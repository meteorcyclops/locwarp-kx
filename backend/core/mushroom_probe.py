"""Pure, text-first OCR classification for the mushroom finder.

This module deliberately has no device, GPS, tap, subprocess, filesystem, or
network dependency.  It consumes the JSON emitted by ``macos/petal-ocr`` and
returns a conservative result suitable for an orchestration layer to inspect.

Only complete, high-confidence OCR labels are classified.  The first version
does not contain an icon/image model: a mushroom icon without a readable name
is therefore ``unknown``.  ``source='phone'`` additionally requires fresh,
identity-checked context and a GPS acknowledgement; an offline result is
never presented as phone-verified.
"""

from __future__ import annotations

import math
import re
import time
import unicodedata
from typing import Any


MODEL_VERSION = "mushroom-ocr-text-v1"
MIN_CONFIDENCE = 0.90
MAX_PHONE_FRAME_AGE_SECONDS = 5.0


# The aliases are intentionally small and explicit.  Matching is against a
# complete label (plus an optional quantity suffix), not an arbitrary
# substring.  Longer aliases precede their one-character forms below.
_TYPE_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("ice_blue", "color", ("冰藍色", "冰蓝色", "冰藍", "冰蓝", "ice blue", "iceblue")),
    ("yellow", "color", ("黃色", "黄色", "黃", "黄", "yellow")),
    ("purple", "color", ("紫色", "紫", "purple")),
    ("white", "color", ("白色", "白", "white")),
    ("gray", "color", ("灰色", "灰", "gray", "grey")),
    ("pink", "color", ("粉紅色", "粉红色", "粉紅", "粉红", "粉色", "pink")),
    ("red", "color", ("紅色", "红色", "紅", "红", "red")),
    ("blue", "color", ("藍色", "蓝色", "藍", "蓝", "blue")),
    ("crystal", "element", ("水晶", "晶", "crystal")),
    ("electric", "element", ("電氣", "电气", "電", "电", "electric", "thunder")),
    ("fire", "element", ("火焰", "火", "fire")),
    ("water", "element", ("水", "water")),
    ("poison", "element", ("毒", "poison")),
)

_LARGE_ALIASES = ("大型", "大號", "大号", "large", "大")
_ORDINARY_SIZE_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("small", ("小型", "小號", "小号", "small", "小")),
    ("medium", ("中型", "中號", "中号", "medium", "中")),
    ("normal", ("普通", "一般", "正常", "normal", "common", "ordinary")),
)
_GIANT_ALIASES = ("巨型", "巨大", "giant")
_EVENT_ALIASES = ("活動", "活动", "限定", "限時", "限时", "event", "seasonal", "special")
_MUSHROOM_ALIASES = ("蘑菇", "菇", "mushrooms", "mushroom")

# UI evidence is intentionally not inferred from a recognized item line.  A
# line containing only a mushroom name proves an item label, not that the
# screen is a game details/list screen.
_DETAIL_WORKLOAD_ZH = ("總工作量", "总工作量", "大家的合計工作力")
_DETAIL_WORKLOAD_EN = ("total workload", "totalworkload")
_DETAIL_JOIN_ZH = ("參加", "参加")
_DETAIL_JOIN_EN = ("join",)
_EXPEDITION_ZH = ("遠征", "远征")
_EXPEDITION_EN = ("expedition",)
_MUSHROOM_UI_EXACT = {
    "蘑菇",
    "菇列表",
    "蘑菇列表",
    "蘑菇清單",
    "蘑菇清单",
    "mushroom",
    "mushrooms",
    "mushroomlist",
    "mushroommenu",
    "mushroomexpedition",
    "蘑菇遠征",
    "蘑菇远征",
}
_ALL_MARKERS = {
    "全部",
    "所有",
    "完整",
    "完整列表",
    "清單完整",
    "清单完整",
    "all",
    "allmushrooms",
    "complete",
    "completelist",
    "fulllist",
}
_BLOCKED_MARKERS = (
    "解鎖",
    "解锁",
    "鎖定",
    "锁定",
    "登入",
    "登录",
    "lockscreen",
    "screenlocked",
    "appnotforeground",
    "permissiondenied",
    "wdaerror",
)


def _empty_result(*, screen_state: str = "unknown", reason: str = "unknown") -> dict[str, Any]:
    return {
        "outcome": "unknown",
        "screen_state": screen_state,
        "reason": reason,
        "items": [],
        "density_count": None,
        "model_version": MODEL_VERSION,
    }


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _clean_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).strip()
    return re.sub(r"\s+", " ", value)


def _compact(value: str) -> str:
    """Normalize OCR text for exact-ish label matching.

    Unicode punctuation, spaces, and OCR separators are removed.  ASCII
    letters are case-folded.  The parser still anchors the resulting string,
    so removing punctuation cannot turn an arbitrary sentence into a label.
    """

    value = unicodedata.normalize("NFKC", value).casefold()
    return "".join(
        char
        for char in value
        if char.isalnum() or "\u3400" <= char <= "\u9fff" or "\uF900" <= char <= "\uFAFF"
    )


def _sorted_aliases(aliases: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    return tuple(sorted((_compact(alias) for alias in aliases), key=len, reverse=True))


def _normalise_ocr(ocr: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    if not isinstance(ocr, dict):
        return None, "malformed_ocr"
    width = ocr.get("width")
    height = ocr.get("height")
    if not _is_number(width) or not _is_number(height) or width <= 0 or height <= 0:
        return None, "malformed_dimensions"
    raw_lines = ocr.get("lines")
    if not isinstance(raw_lines, list):
        return None, "malformed_lines"

    result: list[dict[str, Any]] = []
    for index, line in enumerate(raw_lines):
        if not isinstance(line, dict) or not isinstance(line.get("text"), str):
            return None, f"malformed_line_{index}"
        text = _clean_text(line["text"])
        confidence = line.get("confidence")
        values = tuple(line.get(key) for key in ("x", "y", "width", "height"))
        if not text:
            return None, f"malformed_line_{index}"
        if not _is_number(confidence) or confidence < 0 or confidence > 1:
            return None, f"malformed_confidence_{index}"
        if any(not _is_number(value) for value in values):
            return None, f"malformed_bbox_{index}"
        x, y, box_width, box_height = values
        # petal-ocr returns normalized top-left boxes, even though width/height
        # describe the source image in pixels.
        if (
            x < 0
            or y < 0
            or box_width <= 0
            or box_height <= 0
            or x > 1
            or y > 1
            or x + box_width > 1.000001
            or y + box_height > 1.000001
        ):
            return None, f"malformed_bbox_{index}"
        result.append(
            {
                "index": index,
                "text": text,
                "compact": _compact(text),
                "confidence": float(confidence),
                "x": float(x),
                "y": float(y),
                "width": float(box_width),
                "height": float(box_height),
            }
        )
    return result, None


def _quantity_suffixes() -> tuple[str, ...]:
    # A small, bounded suffix allows OCR such as "...蘑菇 ×2" without making
    # arbitrary trailing prose part of a label.
    return ("",) + tuple(str(number) for number in range(1, 1000)) + tuple(
        f"x{number}" for number in range(1, 1000)
    )


_QUANTITY_SUFFIXES = _quantity_suffixes()


def _matches_base(compact: str, base: str) -> bool:
    if compact == base:
        return True
    if not compact.startswith(base):
        return False
    suffix = compact[len(base) :]
    return suffix in _QUANTITY_SUFFIXES


def _label_result(
    *, size: str, mushroom_type: str, family: str, target: bool
) -> dict[str, Any]:
    return {
        "size": size,
        "type": mushroom_type,
        "family": family,
        "target": target,
    }


def _match_typed(compact: str, size_specs: tuple[tuple[str, tuple[str, ...]], ...], *, target: bool) -> dict[str, Any] | None:
    """Match a complete size + typed mushroom label in either common order."""

    for size, raw_size_aliases in size_specs:
        size_aliases = _sorted_aliases(raw_size_aliases)
        for mushroom_type, family, raw_type_aliases in _TYPE_SPECS:
            type_aliases = _sorted_aliases(raw_type_aliases)
            for size_alias in size_aliases:
                for type_alias in type_aliases:
                    for mushroom_alias in _sorted_aliases(_MUSHROOM_ALIASES):
                        bases = (
                            f"{size_alias}{type_alias}{mushroom_alias}",
                            f"{size_alias}的{type_alias}{mushroom_alias}",
                            f"{type_alias}{size_alias}{mushroom_alias}",
                        )
                        if any(_matches_base(compact, base) for base in bases):
                            return _label_result(
                                size=size,
                                mushroom_type=mushroom_type,
                                family=family,
                                target=target,
                            )
    return None


def _match_generic(compact: str, size_specs: tuple[tuple[str, tuple[str, ...]], ...]) -> dict[str, Any] | None:
    for size, raw_size_aliases in size_specs:
        for size_alias in _sorted_aliases(raw_size_aliases):
            for mushroom_alias in _sorted_aliases(_MUSHROOM_ALIASES):
                if _matches_base(compact, f"{size_alias}{mushroom_alias}"):
                    # The public schema has a closed family enum.  A generic
                    # ordinary/giant/event label is still useful as a
                    # non-target item; color is the neutral family used by the
                    # text-only classifier when no element was named.
                    return _label_result(
                        size=size,
                        mushroom_type="unknown",
                        family="color",
                        target=False,
                    )
    return None


def _contains_mushroom(compact: str) -> bool:
    return any(alias in compact for alias in _sorted_aliases(_MUSHROOM_ALIASES))


def _contains_exclusion(compact: str) -> bool:
    aliases = _sorted_aliases(_GIANT_ALIASES + _EVENT_ALIASES)
    return any(alias in compact for alias in aliases)


def _parse_label(compact: str) -> tuple[str, dict[str, Any] | None]:
    """Return ``target``, ``non_target``, ``ambiguous`` or ``unrecognized``."""

    if not compact:
        return "unrecognized", None

    # Exclusions are checked before Large.  Thus "Large Giant ..." cannot be
    # accidentally promoted to a target by finding only the Large token.
    if _contains_exclusion(compact):
        giant = _match_typed(compact, (("giant", _GIANT_ALIASES),), target=False)
        if giant is not None:
            return "non_target", giant
        giant_generic = _match_generic(compact, (("giant", _GIANT_ALIASES),))
        if giant_generic is not None:
            return "non_target", giant_generic
        event = _match_typed(compact, (("event", _EVENT_ALIASES),), target=False)
        if event is not None:
            return "non_target", event
        event_generic = _match_generic(compact, (("event", _EVENT_ALIASES),))
        if event_generic is not None:
            return "non_target", event_generic
        if _contains_mushroom(compact):
            return "ambiguous", None

    target = _match_typed(
        compact,
        (("large", _LARGE_ALIASES),),
        target=True,
    )
    if target is not None:
        return "target", target

    for size, aliases in _ORDINARY_SIZE_SPECS:
        typed = _match_typed(compact, ((size, aliases),), target=False)
        if typed is not None:
            return "non_target", typed
    ordinary_generic = _match_generic(compact, _ORDINARY_SIZE_SPECS)
    if ordinary_generic is not None:
        return "non_target", ordinary_generic

    # A complete large/giant/ordinary marker without a known color/element is
    # not enough to claim a target or a negative result.
    if _contains_mushroom(compact) and any(
        alias in compact
        for alias in _sorted_aliases(_LARGE_ALIASES + _GIANT_ALIASES + tuple(
            alias for _, aliases in _ORDINARY_SIZE_SPECS for alias in aliases
        ))
    ):
        return "ambiguous", None
    return "unrecognized", None


def _bbox(line: dict[str, Any]) -> list[float]:
    return [line["x"], line["y"], line["width"], line["height"]]


def _item_from_line(line: dict[str, Any], parsed: dict[str, Any]) -> dict[str, Any]:
    item = {
        "label": line["text"],
        "size": parsed["size"],
        "type": parsed["type"],
        "family": parsed["family"],
        "target": bool(parsed["target"]),
        "confidence": line["confidence"],
        "bbox": _bbox(line),
        "_line_index": line["index"],
    }
    return item


def _nearby(a: dict[str, Any], b: dict[str, Any]) -> bool:
    ax0, ay0 = a["x"], a["y"]
    ax1, ay1 = ax0 + a["width"], ay0 + a["height"]
    bx0, by0 = b["x"], b["y"]
    bx1, by1 = bx0 + b["width"], by0 + b["height"]
    horizontal = max(0.0, max(ax0, bx0) - min(ax1, bx1)) <= 0.08
    vertical = max(0.0, max(ay0, by0) - min(ay1, by1)) <= 0.08
    same_row = abs((ay0 + ay1) / 2 - (by0 + by1) / 2) <= 0.035
    same_column = abs((ax0 + ax1) / 2 - (bx0 + bx1) / 2) <= 0.16
    return (horizontal and same_row) or (vertical and same_column)


def _is_label_fragment(line: dict[str, Any]) -> bool:
    compact = line["compact"]
    if len(compact) > 24 or not compact:
        return False
    known = _sorted_aliases(
        _LARGE_ALIASES
        + _GIANT_ALIASES
        + _EVENT_ALIASES
        + tuple(alias for _, aliases in _ORDINARY_SIZE_SPECS for alias in aliases)
        + tuple(alias for _, _, aliases in _TYPE_SPECS for alias in aliases)
        + _MUSHROOM_ALIASES
    )
    return any(alias in compact for alias in known)


def _extract_items(lines: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool, bool, bool]:
    """Extract labels and return items, ambiguity, low-confidence, unparsed."""

    direct: dict[int, tuple[str, dict[str, Any]]] = {}
    ambiguous = False
    low_confidence = False
    unparsed_mushroom = False

    for line in lines:
        status, parsed = _parse_label(line["compact"])
        if status == "ambiguous":
            ambiguous = True
        elif parsed is not None:
            direct[line["index"]] = (status, parsed)
            if line["confidence"] < MIN_CONFIDENCE:
                low_confidence = True
        elif _contains_mushroom(line["compact"]) and not _is_mushroom_ui_line(line):
            unparsed_mushroom = True

    # Vision can wrap a label into two adjacent lines.  Join only short,
    # label-like fragments with reliable confidence and a tight geometry; do
    # not join arbitrary sentences.
    consumed: set[int] = set()
    unresolved = [line for line in lines if line["index"] not in direct]
    for offset, first in enumerate(unresolved):
        if first["index"] in consumed or first["confidence"] < MIN_CONFIDENCE or not _is_label_fragment(first):
            continue
        for second in unresolved[offset + 1 :]:
            if second["index"] in consumed or second["confidence"] < MIN_CONFIDENCE or not _is_label_fragment(second):
                continue
            if not _nearby(first, second):
                continue
            ordered = sorted((first, second), key=lambda line: (line["y"], line["x"]))
            candidates = (
                "".join(line["compact"] for line in ordered),
                "".join(line["compact"] for line in reversed(ordered)),
            )
            parsed_result: tuple[str, dict[str, Any]] | None = None
            for candidate in candidates:
                status, parsed = _parse_label(candidate)
                if parsed is not None:
                    if parsed_result is not None and parsed_result[1] != parsed:
                        ambiguous = True
                        parsed_result = None
                        break
                    parsed_result = (status, parsed)
            if parsed_result is None:
                continue
            status, parsed = parsed_result
            x0 = min(first["x"], second["x"])
            y0 = min(first["y"], second["y"])
            x1 = max(first["x"] + first["width"], second["x"] + second["width"])
            y1 = max(first["y"] + first["height"], second["y"] + second["height"])
            merged = {
                "label": f"{first['text']} {second['text']}",
                "size": parsed["size"],
                "type": parsed["type"],
                "family": parsed["family"],
                "target": bool(parsed["target"]),
                "confidence": min(first["confidence"], second["confidence"]),
                "bbox": [x0, y0, x1 - x0, y1 - y0],
                "_line_index": min(first["index"], second["index"]),
            }
            direct[first["index"]] = (status, merged)
            consumed.update((first["index"], second["index"]))
            break

    items: list[dict[str, Any]] = []
    for index in sorted(direct):
        status, parsed = direct[index]
        if "label" in parsed:
            item = parsed
        else:
            line = next(line for line in lines if line["index"] == index)
            item = _item_from_line(line, parsed)
        # Merged entries already contain the public fields; direct entries
        # produced by _item_from_line do as well.
        items.append(item)

    # Two different high-confidence labels occupying the same visual cell are
    # contradictory.  Distinct list rows are allowed.
    for left_index, left in enumerate(items):
        for right in items[left_index + 1 :]:
            if left["_line_index"] == right["_line_index"]:
                if left["size"] != right["size"] or left["type"] != right["type"]:
                    ambiguous = True
                continue
            if _boxes_conflict(left["bbox"], right["bbox"]):
                if (left["size"], left["type"], left["target"]) != (
                    right["size"],
                    right["type"],
                    right["target"],
                ):
                    ambiguous = True

    # Recompute this after wrapped-label promotion.  In particular, the
    # second fragment of a merged label must not remain as an unread mushroom
    # line, while an independent unread line must still block a negative
    # result.
    recognized_indices = set(direct)
    unparsed_mushroom = any(
        _contains_mushroom(line["compact"])
        and line["index"] not in recognized_indices
        and line["index"] not in consumed
        and not _is_mushroom_ui_line(line)
        for line in lines
    )

    return items, ambiguous, low_confidence, unparsed_mushroom


def _boxes_conflict(left: list[float], right: list[float]) -> bool:
    lx, ly, lw, lh = left
    rx, ry, rw, rh = right
    lright, lbottom = lx + lw, ly + lh
    rright, rbottom = rx + rw, ry + rh
    overlap_width = max(0.0, min(lright, rright) - max(lx, rx))
    overlap_height = max(0.0, min(lbottom, rbottom) - max(ly, ry))
    overlap = overlap_width * overlap_height
    smaller = min(lw * lh, rw * rh)
    if smaller <= 0:
        return True
    return overlap / smaller >= 0.55


def _contains_anchor(compact: str, aliases: tuple[str, ...]) -> bool:
    compact_aliases = _sorted_aliases(aliases)
    for alias in compact_aliases:
        if compact == alias or compact.startswith(alias):
            remainder = compact[len(alias) :]
            # Chinese counters and English numeric totals are safe suffixes;
            # arbitrary prose is not an anchor.
            if not remainder or remainder.isdigit():
                return True
    return False


def _detail_workload(line: dict[str, Any]) -> bool:
    return _contains_anchor(line["compact"], _DETAIL_WORKLOAD_ZH + _DETAIL_WORKLOAD_EN)


def _detail_join(line: dict[str, Any]) -> bool:
    compact = line["compact"]
    if _contains_anchor(compact, _DETAIL_JOIN_ZH):
        return True
    # English word boundaries are approximated after NFKC compaction.  The
    # accepted labels are exact ``join`` or a numeric/short UI suffix, never
    # e.g. ``joining`` or an arbitrary sentence.
    return _contains_anchor(compact, _DETAIL_JOIN_EN)


def _is_expedition_line(line: dict[str, Any]) -> bool:
    compact = line["compact"]
    if compact in _sorted_aliases(_EXPEDITION_ZH + _EXPEDITION_EN):
        return True
    return compact in {
        "蘑菇遠征",
        "蘑菇远征",
        "expeditionlist",
        "mushroomexpedition",
    }


def _is_mushroom_ui_line(line: dict[str, Any]) -> bool:
    compact = line["compact"]
    if compact in _MUSHROOM_UI_EXACT:
        return True
    return compact.startswith(("mushroomlist", "mushroommenu", "蘑菇列表", "蘑菇清單", "蘑菇清单"))


def _is_complete_marker(line: dict[str, Any]) -> tuple[bool, int | None]:
    compact = line["compact"]
    if compact in _ALL_MARKERS:
        return True, None
    if re.fullmatch(r"showing(\d+)of(\d+)", compact):
        match = re.fullmatch(r"showing(\d+)of(\d+)", compact)
        assert match is not None
        return match.group(1) == match.group(2), int(match.group(2))
    if re.fullmatch(r"(?:\d+)of(?:\d+)", compact):
        match = re.fullmatch(r"(\d+)of(\d+)", compact)
        assert match is not None
        return match.group(1) == match.group(2), int(match.group(2))
    raw = line["text"].casefold()
    match = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", raw)
    if match:
        return match.group(1) == match.group(2), int(match.group(2))
    match = re.fullmatch(r"\s*(?:共|總共|总共|total)\s*(\d+)\s*", raw, flags=re.IGNORECASE)
    if match:
        return True, int(match.group(1))
    return False, None


def _validate_phone_context(context: dict[str, Any], now: float | None) -> str | None:
    source = context.get("source", "offline")
    if source != "phone":
        if source == "offline":
            return None
        return "invalid_source"

    device_udid = context.get("device_udid")
    expected_udid = context.get("expected_udid")
    if not isinstance(device_udid, str) or not device_udid:
        return "phone_udid_missing"
    if not isinstance(expected_udid, str) or not expected_udid:
        return "phone_expected_udid_missing"
    if device_udid != expected_udid:
        return "phone_udid_mismatch"

    location_epoch = context.get("location_epoch")
    expected_epoch = context.get("expected_epoch")
    if location_epoch is None or expected_epoch is None:
        return "phone_epoch_missing"
    if isinstance(location_epoch, (dict, list)) or isinstance(expected_epoch, (dict, list)):
        return "phone_epoch_malformed"
    if isinstance(location_epoch, (int, float)) or isinstance(expected_epoch, (int, float)):
        if not _is_number(location_epoch) or not _is_number(expected_epoch):
            return "phone_epoch_malformed"
        if location_epoch != expected_epoch:
            return "phone_epoch_mismatch"
    elif location_epoch != expected_epoch:
        return "phone_epoch_mismatch"

    if context.get("app_verified") is not True:
        return "phone_app_unverified"

    captured_at = context.get("captured_at")
    gps_ack_at = context.get("gps_ack_at")
    if not _is_number(captured_at):
        return "phone_capture_time_missing"
    if not _is_number(gps_ack_at):
        # A read-only current-point inspection without a cache ACK cannot
        # establish that this frame belongs after the expected GPS delivery.
        return "phone_gps_ack_missing"
    reference_now = time.time() if now is None else now
    if not _is_number(reference_now):
        return "phone_now_malformed"
    if captured_at > reference_now or gps_ack_at > reference_now:
        return "phone_frame_future"
    if reference_now - captured_at > MAX_PHONE_FRAME_AGE_SECONDS:
        return "phone_frame_stale"
    if captured_at < gps_ack_at:
        return "phone_frame_before_gps_ack"
    return None


def _public_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "label": item["label"],
            "size": item["size"],
            "type": item["type"],
            "family": item["family"],
            "target": item["target"],
            "confidence": item["confidence"],
            "bbox": item["bbox"],
        }
        for item in items
    ]


def classify_ocr(
    ocr: dict,
    *,
    context: dict | None = None,
    now: float | None = None,
) -> dict:
    """Classify OCR text into a conservative mushroom finding result.

    ``ocr`` must be the normalized top-left JSON shape emitted by
    ``macos/petal-ocr``.  For a phone source, ``context`` must prove the
    expected UDID/epoch, a fresh frame, a post-GPS-ACK timestamp, and a
    verified foreground app.  Offline input may be used for fixtures and
    manual review, but its result reason remains explicitly offline.
    """

    result = _empty_result()
    if context is not None and not isinstance(context, dict):
        result.update(screen_state="blocked", reason="invalid_context")
        return result
    context_data = context or {}
    context_error = _validate_phone_context(context_data, now)
    if context_error is not None:
        result.update(screen_state="blocked", reason=context_error)
        return result
    source = context_data.get("source", "offline")

    lines, ocr_error = _normalise_ocr(ocr)
    if ocr_error is not None or lines is None:
        result["reason"] = ocr_error or "malformed_ocr"
        return result

    if any(
        line["confidence"] >= MIN_CONFIDENCE
        and any(marker in line["compact"] for marker in _BLOCKED_MARKERS)
        for line in lines
    ):
        result.update(screen_state="blocked", reason="blocked_screen")
        return result

    from core.mushroom_idle_details import idle_details_evidence
    idle = idle_details_evidence(ocr)
    # Only the exact type-specific description in an independently verified
    # idle sheet is explanatory text. Unknown mushroom prose still blocks.
    description_indices = set(idle.get("description_indices", [])) if idle.get("valid") else set()
    items, ambiguous, low_confidence, unparsed_mushroom = _extract_items(
        [line for line in lines if line["index"] not in description_indices])
    if ambiguous:
        result["reason"] = "ambiguous_labels"
        return result
    if not items:
        result["reason"] = "no_mushroom_text"
        return result
    if low_confidence:
        result["reason"] = "low_confidence_mushroom_label"
        return result
    if unparsed_mushroom:
        result["reason"] = "unread_mushroom_label"
        return result

    high_workload = [line for line in lines if line["confidence"] >= MIN_CONFIDENCE and _detail_workload(line)]
    high_join = [line for line in lines if line["confidence"] >= MIN_CONFIDENCE and _detail_join(line)]
    detail_evidence = bool(high_workload and high_join) or idle.get("valid") is True

    high_expedition = [line for line in lines if line["confidence"] >= MIN_CONFIDENCE and _is_expedition_line(line)]
    high_mushroom_ui = [
        line
        for line in lines
        if line["confidence"] >= MIN_CONFIDENCE and _is_mushroom_ui_line(line)
    ]
    list_evidence = bool(high_expedition and high_mushroom_ui)

    if detail_evidence and list_evidence:
        result["reason"] = "conflicting_screen_evidence"
        return result

    target_items = [item for item in items if item["target"]]
    if detail_evidence:
        if len(items) != 1:
            result["reason"] = "details_multiple_items"
            return result
        result.update(
            outcome="found" if target_items else "no_target",
            screen_state="mushroom_details",
            reason=(
                "target_found_details_phone"
                if target_items and source == "phone"
                else "target_found_details_offline"
                if target_items
                else "no_target_details_phone"
                if source == "phone"
                else "no_target_details_offline"
            ),
            items=_public_items(items),
        )
        return result

    if list_evidence:
        complete = False
        marker_total: int | None = None
        for line in lines:
            if line["confidence"] < MIN_CONFIDENCE:
                continue
            marker, total = _is_complete_marker(line)
            if marker:
                complete = True
                marker_total = total if total is not None else marker_total
        if target_items:
            result.update(
                outcome="found",
                screen_state="mushroom_list",
                reason="target_found_list_phone" if source == "phone" else "target_found_list_offline",
                items=_public_items(items),
            )
        elif complete:
            result.update(
                outcome="no_target",
                screen_state="mushroom_list",
                reason="no_target_complete_list_phone" if source == "phone" else "no_target_complete_list_offline",
                items=_public_items(items),
            )
        else:
            result["reason"] = "incomplete_mushroom_list"
            return result
        # A count is only exposed when the visible list has explicit complete
        # evidence and the optional total agrees with the parsed item count.
        if complete and (marker_total is None or marker_total == len(items)):
            result["density_count"] = len(items)
        return result

    result["reason"] = "screen_unverified"
    return result


__all__ = ["classify_ocr", "MODEL_VERSION"]
