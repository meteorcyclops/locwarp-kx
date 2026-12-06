"""Classify an anchored map object as an element mushroom or a regular one.

Element mushrooms differ from regular ones by their effect overlay (flames,
lightning glow, water bubbles, crystal shards, teal mist), not by cap colour:
a regular red, yellow or blue mushroom shares the element's base colour.  The
window below the anchor is therefore described by a hue x saturation
histogram of foreground pixels, sized by the anchor so it is zoom invariant,
and compared with hand-labelled prototypes by k-nearest neighbours.

Prototypes are features only (no images) built by
``scripts/build_mushroom_marker_prototypes.py`` from reviewed screenshots.
Like every detector here, the result is a review/inspection clue, never
size or target proof.
"""
from __future__ import annotations

import colorsys
import json
import math
from pathlib import Path
from typing import Any

from PIL import Image

FEATURE_VERSION = "marker-window-hs-hist-glow-v2"
LABELS = ("regular", "fire", "crystal", "water", "poison", "electric")
HUE_BINS = 12
GRID = 40
WINDOW_HALF_WIDTH = 2.3   # anchor diameters either side of the anchor centre
WINDOW_TOP = .15          # anchor diameters below the anchor
WINDOW_BOTTOM = 3.6
FOREGROUND_DELTA = 28
AVATAR_CENTRE = (.5, .5)
AVATAR_RADIUS = .05       # the player's avatar is masked, never evidence
K = 3
# Distance-weighted share of the k votes.  Location-held-out on the reviewed
# set: 0.6 -> 42/43 elements, 3 false; 0.7 -> 42/43, 1 false.  Radar run
# 7026f471 flagged a blue mushroom on flowers as poison at 0.65.
MIN_ELEMENT_SCORE = .7
# Electric's lightning glow: bright, pale-yellow cells of the 40x40 window.
# Scattered yellow flowers average out with the grass at that size; a glow
# does not.  Ground truth: electric median 0.28 (min 0.20), regular 0.03
# (p90 0.08).  Radar run 93c7fc8f missed an electric on a yellow flower bed
# without it; location-held-out 55/57 -> 56/57 with no new error.
GLOW_MIN_VALUE = .9
GLOW_SATURATION = (.2, .75)
GLOW_HUE = (40 / 360, 75 / 360)
FEATURE_LENGTH = HUE_BINS * 3 + 3

_DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "mushroom_icons" / "marker_prototypes.json"


def _load_prototypes() -> list[tuple[str, tuple[float, ...]]]:
    try:
        payload = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict) or payload.get("feature_version") != FEATURE_VERSION:
        return []
    rows = []
    for item in payload.get("prototypes", []):
        if (isinstance(item, list) and len(item) == 2 and item[0] in LABELS
                and isinstance(item[1], list) and len(item[1]) == FEATURE_LENGTH):
            rows.append((item[0], tuple(float(v) for v in item[1])))
    return rows


_PROTOTYPES = _load_prototypes()


def model_available() -> bool:
    return bool(_PROTOTYPES)


def window_box(marker_bbox: dict[str, float], size: tuple[int, int]) -> tuple[int, int, int, int]:
    width, height = size
    diameter = (marker_bbox["width"] + marker_bbox["height"] * height / width) / 2
    centre_x = marker_bbox["x"] + marker_bbox["width"] / 2
    marker_bottom = marker_bbox["y"] + marker_bbox["height"]
    return (
        int((centre_x - WINDOW_HALF_WIDTH * diameter) * width),
        int((marker_bottom + WINDOW_TOP * diameter * width / height) * height),
        int((centre_x + WINDOW_HALF_WIDTH * diameter) * width),
        int((marker_bottom + WINDOW_BOTTOM * diameter * width / height) * height),
    )


def window_features(image: Image.Image, marker_bbox: dict[str, float]) -> list[float]:
    """Foreground hue x saturation histogram of the window below an anchor."""

    width, height = image.size
    x0, y0, x1, y1 = window_box(marker_bbox, (width, height))
    crop = image.crop((x0, y0, x1, y1)).convert("RGB").resize((GRID, GRID), Image.Resampling.BOX)
    data = crop.load()
    step_x, step_y = (x1 - x0) / GRID, (y1 - y0) / GRID
    border = ([data[x, y] for x in range(GRID) for y in (0, GRID - 1)]
              + [data[x, y] for y in range(GRID) for x in (0, GRID - 1)])
    background = tuple(sorted(p[c] for p in border)[len(border) // 2] for c in range(3))
    histogram = [0.0] * (HUE_BINS * 3)
    counted = foreground = pale = 0
    for y in range(GRID):
        for x in range(GRID):
            fx = (x0 + (x + .5) * step_x) / width
            fy = (y0 + (y + .5) * step_y) / height
            if not (0 <= fx <= 1 and 0 <= fy <= 1):
                continue
            if math.hypot(fx - AVATAR_CENTRE[0], (fy - AVATAR_CENTRE[1]) * height / width) <= AVATAR_RADIUS:
                continue
            counted += 1
            r, g, b = data[x, y]
            if max(abs(r - background[0]), abs(g - background[1]), abs(b - background[2])) < FOREGROUND_DELTA:
                continue
            foreground += 1
            hue, saturation, value = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
            band = 0 if saturation < .25 else (1 if saturation < .6 else 2)
            histogram[int(hue * HUE_BINS) % HUE_BINS * 3 + band] += 1
            if saturation < .18 and value > .82:
                pale += 1
    counted = max(counted, 1)
    glow = 0
    for y in range(GRID):
        for x in range(GRID):
            r, g, b = data[x, y]
            hue, saturation, value = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
            if (value >= GLOW_MIN_VALUE and GLOW_SATURATION[0] <= saturation <= GLOW_SATURATION[1]
                    and GLOW_HUE[0] <= hue <= GLOW_HUE[1]):
                glow += 1
    return [v / counted for v in histogram] + [foreground / counted, pale / counted, glow / (GRID * GRID)]


def _distance(first: tuple[float, ...] | list[float], second: tuple[float, ...]) -> float:
    return sum((a - b) ** 2 / (a + b + 1e-6) for a, b in zip(first, second))


def classify_marked_object(image: Image.Image, clue: dict[str, Any]) -> dict[str, Any] | None:
    """Return ``{label, score, votes, nearest_distance}`` or None.

    ``score`` is the distance-weighted share of the k nearest prototypes that
    agree with ``label``.  An element label below MIN_ELEMENT_SCORE is
    reported as ``regular``: the default for an anchored object is "not a
    target", never a guessed element.
    """

    marker = clue.get("marker_bbox") if isinstance(clue, dict) else None
    if not _PROTOTYPES or not isinstance(marker, dict):
        return None
    features = window_features(image, marker)
    nearest = sorted((_distance(features, proto), label) for label, proto in _PROTOTYPES)[:K]
    weights: dict[str, float] = {}
    for distance, label in nearest:
        weights[label] = weights.get(label, 0.0) + 1.0 / (distance + 1e-3)
    total = sum(weights.values())
    label, weight = max(weights.items(), key=lambda pair: pair[1])
    score = weight / total
    if label != "regular" and score < MIN_ELEMENT_SCORE:
        label, score = "regular", weights.get("regular", 0.0) / total
    return {
        "label": label,
        "score": float(round(score, 6)),
        "votes": sum(1 for _distance_value, item in nearest if item == label),
        "nearest_distance": float(round(nearest[0][0], 6)),
        "feature_version": FEATURE_VERSION,
    }


__all__ = ["FEATURE_VERSION", "LABELS", "classify_marked_object", "model_available", "window_box", "window_features"]
