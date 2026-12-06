"""Locate marked map objects; the anchor for typed mushroom candidates.

Every mushroom on the bird's-eye map carries an anchor above it: a red dot
with a pale rim, or, while a challenge runs, a white timer disc with a red
sector next to a dark teal participant pill.  The anchor's size gives the
object's on-screen scale, so the element classifier works at any zoom.

This module only localizes objects.  A clue is never element/size or tap
proof by itself.  No phone, GPS, OCR, model download or gestures live here.
"""
from __future__ import annotations

import colorsys
import math
from collections import deque

from PIL import Image, ImageChops, ImageFilter

METHOD = "rimmed_marker_object_v2"
SAMPLE_WIDTH = 360
MAX_CLUES = 12
MAP_TOP = .052                 # below the status bar
STATUS_PILL = (.24, .76, .058)  # Dynamic Island / clock row: x0, x1, y1
MAP_BOTTOM = .91
AVATAR_CENTRE = (.5, .5)
AVATAR_RADIUS = .046           # in width units; red avatar features stay out
AVATAR_ARROW_RADIUS = .075     # white heading arrow beside the teal ring
RIM_DIRECTIONS = 32


def _is_red(r: int, g: int, b: int) -> bool:
    return r >= 170 and r - g >= 65 and r - b >= 50 and g <= 135 and b <= 145


def _is_white(r: int, g: int, b: int) -> bool:
    return min(r, g, b) >= 222 and max(r, g, b) - min(r, g, b) <= 35


def _avatar_distance(fx: float, fy: float, aspect: float) -> float:
    dx = fx - AVATAR_CENTRE[0]
    dy = (fy - AVATAR_CENTRE[1]) * aspect
    return math.hypot(dx, dy)


def _excluded(x: int, y: int, width: int, height: int) -> bool:
    fx, fy = x / width, y / height
    if fy < MAP_TOP or fy > MAP_BOTTOM:
        return True
    if fy < STATUS_PILL[2] and STATUS_PILL[0] <= fx <= STATUS_PILL[1]:
        return True
    if .84 <= fx <= .97 and fy <= .145:
        return True  # independently verified compass, not a map object
    return _avatar_distance(fx, fy, height / width) <= AVATAR_RADIUS


def _components(mask, width: int, height: int):
    """Yield 8-connected components of an eroded mask as bounding boxes.

    A 3x3 erosion cuts the thin bridge where an anchor touches the red cap
    of its own mushroom; each box is grown back by one pixel.
    """
    core = mask.filter(ImageFilter.MinFilter(3)).load()
    seen = bytearray(width * height)
    for seed_y in range(height):
        for seed_x in range(width):
            if not core[seed_x, seed_y] or seen[seed_y * width + seed_x]:
                continue
            seen[seed_y * width + seed_x] = 1
            queue = deque([(seed_x, seed_y)])
            left = right = seed_x
            top = bottom = seed_y
            while queue:
                x, y = queue.popleft()
                left, right = min(left, x), max(right, x)
                top, bottom = min(top, y), max(bottom, y)
                for yy in range(max(0, y - 1), min(height, y + 2)):
                    for xx in range(max(0, x - 1), min(width, x + 2)):
                        index = yy * width + xx
                        if core[xx, yy] and not seen[index]:
                            seen[index] = 1
                            queue.append((xx, yy))
            yield (max(0, left - 1), max(0, top - 1),
                   min(width, right + 2), min(height, bottom + 2))


def _pale_rim(full, image_size, scale: float, cx: float, cy: float, radius: float) -> int:
    """Count directions with a pale pixel just outside the disc.

    The rim is about one sample pixel after BOX downsampling, so it is read
    from the full-resolution frame instead.
    """
    width, height = image_size
    fcx, fcy, fr = (cx + .5) * scale, (cy + .5) * scale, radius * scale
    found = 0
    for k in range(RIM_DIRECTIONS):
        angle = 2 * math.pi * k / RIM_DIRECTIONS
        ca, sa = math.cos(angle), math.sin(angle)
        for step in range(-2, 7):
            rr = fr + step * scale / 6
            px, py = int(fcx + rr * ca), int(fcy + rr * sa)
            if 0 <= px < width and 0 <= py < height:
                r, g, b = full[px, py]
                if min(r, g, b) >= 200 and max(r, g, b) - min(r, g, b) <= 50:
                    found += 1
                    break
    return found


def _allowed_area(width: int, height: int) -> Image.Image:
    """255 where a map anchor may be; the same geometry as ``_excluded``."""
    allowed = Image.new("L", (width, height), 0)
    pixels = allowed.load()
    for y in range(height):
        for x in range(width):
            if not _excluded(x, y, width, height):
                pixels[x, y] = 255
    return allowed


_ALLOWED_CACHE: dict[tuple[int, int], Image.Image] = {}


def _masks(sample: Image.Image) -> tuple[Image.Image, Image.Image]:
    """Red-anchor and timer-disc masks with whole-image channel operations."""
    width, height = sample.size
    allowed = _ALLOWED_CACHE.get((width, height))
    if allowed is None:
        allowed = _ALLOWED_CACHE.setdefault((width, height), _allowed_area(width, height))
    r, g, b = sample.split()
    def at_least(channel, value):
        return channel.point(lambda v: 255 if v >= value else 0)
    def at_most(channel, value):
        return channel.point(lambda v: 255 if v <= value else 0)
    red = ImageChops.multiply(at_least(r, 170), at_least(ImageChops.subtract(r, g), 65))
    red = ImageChops.multiply(red, at_least(ImageChops.subtract(r, b), 50))
    red = ImageChops.multiply(red, ImageChops.multiply(at_most(g, 135), at_most(b, 145)))
    low = ImageChops.darker(ImageChops.darker(r, g), b)
    high = ImageChops.lighter(ImageChops.lighter(r, g), b)
    white = ImageChops.multiply(at_least(low, 222), at_most(ImageChops.subtract(high, low), 35))
    red = ImageChops.multiply(red, allowed)
    timer = ImageChops.multiply(ImageChops.lighter(red, white), allowed)
    return red, timer


def marked_object_clues(image: Image.Image, diagnostics: dict | None = None) -> list[dict]:
    rgb = image.convert("RGB")
    width = SAMPLE_WIDTH
    height = round(rgb.height * width / rgb.width)
    sample = rgb.resize((width, height), Image.Resampling.BOX)
    pixels = sample.load()
    full = rgb.load()
    scale = rgb.width / width
    aspect = height / width
    diagnostics = diagnostics if diagnostics is not None else {}
    diagnostics.update(method=METHOD, rejections={}, markers=[], battle_timers=0)

    def reject(reason: str) -> None:
        diagnostics["rejections"][reason] = diagnostics["rejections"].get(reason, 0) + 1

    red_mask, timer_mask = _masks(sample)
    red_px, timer_px = red_mask.load(), timer_mask.load()

    # [top, left, right, bottom, cx, cy, w, h, clipped, anchor]
    markers: list[list] = []
    for left, top, right, bottom in _components(red_mask, width, height):
        mw, mh = right - left, bottom - top
        area = sum(1 for yy in range(top, bottom) for xx in range(left, right) if red_px[xx, yy])
        clipped = left == 0 or right == width
        ratio_ok = .65 <= mw / mh <= 1.45 or (clipped and .35 <= mw / mh <= 1.45)
        if not (.012 <= mw / width <= .065 and mh / width <= .065 and ratio_ok
                and area / (mw * mh) >= .58):
            reject("marker_shape")
            continue
        cx, cy = (left + right - 1) / 2, (top + bottom - 1) / 2
        rim = _pale_rim(full, rgb.size, scale, cx, cy, (mw + mh) / 4)
        if rim < RIM_DIRECTIONS * (.30 if clipped else .45):
            reject("marker_rim")
            continue
        markers.append([top, left, right, bottom, cx, cy, mw, mh, clipped, "red_dot"])

    # A running challenge replaces the red dot by a white timer disc whose
    # red sector may be tiny.  A red dot found inside such a disc takes the
    # disc's geometry; a new disc needs the participant pill to its right.
    for left, top, right, bottom in _components(timer_mask, width, height):
        mw, mh = right - left, bottom - top
        if not (.02 <= mw / width <= .065 and .75 <= mw / mh <= 1.33):
            continue
        area = reds = 0
        for yy in range(top, bottom):
            for xx in range(left, right):
                if timer_px[xx, yy]:
                    area += 1
                    reds += _is_red(*pixels[xx, yy])
        whites = area - reds
        if area / (mw * mh) < .62 or whites < .25 * area or reds < max(3, .04 * area):
            continue
        cx, cy = (left + right - 1) / 2, (top + bottom - 1) / 2
        inner = [m for m in markers if left <= m[4] <= right and top <= m[5] <= bottom and m[6] < mw]
        if inner:
            for marker in inner:
                marker[:8] = [top, left, right, bottom, cx, cy, mw, mh]
                marker[9] = "battle_timer"
            diagnostics["battle_timers"] += 1
            continue
        if _avatar_distance(cx / width, cy / height, aspect) <= AVATAR_ARROW_RADIUS:
            continue
        if any(abs(cx - m[4]) <= mw and abs(cy - m[5]) <= mh for m in markers):
            continue
        pill = [pixels[xx, yy] for yy in range(top + mh // 4, bottom - mh // 4)
                for xx in range(right + 1, min(width, right + 1 + mw))]
        teal = sum(1 for r, g, b in pill if b - r >= 25 and g - b >= 8 and r <= 110)
        if not pill or teal < .35 * len(pill):
            reject("battle_timer_without_pill")
            continue
        markers.append([top, left, right, bottom, cx, cy, mw, mh, left == 0 or right == width, "battle_timer"])
        diagnostics["battle_timers"] += 1

    markers.sort()
    clues: list[dict] = []
    bodies: list[tuple[tuple[int, int, int, int], tuple[int, int, int, int]]] = []
    for top, left, right, bottom, cx, cy, mw, mh, clipped, anchor in markers:
        if len(diagnostics["markers"]) < 24:
            diagnostics["markers"].append({"x": cx / width, "y": cy / height, "anchor": anchor})
        x0, x1 = max(0, round(cx - mw * 2.0)), min(width, round(cx + mw * 2.0))
        y0, y1 = bottom + 1, min(round(height * .94), bottom + round(mh * 3.5))
        if y1 <= y0:
            reject("object_outside_map")
            continue
        ring = [pixels[xx, yy] for yy in (max(0, top - mh), min(height - 1, y1)) for xx in range(x0, x1)]
        background = tuple(sorted(p[c] for p in ring)[len(ring) // 2] for c in range(3))
        support = []
        for yy in range(y0, y1):
            for xx in range(x0, x1):
                if (.38 <= xx / width <= .63 and .89 <= yy / height <= .95
                        or xx / width <= .16 and yy / height >= .88):
                    continue  # bottom navigation chrome cannot be an object
                r, g, b = pixels[xx, yy]
                hue, sat, val = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
                # Warm caps/stems, bright neutral/crystal and blue pixels may
                # support an object; purple roads and green seedlings do not.
                warm = r >= 120 and g >= 85 and r - b >= 35
                neutral = min(r, g, b) >= 170 and max(r, g, b) - min(r, g, b) <= 55
                blue = .52 <= hue <= .69 and val >= .45 and sat >= .3
                if (warm or neutral or blue) and max(
                        abs(v - bg) for v, bg in zip((r, g, b), background)) >= 35:
                    support.append((xx, yy))
        if len(support) < max(16, mw * mh * .40):
            reject("object_support")
            continue
        ol, orr = min(p[0] for p in support), max(p[0] for p in support) + 1
        ot, ob = min(p[1] for p in support), max(p[1] for p in support) + 1
        if orr - ol < mw * 1.2 or ob - ot < mh * .65:
            reject("object_extent")
            continue
        if len(support) / ((orr - ol) * (ob - ot)) < .16:
            reject("object_fill")
            continue
        # A red cap of an accepted mushroom can look like a second anchor; it
        # yields a window mostly inside that mushroom's.  Adjacent mushrooms
        # keep their own body, so only a mostly-contained window is dropped.
        obj = (ol, ot, orr, ob)
        duplicate = False
        for body, other in bodies:
            ix = max(0, min(obj[2], other[2]) - max(obj[0], other[0]))
            iy = max(0, min(obj[3], other[3]) - max(obj[1], other[1]))
            if (body[0] <= cx <= body[2] and body[1] <= cy <= body[3]
                    and ix * iy >= .6 * (obj[2] - obj[0]) * (obj[3] - obj[1])):
                duplicate = True
                break
        if duplicate:
            reject("marker_on_accepted_object")
            continue
        bodies.append(((ol - 1, max(ot, bottom + 1), orr + 1, ob), obj))
        # Bounding boxes may include surrounding pixels; they are review
        # windows, not safe tap coordinates. Edge truncation stays explicit.
        clues.append({
            "bbox": {"x": ol / width, "y": ot / height,
                     "width": (orr - ol) / width, "height": (ob - ot) / height},
            "marker_bbox": {"x": left / width, "y": top / height,
                            "width": mw / width, "height": mh / height},
            "anchor": anchor,
            "method": METHOD,
            "review_only": True, "tap_allowed": False, "size_verified": False,
            "edge_clipped": clipped or x0 == 0 or x1 == width or ob >= round(height * .94),
        })
        if len(clues) >= MAX_CLUES:
            break
    return clues
