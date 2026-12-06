"""Label collection: open every anchored map object once and keep its card.

The label mode reuses the verified (gesture-backed) inspection path.  Only
its candidate list differs: instead of classifier-picked elements it offers
every anchored object, regular mushrooms included, so the game's own card
title becomes the training label for both positives and negatives.

Nothing here dispatches a gesture.  The controller's existing per-candidate
gates (fresh frame identity, calibrated region, single tap, two-frame title
confirmation, verified dismissal) remain the only action path.
"""
from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Mapping

LABEL_MAX_CANDIDATES = 6
LABEL_CANDIDATE_TEMPLATE_ID = "marker-label-collection-v1"
LABEL_TYPES = frozenset({"regular", "fire", "crystal", "water", "poison", "electric"})
# Where a tap's card stays whole on screen.  Measured on 20 read cards: a
# card spans up to 0.26 screen widths either side of the tap (long place
# names; the game only partly pulls edge cards inward) and its top sits up
# to 0.157 above the tap.  A clipped card loses the arrow the reader needs.
CARD_SAFE_X = (0.20, 0.80)
CARD_SAFE_TOP_Y = 0.22

# Order matters: 水晶 must win over 水.
_ELEMENT_WORDS = (
    ("水晶", "crystal"), ("晶", "crystal"), ("crystal", "crystal"),
    ("火", "fire"), ("fire", "fire"),
    ("水", "water"), ("water", "water"),
    ("電", "electric"), ("电", "electric"), ("electric", "electric"),
    ("毒", "poison"), ("poison", "poison"), ("toxic", "poison"),
)
_SIZE_WORDS = (
    ("巨大", "giant"), ("特大", "giant"), ("大型", "large"), ("大", "large"),
    ("小型", "small"), ("小", "small"), ("一般", "normal"), ("普通", "normal"),
    ("giant", "giant"), ("large", "large"), ("big", "large"), ("small", "small"),
    ("normal", "normal"), ("common", "normal"),
)
_MUSHROOM = re.compile(r"(?:蘑菇|菇|mushroom)", re.IGNORECASE)


def _inside(box: Mapping[str, Any], region: tuple[float, float, float, float] | None) -> bool:
    if region is None:
        return True
    try:
        x, y, w, h = (float(box[key]) for key in ("x", "y", "width", "height"))
    except (KeyError, TypeError, ValueError):
        return False
    rx, ry, rw, rh = region
    return rx <= x and ry <= y and x + w <= rx + rw and y + h <= ry + rh


def _tap_readable(box: Mapping[str, Any]) -> bool:
    """The tap point (box centre) must lie where a map card can be verified.

    The card reader accepts a selected point only inside its own map bounds,
    which end above the calibrated tap region; a card opened lower could
    never be read or dismissed.
    """
    from core.mushroom_callout import MAP_X0, MAP_X1, MAP_Y0, MAP_Y1
    try:
        x = float(box["x"]) + float(box["width"]) / 2
        y = float(box["y"]) + float(box["height"]) / 2
    except (KeyError, TypeError, ValueError):
        return False
    return (max(MAP_X0, CARD_SAFE_X[0]) <= x <= min(MAP_X1, CARD_SAFE_X[1])
            and max(MAP_Y0, CARD_SAFE_TOP_Y) <= y <= MAP_Y1)


def label_candidates(detection: Mapping[str, Any], region: tuple[float, float, float, float] | None = None
                     ) -> list[dict[str, Any]]:
    """Every fully visible anchored object, top to bottom, as a candidate.

    ``region`` is the phone's calibrated tap region; an object outside it
    is never listed, so the tap gate's region refusal cannot end a scan.
    """

    diagnostics = detection.get("diagnostics") if isinstance(detection, Mapping) else None
    channel = diagnostics.get("marker_channel") if isinstance(diagnostics, Mapping) else None
    objects = channel.get("objects") if isinstance(channel, Mapping) else None
    if not isinstance(objects, list):
        return []
    usable = []
    for item in objects:
        if (not isinstance(item, Mapping) or item.get("edge_clipped") is not False
                or item.get("label") not in LABEL_TYPES or not isinstance(item.get("bbox"), Mapping)
                or not _inside(item["bbox"], region) or not _tap_readable(item["bbox"])):
            continue
        usable.append(item)
    usable.sort(key=lambda item: (round(item["bbox"]["y"], 3), item["bbox"]["x"]))
    return [{
        "type": item["label"],
        # The tap gate's score is identity confidence, not element
        # confidence; every anchored object is equally worth reading here.
        "score": 1.0,
        "classifier_score": item.get("score"),
        "bbox": deepcopy(dict(item["bbox"])),
        "marker_bbox": deepcopy(item.get("marker_bbox")),
        "anchor": item.get("anchor"),
        "size_verified": False,
        "template_id": LABEL_CANDIDATE_TEMPLATE_ID,
    } for item in usable]


def label_detection(detection: Mapping[str, Any], region: tuple[float, float, float, float] | None = None
                    ) -> dict[str, Any]:
    """Return a copy of a map detection whose candidates are label targets."""

    copied = deepcopy(dict(detection))
    if copied.get("screen_state") != "map":
        return copied
    candidates = label_candidates(copied, region)
    # The element detector's own view stays available: map-proof gates that
    # ask "does this frame still need inspection?" must not count regular
    # mushrooms opened only for labels.
    copied["element_candidates"] = copied.get("candidates", [])
    copied["element_outcome"] = copied.get("outcome")
    copied["candidates"] = candidates
    copied["label_collection"] = True
    if candidates and copied.get("outcome") != "candidates":
        copied["outcome"] = "candidates"
        copied["reason"] = "anchored_objects_for_labeling"
    return copied


def parse_card_title(title: Any) -> dict[str, Any] | None:
    """Map a card title such as ``大水蘑菇`` to ``{type, size}``."""

    if not isinstance(title, str):
        return None
    text = "".join(title.split())
    if not _MUSHROOM.search(text):
        return {"type": "not_mushroom", "size": None, "title": title}
    lowered = text.casefold()
    element = next((value for word, value in _ELEMENT_WORDS if word in lowered), None)
    size = next((value for word, value in _SIZE_WORDS if lowered.startswith(word)), None)
    return {"type": element or "regular", "size": size, "title": title}


def label_records(entries: list[Mapping[str, Any]], *, overview_frame_hash: Any) -> list[dict[str, Any]]:
    """One record per opened object whose card title was read and confirmed."""

    records = []
    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get("navigation_roundtrip_verified") is not True:
            continue
        candidate = entry.get("label_candidate") or entry.get("candidate")
        agreement = entry.get("title_agreement")
        if not isinstance(candidate, Mapping):
            continue
        callout = entry.get("map_callout") if isinstance(entry.get("map_callout"), Mapping) else {}
        title = callout.get("title")
        if not isinstance(title, str):
            # A tap that opened the full details page names the mushroom in
            # the classified items instead of a map card.
            result = entry.get("result") if isinstance(entry.get("result"), Mapping) else {}
            items = result.get("items") if result.get("outcome") in ("found", "no_target") else None
            if isinstance(items, list) and len(items) == 1 and isinstance(items[0], Mapping):
                title = items[0].get("label")
        parsed = parse_card_title(title)
        if parsed is None:
            continue
        records.append({
            "overview_frame_hash": overview_frame_hash,
            "bbox": deepcopy(candidate.get("bbox")),
            "marker_bbox": deepcopy(candidate.get("marker_bbox")),
            "anchor": candidate.get("anchor"),
            "predicted": candidate.get("type"),
            "classifier_score": candidate.get("classifier_score"),
            "card_title": title,
            "card_type": parsed["type"],
            "card_size": parsed["size"],
            "title_confidence": callout.get("label_confidence"),
            "title_confirmed": isinstance(agreement, Mapping) and agreement.get("verified") is True,
            "outcome": (entry.get("result") or {}).get("outcome"),
        })
    return records


__all__ = ["LABEL_MAX_CANDIDATES", "LABEL_TYPES", "label_candidates", "label_detection",
           "label_records", "parse_card_title"]
