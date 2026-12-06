"""Pure evidence gates for the intermediate mushroom map callout.

The first tap on a map mushroom can reveal a small black information card
instead of the mushroom details page.  This module recognises that card from
an already captured frame only.  It performs no phone, GPS, OCR, filesystem,
or network I/O; OCR and image bytes are supplied by the caller.
"""

from __future__ import annotations

import io
import math
import re
import unicodedata
from typing import Any, Callable, Mapping

from PIL import Image, ImageOps


MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000

# A callout must be in the map body, not in the status/navigation bars.  These
# are intentionally broad map bounds; the selected-point and card geometry
# gates provide the more specific binding.
MAP_X0, MAP_X1 = 0.02, 0.98
MAP_Y0, MAP_Y1 = 0.08, 0.82
# A mushroom close to the top edge can place its black callout above the map
# body's ordinary OCR margin (the live iPhone frame observed 0.068).  Only the
# callout's text/card geometry may use this narrower top allowance; the
# selected mushroom point must still remain inside MAP_Y0..MAP_Y1 below.
CALLOUT_Y0 = 0.045

_FORBIDDEN_LABELS = ("參加", "参加", "加入", "購買", "购买", "buy", "purchase", "join")
_ARROW_TEXT = frozenset({">", "＞", "›", "»", "→", "➜", "➤"})
MAX_CARD_ARROW_PADDING = .18  # Wrapped place names leave extra right padding.
# Vision can report a line visibly touching the screen edge with a tiny
# normalized overflow (the observed iPhone callout was x=-0.000277).  Only
# callout text may use this tolerance; all card, arrow, selected-point and CTA
# gates below remain mandatory.
MAX_HORIZONTAL_OCR_EDGE_CLIP = .01
MIN_VISIBLE_LINE_RATIO = .80

_CN_SIZE = r"(?:一般|普通|大型|大|巨大|特大|小型|小)"
_CN_KIND = r"(?:灰色|紅色|红色|紅|红|藍色|蓝色|藍|蓝|黃色|黄色|黃|黄|白色|白|紫色|紫|火焰|火|水晶|元素|晶|水|電|电|毒|有毒|冰|岩|華麗|华丽)"
# Up to two colour/element words: newer mushrooms such as 小冰藍蘑菇 combine
# two (冰 + 藍).  A game card always leads with its size, so a size word plus
# a short name (seasonal ones such as 一般萬聖節蘑菇) is also a mushroom card.
# The grammar stays exact; a bare 蘑菇 is still not a label.
_CN_LABEL = re.compile(rf"(?:{_CN_SIZE}(?:{_CN_KIND}){{0,2}}|(?:{_CN_KIND}){{1,2}}"
                       rf"|{_CN_SIZE}[\u4e00-\u9fff]{{1,4}})(?:蘑菇|菇)")
_EN_SIZE = r"(?:normal|common|large|giant|big|small)"
_EN_KIND = r"(?:gray|grey|red|blue|yellow|white|purple|fire|water|electric|ice|poison|toxic|crystal|rock|element)"
_EN_LABEL = re.compile(rf"(?:{_EN_SIZE}(?:{_EN_KIND}){{0,2}}|(?:{_EN_KIND}){{1,2}})mushroom")


def _empty(reason: str) -> dict[str, Any]:
    return {
        "valid": False,
        "reason": reason,
        "title": None,
        "label_confidence": None,
        "box": None,
        "tap": None,
    }


def _public_title_bbox(box: tuple[float, float, float, float]) -> dict[str, float]:
    """Return a normalized OCR title box in the public JSON shape."""

    return {
        "x": round(box[0], 6),
        "y": round(box[1], 6),
        "width": round(box[2], 6),
        "height": round(box[3], 6),
    }


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(float(value))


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
    if not (0.0 <= x < 1.0 and 0.0 <= y < 1.0 and 0.0 < width <= 1.0 and 0.0 < height <= 1.0):
        return None
    if x + width > 1.000001 or y + height > 1.000001:
        return None
    return x, y, width, height


def _map_box(
    value: tuple[float, float, float, float],
    *,
    allow_clipped_edge: bool = False,
    allow_top_callout: bool = False,
) -> bool:
    x, y, width, height = value
    x0, x1 = (0., 1.) if allow_clipped_edge else (MAP_X0, MAP_X1)
    y0 = CALLOUT_Y0 if allow_top_callout else MAP_Y0
    return x >= x0 and y >= y0 and x + width <= x1 and y + height <= MAP_Y1


def _compact(text: str) -> str:
    return "".join(text.casefold().split())


def _mushroom_label(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    compact = _compact(text)
    if not compact or any(token in compact for token in _FORBIDDEN_LABELS):
        return False
    # Exact grammar prevents arbitrary OCR text containing a single known
    # character (for example the ``大`` in an unrelated sentence) from being
    # promoted to a mushroom label.  A bare ``蘑菇``/``mushroom`` is likewise
    # insufficient without a known size, colour, or element.
    return bool(_CN_LABEL.fullmatch(compact) or _EN_LABEL.fullmatch(compact))


def _line_box(
    line: Mapping[str, Any],
    *,
    allow_horizontal_edge_clip: bool = False,
) -> tuple[float, float, float, float] | None:
    box = _box(line)
    if box is not None or not allow_horizontal_edge_clip:
        return box

    values = tuple(line.get(key) for key in ("x", "y", "width", "height"))
    if any(not _number(item) for item in values):
        return None
    x, y, width, height = (float(item) for item in values)
    right, bottom = x + width, y + height
    if (width <= 0 or height <= 0 or not 0.0 <= y < 1.0
            or bottom > 1.000001 or right <= 0.0 or x >= 1.0):
        return None
    left_clip = max(0.0, -x)
    right_clip = max(0.0, right - 1.0)
    if max(left_clip, right_clip) > MAX_HORIZONTAL_OCR_EDGE_CLIP:
        return None
    visible_left, visible_right = max(0.0, x), min(1.0, right)
    visible_width = visible_right - visible_left
    if visible_width <= 0 or visible_width / width < MIN_VISIBLE_LINE_RATIO:
        return None
    return _box({
        "x": visible_left,
        "y": y,
        "width": visible_width,
        "height": height,
    })


def _line_confidence(line: Mapping[str, Any]) -> float | None:
    value = line.get("confidence")
    return float(value) if _number(value) and 0.0 <= float(value) <= 1.0 else None


def _arrow(line: Mapping[str, Any]) -> bool:
    text = line.get("text")
    return isinstance(text, str) and _compact(text) in _ARROW_TEXT


def _pixel_arrow_box(
    image: Image.Image,
    *,
    title_y: float,
    second_box: tuple[float, float, float, float],
) -> tuple[float, float, float, float] | None:
    """Find one white right-chevron in the OCR-derived callout band.

    Vision OCR occasionally returns the title and location but drops the
    single-character arrow.  This fallback does not tap a fixed coordinate:
    it accepts only one compact, bright, neutral chevron-shaped component to
    the right of the second line.  Card darkness, map bounds, selected-point
    binding, and forbidden-label checks still run after this function.
    """

    width, height = image.size
    second_right = second_box[0] + second_box[2]
    left = max(0, int((second_right - 0.015) * width))
    right = min(width, int((second_right + MAX_CARD_ARROW_PADDING) * width))
    top = max(0, int((title_y - 0.03) * height))
    bottom = min(height, int((second_box[1] + second_box[3] + 0.04) * height))
    if right <= left or bottom <= top:
        return None

    pixels = image.load()
    bright: set[tuple[int, int]] = set()
    for py in range(top, bottom):
        for px in range(left, right):
            red, green, blue = pixels[px, py]
            # The arrow is white/neutral.  This excludes coloured map texture
            # while retaining anti-aliased edge pixels around the glyph.
            if min(red, green, blue) >= 150 and max(red, green, blue) - min(red, green, blue) <= 60:
                bright.add((px, py))

    candidates: list[tuple[float, float, float, float]] = []
    while bright:
        seed = bright.pop()
        stack = [seed]
        component = [seed]
        while stack:
            px, py = stack.pop()
            for next_x in (px - 1, px, px + 1):
                for next_y in (py - 1, py, py + 1):
                    point = (next_x, next_y)
                    if point in bright:
                        bright.remove(point)
                        stack.append(point)
                        component.append(point)
        if len(component) < 40:
            continue

        xs = [point[0] for point in component]
        ys = [point[1] for point in component]
        box_left, box_right = min(xs), max(xs)
        box_top, box_bottom = min(ys), max(ys)
        box_width = box_right - box_left + 1
        box_height = box_bottom - box_top + 1
        if not (5 <= box_width <= 48 and 12 <= box_height <= 90):
            continue
        if not 1.35 <= box_height / box_width <= 3.20:
            continue

        rows: dict[int, list[int]] = {}
        for px, py in component:
            rows.setdefault(py, []).append(px)
        row_keys = sorted(rows)
        edge_count = max(1, len(row_keys) // 5)

        def row_center(row: int) -> float:
            values = rows[row]
            return (min(values) + max(values)) / 2.0

        top_center = sum(row_center(row) for row in row_keys[:edge_count]) / edge_count
        bottom_center = sum(row_center(row) for row in row_keys[-edge_count:]) / edge_count
        middle_start = int(len(row_keys) * 0.40)
        middle_end = max(middle_start + 1, int(len(row_keys) * 0.65))
        middle_center = max(row_center(row) for row in row_keys[middle_start:middle_end])
        # A right-chevron has two arms whose outer ends are near the same x,
        # while the middle bends substantially to the right.  This rejects
        # ordinary text glyphs and diagonal road pixels.
        if abs(top_center - bottom_center) > box_width * 0.75:
            continue
        if middle_center - max(top_center, bottom_center) < max(2.0, box_width * 0.30):
            continue

        candidate = (
            box_left / width,
            box_top / height,
            box_width / width,
            box_height / height,
        )
        center_y = candidate[1] + candidate[3] / 2.0
        if candidate[0] < second_right - 0.015 or candidate[0] > second_right + MAX_CARD_ARROW_PADDING:
            continue
        if center_y < title_y - 0.03 or center_y > second_box[1] + second_box[3] + 0.04:
            continue
        if not _map_box(candidate):
            continue
        candidates.append(candidate)

    return candidates[0] if len(candidates) == 1 else None


def _point(value: Any) -> tuple[float, float] | None:
    if isinstance(value, Mapping):
        if isinstance(value.get("tap"), Mapping):
            value = value["tap"]
        values = (value.get("x"), value.get("y"))
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        values = tuple(value)
    else:
        return None
    if any(not _number(item) for item in values):
        return None
    x, y = (float(item) for item in values)
    return (x, y) if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 else None


def _boxes_overlap(first: tuple[float, float, float, float], second: tuple[float, float, float, float]) -> bool:
    first_right = first[0] + first[2]
    first_bottom = first[1] + first[3]
    second_right = second[0] + second[2]
    second_bottom = second[1] + second[3]
    return (
        min(first_right, second_right) > max(first[0], second[0])
        and min(first_bottom, second_bottom) > max(first[1], second[1])
    )


def _dark_background(image: Image.Image, card: tuple[float, float, float, float]) -> bool:
    x, y, width, height = card
    left, top = round(x * image.width), round(y * image.height)
    right, bottom = round((x + width) * image.width), round((y + height) * image.height)
    if right <= left or bottom <= top:
        return False
    crop = image.crop((left, top, right, bottom))
    flattened = getattr(crop, "get_flattened_data", None)
    pixels = list(flattened() if callable(flattened) else crop.getdata())
    if not pixels:
        return False
    dark = sum(1 for red, green, blue in pixels if max(red, green, blue) <= 100) / len(pixels)
    mean = sum((red + green + blue) / 3.0 for red, green, blue in pixels) / len(pixels)
    return dark >= 0.45 and mean < 140.0


def _callout_evidence(
    frame: Mapping[str, Any],
    selected_point: Any = None,
    *,
    title_min_confidence: float = 0.45,
    refinement: bool = False,
    title_matcher: Callable[[Any], bool] = _mushroom_label,
    missing_reason: str = "mushroom_label_missing",
    forbidden_reason: str = "mushroom_label_forbidden",
) -> dict[str, Any]:
    """Run the shared callout geometry gate.

    ``frame`` must contain OCR ``lines`` and ``image_bytes``.  The function
    returns a JSON-shaped result with a normalized card ``box`` and a tap at
    the verified right-arrow center.  The label confidence is reported as
    OCR confidence only; it is not a mushroom size or target-accuracy claim.

    Refinement mode accepts a title at the lower .30 floor only to locate a
    later OCR ROI.  It never returns a valid callout or an actionable tap.
    """

    if not isinstance(frame, Mapping):
        return _empty("frame_invalid")
    raw = frame.get("image_bytes")
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        return _empty("image_missing")
    try:
        raw_bytes = bytes(raw)
    except (TypeError, ValueError):
        return _empty("image_invalid")
    if not raw_bytes:
        return _empty("image_missing")
    if len(raw_bytes) > MAX_IMAGE_BYTES:
        return _empty("image_too_large")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                return _empty("image_pixels_too_large")
            image = ImageOps.exif_transpose(opened).convert("RGB")
            image.load()
    except (OSError, ValueError, TypeError, SyntaxError, Image.DecompressionBombError):
        return _empty("image_invalid")

    ocr = frame.get("ocr")
    lines = ocr.get("lines") if isinstance(ocr, Mapping) else None
    if not isinstance(lines, list):
        return _empty("ocr_lines_missing")

    title_line: Mapping[str, Any] | None = None
    title_index: int | None = None
    title_box: tuple[float, float, float, float] | None = None
    title_conf: float | None = None
    forbidden_title = False
    for line_index, raw_line in enumerate(lines):
        if not isinstance(raw_line, Mapping):
            continue
        text = raw_line.get("text")
        compact = _compact(text) if isinstance(text, str) else ""
        if any(token in compact for token in _FORBIDDEN_LABELS):
            forbidden_title = True
        box = _line_box(raw_line, allow_horizontal_edge_clip=True)
        confidence = _line_confidence(raw_line)
        if (box is None
                or not _map_box(box, allow_clipped_edge=True, allow_top_callout=True)
                or not title_matcher(text)):
            continue
        if title_line is None or box[1] < title_box[1]:
            title_line, title_index, title_box, title_conf = raw_line, line_index, box, confidence

    if title_line is None:
        return _empty(missing_reason if not forbidden_title else forbidden_reason)
    if title_conf is None or title_conf < title_min_confidence:
        result = _empty("mushroom_label_confidence_low")
        if refinement:
            result.update(
                eligible=False,
                title=str(title_line.get("text", "")).strip(),
                label_confidence=title_conf,
                title_index=title_index,
                title_bbox=_public_title_bbox(title_box),
            )
        return result

    assert title_box is not None
    title_x, title_y, title_w, title_h = title_box
    second_line: Mapping[str, Any] | None = None
    second_box: tuple[float, float, float, float] | None = None
    for raw_line in lines:
        if raw_line is title_line or not isinstance(raw_line, Mapping):
            continue
        text = raw_line.get("text")
        if not isinstance(text, str) or not text.strip() or any(token in _compact(text) for token in _FORBIDDEN_LABELS):
            continue
        box = _line_box(raw_line, allow_horizontal_edge_clip=True)
        confidence = _line_confidence(raw_line)
        if (box is None or confidence is None or confidence < 0.20
                or not _map_box(box, allow_clipped_edge=True, allow_top_callout=True)):
            continue
        if box[1] < title_y + title_h * 0.25 or box[1] - title_y > 0.08:
            continue
        overlap = min(box[0] + box[2], title_x + title_w) - max(box[0], title_x)
        if (abs((box[0] + box[2] / 2) - (title_x + title_w / 2)) > .15
                or overlap < min(box[2], title_w) * .45 or box[2] < title_w * .45):
            continue
        if second_line is None or box[1] < second_box[1]:
            second_line, second_box = raw_line, box
    if second_line is None or second_box is None:
        return _empty("callout_second_line_missing")

    arrow_line: Mapping[str, Any] | None = None
    arrow_box: tuple[float, float, float, float] | None = None
    for raw_line in lines:
        if not isinstance(raw_line, Mapping) or not _arrow(raw_line):
            continue
        box = _line_box(raw_line)
        confidence = _line_confidence(raw_line)
        if box is None or confidence is None or confidence < 0.20 or not _map_box(box, allow_top_callout=True):
            continue
        if box[0] < second_box[0] + second_box[2] - 0.03:
            continue
        if box[0] - (second_box[0] + second_box[2]) > MAX_CARD_ARROW_PADDING:
            continue
        center_y = box[1] + box[3] / 2.0
        if center_y < title_y - 0.03 or center_y > second_box[1] + second_box[3] + 0.04:
            continue
        if arrow_line is None or box[0] < arrow_box[0]:
            arrow_line, arrow_box = raw_line, box
    if arrow_line is None:
        arrow_box = _pixel_arrow_box(image, title_y=title_y, second_box=second_box)
    if arrow_box is None:
        return _empty("callout_arrow_missing")

    card_left = max(0.0, min(title_box[0], second_box[0]) - 0.015)
    card_top = max(0.0, title_box[1] - 0.008)
    card_right = min(1.0, max(second_box[0] + second_box[2], arrow_box[0] + arrow_box[2]) + 0.015)
    card_bottom = min(1.0, second_box[1] + second_box[3] + 0.012)
    card = (card_left, card_top, card_right - card_left, card_bottom - card_top)
    # Cards at the screen edge may clip the place name/background. The exact
    # mushroom title and safe arrow must still be fully inside map margins.
    if not _map_box(card, allow_clipped_edge=True, allow_top_callout=True):
        return _empty("callout_outside_map")
    # A participation or purchase CTA inside the same dark card invalidates
    # the whole card.  Do not merely skip that OCR line and trust the rest of
    # the geometry: the returned tap must never enter a gameplay action.
    for raw_line in lines:
        if not isinstance(raw_line, Mapping) or not isinstance(raw_line.get("text"), str):
            continue
        if not any(token in _compact(raw_line["text"]) for token in _FORBIDDEN_LABELS):
            continue
        raw_box = _line_box(raw_line)
        if raw_box is not None and _boxes_overlap(raw_box, card):
            return _empty(forbidden_reason)
    if not _dark_background(image, card):
        return _empty("callout_background_not_dark")

    if selected_point is not None:
        point = _point(selected_point)
        if point is None:
            return _empty("selected_point_invalid")
        px, py = point
        if not (MAP_X0 <= px <= MAP_X1 and MAP_Y0 <= py <= MAP_Y1):
            return _empty("selected_point_outside_map")
        if not (card_left - 0.10 <= px <= card_right + 0.10 and card_bottom - 0.015 <= py <= card_bottom + 0.20):
            return _empty("callout_selected_point_mismatch")

    tap = {
        "x": round(arrow_box[0] + arrow_box[2] / 2.0, 6),
        "y": round(arrow_box[1] + arrow_box[3] / 2.0, 6),
    }
    result = {
        "valid": True,
        "reason": "callout_verified",
        "title": str(title_line.get("text", "")).strip(),
        "label_confidence": title_conf,
        "title_index": title_index,
        "title_bbox": _public_title_bbox(title_box),
        "box": {
            "x": round(card[0], 6),
            "y": round(card[1], 6),
            "width": round(card[2], 6),
            "height": round(card[3], 6),
        },
        "tap": tap,
    }
    if refinement:
        # Refinement is strictly a locator. Preserve geometry diagnostics but
        # remove every action/positive authorization from the result.
        result.update(
            valid=False,
            eligible=True,
            reason="callout_refinement_eligible",
            tap=None,
        )
    return result


def callout_evidence(frame: Mapping[str, Any], selected_point: Any = None) -> dict[str, Any]:
    """Validate an intermediate black mushroom callout and its safe tap.

    The original .45 title-confidence and all geometry/CTA gates remain the
    only path that returns ``valid=True`` with an actionable arrow tap.
    """

    return _callout_evidence(frame, selected_point, title_min_confidence=.45)


def callout_refinement_evidence(frame: Mapping[str, Any], selected_point: Any = None) -> dict[str, Any]:
    """Locate a low-confidence callout title for a read-only OCR ROI.

    This uses exactly the existing card, arrow, dark-background, forbidden CTA
    and selected-point gates.  Confidence .30 makes the result eligible only;
    ``valid`` is always false and ``tap`` is always ``None``.
    """

    result = _callout_evidence(
        frame,
        selected_point,
        title_min_confidence=.30,
        refinement=True,
    )
    # Keep malformed/geometry-failed paths explicitly action-free too.
    result["eligible"] = bool(result.get("eligible", False))
    result["valid"] = False
    result["tap"] = None
    result.setdefault("title_index", None)
    result.setdefault("title_bbox", None)
    return result


_NON_TARGET_CALLOUT_TITLES = frozenset({"一般華麗蘑菇", "一般华丽蘑菇"})
_NON_MUSHROOM_MAP_OBJECT_TITLES = {"花苞": "bud"}


def _normalized_title(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def _non_mushroom_map_object_title(value: Any) -> bool:
    return _normalized_title(value) in _NON_MUSHROOM_MAP_OBJECT_TITLES


def callout_dismissal_evidence(frame: Mapping[str, Any], selected_point: Any) -> dict[str, Any]:
    """Locate a name card for selected-icon dismissal, never its arrow.

    A low OCR score cannot certify a target, but the complete label plus
    card/arrow pixels and spatial gates can identify an overlay to dismiss.
    The controller must independently compare two fresh, same-phone/epoch
    captures and then verify the card disappeared. No raw tap is returned.
    Calibration and positive classification keep their original thresholds.
    """
    result = _callout_evidence(frame, selected_point,
        title_min_confidence=.30, refinement=True)
    result["dismissal_eligible"] = bool(result.get("eligible")
        and _mushroom_label(result.get("title")))
    result.update(valid=False, tap=None, purpose="selected_icon_dismissal")
    return result


def non_mushroom_callout_dismissal_evidence(
    frame: Mapping[str, Any], selected_point: Any
) -> dict[str, Any]:
    """Authorize dismissal of one exact, high-confidence non-mushroom card.

    A false-positive icon proposal can select a map bud and reveal its ordinary
    navigation card.  This gate exists only so the controller can close that
    selected overlay and continue the time-bounded scan.  It accepts no fuzzy
    labels, returns no raw tap, and retains the same card darkness, arrow,
    selected-point, map-boundary, and forbidden-CTA checks as mushroom cards.
    """

    result = _callout_evidence(
        frame,
        selected_point,
        title_min_confidence=.90,
        refinement=True,
        title_matcher=_non_mushroom_map_object_title,
        missing_reason="non_mushroom_map_object_label_missing",
        forbidden_reason="non_mushroom_map_object_forbidden",
    )
    normalized = _normalized_title(result.get("title"))
    object_type = _NON_MUSHROOM_MAP_OBJECT_TITLES.get(normalized)
    result["dismissal_eligible"] = bool(result.get("eligible") and object_type)
    result.update(
        valid=False,
        tap=None,
        purpose="selected_non_mushroom_icon_dismissal",
        callout_kind="non_mushroom_map_object",
        object_type=object_type,
    )
    return result


def _exact_non_target_title(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    compact = "".join(unicodedata.normalize("NFKC", value).casefold().split())
    return compact if compact in _NON_TARGET_CALLOUT_TITLES else None


def _strong_callout_geometry(evidence: Mapping[str, Any]) -> bool:
    return (
        evidence.get("valid") is True
        and evidence.get("reason") == "callout_verified"
        and _box(evidence.get("box")) is not None
        and _point(evidence.get("tap")) is not None
        and _box(evidence.get("title_bbox")) is not None
    )


def is_known_non_target_callout_label(evidence: Mapping[str, Any]) -> bool:
    """Return whether a strong navigation card is the exact normal 華麗 label.

    This is only a safe navigation hint.  It does not emit a classifier result
    and does not prove a target/non-target details page.
    """

    if not isinstance(evidence, Mapping) or not _strong_callout_geometry(evidence):
        return False
    confidence = evidence.get("label_confidence")
    return bool(_number(confidence) and .45 <= float(confidence) <= 1.0
                and _exact_non_target_title(evidence.get("title")) is not None)


def is_readable_map_callout(evidence: Mapping[str, Any]) -> bool:
    """Return whether a strong map card has an exact readable mushroom name.

    This is navigation-only evidence.  A readable .45--.89 title remains
    pending and is never promoted to a target or a confirmed non-target.
    """

    if not isinstance(evidence, Mapping) or not _strong_callout_geometry(evidence):
        return False
    confidence = evidence.get("label_confidence")
    title = evidence.get("title")
    return bool(
        _number(confidence)
        and .45 <= float(confidence) <= 1.0
        and isinstance(title, str)
        and _mushroom_label(title)
    )


def classify_map_callout(evidence: Mapping[str, Any]) -> dict[str, Any] | None:
    """Classify only an exact, high-confidence map-callout mushroom title.

    The generic probe parser remains the vocabulary authority.  Only a
    ``large`` item whose canonical type is in ``TARGET_SCOPE`` is marked as a
    positive target.  Other exact parser items (ordinary, colour, or a large
    out-of-scope type) are returned as readable non-target items, while
    unknown/ambiguous labels stay pending (``None``).  This function can
    never emit an ``outcome``/``found`` result.
    """

    if not is_readable_map_callout(evidence):
        return None
    confidence = evidence.get("label_confidence")
    if not _number(confidence) or float(confidence) < .90:
        return None
    if _exact_non_target_title(evidence.get("title")) is not None:
        item = classify_non_target_callout(evidence)
        if item is None:
            return None
        title_box = _box(evidence.get("title_bbox"))
        if title_box is None:
            return None
        item["bbox"] = [float(value) for value in title_box]
        return item

    title = evidence.get("title")
    if not isinstance(title, str):
        return None
    try:
        from core.mushroom_probe import _compact as probe_compact, _parse_label
        status, parsed = _parse_label(probe_compact(title))
    except Exception:
        return None
    if status not in {"target", "non_target"} or not isinstance(parsed, Mapping):
        return None
    size, mushroom_type = parsed.get("size"), parsed.get("type")
    family = parsed.get("family")
    if (
        not isinstance(size, str)
        or not size
        or size == "unknown"
        or not isinstance(mushroom_type, str)
        or not mushroom_type
        or mushroom_type == "unknown"
        or not isinstance(family, str)
        or not family
    ):
        return None
    from core.mushroom_targets import TARGET_SCOPE
    title_box = _box(evidence.get("title_bbox"))
    if title_box is None:
        return None
    bbox = [float(value) for value in title_box]
    return {
        "label": title.strip(),
        "size": size,
        "type": str(mushroom_type),
        "family": family,
        "target": bool(size == "large" and mushroom_type in TARGET_SCOPE),
        "confidence": float(confidence),
        "bbox": bbox,
        "title_bbox": bbox,
    }


def classify_non_target_callout(evidence: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return one exact, high-confidence non-target callout item.

    Only the exact ordinary ``一般華麗蘑菇`` spelling (traditional or
    simplified, with whitespace normalized) is accepted.  The returned item
    is not a ``found`` result and contains no tap authorization.
    """

    if not isinstance(evidence, Mapping) or not _strong_callout_geometry(evidence):
        return None
    confidence = evidence.get("label_confidence")
    if not _number(confidence) or float(confidence) < .90 or float(confidence) > 1.0:
        return None
    if _exact_non_target_title(evidence.get("title")) is None:
        return None
    title_box = _box(evidence.get("title_bbox"))
    if title_box is None:
        return None
    return {
        "label": str(evidence.get("title", "")).strip(),
        "size": "normal",
        "type": "event",
        "family": "event",
        "target": False,
        "confidence": float(confidence),
        "title_bbox": [float(value) for value in title_box],
    }


__all__ = [
    "callout_dismissal_evidence",
    "callout_evidence",
    "callout_refinement_evidence",
    "classify_map_callout",
    "classify_non_target_callout",
    "is_known_non_target_callout_label",
    "is_readable_map_callout",
    "non_mushroom_callout_dismissal_evidence",
]
