"""Read-only full-page flower-catalog observation.

The catalog is a moving two-dimensional view.  This module deliberately keeps
three different kinds of evidence separate:

* a literal, high-confidence OCR name (the only evidence that can populate
  ``cards`` or a slot's ``name``);
* a row/column slot with explicit ``unread``/``obscured``/``clipped`` state;
* a numeric count, which is useful only when its own evidence is unambiguous.

The iPhone screen has a fixed header whose bottle animation changes every few
seconds.  The old thumbnail included that animation.  ``header_signature`` is
now a 4x4 tile-median signature of the fixed bottle *contents* only; the
animated glow, badge, and world are intentionally outside the signature.

No function in this file scrolls, taps, starts planting, sends GPS, or infers
an identity from a grid position.
"""

from __future__ import annotations

import time
from collections import defaultdict

from core.petal_catalog import ORDINARY, flower_name, number


SCREEN_SIZE = (1179, 2556)
COL_X = (.20, .50, .80)
ROW_GAP = .237
ROW_TOLERANCE = .045
LABEL_Y_MIN = .39
LABEL_Y_MAX = .975
ACTION_Y_MIN = .50
ACTION_Y_MAX = .89
COUNT_Y_OFFSET = .057
COUNT_Y_TOLERANCE = .032
LABEL_X_TOLERANCE = .115
# Long seasonal names can nearly fill one card.  A full-frame OCR pass may
# concatenate adjacent columns (page023) or corrupt the last glyph while still
# reporting high confidence (page029).  A per-column cell is the independent
# identity evidence; it is deliberately wider than the action/tap box but does
# not cross into the neighbouring card.
LABEL_CELL_X = (.050, .350, .650)
LABEL_CELL_WIDTH = .300
LABEL_CELL_HEIGHT = .054
LONG_LABEL_WIDTH = .24
LONG_LABEL_LENGTH = 7
BACK_OVERLAY = (.035, .84, .16, .98)
GRID_X_MIN = .025
GRID_X_MAX = .050
GRID_Y_MIN = .30
GRID_Y_MAX = .985
GRID_SAMPLE_STEP = .01
GUTTER_MARGIN = .015
SCROLLBAR_EDGE_TOLERANCE = .010


def _empty_result():
    return dict(
        valid=False,
        cards={},
        slots=[],
        selected=None,
        header_signature=None,
        header_static_signature=None,
        header_signature_version=None,
        header_signature_region=None,
        header_identity=None,
        banner={"state": "unknown", "present": None, "bbox": None,
                "text_evidence": False, "pixel_evidence": False},
        content_region=None,
        coverage={"state": "unverified", "rows": [], "slot_count": 0,
                  "recognized_count": 0, "unresolved_count": 0},
        scroll_safe=False,
        scroll_region=None,
        scroll_gutter={"state": "unverified", "region": None,
                       "sample_count": 0, "background_ratio": 0},
    )


def _finite(value):
    return number(value) and not isinstance(value, bool)


def _confidence(value):
    return _finite(value) and .0 <= value <= 1.0


def _high_confidence(value):
    return _confidence(value) and value >= .9


def _line_box(line):
    if not isinstance(line, dict):
        return None
    values = [line.get(key) for key in ("x", "y", "width", "height")]
    if not all(_finite(value) for value in values):
        return None
    x, y, width, height = values
    if width <= 0 or height <= 0 or x < 0 or y < 0 or x + width > 1.01 or y + height > 1.01:
        return None
    return [x, y, x + width, y + height]


def _line_center(line):
    box = _line_box(line)
    if box is None:
        return None
    return ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)


def _is_numeric_text(value):
    return (isinstance(value, str) and value.isascii() and value.isdigit()
            and 1 <= len(value) <= 4)


def _numeric_line(line):
    if (not isinstance(line, dict) or not _is_numeric_text(line.get("text"))
            or not _high_confidence(line.get("confidence"))):
        return None
    point = _line_center(line)
    return (int(line["text"]), point, _line_box(line)) if point is not None else None


def _identity_line(line):
    if not isinstance(line, dict):
        return None
    name = flower_name(line.get("text"))
    point = _line_center(line)
    if name is None or point is None or not _high_confidence(line.get("confidence")):
        return None
    x, y = point
    if not LABEL_Y_MIN <= y <= LABEL_Y_MAX:
        return None
    if min(abs(x - column) for column in COL_X) > LABEL_X_TOLERANCE:
        return None
    return name, point, _line_box(line), line["confidence"]


def _label_cell_roi(slot):
    """Return one independent, column-bounded label ROI for a slot.

    The OCR helper reports normalized full-frame coordinates even when a ROI is
    requested.  Keep the returned box in the same coordinate contract and use
    a single cell per request so adjacent long labels cannot be merged.
    """
    if not isinstance(slot, dict):
        return None
    column = slot.get("column")
    row_y = slot.get("row_y")
    if type(column) is not int or not 0 <= column < len(LABEL_CELL_X):
        return None
    if not _finite(row_y) or not LABEL_Y_MIN <= row_y <= LABEL_Y_MAX:
        return None
    return (LABEL_CELL_X[column], row_y - .026,
            LABEL_CELL_WIDTH, LABEL_CELL_HEIGHT)


def _context_label_roi(slot):
    """Bounded vertical context, same column; no adjacent-label identity hint."""
    base = _label_cell_roi(slot)
    if base is None:
        return None
    top = slot['row_y'] - .036
    if top < 0 or top + .075 > 1:
        return None
    return (base[0], top, base[2], .075)


def _label_line_for_slot(result, slot):
    """Accept exactly one canonical, high-confidence line in a cell ROI."""
    if not isinstance(result, dict) or not isinstance(slot, dict):
        return None
    textual = [line for line in result.get("lines", [])
               if isinstance(line, dict)
               and not _is_numeric_text(line.get("text"))]
    exact = [line for line in textual if _identity_line(line) is not None]
    if len(textual) != 1 or len(exact) != 1:
        return None
    center = _line_center(exact[0])
    column = slot.get("column")
    row_y = slot.get("row_y")
    if center is None or type(column) is not int or not 0 <= column < len(COL_X):
        return None
    if (abs(center[0] - COL_X[column]) > .11
            or abs(center[1] - row_y) > .025):
        return None
    return exact[0]


def _label_candidate(line):
    """Return any plausible label fragment, including an OCR-corrupted one."""
    if not isinstance(line, dict) or _is_numeric_text(line.get("text")):
        return None
    point = _line_center(line)
    box = _line_box(line)
    text = line.get("text")
    if point is None or box is None or not isinstance(text, str) or not text.strip():
        return None
    x, y = point
    if not LABEL_Y_MIN <= y <= LABEL_Y_MAX:
        return None
    if min(abs(x - column) for column in COL_X) > LABEL_X_TOLERANCE:
        return None
    # Banner prose is wide (about .46-.75 of the screen) and must not create a
    # phantom row at y=.46.  Flower labels and OCR-corrupted labels are all
    # <=.25 wide in the calibrated captures.
    if (box[2] - box[0] < .045 or box[2] - box[0] > .25
            or len(text.strip()) < 2 or len(text.strip()) > 14):
        return None
    return text, point, box, line.get("confidence", 0)


def _cluster(values, tolerance):
    result = []
    for value in sorted(values):
        if not result or value - result[-1][-1] > tolerance:
            result.append([value])
        else:
            result[-1].append(value)
    return [sum(cluster) / len(cluster) for cluster in result]


def _sample(image, x, y):
    width, height = image.size
    px = max(0, min(width - 1, round(x * (width - 1))))
    py = max(0, min(height - 1, round(y * (height - 1))))
    return image.getpixel((px, py))


def _is_grid_background(pixel):
    r, g, b = pixel
    return (200 <= r <= 245 and 224 <= g <= 255 and 224 <= b <= 255
            and g - r >= 5 and b - r >= 3)


def _is_plain_white(pixel):
    """Exact page white, excluding gray shadows and colored controls."""
    return min(pixel) >= 252 and max(pixel) - min(pixel) <= 2


def _back_overlay_present(image):
    """Detect the white circular back button without treating OCR as proof."""
    samples = []
    for y in (.87, .89, .90, .91, .92, .93, .94, .95):
        for x in (.045, .06, .075, .09, .105, .12, .135, .15):
            samples.append(_sample(image, x, y))
    white = sum(1 for pixel in samples if min(pixel) >= 245)
    return white / max(1, len(samples)) >= .28


def _back_read_overlay(image):
    """Return the evidence-backed read obstruction, conservatively.

    ``BACK_OVERLAY`` is intentionally broad because it is still used by the
    action/tap safety gate. Inventory coverage may use a narrower region only
    when the frame contains the dark back-arrow pixels below the last label
    row; this avoids turning a label at y~.86 into ``obscured`` merely because
    the return button's broad historical box starts at y=.84.
    """
    if not _back_overlay_present(image):
        return None
    width, height = image.size
    points = []
    for py in range(round(.895 * height), round(.975 * height)):
        for px in range(round(.045 * width), round(.15 * width)):
            pixel = image.getpixel((px, py))
            if max(pixel) < 120 and max(pixel) - min(pixel) <= 20:
                points.append((px, py))
    if points:
        x0, x1 = min(point[0] for point in points), max(point[0] for point in points)
        y0, y1 = min(point[1] for point in points), max(point[1] for point in points)
        if (round(.012 * width) <= x1 - x0 <= round(.08 * width)
                and y1 - y0 <= round(.06 * height)):
            return [BACK_OVERLAY[0], .89, BACK_OVERLAY[2], BACK_OVERLAY[3]]
    # A synthetic/low-contrast frame may show the white circle without a
    # recoverable arrow. Keep the old broad read obstruction in that case;
    # fail closed for coverage rather than claiming an unread label is clear.
    return list(BACK_OVERLAY)


def _intersects(first, second):
    return (first[0] < second[2] and second[0] < first[2]
            and first[1] < second[3] and second[1] < first[3])


def _clipped(box):
    return (box[0] < .005 or box[1] < .36 or box[2] > .995
            or box[3] > .985)


def _safe_gutter(image, *, allow_white=False, content_top=.36):
    """Find a blank edge strip; white requires independent catalog evidence."""
    best = None
    for x in (.028, .032, .036, .040, .044):
        ys = []
        y = max(GRID_Y_MIN, content_top)
        while y <= GRID_Y_MAX + 1e-9:
            # Check the complete narrow corridor, not just its center line.
            samples = [_sample(image, max(.025, min(.055, x+dx)), y)
                       for dx in (-.008,-.004,0,.004,.008)]
            ok = all(_is_grid_background(p) or (
                allow_white and min(p) >= 248 and max(p)-min(p) <= 5)
                for p in samples)
            ys.append((y, ok))
            y += GRID_SAMPLE_STEP
        runs = []
        start = None
        for y, ok in ys + [(GRID_Y_MAX + GRID_SAMPLE_STEP, False)]:
            if ok and start is None:
                start = y
            elif not ok and start is not None:
                end = y - GRID_SAMPLE_STEP
                if end - start >= .14:
                    runs.append((start, end))
                start = None
        for start, end in runs:
            # Stay below the fixed header and above the return button. White
            # pixels alone never authorize this corridor: parse_catalog owns
            # the independent label, header and scrollbar prerequisites.
            safe_top = max(GRID_Y_MIN, content_top) + GUTTER_MARGIN
            safe_bottom = min(GRID_Y_MAX - GUTTER_MARGIN,
                              BACK_OVERLAY[1] - GUTTER_MARGIN)
            trimmed = (max(safe_top, start + GUTTER_MARGIN),
                       min(safe_bottom, end - GUTTER_MARGIN))
            if trimmed[1] - trimmed[0] < .12:
                continue
            score = (trimmed[1] - trimmed[0], -abs(x - .036))
            if best is None or score > best[0]:
                best = (score, x, trimmed, start, end)
    if best is None:
        return None
    _, x, (y0, y1), start, end = best
    region = [round(max(.025, x - .008), 4), round(y0, 4),
              round(min(.055, x + .008), 4), round(y1, 4)]
    sample_count = max(1, round((end - start) / GRID_SAMPLE_STEP))
    return region, sample_count, round((region[3] - region[1]) / max(.001, end - start), 3)


def _banner_evidence(image, lines):
    text_evidence = any(
        isinstance(line, dict)
        and _high_confidence(line.get("confidence"))
        and isinstance(line.get("text"), str)
        and ("秋季節慶活動" in line["text"] or "蝴蝶餅" in line["text"])
        and .34 <= (_line_center(line) or (0, -1))[1] <= .49
        for line in lines
    )
    panel_samples = []
    for y in (.39, .42, .45, .47):
        for x in (.08, .25, .50, .75, .90):
            panel_samples.append(_sample(image, x, y))
    teal = sum(1 for r, g, b in panel_samples
               if r < 150 and g > 165 and b > 145 and g - r >= 25 and b - r >= 15)
    pixel_ratio = teal / max(1, len(panel_samples))
    pixel_evidence = pixel_ratio >= .55
    if text_evidence or pixel_evidence:
        state, present = "present", True
    else:
        # Most of the y=.42 row may be covered by the moving cards.  The
        # narrow left gutter is stable and distinguishes the scrolled grid
        # from the seasonal teal banner.
        grid_samples = [_is_grid_background(_sample(image, x, y))
                        for x in (.035, .040, .045)
                        for y in (.40, .42, .45)]
        grid = sum(grid_samples) / len(grid_samples)
        state, present = (("absent", False) if grid >= .8 else ("unknown", None))
    return {
        "state": state,
        "present": present,
        "bbox": [.027, .36, .976, .49] if present else None,
        "text_evidence": bool(text_evidence),
        "pixel_evidence": bool(pixel_evidence),
        "pixel_ratio": round(pixel_ratio, 3),
    }


def _header_static_signature(image, sheet_y):
    """Median RGB at the rim/contents below the animated upper glass.

    White pixels remain evidence: removing them made a blank HSV histogram
    falsely appear identical across different images.
    """
    from PIL import ImageStat
    x0, x1 = .45, .55
    y0, y1 = sheet_y - .0305, sheet_y - .0135
    width, height = image.size
    result=[]
    for row in range(4):
        for col in range(4):
            box=(round((x0+col*(x1-x0)/4)*width),round((y0+row*(y1-y0)/4)*height),
                 round((x0+(col+1)*(x1-x0)/4)*width),round((y0+(row+1)*(y1-y0)/4)*height))
            result.extend(ImageStat.Stat(image.crop(box)).median)
    return result, [x0, y0, x1, y1]


def _scrollbar_evidence(image):
    """Independent boundary proof; an ACK/no-op gesture is not an edge."""
    rows=[]
    for py in range(round(.36*2556),round(.97*2556),3):
        labels=[]
        for x in (.980,.982,.984):
            r,g,b=image.getpixel((round(x*1179),py))
            labels.append('thumb' if b-r>12 and b-g>12 and 150<r<211 and abs(r-g)<20
                          else 'track' if b-r>7 and b-g>7 and 210<=r<242 and abs(r-g)<15 else None)
        kind='thumb' if labels.count('thumb')>=2 else 'track' if labels.count('track')>=2 else None
        rows.append((py/2556,kind))
    track=[y for y,k in rows if k];thumb=[y for y,k in rows if k=='thumb']
    if not track or not thumb or max(track)-min(track)<.4 or max(thumb)-min(thumb)<.012:
        return dict(valid=False,at_top=None,at_bottom=None)
    if len(thumb)*3/2556 < (max(thumb)-min(thumb))*.9:
        return dict(valid=False,at_top=None,at_bottom=None)
    return dict(valid=True,
                # The scrollbar has a rounded/anti-aliased cap: on the real
                # top frame the first purple thumb pixel is ~.007 below the
                # first pale track pixel.  Keep this tolerance well below a
                # real page displacement while accepting that cap.
                at_top=min(thumb)-min(track)<=SCROLLBAR_EDGE_TOLERANCE,
                at_bottom=max(track)-max(thumb)<=SCROLLBAR_EDGE_TOLERANCE,
                thumb_top=min(thumb),thumb_bottom=max(thumb),
                track_top=min(track),track_bottom=max(track))


def _header_quality(image, region):
    pixels = []
    x0, y0, x1, y1 = region
    for row in range(8):
        for column in range(8):
            pixels.append(_sample(image, x0 + (x1 - x0) * (column + .5) / 8,
                                  y0 + (y1 - y0) * (row + .5) / 8))
    if not pixels:
        return "weak"
    span = max(max(channel) - min(channel) for channel in zip(*pixels))
    return "strong" if span >= 20 else "weak"


def _rows_from_labels(lines):
    identities = [_identity_line(line) for line in lines]
    identities = [value for value in identities if value is not None]
    rows = _cluster([value[1][1] for value in identities], ROW_TOLERANCE)
    if not rows:
        return [], identities
    evidence = [_numeric_line(line) for line in lines]
    evidence += [_label_candidate(line) for line in lines]
    evidence = [item for item in evidence if item is not None]
    changed = True
    while changed:
        changed = False
        for base in list(rows):
            for candidate in (base - ROW_GAP, base + ROW_GAP):
                if not LABEL_Y_MIN <= candidate <= LABEL_Y_MAX:
                    continue
                if any(abs(item[1][1] - candidate) <= .072 for item in evidence):
                    if all(abs(candidate - current) > ROW_TOLERANCE for current in rows):
                        rows.append(candidate)
                        changed = True
    return sorted(rows), identities


def _visible_grid_rows(rows, banner):
    """Reserve every visible grid row, even one with no OCR at all.

    Spacing supplies unknown slots only, never a flower identity or count.
    Both viewport edges matter: merely filling gaps between OCR rows can hide
    an entirely unread first/last row and falsely claim a complete catalog.
    """
    lower=.515 if banner.get('present') is True else LABEL_Y_MIN
    rows=[y for y in rows if lower < y <= LABEL_Y_MAX]
    if not rows:return []
    anchor=rows[0]
    for step in range(-4,5):
        y=anchor+ROW_GAP*step
        if lower <= y <= LABEL_Y_MAX and all(abs(y-r)>ROW_TOLERANCE for r in rows):
            rows.append(y)
    return sorted(rows)


def _slot_count(lines, row_y, column, menu_card=None):
    expected_y = row_y - COUNT_Y_OFFSET
    values = []
    for line in lines:
        reading = _numeric_line(line)
        if reading is None:
            continue
        value, (x, y), box = reading
        if abs(y - expected_y) <= COUNT_Y_TOLERANCE and -.04 <= x - COL_X[column] <= .145:
            values.append((value, line.get("confidence", 0), box))
    distinct = []
    for value, confidence, box in values:
        if value not in [item[0] for item in distinct]:
            distinct.append((value, confidence, box))
    full = None
    full_confidence = 0
    full_confirmed = False
    full_source = None
    if isinstance(menu_card, dict):
        candidate = menu_card.get("count")
        candidate_confidence = menu_card.get("confidence", 0)
        explicit_confirmed = menu_card.get("count_confirmed")
        if type(candidate) is int and candidate >= 0 and _high_confidence(candidate_confidence):
            if explicit_confirmed is not False:
                full, full_confidence = candidate, candidate_confidence
            full_confirmed = explicit_confirmed is True
            full_source = menu_card.get("count_source", "menu")
        elif type(candidate) is int and candidate >= 0:
            full_confidence = candidate_confidence if _confidence(candidate_confidence) else 0
            full_source = menu_card.get("count_source", "menu_unknown")
    candidates = [value for value, _, _ in distinct]
    if full is not None:
        if candidates and any(value != full for value in candidates):
            return dict(count=None, confidence=0, count_confirmed=False,
                        count_status="conflict", count_conflict=True,
                        count_candidates=list(dict.fromkeys([full] + candidates)),
                        count_roi=(distinct[0][2] if distinct else None),
                        count_source="conflict")
        count = full
        confidence = full_confidence
        source = full_source or "menu"
    elif len(candidates) == 1:
        count, confidence, source = distinct[0][0], distinct[0][1], "full_frame"
        full_confirmed = False
    elif len(candidates) > 1:
        return dict(count=None, confidence=0, count_confirmed=False,
                    count_status="conflict", count_conflict=True,
                    count_candidates=candidates, count_roi=distinct[0][2],
                    count_source="conflict")
    else:
        count, confidence, source = None, 0, "unread"
    count_status = "confirmed" if full_confirmed and count is not None else (
        "observed" if count is not None else "unread")
    roi_box = distinct[0][2] if distinct else None
    return dict(count=count, confidence=confidence if count is not None else 0,
                count_confirmed=bool(full_confirmed and count is not None),
                count_status=count_status, count_conflict=False,
                count_candidates=([count] if count is not None else []),
                count_roi=roi_box, count_source=source)


def _default_count_roi(row_y, column):
    # Full calibrated white badge, not the OCR box of a possibly truncated
    # digit. API contract is left/top/width/height, never x0/y0/x1/y1.
    return [COL_X[column]+.005, row_y-.070, .140, .040]


def _narrow_count_roi(slot):
    """Return the small badge ROI used only for a bounded count refinement."""
    if not isinstance(slot, dict):
        return None
    column, row_y = slot.get("column"), slot.get("row_y")
    if type(column) is not int or not 0 <= column < len(COL_X):
        return None
    if not _finite(row_y) or not LABEL_Y_MIN <= row_y <= LABEL_Y_MAX:
        return None
    # Reduce refill-button interference but keep the entire 1-3 digit field.
    # A .080 crop truncates real 260/400 badges to 2/4; .110 retains all digits.
    # badge_reading ignores nonnumeric '+' tokens; zero checks the full badge.
    return (COL_X[column] + .005, row_y - .070, .110, .040)


def _clear_frame_witnesses(catalog):
    """Numeric agreement is local to this screenshot, never persisted evidence."""
    for item in [*catalog.get('cards', {}).values(), *catalog.get('slots', [])]:
        item.pop('_count_witnesses', None)


def _confirm_selected_header(catalog, menu):
    """Cross-check a visible selected badge with its independent header ROI.

    Never create a badge count from the header, infer an offscreen selection,
    or borrow a previous frame. Disagreeing current-image numbers fail closed.
    """
    selected = catalog.get('selected')
    header = menu.get('header_roi_remaining')
    header_confidence = menu.get('header_roi_confidence', 0)
    identity = catalog.get('header_identity', {})
    if (catalog.get('valid') is not True or not selected
            or menu.get('selected') != selected
            or identity.get('state') != 'verified'
            or identity.get('selected') != selected
            or type(header) is not int or header < 0
            or menu.get('header_remaining') != header
            or menu.get('header_conflict')
            or not _high_confidence(header_confidence)):
        return
    card = catalog.get('cards', {}).get(selected)
    slot = next((s for s in catalog.get('slots', []) if s.get('name') == selected), None)
    if (not isinstance(card, dict) or slot is None
            or card.get('count_confirmed') is True
            or card.get('count_status') == 'conflict'
            or type(card.get('count')) is not int
            or not _high_confidence(card.get('confidence', 0))):
        return
    _merge_count(card, slot, header, header_confidence)
    if card.get('count_confirmed') is True:
        card['count_source'] = slot['count_source'] = 'badge_and_selected_header'


def _merge_count(card, slot, value, confidence):
    """Merge one ROI read without hiding conflicts or erasing stable zero."""
    old = card.get("count")
    old_status = card.get("count_status")
    old_confidence = card.get("confidence", 0)
    old_confirmed = card.get("count_confirmed") is True
    if old_status == 'conflict':
        return  # A third reading must not erase contradictory same-frame OCR.
    # All witnesses belong to this one captured image. A blank refinement
    # invalidates the displayed count, but must not erase a previous numeric
    # witness: otherwise 73 -> blank -> 3 silently hides a real disagreement,
    # and 2 -> blank -> 2 never receives its second independent confirmation.
    witnesses = list(card.get('_count_witnesses', []))
    if type(old) is int and old >= 0 and _high_confidence(old_confidence):
        witnesses.append((old, old_confidence))
    if type(value) is int and value >= 0 and _high_confidence(confidence):
        if any(number != value for number, _ in witnesses):
            candidates = []
            for candidate in (*[number for number, _ in witnesses], value):
                if type(candidate) is int and candidate not in candidates:
                    candidates.append(candidate)
            update = dict(count=None, confidence=0, count_confirmed=False,
                          count_status="conflict", count_conflict=True,
                          count_candidates=candidates, count_source="roi_conflict")
        else:
            update = dict(count=value, confidence=min([confidence, *[c for _, c in witnesses]]),
                          count_confirmed=bool(witnesses),
                          count_status="confirmed" if witnesses else "observed",
                          count_conflict=False,
                          count_candidates=[value], count_source="badge_roi")
        witnesses.append((value, confidence))
    elif old_confirmed and type(old) is int:
        update = dict(count=old, confidence=old_confidence,
                      count_confirmed=True, count_status=old_status or "confirmed")
    else:
        update = dict(count=None, confidence=0, count_confirmed=False,
                      count_status="unread" if old_status != "conflict" else old_status,
                      count_conflict=old_status == "conflict",
                      count_candidates=card.get("count_candidates", []))
    card.update(update)
    card['_count_witnesses'] = list(dict.fromkeys(witnesses))
    slot.update({key: card[key] for key in (
        "count", "confidence", "count_confirmed", "count_status",
        "count_conflict", "count_candidates", "count_source") if key in card})


def _apply_label_refinement(catalog, slot, line):
    """Require the per-cell label to agree before retaining a long name.

    A missing or disagreeing cell read is an identity conflict, not permission
    to replace the full-frame string.  This keeps a same-frame OCR typo from
    silently becoming a durable card; the next fresh page can resolve it.
    """
    if not isinstance(catalog, dict) or not isinstance(slot, dict):
        return False
    expected = slot.get("name")
    exact = _identity_line(line) if line is not None else None
    refined_name = exact[0] if exact is not None else None
    if expected is None:
        return False
    if refined_name != expected:
        card = catalog.get("cards", {}).pop(expected, None)
        slot.update(name=None, state="obscured", identity_confidence=0,
                    identity_conflict=True, obscured_by="label_cell_roi",
                    raw_label=expected)
        if refined_name is not None:
            slot["raw_label_refined"] = refined_name
        if catalog.get("selected") == expected:
            catalog["selected"] = None
        header_identity = catalog.get("header_identity")
        if isinstance(header_identity, dict) and header_identity.get("selected") == expected:
            header_identity["selected"] = None
        # Keep catalog validity conservative after removing the contradictory
        # card. It may remain valid with other cards, but never with <2.
        cards = catalog.get("cards")
        catalog["valid"] = isinstance(cards, dict) and len(cards) >= 2
        catalog["coverage"] = _coverage(catalog.get("slots", []),
                                         catalog.get("banner", {}))
        return False
    confidence = exact[3]
    slot.update(identity_refined=True, identity_source="label_cell_roi",
                identity_refined_confidence=confidence)
    card = catalog.get("cards", {}).get(expected)
    if isinstance(card, dict):
        card.update(identity_refined=True, identity_source="label_cell_roi",
                    identity_refined_confidence=confidence)
    return True


def _build_slot(row_y, column, lines, menu, image, overlay):
    slot = dict(row_y=float(row_y), column=column, name=None, state="unread",
                action_safe=False, tap_safe=False, count=None, confidence=0,
                count_confirmed=False, count_status="unread",
                count_conflict=False, count_candidates=[], count_roi=None)
    expected_x = COL_X[column]
    identity = []
    fragments = []
    for line in lines:
        center = _line_center(line)
        if center is None or abs(center[0] - expected_x) > LABEL_X_TOLERANCE:
            continue
        if abs(center[1] - row_y) > .072:
            continue
        exact = _identity_line(line)
        if exact is not None:
            identity.append(exact)
        else:
            candidate = _label_candidate(line)
            if candidate is not None:
                fragments.append(candidate)
    if len(identity) == 1:
        name, point, box, confidence = identity[0]
        slot.update(name=name, state="read", tap=[point[0], point[1]],
                    label_bbox=box, identity_confidence=confidence)
    elif len(identity) > 1:
        slot.update(state="obscured", identity_conflict=True,
                    identity_confidence=0)
    elif fragments:
        fragment = sorted(fragments, key=lambda item: item[3], reverse=True)[0]
        slot.update(raw_label=fragment[0], raw_label_bbox=fragment[2],
                    raw_label_confidence=fragment[3], identity_confidence=0)
        slot["state"] = "clipped" if _clipped(fragment[2]) else "unread"
    else:
        slot["identity_confidence"] = 0

    label_box = slot.get("label_bbox") or slot.get("raw_label_bbox")
    if label_box is not None and _clipped(label_box):
        slot["state"] = "clipped"
    expected_label=[expected_x-.11,row_y-.024,expected_x+.11,row_y+.024]
    # Keep the historical broad region for tap safety, but use only
    # image-backed evidence for inventory/read obstruction. This lets a label
    # above the actual return circle remain coverage evidence without making
    # its tap safe.
    tap_obscured = bool(overlay and _intersects(label_box or expected_label,
                                                 BACK_OVERLAY))
    read_overlay = _back_read_overlay(image) if overlay else None
    read_obscured = bool(read_overlay and
                         _intersects(label_box or expected_label, read_overlay))
    if read_obscured:
        slot["state"] = "obscured"
        slot["obscured_by"] = "back_button"
    slot["action_safe"] = bool(
        slot.get("state") == "read"
        and ACTION_Y_MIN <= row_y <= ACTION_Y_MAX
        and not tap_obscured and label_box is not None
        and not _clipped(label_box)
    )
    slot["tap_safe"] = slot["action_safe"]
    slot["tap"] = slot.get("tap", [expected_x, row_y])
    slot["bbox"] = [max(.05, expected_x - .15), max(.30, row_y - .17),
                     min(.95, expected_x + .15), min(.99, row_y + .035)]
    menu_card = menu.get("cards", {}).get(slot["name"]) if slot.get("name") else None
    count = _slot_count(lines, row_y, column, menu_card)
    slot.update(count)
    slot["count_roi"] = _default_count_roi(row_y, column)
    # The last row need not contain three flowers. Missing OCR alone is not
    # empty-space evidence: require the full bottle/badge/label area to be
    # visible, blank background, with no OCR fragments anywhere in it.
    box=[expected_x-.115,row_y-.17,expected_x+.115,row_y+.03]
    if (slot['state']=='unread' and not slot.get('name') and slot.get('count') is None
            and not slot.get('raw_label') and .36 < box[1] and box[3] < .965
            and not (overlay and _intersects(box,BACK_OVERLAY))
            and not any(_line_box(line) and _intersects(_line_box(line),box) for line in lines)):
        pixels=[_sample(image,box[0]+(box[2]-box[0])*(x+.5)/24,
                        box[1]+(box[3]-box[1])*(y+.5)/32)
                for y in range(32) for x in range(24)]
        if all(_is_grid_background(pixel) for pixel in pixels):
            slot.update(state='empty',empty_evidence='visible_blank_grid')
        elif all(_is_plain_white(pixel) for pixel in pixels):
            # White page background is only a candidate. parse_catalog must
            # promote it after the independent header/catalog/scrollbar frame
            # gates pass; a raw white or unknown frame never becomes empty.
            slot.update(empty_candidate='visible_blank_white')
    return slot


def _selected_from_image(slots, image):
    candidates = []
    for slot in slots:
        name = slot.get("name")
        point = slot.get("tap")
        if name is None or not isinstance(point, list) or len(point) != 2:
            continue
        x, y = point
        samples = [_sample(image, x + dx, y + dy)
                   for dx in (-.07, 0, .07) for dy in (.022, .026)]
        if all(min(pixel) >= 249 for pixel in samples):
            candidates.append(name)
    return candidates[0] if len(candidates) == 1 else None


def _card_from_slot(slot):
    name = slot.get("name")
    if name is None:
        return None
    card = dict(
        count=slot.get("count"),
        confidence=slot.get("confidence", 0),
        identity_confidence=slot.get("identity_confidence", 0),
        identity_refined=slot.get("identity_refined") is True,
        identity_source=slot.get("identity_source"),
        identity_refined_confidence=slot.get("identity_refined_confidence", 0),
        count_confirmed=slot.get("count_confirmed") is True,
        count_status=slot.get("count_status", "unread"),
        count_conflict=slot.get("count_conflict") is True,
        count_candidates=list(slot.get("count_candidates", [])),
        count_source=slot.get("count_source"),
        tap=list(slot.get("tap", [COL_X[slot.get("column", 0)], slot["row_y"]])),
        bbox=list(slot["bbox"]),
        action_safe=slot.get("action_safe") is True,
        tap_safe=slot.get("tap_safe") is True,
        row_y=slot["row_y"],
        column=slot["column"],
        slot_state=slot.get("state", "unread"),
    )
    if slot.get("count_roi") is not None:
        card["count_roi"] = list(slot["count_roi"])
    return card


def _coverage(slots, banner):
    rows = []
    for slot in slots:
        row = slot["row_y"]
        if all(abs(row - value) > ROW_TOLERANCE for value in rows):
            rows.append(row)
    recognized = sum(1 for slot in slots if slot.get("state") == "read"
                     and flower_name(slot.get("name")) is not None)
    unresolved = sum(1 for slot in slots if slot.get("state") in
                     {"unread", "obscured", "clipped"})
    return dict(state="partial" if unresolved else "observed",
                rows=[round(value, 6) for value in sorted(rows)],
                slot_count=len(slots), recognized_count=recognized,
                unresolved_count=unresolved, banner_state=banner.get("state"))


def parse_catalog(ocr, image_path, menu):
    """Parse one captured iPhone page without inventing missing identities."""
    result = _empty_result()
    if (not isinstance(ocr, dict) or (ocr.get("width"), ocr.get("height")) != SCREEN_SIZE
            or not isinstance(menu, dict)):
        return result
    sheet_y = menu.get("sheet_y")
    # Inventory reading is independent of permission to act. A transiently
    # unreadable play/stop control must not suppress label/badge refinement.
    # The watcher, navigation runtime and device dispatch retain their own
    # strict planting-state checks before any gesture.
    if not _finite(sheet_y) or not .18 < sheet_y < .29:
        return result
    if type(menu.get("planting")) is not bool and menu.get("valid") is not True:
        return result
    lines = ocr.get("lines")
    if not isinstance(lines, list):
        return result
    try:
        from PIL import Image
        with Image.open(image_path) as raw:
            if raw.size != SCREEN_SIZE:
                return result
            image = raw.convert("RGB")
            banner = _banner_evidence(image, lines)
            rows, _ = _rows_from_labels(lines)
            rows=_visible_grid_rows(rows,banner)
            if not rows:
                return result
            overlay = _back_overlay_present(image)
            slots = [_build_slot(row, column, lines, menu, image, overlay)
                     for row in rows for column in range(3)]
            locations = defaultdict(list)
            for index, slot in enumerate(slots):
                if flower_name(slot.get("name")) is not None:
                    locations[slot["name"]].append(index)
            duplicate_names = {name for name, indexes in locations.items() if len(indexes) > 1}
            for name in duplicate_names:
                for index in locations[name]:
                    slots[index].update(name=None, state="obscured",
                                        identity_confidence=0,
                                        identity_conflict=True,
                                        raw_label=name, obscured_by="duplicate_label")
            cards = {}
            for slot in slots:
                card = _card_from_slot(slot)
                if card is not None and slot.get("name") not in duplicate_names:
                    cards[slot["name"]] = card
            valid = len(cards) >= 2 and not duplicate_names
            selected = _selected_from_image(slots, image) if valid else None
            signature, region = _header_static_signature(image, sheet_y)
            header_quality = _header_quality(image, region)
            scrollbar = _scrollbar_evidence(image)
            white_empty_gate = (valid and header_quality == "strong"
                                and scrollbar.get("valid") is True)
            if white_empty_gate:
                for slot in slots:
                    if slot.get("empty_candidate") == "visible_blank_white":
                        slot.update(state="empty",
                                    empty_evidence="visible_blank_white")
            gutter = _safe_gutter(image,
                allow_white=white_empty_gate,
                content_top=max(.36, scrollbar.get('track_top', .36)))
            if gutter is not None:
                scroll_region, sample_count, ratio = gutter
                scroll_info = dict(state="verified", region=scroll_region,
                                   sample_count=sample_count,
                                   background_ratio=ratio)
            else:
                scroll_region = None
                scroll_info = dict(state="unverified", region=None,
                                   sample_count=0, background_ratio=0)
            result.update(
                valid=valid,
                cards=cards,
                slots=slots,
                selected=selected,
                header_signature=signature,
                header_static_signature=signature,
                header_signature_version="bottle_rim_median_rgb_v2",
                header_signature_region=region,
                header_identity=dict(
                    state="verified" if valid else "unverified",
                    selected=selected or menu.get("selected"),
                    evidence="fixed_bottle_contents",
                    quality=header_quality,
                    dynamic_excluded=True,
                ),
                banner=banner,
                content_region=[.027, .49 if banner["present"] else .35,
                                .976, .99],
                coverage=_coverage(slots, banner),
                scroll_safe=scroll_region is not None,
                scroll_region=scroll_region,
                scroll_gutter=scroll_info,
                scrollbar=scrollbar,
            )
            return result
    except (OSError, ValueError, TypeError):
        return result


async def observe_catalog(phone, path, *, inventory_only=False, refine_names=True):
    """Capture once, then batch count/header refinements against that frame."""
    from petal_probe import run_ocr_batch, badge_reading

    observer = getattr(phone, "observe_catalog_base", None)
    if observer is None:
        observer = getattr(phone, "observe")
    frame = await observer(path)
    extra_started = time.perf_counter()
    catalog = parse_catalog(frame.get("ocr", {}), path, frame.get("menu", {}))
    refined_by_slot = {}
    # Recover literal names in a larger local view; position only supplies the
    # ROI, never the identity. Obscured/clipped labels remain unresolved.
    missing = [s for s in catalog.get('slots',[]) if s.get('name') is None
               and s.get('state') == 'unread' and .39 <= s['row_y'] <= .96]
    if missing and refine_names:
        label_jobs = [(slot, _label_cell_roi(slot)) for slot in missing]
        label_jobs = [(slot, roi) for slot, roi in label_jobs
                      if roi is not None]
        labels = await run_ocr_batch(phone.ocr, path,
            [roi for _, roi in label_jobs]) if label_jobs else []
        additions=[]
        context_jobs=[]
        for (slot, _), result in zip(label_jobs, labels):
            exact = _label_line_for_slot(result, slot)
            if exact is not None:
                additions.append(exact)
                refined_by_slot[(slot.get("column"), round(slot.get("row_y"), 6))] = exact
            elif (slot.get('raw_label') and type(slot.get('count')) is int
                  and slot['count'] >= 0 and _high_confidence(slot.get('confidence', 0))):
                roi = _context_label_roi(slot)
                if roi is not None:
                    context_jobs.append((slot, roi))
        if context_jobs:
            contextual = await run_ocr_batch(phone.ocr, path, [roi for _, roi in context_jobs])
            if len(contextual) != len(context_jobs):
                raise RuntimeError('catalog contextual label response does not match slots')
            for (slot, _), result in zip(context_jobs, contextual):
                exact = _label_line_for_slot(result, slot)
                # Context is additional evidence for a literal already seen,
                # not permission to rename an unknown flower from its column.
                if exact is not None and exact.get('text', '').strip() == slot['raw_label'].strip():
                    additions.append(exact)
                    refined_by_slot[(slot.get('column'), round(slot.get('row_y'), 6))] = exact
        if additions:
            frame['ocr']['lines'].extend(additions)
            catalog=parse_catalog(frame['ocr'],path,frame['menu'])
    # Full-frame OCR is especially fragile for long names. Require a separate
    # cell read for every unrecovered long label; a disagreement or a blank
    # read becomes an identity conflict rather than a silent replacement.
    if refine_names:
        for slot in catalog.get("slots", []):
            key = (slot.get("column"), round(slot.get("row_y", -1), 6))
            exact = refined_by_slot.get(key)
            if exact is not None and slot.get("name") == _identity_line(exact)[0]:
                _apply_label_refinement(catalog, slot, exact)
        long_slots = [slot for slot in catalog.get("slots", [])
                      if slot.get("name")
                      and not slot.get("identity_refined")
                      and (len(slot["name"]) >= LONG_LABEL_LENGTH
                           or ((slot.get("label_bbox") or [0, 0, 0, 0])[2]
                               - (slot.get("label_bbox") or [0, 0, 0, 0])[0]
                               >= LONG_LABEL_WIDTH))]
        long_jobs = [(slot, _label_cell_roi(slot)) for slot in long_slots]
        long_jobs = [(slot, roi) for slot, roi in long_jobs if roi is not None]
        if long_jobs:
            long_reads = await run_ocr_batch(phone.ocr, path,
                [roi for _, roi in long_jobs])
            for (slot, _), reading in zip(long_jobs, long_reads):
                _apply_label_refinement(catalog, slot,
                                        _label_line_for_slot(reading, slot))
    slots = catalog.get("slots", [])
    if inventory_only:
        # Scanning never taps flowers. Refine only missing/small badges: this
        # keeps the pass bounded while supplying the second numeric read needed
        # to confirm useful low counts.  Empty/ambiguous/conflicting OCR stays
        # unknown; in particular, a same-frame blank is never treated as zero.
        narrow_slots = [slot for slot in slots
                        if slot.get("name")
                        and slot.get("count_status") != "conflict"
                        and (slot.get("count") is None
                             or slot.get("count") <= 15)]
        # Preserve the original full-badge read (e.g. real orchid 9 is missed
        # by the smaller crop), then reduce refill-button interference only
        # for unresolved slots.
        # Two bounded passes, both from this same screenshot, never a stale ROI.
        for pass_index in (0, 1):
            pending = [slot for slot in narrow_slots
                       if slot.get('count_status') != 'conflict'
                       and slot.get('count_confirmed') is not True]
            narrow_jobs = [(slot, _default_count_roi(slot['row_y'], slot['column'])
                            if pass_index == 0 else _narrow_count_roi(slot))
                           for slot in pending]
            narrow_jobs = [(slot, roi) for slot, roi in narrow_jobs if roi is not None]
            if not narrow_jobs:
                break
            narrow = await run_ocr_batch(phone.ocr, path,
                [roi for _, roi in narrow_jobs])
            if not isinstance(narrow, list) or len(narrow) != len(narrow_jobs):
                raise RuntimeError("catalog narrow OCR batch response does not match slots")
            for (slot, _), reading in zip(narrow_jobs, narrow):
                card = catalog.get("cards", {}).get(slot["name"])
                if not isinstance(card, dict):
                    continue
                value, confidence = badge_reading(reading)
                _merge_count(card, slot, value, confidence)
                if card.get('count') is None and card.get('count_status') != 'conflict':
                    from petal_zero import zero_badge
                    score = zero_badge(path, card['tap'], catalog_badge=True)
                    if score is not None and not any(v != 0 for v in card.get('count_candidates', [])):
                        card.update(count=0, confidence=score, count_confirmed=True,
                                    count_status='confirmed', count_source='zero_glyph')
                        slot.update(count=0, confidence=score, count_confirmed=True,
                                    count_status='confirmed')
                catalog["cards"][slot["name"]].update(card)
        # Two independent full frames validate inventory in the accumulator;
        # this selective badge pass adds evidence without any flower action.
        _clear_frame_witnesses(catalog)
        frame['catalog']=catalog
        extra=(time.perf_counter()-extra_started)*1000
        frame['total_duration_ms']=frame.get('total_duration_ms',0)+extra
        frame['ocr_duration_ms']=frame.get('ocr_duration_ms',0)+extra
        return frame
    rois = []
    roi_slots = []
    for slot in slots:
        roi = slot.get("count_roi")
        if isinstance(roi, (list, tuple)) and len(roi) == 4:
            rois.append(tuple(roi))
            roi_slots.append(slot)
    menu = frame.get("menu", {})
    header_y = menu.get("sheet_y")
    refine_header = (catalog.get("valid") is True
                     and menu.get("header_roi_remaining") is None
                     and _finite(header_y))
    if refine_header:
        rois.append((.55, header_y - .027, .11, .045))
    if rois:
        refined = await run_ocr_batch(phone.ocr, path, rois)
        if not isinstance(refined, list) or len(refined) != len(rois):
            raise RuntimeError("catalog OCR batch response does not match slots")
        for slot, reading in zip(roi_slots, refined):
            value, confidence = badge_reading(reading)
            name = slot.get("name")
            card = catalog.get("cards", {}).get(name) if name else None
            if card is None:
                card = slot
            _merge_count(card, slot, value, confidence)
            if name and name in catalog.get("cards", {}):
                catalog["cards"][name].update(card)
        if refine_header:
            value, confidence = badge_reading(refined[-1])
            menu["header_roi_remaining"] = value
            menu["header_roi_confidence"] = confidence
            full = menu.get("header_remaining")
            conflict = (value is not None and type(full) is int and value != full)
            menu["header_conflict"] = bool(menu.get("header_conflict") or conflict)
            # Keep the full-frame value authoritative when both reads exist;
            # a disagreement remains visible and fail-closed upstream.
            if value is not None and full is None:
                menu["header_remaining"] = value
        narrow_slots=[s for s in slots if s.get('name') and s.get('count_status')!='conflict'
                      and (s.get('count') is None or s['count']<=15)]
        if narrow_slots:
            narrow=await run_ocr_batch(phone.ocr,path,
                [_narrow_count_roi(s) for s in narrow_slots])
            from petal_zero import zero_badge
            for slot,reading in zip(narrow_slots,narrow):
                card=catalog['cards'][slot['name']]
                value,confidence=badge_reading(reading)
                _merge_count(card,slot,value,confidence)
                if card.get('count') is None and card.get('count_status')!='conflict':
                    score=zero_badge(path,card['tap'],catalog_badge=True)
                    if score is not None and not any(v != 0 for v in card.get('count_candidates',[])):
                        card.update(count=0,confidence=score,count_confirmed=True,count_status='confirmed',count_source='zero_glyph')
                        slot.update(count=0,confidence=score,count_confirmed=True,count_status='confirmed')
    extra = (time.perf_counter() - extra_started) * 1000
    frame["ocr_duration_ms"] = frame.get("ocr_duration_ms", 0) + extra
    frame["total_duration_ms"] = frame.get("total_duration_ms", 0) + extra
    _confirm_selected_header(catalog, menu)
    _clear_frame_witnesses(catalog)
    frame["catalog"] = catalog
    return frame
