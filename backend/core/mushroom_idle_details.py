"""Fail-closed evidence gates for observed idle elemental details sheets.

The idle details sheet in the observed game frame is intentionally kept
separate from the existing mushroom classifier.  It contains a strength
number, an exact mushroom title, a type-specific Pikmin description,
and a join button.  This module only consumes an OCR mapping supplied by its
caller; it does not capture a frame, inspect pixels, choose a tap target, or
perform any device/GPS/network operation.

The full evidence gate requires all four anchors to have confidence >= 0.90.
Observed frames have title confidence 0.30/0.50 and join confidence 0.30,
so they cannot certify a target. ``idle_details_refinement_eligible`` is a deliberately
weaker, non-authorising gate for locating title/join ROIs for a second OCR
pass.  It never returns ``valid=True`` and never grants a tap/target.
"""

from __future__ import annotations

import math
import re
import unicodedata
from copy import deepcopy
from typing import Any, Mapping


MIN_CONFIDENCE = 0.90

# These are not replacements for the strict gate.  They are the observed
# lower bounds used only for a refinement ROI locator.  The original OCR
# confidence is always returned unchanged.
REFINEMENT_TITLE_MIN_CONFIDENCE = 0.30
REFINEMENT_JOIN_MIN_CONFIDENCE = 0.30
# Navigation only needs an exact typed title to recognise that the details
# sheet is open before a safe back action.  It is never a target/classifier
# decision, and still requires strong strength/description/join anchors.
NAVIGATION_TITLE_MIN_CONFIDENCE = 0.30

# Keep the title vocabulary exact and small.  The classifier is deliberately
# not imported here: this helper must not widen or alter its rules.
IDLE_FIRE_TITLES = frozenset({"一般火蘑菇", "大火蘑菇", "大型火蘑菇"})
IDLE_FIRE_DESCRIPTION = "只有不怕火的紅色皮克敏可以摧毀火蘑菇"
IDLE_DESCRIPTIONS = {
    "火": IDLE_FIRE_DESCRIPTION,
    "水": "只有會游泳的藍色皮克敏可以摧毀水蘑菇",
    # Observed on iPhone at Chiesa di Deserto, 2026-09-14; not inferred
    # from the yellow icon or a presumed translation.
    "電": "只有不怕電的黃色皮克敏可以摧毀電蘑菇",
}
IDLE_TITLES = frozenset(size + kind + "蘑菇" for kind in IDLE_DESCRIPTIONS for size in ("一般", "大", "大型"))
IDLE_FIRE_JOIN_TEXTS = frozenset({"參加", "砂參加"})

# The observed idle sheet has the strength number above the title, followed
# by the description and the join control.  These broad normalized regions
# reject status-bar/map-card text while allowing small layout drift.
_REGIONS = {
    "strength": (0.00, 0.30, 0.65, 0.55),
    "title": (0.15, 0.50, 0.85, 0.68),
    "description": (0.02, 0.58, 0.98, 0.72),
    "join": (0.20, 0.63, 0.80, 0.77),
}

_STRENGTH_RE = re.compile(r"[1-9][0-9]{0,2}(?:,[0-9]{3})+")
_DESCRIPTION_TEXTS = frozenset(description + suffix for description in IDLE_DESCRIPTIONS.values()
    for suffix in ("", "。", "."))


def _empty_anchors() -> dict[str, list[dict[str, Any]]]:
    return {"strength": [], "title": [], "description": [], "join": []}


def _result(
    *,
    valid: bool,
    reason: str,
    anchors: dict[str, list[dict[str, Any]]],
    eligible: bool | None = None,
) -> dict[str, Any]:
    description_indices = [item["index"] for item in anchors["description"]]
    result: dict[str, Any] = {
        "valid": bool(valid),
        "reason": reason,
        "anchors": anchors,
        # The caller may remove only this exact, verified description from
        # classifier input.  No other OCR text is implicitly trusted.
        "description_indices": description_indices,
    }
    if eligible is not None:
        result["eligible"] = bool(eligible)
    return result


def _number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _box(value: Any) -> tuple[float, float, float, float] | None:
    if isinstance(value, Mapping):
        values = tuple(value.get(key) for key in ("x", "y", "width", "height"))
    elif isinstance(value, (list, tuple)) and len(value) == 4:
        values = tuple(value)
    else:
        return None
    if any(not _number(item) for item in values):
        return None
    x, y, width, height = (float(item) for item in values)
    if not (0.0 <= x < 1.0 and 0.0 <= y < 1.0):
        return None
    if not (0.0 < width <= 1.0 and 0.0 < height <= 1.0):
        return None
    if x + width > 1.000001 or y + height > 1.000001:
        return None
    return x, y, width, height


def _line_box(line: Mapping[str, Any]) -> tuple[float, float, float, float] | None:
    direct = _box(line)
    if direct is not None:
        return direct
    return _box(line.get("bbox"))


def _compact(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in normalized if not character.isspace())


def _prepare_lines(ocr: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    if not isinstance(ocr, Mapping) or not isinstance(ocr.get("lines"), list):
        return None, "ocr_lines_unavailable"

    prepared: list[dict[str, Any]] = []
    for index, raw_line in enumerate(ocr["lines"]):
        if not isinstance(raw_line, Mapping):
            return None, "ocr_line_malformed"
        text = raw_line.get("text")
        confidence = raw_line.get("confidence")
        box = _line_box(raw_line)
        if not isinstance(text, str) or not _number(confidence) or not 0.0 <= float(confidence) <= 1.0:
            return None, "ocr_line_malformed"
        if box is None:
            return None, "ocr_bbox_invalid"
        prepared.append(
            {
                "index": index,
                "text": text,
                "compact": _compact(text),
                "confidence": float(confidence),
                "box": box,
                "line": deepcopy(dict(raw_line)),
            }
        )
    return prepared, None


def _inside(box: tuple[float, float, float, float], region: tuple[float, float, float, float]) -> bool:
    x, y, width, height = box
    rx0, ry0, rx1, ry1 = region
    return x >= rx0 and y >= ry0 and x + width <= rx1 and y + height <= ry1


def _anchor_record(candidate: dict[str, Any]) -> dict[str, Any]:
    record = candidate["line"]
    record["index"] = candidate["index"]
    return record


def _matches(role: str, compact: str) -> bool:
    if role == "strength":
        return _STRENGTH_RE.fullmatch(compact) is not None
    if role == "title":
        return compact in IDLE_TITLES
    if role == "description":
        return compact in _DESCRIPTION_TEXTS
    if role == "join":
        return compact in IDLE_FIRE_JOIN_TEXTS
    return False


def _select(
    lines: list[dict[str, Any]],
    role: str,
) -> tuple[dict[str, Any] | None, str | None]:
    region = _REGIONS[role]
    candidates = [
        line
        for line in lines
        if _matches(role, line["compact"]) and _inside(line["box"], region)
    ]
    if not candidates:
        return None, f"{role}_missing"
    if len(candidates) != 1:
        return None, f"{role}_ambiguous"
    return candidates[0], None


def _size_ok(role: str, box: tuple[float, float, float, float]) -> bool:
    _, _, width, height = box
    ranges = {
        "strength": (0.03, 0.65, 0.004, 0.10),
        "title": (0.04, 0.70, 0.004, 0.10),
        "description": (0.10, 0.96, 0.004, 0.08),
        "join": (0.03, 0.45, 0.004, 0.09),
    }
    min_width, max_width, min_height, max_height = ranges[role]
    return min_width <= width <= max_width and min_height <= height <= max_height


def _layout_reason(selected: dict[str, dict[str, Any]]) -> str | None:
    title_text = selected["title"]["compact"]
    description_text = selected["description"]["compact"].rstrip("。.")
    if not any(title_text.endswith(kind + "蘑菇") and description_text == description
               for kind, description in IDLE_DESCRIPTIONS.items()):
        return "title_description_type_mismatch"
    strength = selected["strength"]["box"]
    title = selected["title"]["box"]
    description = selected["description"]["box"]
    join = selected["join"]["box"]
    for role, candidate in selected.items():
        if not _size_ok(role, candidate["box"]):
            return f"{role}_geometry_invalid"

    strength_bottom = strength[1] + strength[3]
    title_bottom = title[1] + title[3]
    description_bottom = description[1] + description[3]
    if strength_bottom > title[1] - 0.015:
        return "strength_not_above_title"
    if description[1] < title_bottom + 0.004:
        return "description_not_below_title"
    if join[1] < description_bottom + 0.004:
        return "join_not_below_description"

    title_center = title[0] + title[2] / 2.0
    description_center = description[0] + description[2] / 2.0
    join_center = join[0] + join[2] / 2.0
    if abs(title_center - description_center) > 0.22:
        return "title_description_misaligned"
    if abs(join_center - description_center) > 0.30:
        return "join_description_misaligned"
    return None


def _analyze(ocr: Any) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]] | None, str | None]:
    anchors = _empty_anchors()
    lines, parse_error = _prepare_lines(ocr)
    if lines is None:
        return anchors, None, parse_error

    selected: dict[str, dict[str, Any]] = {}
    for role in ("strength", "title", "description", "join"):
        candidate, error = _select(lines, role)
        if candidate is None:
            return anchors, None, error
        selected[role] = candidate
        anchors[role].append(_anchor_record(candidate))

    layout_error = _layout_reason(selected)
    if layout_error is not None:
        return anchors, None, layout_error
    return anchors, selected, None


def _confidence_reason(
    selected: dict[str, dict[str, Any]],
    *,
    title_min: float,
    join_min: float,
    strength_min: float = MIN_CONFIDENCE,
) -> str | None:
    minimums = {
        "strength": strength_min,
        "description": MIN_CONFIDENCE,
        "title": title_min,
        "join": join_min,
    }
    for role, minimum in minimums.items():
        if selected[role]["confidence"] < minimum:
            return f"{role}_confidence_below_threshold"
    return None


def idle_details_evidence(ocr: Any) -> dict[str, Any]:
    """Return strict evidence for the observed idle fire/water layout.

    All four anchors, including title and join, must have confidence >= 0.90.
    The returned description record includes its original zero-based OCR line
    index in both ``anchors["description"][0]["index"]`` and
    ``description_indices``.  A valid result contains no synthetic
    ``總工作量``/workload anchor.
    """

    anchors, selected, error = _analyze(ocr)
    if selected is None:
        return _result(valid=False, reason=error or "idle_details_unverified", anchors=anchors)

    confidence_error = _confidence_reason(
        selected,
        title_min=MIN_CONFIDENCE,
        join_min=MIN_CONFIDENCE,
    )
    if confidence_error is not None:
        return _result(valid=False, reason=confidence_error, anchors=anchors)
    return _result(valid=True, reason="idle_details_anchors_verified", anchors=anchors)


def idle_details_refinement_eligible(ocr: Any) -> dict[str, Any]:
    """Locate exact title/join ROIs for a second OCR pass, without authority.

    The fixed type-specific description requires >= 0.90; the strength
    number >= 0.50 and exact title/join >= 0.30 only locate a second read.
    The result is always ``valid=False``. Navigation and target decisions
    must independently pass their respective evidence gates afterward.
    """

    anchors, selected, error = _analyze(ocr)
    if selected is None:
        return _result(valid=False, eligible=False, reason=error or "refinement_not_eligible", anchors=anchors)

    confidence_error = _confidence_reason(
        selected,
        title_min=REFINEMENT_TITLE_MIN_CONFIDENCE,
        join_min=REFINEMENT_JOIN_MIN_CONFIDENCE,
        strength_min=.50,
    )
    if confidence_error is not None:
        return _result(valid=False, eligible=False, reason=confidence_error, anchors=anchors)
    return _result(valid=False, eligible=True, reason="idle_details_refinement_eligible", anchors=anchors)


def idle_navigation_evidence(ocr: Any) -> dict[str, Any]:
    """Verify the details sheet for safe navigation, never for targeting.

    Exact type-specific description and join remain >= .90. The numeric
    strength (.50) and exact typed title (.30) are layout hints only, not
    readings of size or strength. This matches the observed idle water sheet
    while preserving the strict .90 target gate separately.
    """

    anchors, selected, error = _analyze(ocr)
    if selected is None:
        return _result(valid=False, reason=error or "idle_navigation_unverified", anchors=anchors)

    confidence_error = _confidence_reason(
        selected,
        title_min=NAVIGATION_TITLE_MIN_CONFIDENCE,
        join_min=MIN_CONFIDENCE,
        strength_min=.50,
    )
    if confidence_error is not None:
        return _result(valid=False, reason=confidence_error, anchors=anchors)
    return _result(valid=True, reason="idle_navigation_anchors_verified", anchors=anchors)


__all__ = [
    "IDLE_FIRE_DESCRIPTION",
    "IDLE_FIRE_JOIN_TEXTS",
    "IDLE_FIRE_TITLES",
    "MIN_CONFIDENCE",
    "idle_details_evidence",
    "idle_navigation_evidence",
    "idle_details_refinement_eligible",
]
