#!/usr/bin/env python3
"""Read-only iPhone petal-menu prototype. No touch, GPS, or flower consumption.

Automatic switching is deliberately unavailable until a device controller and
positive planting-state evidence have both been validated on the real phone.
"""
import argparse
import asyncio
import json
import math
import re
import sys
import time
from pathlib import Path
import petal_ocr_windows
from petal_zero import zero_badge

FLOWERS = ("白色花瓣", "黃色花瓣", "紅色花瓣", "藍色花瓣")
COL_X = dict(zip(FLOWERS, (.20, .50, .80, .20)))
ROW_GAP = .237
GRID_TOLERANCE = .045
ROW_TOLERANCE = .020
LABEL_ROI_WIDTH = .190
LABEL_ROI_HEIGHT = .045


def header_reading(ocr):
    """A header is corroboration, not the identity of the selected flower."""
    anchors = [x for x in ocr["lines"] if x["text"] == "大家一起"
               and x["confidence"] >= .9 and .70 < x["x"] < .78
               and .18 < x["y"] < .65]
    if len(anchors) != 1:
        return None
    y = anchors[0]["y"]
    headers = [x for x in ocr["lines"] if re.fullmatch(r"[0-9]{1,4}", x["text"])
               and .9 <= x["confidence"] <= 1 and .55 < x["x"] < .66
               and -.025 < x["y"]-y < .015]
    return int(headers[0]["text"]) if len(headers) == 1 else None


def sheet_evidence(ocr, image_path):
    """iPhone calibration: anchors + red panel + white square imply planting.

    A partially expanded sheet can prove planting but not inventory/selection.
    Unknown is never converted to idle. The frame is not proof of GPS delivery.
    """
    from PIL import Image
    unknown = {"planting": None, "header_remaining": None, "sheet_y": None,
               "evidence": "sheet_unverified"}
    anchors = [x for x in ocr["lines"] if x["text"] == "大家一起"
               and x["confidence"] >= .9 and .70 < x["x"] < .78
               and .18 < x["y"] < .65]
    if len(anchors) != 1:
        return unknown
    y = anchors[0]["y"]
    if not any("步行距離" in x["text"] and x["confidence"] >= .5
               and .02 < x["y"]-y < .06 for x in ocr["lines"]):
        return unknown
    with Image.open(image_path) as raw:
        if raw.size != (1179, 2556):
            return unknown
        image = raw.convert("RGB")
        def pixel(x, dy):
            return image.getpixel((round(x*1178), round((y+dy)*2555)))
        panels = [pixel(x, -.075) for x in (.10, .60, .85)]
        square = [pixel(x, dy) for x, dy in ((.390, -.020), (.414, -.020),
                  (.390, -.008), (.414, -.008), (.400, -.015))]
        red = all(r > 220 and g < 160 and b < 170 and r-g > 80 for r,g,b in panels)
        white_square = all(min(p) > 245 for p in square)
        white_panel = all(min(p) > 245 for p in panels)
        green_right = all(g > r+25 and g > b+10 for r,g,b in (square[1], square[3]))
        idle_triangle = min(square[4]) > 245 and green_right
        # An empty bottle disables the play control: its grey triangle backing
        # is not the green idle button, and never means planting is running.
        # Require the triangle's white interior and two distinct grey pixels;
        # plain white/black frames and a rectangular stop control do not pass.
        grey_right = all(max(p)-min(p) <= 24 and 100 <= sum(p)/3 <= 205
                         for p in (square[1], square[3]))
        disabled_triangle = (min(square[4]) > 245 and min(square[0]) > 245
                             and min(square[2]) > 230 and grey_right)
    planting = (True if red and white_square else
                False if white_panel and (idle_triangle or disabled_triangle) else None)
    return {"planting": planting, "header_remaining": header_reading(ocr),
            "sheet_y": y, "evidence": "red_panel_and_stop_square" if planting is True else
            "white_panel_and_disabled_play" if planting is False and disabled_triangle else
            "white_panel_and_play_triangle" if planting is False else "button_unverified"}


def read_menu(ocr):
    lines = ocr["lines"]
    # Two independent anchors reject lock screen, dialogs, and other apps.
    valid = (any(x["text"] == "大家一起" and x["confidence"] >= .9 for x in lines)
             and any("步行距離" in x["text"] or "種花中" in x["text"] for x in lines))
    cards = {}
    for label in lines:
        if label["text"] not in FLOWERS or label["confidence"] < .9:
            continue
        flower = label["text"]
        if flower in cards:
            return {"valid": False, "reason": "ambiguous_labels", "cards": {}}
        cx = label["x"] + label["width"] / 2
        ly = label["y"]
        # The petal badge is immediately above the label. Nectar appears much
        # further up; deliberately exclude it even when petal OCR is missing.
        badges = [x for x in lines if re.fullmatch(r"\d{1,4}", x["text"])
                  and x["confidence"] >= .9
                  and .025 < ly - x["y"] < .075
                  and abs((x["x"] + x["width"] / 2) - cx) < .085]
        cards[flower] = {"count": int(badges[0]["text"]) if len(badges) == 1 else None,
                         "tap": [cx, ly + label["height"] / 2],
                         "confidence": min(label["confidence"], badges[0]["confidence"]) if len(badges) == 1 else 0}
    valid = valid and len(cards) >= 2
    return {"valid": valid, "reason": "menu_verified" if valid else "screen_unverified",
            "cards": cards}


def _high_confidence(value):
    return (type(value) in (int, float) and math.isfinite(value)
            and .9 <= value <= 1)


def _line_tap(line):
    """Return a full-frame label tap point, or None for malformed OCR."""
    try:
        values = (line["x"], line["y"], line["width"], line["height"])
    except (KeyError, TypeError):
        return None
    if (any(type(value) not in (int, float) or not math.isfinite(value)
            for value in values)):
        return None
    return [line["x"] + line["width"] / 2,
            line["y"] + line["height"] / 2]


def _safe_grid_point(flower, point):
    return (isinstance(point, (list, tuple)) and len(point) == 2
            and all(type(value) in (int, float) and math.isfinite(value)
                    for value in point)
            and abs(point[0] - COL_X[flower]) <= GRID_TOLERANCE
            and .50 <= point[1] < .94)


def _numeric_text(value):
    return isinstance(value, str) and re.fullmatch(r"\d{1,4}", value) is not None


def _grid_row_for_recovery(menu, ocr):
    """Find a same-frame ordinary-petal grid row without inventing labels.

    Only literal, high-confidence labels already accepted by ``read_menu`` can
    be anchors.  A low-confidence ordinary label is checked for geometry but
    never becomes an anchor.  Any duplicate or misplaced ordinary label makes
    the entire recovery attempt fail closed.
    """
    if menu.get("valid") is not True:
        return None
    lines = ocr.get("lines", [])
    anchors = {}
    raw_matches = {}
    for flower in FLOWERS:
        matches = [line for line in lines if line.get("text") == flower]
        raw_matches[flower] = matches
        if len(matches) > 1:
            return None
        if not matches:
            continue
        line = matches[0]
        point = _line_tap(line)
        if point is None:
            return None
        if not _safe_grid_point(flower, point):
            return None
        if _high_confidence(line.get("confidence")):
            card = menu.get("cards", {}).get(flower)
            card_point = card.get("tap") if isinstance(card, dict) else None
            if (card_point is None or not _safe_grid_point(flower, card_point)
                    or any(abs(a - b) > .006 for a, b in zip(point, card_point))):
                return None
            anchors[flower] = point

    # At least two exact anchors are required; one anchor plus a number is not
    # enough to establish the normal four-card layout.
    if len(anchors) < 2:
        return None
    first_row = [anchors[flower] for flower in FLOWERS[:3] if flower in anchors]
    if not first_row:
        return None
    row_y = sum(point[1] for point in first_row) / len(first_row)
    if max(point[1] for point in first_row) - min(point[1] for point in first_row) > ROW_TOLERANCE:
        return None
    if "藍色花瓣" in anchors and abs(anchors["藍色花瓣"][1] - (row_y + ROW_GAP)) > ROW_TOLERANCE:
        return None

    # A low-confidence ordinary label may be recovered only when it is already
    # in the same calibrated slot. A displaced label is ambiguity, not a cue
    # to search elsewhere.
    for flower, matches in raw_matches.items():
        if not matches:
            continue
        point = _line_tap(matches[0])
        expected_y = row_y + (ROW_GAP if flower == "藍色花瓣" else 0)
        if abs(point[1] - expected_y) > ROW_TOLERANCE:
            return None
    return row_y


def _other_label_at(lines, flower, point):
    """Reject a slot proved to contain a different high-confidence label.

    Low-confidence OCR is not an identity: a fresh exact ROI may resolve it,
    but must still meet the unchanged .9 gate before a card exists.
    """
    for line in lines:
        text = line.get("text")
        if text in FLOWERS or _numeric_text(text) or not _high_confidence(line.get("confidence")):
            continue
        other = _line_tap(line)
        if (other is not None and abs(other[0] - COL_X[flower]) <= .095
                and abs(other[1] - point[1]) <= .040):
            return True
    return False


async def recover_missing_labels(menu, ocr, helper, out, *, ocr_reader=None):
    """Recover missing ordinary labels only from a proven same-frame grid."""
    if ocr_reader is None:
        async def ocr_reader(reader_helper, reader_out, *, roi=None, rois=None):
            if rois is not None:
                return await run_ocr_batch(reader_helper, reader_out, rois)
            return await run_ocr(reader_helper, reader_out, roi)

    row_y = _grid_row_for_recovery(menu, ocr)
    if row_y is None:
        return menu
    missing = [flower for flower in FLOWERS if flower not in menu.get("cards", {})]
    if not missing:
        return menu

    candidates = []
    for flower in missing:
        point = [COL_X[flower], row_y + (ROW_GAP if flower == "藍色花瓣" else 0)]
        if (not _safe_grid_point(flower, point)
                or _other_label_at(ocr.get("lines", []), flower, point)):
            continue
        candidates.append((flower, point))
    if not candidates:
        return menu

    rois = []
    for flower, point in candidates:
        rois.append((point[0] - .09, point[1] - .023,
                     LABEL_ROI_WIDTH, LABEL_ROI_HEIGHT))
    results = await ocr_reader(helper, out, rois=rois)

    def recovered_label(flower, point, result):
        lines = result.get("lines", [])
        matches = [line for line in lines if line.get("text") == flower]
        if len(matches) != 1 or not _high_confidence(matches[0].get("confidence")):
            return None
        # A label ROI must contain one literal label, not a target mixed with a
        # rare label or another OCR fragment. Numeric badge text is outside the
        # label area and is ignored here.
        visible = [line for line in lines if not _numeric_text(line.get("text"))]
        if len(visible) != 1 or visible[0] is not matches[0]:
            return None
        recovered_point = _line_tap(matches[0])
        if (recovered_point is None
                or not _safe_grid_point(flower, recovered_point)
                or any(abs(a - b) > ROW_TOLERANCE for a, b in zip(recovered_point, point))):
            return None
        return matches[0]

    recovered = [line for (flower, point), result in zip(candidates, results)
                 if (line := recovered_label(flower, point, result)) is not None]
    if not recovered:
        return menu
    # Merge all accepted same-frame label evidence, then pair numbers once.
    ocr["lines"].extend(recovered)
    return read_menu(ocr)


def selected_card(menu, ocr, image_path):
    """Calibrated iPhone menu evidence, never an inferred planting status.

    The selected card has a white background below its label; other cards use
    pale teal. Require six white samples and an exact, calibrated label. The
    number/header agreement is a separate action gate: a missing numeral must
    not erase independent evidence of which card is selected.
    """
    from PIL import Image
    if not menu["valid"]:
        return None
    image = Image.open(image_path).convert("RGB")
    width, height = image.size
    if (width, height) != (1179, 2556):
        return None  # iPhone portrait calibration only
    anchors = [x for x in ocr["lines"] if x["text"] == "大家一起" and .9 <= x["confidence"] <= 1
               and .70 < x["x"] < .78 and .18 < x["y"] < .65]
    if len(anchors) != 1:
        return None
    candidates = []
    for flower, card in menu["cards"].items():
        if flower not in FLOWERS:
            continue
        x, y = card["tap"]
        if not (.50 <= y < .94 and abs(x - (.20,.50,.80,.20)[FLOWERS.index(flower)]) < .045):
            continue
        pixels = [image.getpixel((round((x + dx) * (width - 1)), round((y + dy) * (height - 1))))
                  for dx in (-.07, 0, .07) for dy in (.022, .026)]
        if all(min(pixel) >= 249 for pixel in pixels):
            candidates.append(flower)
    return candidates[0] if len(candidates) == 1 else None


async def run_ocr(helper, out, roi=None, rois=None):
    if roi is not None and rois is not None:
        raise ValueError("choose one OCR ROI mode")
    if petal_ocr_windows.is_builtin(helper):
        # Windows: same contract, read in-process instead of a helper per frame.
        return await petal_ocr_windows.run(out, roi=roi, rois=rois)
    args = [str(helper), str(out)]
    if roi is not None:
        args += ["--roi", *(str(v) for v in roi)]
    elif rois is not None:
        if not rois:
            return []
        args += ["--batch-roi", *(str(v) for item in rois for v in item)]
    process = await asyncio.create_subprocess_exec(*args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 8)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await asyncio.wait_for(process.wait(), 3)
        raise
    if process.returncode:
        raise RuntimeError(stderr.decode(errors="replace"))
    result = json.loads(stdout)
    if rois is not None:
        batch = result.get("batch") if isinstance(result, dict) else None
        if not isinstance(batch, list) or len(batch) != len(rois):
            raise RuntimeError("OCR batch response does not match requested ROIs")
        return batch
    return result


async def run_ocr_batch(helper, out, rois):
    """Read several independent ROIs in one helper process.

    The sequential fallback is deliberately retained for old test doubles and
    older local helpers. Production helpers either return an aligned batch or
    fail closed; no partial OCR result is promoted to a card.
    """
    if not rois:
        return []
    try:
        result = await run_ocr(helper, out, rois=rois)
    except TypeError as exc:
        # Existing offline mocks often expose only (helper, out, roi=None).
        # Do not hide unrelated TypeErrors from the actual runner.
        message = str(exc)
        if "rois" not in message and "unexpected keyword" not in message:
            raise
        return [await run_ocr(helper, out, roi) for roi in rois]
    if isinstance(result, list):
        return result
    if isinstance(result, dict) and "lines" in result:
        # A pre-batch helper or a permissive mock may return one ordinary OCR
        # object despite the batch request. Never reuse it for every ROI;
        # re-read each ROI separately instead.
        return [await run_ocr(helper, out, roi) for roi in rois]
    raise RuntimeError("OCR batch reader returned a non-list result")


def badge_reading(ocr):
    """One unambiguous high-confidence numeric token in the small badge ROI."""
    values = [x for x in ocr["lines"] if re.fullmatch(r"\d{1,4}", x["text"])
              and .9 <= x["confidence"] <= 1]
    if len(values) != 1:
        return None, 0
    return int(values[0]["text"]), values[0]["confidence"]


async def capture(screenshot, helper, out):
    capture_started = time.time()
    observed_at = capture_started
    total_started = time.perf_counter()
    image_bytes = await asyncio.wait_for(screenshot.get_screenshot(), 8)
    captured_at = time.time()
    # Captures are diagnostic artifacts in the explicit private output folder.
    out.write_bytes(image_bytes)
    analysis_started = time.time()
    ocr_elapsed = 0.0

    async def read_ocr(reader_helper, reader_out, *, roi=None, rois=None):
        nonlocal ocr_elapsed
        started = time.perf_counter()
        if rois is not None:
            result = await run_ocr_batch(reader_helper, reader_out, rois)
        else:
            result = await run_ocr(reader_helper, reader_out, roi)
        ocr_elapsed += time.perf_counter() - started
        return result

    ocr = await read_ocr(helper, out)
    menu = read_menu(ocr)
    if (ocr.get("roi_supported") is True and ocr.get("width") == 1179
            and ocr.get("height") == 2556 and menu["valid"]):
        menu = await recover_missing_labels(menu, ocr, helper, out,
                                            ocr_reader=read_ocr)
    if (ocr.get("roi_supported") is True and ocr.get("width") == 1179
            and ocr.get("height") == 2556 and menu["valid"]):
        primary_jobs = []
        anchors = [x for x in ocr["lines"] if x["text"] == "大家一起"
                   and .9 <= x["confidence"] <= 1 and .70 < x["x"] < .78
                   and .18 < x["y"] < .65]
        if len(anchors) == 1:
            primary_jobs.append(("header", None,
                                 (.55, anchors[0]["y"]-.027, .11, .045)))
        for card in menu["cards"].values():
            x, y = card["tap"]
            if not (.12 < x < .85 and .50 < y < .94):
                continue
            primary_jobs.append(("card", card, (x, y-.070, .071, .040)))

        primary_results = await read_ocr(
            helper, out, rois=[job[2] for job in primary_jobs]) if primary_jobs else []
        primary_cards = []
        for (kind, card, _), result in zip(primary_jobs, primary_results):
            if kind == "header":
                value, confidence = badge_reading(result)
                menu["header_roi_remaining"] = value
                menu["header_roi_confidence"] = confidence
                continue
            card["full_frame_count"] = card["count"]
            card["count"], card["confidence"] = badge_reading(result)
            card["count_source"] = "badge_roi"
            card["count_confirmed"] = (card["count"] is not None
                                        and card["count"] == card["full_frame_count"])
            primary_cards.append((card, result))

        narrow_jobs = []
        for card, result in primary_cards:
            if card["count"] is None or card["count"] <= 15:
                x, y = card["tap"]
                # A second framing retains the entire badge width, not a crop
                # around an already-recognized digit (which could drop a '1').
                narrow_jobs.append((card, result, (x+.006, y-.062, .071, .025)))
        narrow_results = await read_ocr(
            helper, out, rois=[job[2] for job in narrow_jobs]) if narrow_jobs else []
        for (card, result, _), narrow in zip(narrow_jobs, narrow_results):
            other, conf = badge_reading(narrow)
            if card["count"] is not None and other is not None and other != card["count"]:
                card.update(count=None, confidence=0, count_confirmed=False)
                card["count_source"] = "roi_conflict"
            elif other is not None:
                if card["count"] is None:
                    card["count"], card["confidence"] = other, conf
                card["count_confirmed"] = (card["count"] == other
                    and (badge_reading(result)[0] == other or card["full_frame_count"] == other))
            if card["count"] is None and card["count_source"] != "roi_conflict":
                score = zero_badge(out, card["tap"])
                if score is not None and card["full_frame_count"] in (None, 0):
                    card.update(count=0, confidence=score, count_source="zero_glyph",
                                count_confirmed=True)
        for card, _ in primary_cards:
            if (card["full_frame_count"] is not None and card["count"] is not None
                    and card["full_frame_count"] != card["count"]):
                card.update(count=None, confidence=0, count_confirmed=False,
                            count_source="roi_conflict")
    menu["selected"] = selected_card(menu, ocr, out)
    menu["selection_evidence"] = "unique_card_highlight" if menu["selected"] else None
    menu.update(sheet_evidence(ocr, out))
    menu["header_full_frame_remaining"] = menu["header_remaining"]
    if menu.get("header_roi_remaining") is not None:
        # Prefer the larger local view; disagreement remains visible below.
        menu["header_remaining"] = menu["header_roi_remaining"]
    menu["header_conflict"] = (menu.get("header_roi_remaining") is not None
        and menu["header_full_frame_remaining"] is not None
        and menu["header_roi_remaining"] != menu["header_full_frame_remaining"])
    analysis_finished = time.time()
    timing = {
        "capture_started": capture_started,
        "captured_at": captured_at,
        "analysis_started": analysis_started,
        "analysis_finished": analysis_finished,
        "capture_duration_ms": round(max(0.0, captured_at - capture_started) * 1000, 3),
        "ocr_duration_ms": round(ocr_elapsed * 1000, 3),
        "analysis_duration_ms": round(max(0.0, analysis_finished - analysis_started) * 1000, 3),
        "total_duration_ms": round((time.perf_counter() - total_started) * 1000, 3),
    }
    return {"observed_at": observed_at, "ocr": ocr, "menu": menu, **timing,
            "timing": dict(timing)}


async def run(args):
    from pymobiledevice3.remote.native_tunnel import NativeRemotedTunnel
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
    from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    async with asyncio.timeout(35):
        async with NativeRemotedTunnel(serial=args.udid) as rsd:
            if rsd.udid.casefold() != args.udid.casefold():
                raise RuntimeError("Device identity mismatch")
            async with DvtProvider(rsd) as dvt, Screenshot(dvt) as screenshot:
                result = await capture(screenshot, args.ocr, args.output / "screen.png")
                result["capabilities"] = {"capture": True, "automatic_switch": False,
                    "reason": "automatic_switch_not_live_verified"}
                print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--udid", required=True)
    parser.add_argument("--ocr", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except (Exception, KeyboardInterrupt) as exc:
        print(json.dumps({"state": "needs_attention", "error": str(exc) or type(exc).__name__}), file=sys.stderr)
        sys.exit(1)
