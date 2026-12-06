"""Four ordinary petals only; exact OCR identity and calibrated safe labels.

No fuzzy aliases: special flowers and partially occluded labels are rejected.
The blue label must be scrolled clear of the bottom-left back button first.
"""
import math

FLOWERS = ("白色花瓣", "黃色花瓣", "紅色花瓣", "藍色花瓣")
COL_X = dict(zip(FLOWERS, (.20, .50, .80, .20)))


def checked_switch_target(result, *, target, source, now, size, allow_missing_header=False):
    menu = result["menu"]
    age = now - result["observed_at"]
    if (target not in FLOWERS or source not in FLOWERS or target == source
            or not math.isfinite(age) or not 0 <= age <= 5
            or menu.get("valid") is not True or menu.get("selected") != source
            or menu.get("planting") is not True
            or result["ocr"].get("width") != 1179 or result["ocr"].get("height") != 2556
            or size != {"width": 393, "height": 852}):
        raise ValueError("screen_or_target_unverified")
    current = menu["cards"].get(source, {})
    card = menu["cards"].get(target, {})
    header = menu.get("header_remaining")
    headerless_verified = (allow_missing_header and header is None
        and menu.get("selection_evidence") == "unique_card_highlight"
        and current.get("count_confirmed") is True)
    if menu.get("header_conflict") or (not headerless_verified and current.get("count") != header):
        raise ValueError("source_header_mismatch")
    for item in (current, card):
        confidence = item.get("confidence", 0)
        if (type(item.get("count")) is not int or item["count"] < 0
                or not isinstance(confidence, (float, int)) or not math.isfinite(confidence)
                or not .9 <= confidence <= 1):
            raise ValueError("target_stock_unverified")
    if card["count"] <= 5:
        raise ValueError("target_stock_insufficient")
    x, y = card["tap"]
    if (not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x, y))
            or abs(x - COL_X[target]) > .045 or not .50 <= y <= .89):
        raise ValueError("target_outside_calibrated_label")
    # Labels sit below stock badges: never tap the +, upper panel or back.
    return {"x": x * size["width"], "y": y * size["height"]}
