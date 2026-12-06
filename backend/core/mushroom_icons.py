"""Conservative, CPU-only candidate detection for five map mushroom icons.

The detector is intentionally a *candidate* detector, not a game-state
classifier.  It consumes image bytes, searches bounded map-body windows, and
compares compact colour/shape descriptors with the five labelled reference
profiles.  It never reports a mushroom as large or found: the
``size_verified`` field is always ``False`` and callers must obtain any such
evidence from a separate, human-reviewed flow.

The profiles are derived from the five supplied screenshots.  They are small
feature vectors rather than screenshots, so this module does not retain or
expose raw user frames.  No phone, GPS, subprocess, network, or path-based
image API is used by :func:`detect_element_icons`.
"""

from __future__ import annotations

import io
import json
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter, ImageOps


REFERENCE_MODEL_VERSION = "mushroom-icons-reference-v2"
MODEL_VERSION = "mushroom-marker-knn-v1"
# The reference-window pipeline below still runs, but since the marker model
# its accepted windows are review-only diagnostics (``legacy_candidates``).
LEGACY_MODEL_VERSION = "mushroom-icons-reference-v4-multiscale"
MARKER_TEMPLATE_ID = "marker-knn-v1"
REFERENCE_ONLY = True
# Keep this scope explicit and closed.  The four original descriptors remain
# byte-for-byte unchanged; electric uses a separate yellow-channel descriptor.
MAIN_TYPES = ("fire", "crystal", "water", "poison")
ENABLED_TYPES = MAIN_TYPES + ("electric",)

# Telemetry is deliberately bounded because a single frame can produce many
# search windows.  The detector's candidate output remains capped separately
# by the existing NMS limit below.
MAX_DIAGNOSTIC_PROPOSAL_DETAILS = 12

# The supplied references are 869 x 1884 and put the labelled central icon in
# this box.  Values returned to callers are normalized top-left boxes.
REFERENCE_WIDTH = 869
REFERENCE_HEIGHT = 1884
REFERENCE_BBOX_PX = (350, 842, 511, 958)
REFERENCE_BBOX = {
    "x": REFERENCE_BBOX_PX[0] / REFERENCE_WIDTH,
    "y": REFERENCE_BBOX_PX[1] / REFERENCE_HEIGHT,
    "width": (REFERENCE_BBOX_PX[2] - REFERENCE_BBOX_PX[0]) / REFERENCE_WIDTH,
    "height": (REFERENCE_BBOX_PX[3] - REFERENCE_BBOX_PX[1]) / REFERENCE_HEIGHT,
}

# The newly labelled electric reference has a different map location.  The
# crop contains only the large yellow electric icon; the nearby ordinary
# yellow mushroom is intentionally outside this box.
ELECTRIC_REFERENCE_BBOX_PX = (145, 654, 306, 770)
ELECTRIC_REFERENCE_BBOX = {
    "x": ELECTRIC_REFERENCE_BBOX_PX[0] / REFERENCE_WIDTH,
    "y": ELECTRIC_REFERENCE_BBOX_PX[1] / REFERENCE_HEIGHT,
    "width": (ELECTRIC_REFERENCE_BBOX_PX[2] - ELECTRIC_REFERENCE_BBOX_PX[0]) / REFERENCE_WIDTH,
    "height": (ELECTRIC_REFERENCE_BBOX_PX[3] - ELECTRIC_REFERENCE_BBOX_PX[1]) / REFERENCE_HEIGHT,
}

# The feature patch is deliberately small.  It is large enough to preserve
# the cap/stem colour arrangement but cheap to evaluate on a phone screenshot
# in pure Python.  The lowest part of the supplied box contains the shared
# avatar/triangle/participant UI and is masked by _pixel_signature.
PATCH_WIDTH = 24
PATCH_HEIGHT = 18
PATCH_VISIBLE_FRACTION = 0.84

# Reject dimensions that cannot be the supplied portrait map.  These are
# aspect/scale guards, not a claim that every device must have this exact
# native resolution.
MIN_IMAGE_WIDTH = 240
MIN_IMAGE_HEIGHT = 500
MIN_ASPECT = 0.39
MAX_ASPECT = 0.54
MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000

# A low foreground ratio is a blank map/UI frame, not a useful icon candidate.
# The higher bound also keeps ordinary nearby icons from being promoted when a
# full reference-sized search window is used.
MIN_FOREGROUND_FRACTION = 0.30
MIN_SCORE = 0.47
MIN_SCORE_MARGIN = 0.025

# Electric proposals use only saturated yellow connected components.  These
# bounds are an icon-size gate for the supplied large-electric references;
# they do not relax any original four-type threshold.
ELECTRIC_MIN_COMPONENT_PIXELS = 300
ELECTRIC_MIN_COMPONENT_HEIGHT = 22
ELECTRIC_MIN_FOREGROUND_FRACTION = 0.30
ELECTRIC_MAX_FOREGROUND_FRACTION = 0.52
ELECTRIC_MIN_SCORE = 0.47
ELECTRIC_MIN_SCORE_MARGIN = 0.025

# A few approved reference frames have a large player/road overlay touching
# the labelled icon.  The localized component pass must reject that merged
# region, but the bounded legacy windows can still contain the complete icon.
# Only a high-margin, high-score window may use this fallback; ordinary map
# texture remains below this gate and is retained as review-only evidence.
PROFILE_FALLBACK_MIN_SCORE = 0.80
PROFILE_FALLBACK_MAX_WINDOWS = 180
# A thin-road component just above the primary score floor can still be an
# ambiguous scale hypothesis (notably a half-size reference). Retry the
# bounded profile windows only for that weak segmentation case, then let NMS
# keep the strongest hypothesis.
PROFILE_RETRY_MAX_SCORE = 0.82

# A rejected component can still be useful for the human confirmation flow.
# These bounds are deliberately looser than the primary-object gate, but the
# review path never feeds search windows or candidate indexes.  Keeping this
# separate is important on seasonal maps: a small visible object should be
# locatable without being assigned an element or a size from pixels alone.
REVIEW_MIN_COMPONENT_WIDTH = REFERENCE_BBOX["width"] * 0.40
REVIEW_MIN_COMPONENT_HEIGHT = REFERENCE_BBOX["height"] * 0.18
REVIEW_MAX_COMPONENT_WIDTH = REFERENCE_BBOX["width"] * 1.25
REVIEW_MAX_COMPONENT_HEIGHT = REFERENCE_BBOX["height"] * 1.40
REVIEW_MIN_COMPONENT_FILL = 0.45
REVIEW_MIN_CONTRAST_FRACTION = 0.16
# Purple-road pixels are common textured background, not an object clue.  The
# values are Pillow HSV (0..255) and cover the seasonal road hue used by the
# map fixtures while leaving warm/blue mushroom pixels reviewable.
PURPLE_ROAD_HUE_MIN = 175
PURPLE_ROAD_HUE_MAX = 235

# Connected-component search is performed on a small thumbnail.  It provides
# likely centres without paying for a dense full-resolution sliding window.
SEARCH_SAMPLE_WIDTH = 220
SEARCH_SAMPLE_HEIGHT = 480
MAX_COMPONENTS = 96
MAX_WINDOWS = 180
NMS_IOU_THRESHOLD = 0.36

# The supplied phone UI puts the player avatar/triangle and participant badge
# over the reference centre.  This small exclusion is only for windows whose
# top begins below the labelled icon; the icon's own top window remains
# eligible.  It prevents shared UI pixels from becoming a second candidate.
CENTRE_UI_X0 = 0.43
CENTRE_UI_X1 = 0.57
CENTRE_UI_Y0 = 0.47

_RESAMPLE = getattr(Image, "Resampling", Image).BILINEAR
_DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "mushroom_icons" / "profiles.json"


def _empty_result(
    *,
    screen_state: str = "unknown",
    outcome: str = "unknown",
    reason: str,
    elapsed_ms: float = 0.0,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = {
        "screen_state": screen_state,
        "outcome": outcome,
        "reason": reason,
        "candidates": [],
        "elapsed_ms": float(max(0.0, elapsed_ms)),
        "model_version": MODEL_VERSION,
        "reference_only": REFERENCE_ONLY,
    }
    result["diagnostics"] = diagnostics if diagnostics is not None else _new_diagnostics()
    return result


def _new_channel_diagnostics(icon_types: tuple[str, ...]) -> dict[str, Any]:
    """Return bounded counters for one detector channel."""

    return {
        "enabled_types": list(icon_types),
        "profiles_available": False,
        "raw_component_count": 0,
        "component_count": 0,
        "proposal_count": 0,
        "scored_proposal_count": 0,
        "accepted_proposal_count": 0,
        "candidate_count": 0,
        "best_type_counts": {icon_type: 0 for icon_type in icon_types},
        "accepted_type_counts": {icon_type: 0 for icon_type in icon_types},
        "filter_rejections": {
            "component_below_large_minimum": 0,
            "shared_center_overlay": 0,
            "foreground_below_minimum": 0,
            "foreground_above_maximum": 0,
            "score_below_minimum": 0,
            "score_margin_below_minimum": 0,
            "nms_overlap": 0,
            "candidate_limit": 0,
            "thin_road_separated_on_purple_terrain": 0,
        },
        "proposal_details": [],
    }


def _new_diagnostics() -> dict[str, Any]:
    """Return a compact, JSON-safe detector telemetry envelope.

    The enabled list is intentionally independent of the loaded profile asset:
    it describes the detector's fixed public scope.  ``available_types`` and
    ``profiles_loaded`` make a missing/corrupt asset distinguishable from a
    frame that simply produced no scored proposal.
    """

    available_profile_types = {
        profile["type"]
        for profile in globals().get("_PROFILES", [])
        if isinstance(profile, dict) and profile.get("type") in ENABLED_TYPES
    }
    available_types = [icon_type for icon_type in ENABLED_TYPES if icon_type in available_profile_types]
    electric_channel = _new_channel_diagnostics(("electric",))
    electric_channel["profiles_available"] = "electric" in available_types
    return {
        "enabled_types": list(ENABLED_TYPES),
        "available_types": available_types,
        "profiles_loaded": bool(available_types),
        "model_version": MODEL_VERSION,
        "reference_only": REFERENCE_ONLY,
        "profiles_available": bool(available_types),
        "raw_component_count": 0,
        "component_count": 0,
        "proposal_count": 0,
        "scored_proposal_count": 0,
        "accepted_proposal_count": 0,
        "candidate_count": 0,
        "best_type_counts": {icon_type: 0 for icon_type in ENABLED_TYPES},
        "accepted_type_counts": {icon_type: 0 for icon_type in ENABLED_TYPES},
        "filter_rejections": {
            "component_below_large_minimum": 0,
            "shared_center_overlay": 0,
            "foreground_below_minimum": 0,
            "foreground_above_maximum": 0,
            "score_below_minimum": 0,
            "score_margin_below_minimum": 0,
            "nms_overlap": 0,
            "candidate_limit": 0,
        },
        "gates": {
            "map_frame": "not_evaluated",
            "reference_profiles": "not_evaluated",
        },
        "proposal_details": [],
        "channels": {
            "electric": electric_channel,
        },
    }


def _record_rejection(diagnostics: dict[str, Any], reason: str) -> None:
    """Increment one bounded filter-rejection counter."""

    rejections = diagnostics["filter_rejections"]
    rejections[reason] = int(rejections.get(reason, 0)) + 1


def _bbox_for_box(box: tuple[float, float, float, float]) -> dict[str, float]:
    """Return the same normalized/rounded bbox representation as candidates."""

    return {
        "x": float(round(box[0], 7)),
        "y": float(round(box[1], 7)),
        "width": float(round(box[2], 7)),
        "height": float(round(box[3], 7)),
    }


def _add_proposal_detail(diagnostics: dict[str, Any], detail: dict[str, Any]) -> bool:
    """Append at most the configured number of proposal details.

    The boolean lets the NMS bookkeeping retain references only for details
    that are actually present in the bounded JSON payload.
    """

    details = diagnostics["proposal_details"]
    if len(details) < MAX_DIAGNOSTIC_PROPOSAL_DETAILS:
        details.append(detail)
        return True
    return False


def _load_profiles() -> list[dict[str, Any]]:
    """Load compact profiles without ever touching a source screenshot.

    A missing/corrupt profile asset fails closed.  The optional profile
    builder can recreate the JSON from the labelled reference images during
    development; production detection itself only reads this compact asset.
    """

    try:
        payload = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(payload, dict) or payload.get("model_version") != REFERENCE_MODEL_VERSION:
        return []
    profiles = payload.get("profiles")
    if not isinstance(profiles, list):
        return []
    result: list[dict[str, Any]] = []
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        icon_type = profile.get("type")
        template_id = profile.get("template_id")
        patch = profile.get("patch")
        summary = profile.get("summary")
        if icon_type not in ENABLED_TYPES:
            continue
        if not isinstance(template_id, str) or not template_id:
            continue
        if not isinstance(patch, list) or len(patch) != PATCH_WIDTH * PATCH_HEIGHT * 4:
            continue
        if not isinstance(summary, dict):
            continue
        try:
            patch_values = tuple(int(value) for value in patch)
            summary_values = {
                str(key): float(value) for key, value in summary.items()
            }
        except (TypeError, ValueError, OverflowError):
            continue
        if any(value < 0 or value > 255 for value in patch_values):
            continue
        result.append(
            {
                "type": icon_type,
                "template_id": template_id,
                "patch": patch_values,
                "summary": summary_values,
            }
        )
    # A partial asset is not useful: avoid producing a misleading result if a
    # frozen build accidentally omitted one profile.
    return result if {p["type"] for p in result} == set(ENABLED_TYPES) else []


_PROFILES = _load_profiles()


def _pixel_signature(hue: int, saturation: int, value: int, relative_y: float) -> tuple[int, int, int, int]:
    """Return ``(active, hue, saturation, value)`` for a patch pixel.

    Pillow HSV uses 0..255 for each channel.  Green map tiles, pale road
    paint, and white avatar/UI overlays are deliberately excluded.  The
    warm/cool chroma left behind is the useful reference signal.
    """

    if relative_y >= PATCH_VISIBLE_FRACTION:
        return (0, 0, 0, 0)
    if value < 45 or saturation < 38:
        return (0, 0, 0, 0)
    # Typical map vegetation.  The lower boundary leaves the teal/blue poison
    # shades available while suppressing the large green map background.
    if 45 <= hue <= 104 and saturation >= 45:
        return (0, 0, 0, 0)
    # Beige/cream roads can have a warm hue, but lower saturation than the red
    # and orange icon.  Keep only strongly chromatic warm pixels.
    if 22 <= hue <= 52 and saturation < 155:
        return (0, 0, 0, 0)
    if hue < 35 or hue >= 236 or 100 <= hue < 236:
        return (1, int(hue), int(saturation), int(value))
    return (0, 0, 0, 0)


def _patch_for_box(
    image: Image.Image,
    box: tuple[float, float, float, float],
    object_evidence: dict[str, Any] | None = None,
) -> tuple[tuple[int, ...], dict[str, float]]:
    """Extract a compact HSV patch from a normalized top-left box.

    ``box`` is ``(x, y, width, height)`` in normalized image coordinates.
    Runtime search boxes can therefore move over the map while resized
    screenshots continue to use the same geometry.  The output descriptor is
    independent of absolute screenshot dimensions.
    """

    width, height = image.size
    left, top, box_width, box_height = box
    crop = image.crop(
        (
            round(left * width),
            round(top * height),
            round((left + box_width) * width),
            round((top + box_height) * height),
        )
    ).resize((PATCH_WIDTH, PATCH_HEIGHT), _RESAMPLE)
    hsv = crop.convert("HSV")
    patch: list[int] = []
    active_count = 0
    warm_count = 0
    teal_count = 0
    blue_count = 0
    violet_count = 0
    pale_count = 0
    hue_bins = [0] * 16
    for y in range(PATCH_HEIGHT):
        for x in range(PATCH_WIDTH):
            hue, saturation, value = hsv.getpixel((x, y))
            active, hue, saturation, value = _pixel_signature(
                hue, saturation, value, y / PATCH_HEIGHT
            )
            if active and object_evidence is not None:
                bh = object_evidence["background_hue"]
                bs = object_evidence["background_saturation"]
                bv = object_evidence["background_value"]
                if (_global_active(bh, bs, bv)
                        and min(abs(hue - bh), 256 - abs(hue - bh)) <= 12
                        and abs(saturation - bs) <= 40 and abs(value - bv) <= 30):
                    active, hue, saturation, value = 0, 0, 0, 0
            patch.extend((active, hue, saturation, value))
            if not active:
                continue
            active_count += 1
            hue_bins[min(15, hue * 16 // 256)] += 1
            if hue < 35 or hue >= 236:
                warm_count += 1
            elif 100 <= hue < 130:
                teal_count += 1
            elif 130 <= hue < 180:
                blue_count += 1
            else:
                violet_count += 1
            if value >= 170 and saturation < 130:
                pale_count += 1
    total = PATCH_WIDTH * PATCH_HEIGHT
    divisor = float(active_count or 1)
    summary = {
        "foreground_fraction": active_count / total,
        "warm_fraction": warm_count / total,
        "teal_fraction": teal_count / total,
        "blue_fraction": blue_count / total,
        "violet_fraction": violet_count / total,
        "pale_fraction": pale_count / total,
    }
    for index, count in enumerate(hue_bins):
        summary[f"hue_{index:02d}"] = count / divisor
    return tuple(patch), summary


def _patch_for_image(image: Image.Image) -> tuple[int, int, int, int, tuple[int, ...], dict[str, float]]:
    """Extract the labelled reference patch (used by the profile builder)."""

    left, top, right, bottom = REFERENCE_BBOX_PX
    patch, summary = _patch_for_box(
        image,
        (
            left / REFERENCE_WIDTH,
            top / REFERENCE_HEIGHT,
            (right - left) / REFERENCE_WIDTH,
            (bottom - top) / REFERENCE_HEIGHT,
        ),
    )
    width, height = image.size
    return width, height, left, top, patch, summary


def _electric_pixel_signature(
    hue: int,
    saturation: int,
    value: int,
    relative_y: float,
) -> tuple[int, int, int, int]:
    """Return the yellow-channel signature used only by electric detection."""

    if relative_y >= PATCH_VISIBLE_FRACTION:
        return (0, 0, 0, 0)
    if value < 150 or saturation < 70:
        return (0, 0, 0, 0)
    # Pillow HSV hue is 0..255.  This narrower band follows the labelled
    # electric crop's H35..44 signal and avoids treating every yellow UI/map
    # pixel as an electric mushroom.
    if not 35 <= hue <= 44:
        return (0, 0, 0, 0)
    return (1, int(hue), int(saturation), int(value))


def _electric_patch_for_box(
    image: Image.Image,
    box: tuple[float, float, float, float],
) -> tuple[tuple[int, ...], dict[str, float]]:
    """Extract a compact yellow-channel patch for one electric proposal."""

    width, height = image.size
    left, top, box_width, box_height = box
    crop = image.crop(
        (
            round(left * width),
            round(top * height),
            round((left + box_width) * width),
            round((top + box_height) * height),
        )
    ).resize((PATCH_WIDTH, PATCH_HEIGHT), _RESAMPLE)
    hsv = crop.convert("HSV")
    patch: list[int] = []
    active_count = 0
    top_yellow_count = 0
    lower_yellow_count = 0
    high_value_count = 0
    hue_bins = [0] * 16
    for y in range(PATCH_HEIGHT):
        for x in range(PATCH_WIDTH):
            hue, saturation, value = hsv.getpixel((x, y))
            active, hue, saturation, value = _electric_pixel_signature(
                hue,
                saturation,
                value,
                y / PATCH_HEIGHT,
            )
            patch.extend((active, hue, saturation, value))
            if not active:
                continue
            active_count += 1
            hue_bins[min(15, hue * 16 // 256)] += 1
            if y / PATCH_HEIGHT < 0.45:
                top_yellow_count += 1
            else:
                lower_yellow_count += 1
            if value >= 190:
                high_value_count += 1
    total = PATCH_WIDTH * PATCH_HEIGHT
    divisor = float(active_count or 1)
    summary = {
        "foreground_fraction": active_count / total,
        "warm_fraction": active_count / total,
        "teal_fraction": 0.0,
        "blue_fraction": 0.0,
        "violet_fraction": 0.0,
        "pale_fraction": high_value_count / total,
        "yellow_fraction": active_count / total,
        "yellow_top_fraction": top_yellow_count / total,
        "yellow_lower_fraction": lower_yellow_count / total,
    }
    for index, count in enumerate(hue_bins):
        summary[f"hue_{index:02d}"] = count / divisor
    return tuple(patch), summary


def _electric_patch_for_image(
    image: Image.Image,
) -> tuple[int, int, int, int, tuple[int, ...], dict[str, float]]:
    """Extract the labelled electric reference patch (builder helper)."""

    left, top, right, bottom = ELECTRIC_REFERENCE_BBOX_PX
    patch, summary = _electric_patch_for_box(
        image,
        (
            left / REFERENCE_WIDTH,
            top / REFERENCE_HEIGHT,
            (right - left) / REFERENCE_WIDTH,
            (bottom - top) / REFERENCE_HEIGHT,
        ),
    )
    width, height = image.size
    return width, height, left, top, patch, summary


def _summary_distance(actual: dict[str, float], expected: dict[str, float]) -> float:
    """Bounded descriptor distance used in the similarity score."""

    keys = (
        "foreground_fraction",
        "warm_fraction",
        "teal_fraction",
        "blue_fraction",
        "violet_fraction",
        "pale_fraction",
    )
    distance = sum(min(1.0, abs(actual.get(key, 0.0) - expected.get(key, 0.0)) * 2.5) for key in keys)
    distance /= len(keys)
    hue_distance = sum(
        min(1.0, abs(actual.get(f"hue_{index:02d}", 0.0) - expected.get(f"hue_{index:02d}", 0.0)) * 1.4)
        for index in range(16)
    ) / 16.0
    return min(1.0, distance * 0.68 + hue_distance * 0.32)


def _patch_distance(actual: tuple[int, ...], expected: tuple[int, ...]) -> float:
    """Return a bounded masked HSV distance between two compact patches."""

    if len(actual) != len(expected):
        return 1.0
    total = 0.0
    count = PATCH_WIDTH * PATCH_HEIGHT
    for offset in range(0, len(actual), 4):
        active_a = actual[offset]
        active_b = expected[offset]
        if active_a and active_b:
            hue_a, sat_a, value_a = actual[offset + 1 : offset + 4]
            hue_b, sat_b, value_b = expected[offset + 1 : offset + 4]
            hue_delta = min(abs(hue_a - hue_b), 256 - abs(hue_a - hue_b)) / 128.0
            total += 0.42 * hue_delta
            total += 0.30 * abs(sat_a - sat_b) / 255.0
            total += 0.28 * abs(value_a - value_b) / 255.0
        elif active_a or active_b:
            # A one-sided foreground pixel is a moderate, not catastrophic,
            # penalty because JPEG/resizing moves icon edges by a pixel.
            total += 0.52
    return min(1.0, total / count)


def _similarity(
    actual_patch: tuple[int, ...],
    actual_summary: dict[str, float],
    profile: dict[str, Any],
) -> float:
    patch_distance = _patch_distance(actual_patch, profile["patch"])
    summary_distance = _summary_distance(actual_summary, profile["summary"])
    # The compact patch carries cap/stem arrangement; the summary stabilizes
    # the result under modest rescaling or screenshot compression.
    score = 1.0 - (patch_distance * 0.64 + summary_distance * 0.36)
    return max(0.0, min(1.0, float(score)))


def _electric_similarity(
    actual_patch: tuple[int, ...],
    actual_summary: dict[str, float],
    profile: dict[str, Any],
) -> float:
    """Compare yellow-channel patches without changing the four-type rank."""

    patch_distance = _patch_distance(actual_patch, profile["patch"])
    summary_distance = _summary_distance(actual_summary, profile["summary"])
    extra_keys = (
        "yellow_fraction",
        "yellow_top_fraction",
        "yellow_lower_fraction",
    )
    extra_distance = sum(
        min(1.0, abs(actual_summary.get(key, 0.0) - profile["summary"].get(key, 0.0)) * 2.5)
        for key in extra_keys
    ) / len(extra_keys)
    score = 1.0 - (
        patch_distance * 0.56
        + summary_distance * 0.24
        + extra_distance * 0.20
    )
    return max(0.0, min(1.0, float(score)))


def _seasonal_road_network(structure: Image.Image) -> tuple[bool, float]:
    """Require a thin, connected spanning road, not scattered purple icons.

    Hue/saturation survive dimmer tiles better than absolute RGB cutoffs.
    This is a second, stricter shape path for seasonal roads; it does not
    replace compass, selected birdseye, map texture or overlay checks.
    """
    width, height = structure.size
    pixels = list(structure.convert("HSV").getdata())
    mask = bytearray(181 <= hue <= 239 and saturation >= 45 and value >= 85
                     for hue, saturation, value in pixels)
    road_mask = bytes(mask)
    fraction = sum(mask) / len(mask)
    if not .004 <= fraction <= .30:
        return False, fraction
    for seed in range(len(mask)):
        if not mask[seed]:
            continue
        mask[seed] = 0
        pending = [seed]
        area = 0
        x0 = x1 = seed % width
        y0 = y1 = seed // width
        while pending:
            point = pending.pop()
            x, y = point % width, point // width
            area += 1
            x0, x1 = min(x0, x), max(x1, x)
            y0, y1 = min(y0, y), max(y1, y)
            for yy in range(max(0, y - 1), min(height, y + 2)):
                for xx in range(max(0, x - 1), min(width, x + 2)):
                    index = yy * width + xx
                    if mask[index]:
                        mask[index] = 0
                        pending.append(index)
        span_x, span_y = x1 - x0 + 1, y1 - y0 + 1
        # Both axes must span multiple tiles. Filled cards/objects and
        # disconnected clusters cannot qualify by colour coverage alone.
        if (span_x >= width * .45 and span_y >= height * .45
                and area >= 60 and area / (span_x * span_y) <= .25):
            # A closed UI border has two arms everywhere, like an isolated
            # road loop. Require a junction with at least three distinct arms
            # on a perimeter wider than the sampled road. This intentionally
            # leaves a lone unbranched seasonal road unknown.
            radius = 8
            for cy in range(max(radius, y0), min(height - radius, y1 + 1)):
                for cx in range(max(radius, x0), min(width - radius, x1 + 1)):
                    if not road_mask[cy * width + cx]:
                        continue
                    perimeter = [road_mask[(cy - radius) * width + xx]
                                 for xx in range(cx - radius, cx + radius)]
                    perimeter += [road_mask[yy * width + cx + radius]
                                  for yy in range(cy - radius, cy + radius)]
                    perimeter += [road_mask[(cy + radius) * width + xx]
                                  for xx in range(cx + radius, cx - radius, -1)]
                    perimeter += [road_mask[yy * width + cx - radius]
                                  for yy in range(cy + radius, cy - radius, -1)]
                    arms = sum(value and not perimeter[index - 1]
                               for index, value in enumerate(perimeter))
                    if arms >= 3:
                        return True, fraction
    return False, fraction


def _map_state(image: Image.Image, diagnostics: dict | None = None) -> bool:
    """Require the map compass; a green challenge scene is not a map."""

    width, height = image.size
    def reject(reason: str) -> bool:
        if diagnostics is not None:
            diagnostics["rejection"] = reason
        return False
    if diagnostics is not None:
        diagnostics.update(width=width, height=height, rejection=None)
    if width < MIN_IMAGE_WIDTH or height < MIN_IMAGE_HEIGHT:
        return reject("image_too_small")
    aspect = width / height
    if not MIN_ASPECT <= aspect <= MAX_ASPECT:
        return reject("aspect_ratio")
    from core.mushroom_map_view import map_view_evidence
    view = map_view_evidence(image)["mode"]
    if view == "walking":
        return reject("walking_view")
    compass = image.crop((round(width * .84), round(height * .075),
                          round(width * .96), round(height * .135))).convert("RGB")
    pixels = list(compass.getdata())
    red_fraction = sum(r > 150 and g < 100 and b < 110 for r, g, b in pixels) / max(1, len(pixels))
    white_fraction = sum(min(r, g, b) > 175 for r, g, b in pixels) / max(1, len(pixels))
    if diagnostics is not None:
        diagnostics.update(compass_red_fraction=round(red_fraction, 6), compass_white_fraction=round(white_fraction, 6))
    if red_fraction < .005 or white_fraction < .01:
        return reject("compass_missing")
    lower = image.crop((round(width * .05), round(height * .56),
                        round(width * .95), round(height * .85))).convert("RGB").resize((40, 40))
    white_panel = sum(min(pixel) > 225 and max(pixel) - min(pixel) < 25 for pixel in lower.getdata()) / 1600
    if diagnostics is not None:
        diagnostics["white_panel_fraction"] = round(white_panel, 6)
    if white_panel > .45:
        return reject("white_detail_panel")
    # The game can show textured green grass plus the compass/avatar while
    # city tiles are still loading. Require visible road/map structure;
    # an empty rural view remains unknown, never a negative mushroom result.
    structure = image.crop((0, round(height * .14), width, round(height * .82))).convert("RGB").resize((120, 180))
    structure_pixels = list(structure.getdata())
    road_fraction = sum(r > 155 and g > 145 and b > 105 and abs(r - g) < 38
                        and g - b < 80 and b > r * .62 for r, g, b in structure_pixels) / (120 * 180)
    # The live purple-road theme is not a loading screen. Its alternative
    # path requires the explicit birdseye selector plus distributed road
    # pixels, not just a purple mushroom/flower or a solid tinted screen.
    purple_cells: set[tuple[int, int]] = set()
    purple_rows, purple_columns = [0] * 4, [0] * 4
    purple_count = 0
    for index, (r, g, b) in enumerate(structure_pixels):
        if r >= 115 and b >= 115 and r - g >= 22 and b - g >= 22 and abs(r - b) < 48:
            purple_count += 1
            column, row = (index % 120) // 30, (index // 120) // 45
            purple_cells.add((column, row))
            purple_rows[row] += 1
            purple_columns[column] += 1
    purple_fraction = purple_count / (120 * 180)
    purple_roads = (view == "birdseye" and .01 <= purple_fraction <= .30
                    and len(purple_cells) >= 6
                    and sum(count / 5400 >= .003 for count in purple_rows) >= 3
                    and sum(count / 5400 >= .003 for count in purple_columns) >= 3)
    # Preserve thin road colours: RGB averaging into teal terrain erases
    # their hue before classification at the coarser legacy resolution.
    seasonal_structure = image.crop((0, round(height * .14), width, round(height * .82))).convert("RGB").resize(
        (240, 360), getattr(getattr(Image, "Resampling", Image), "NEAREST"))
    seasonal_network, seasonal_fraction = _seasonal_road_network(seasonal_structure)
    purple_roads = purple_roads or (view == "birdseye" and seasonal_network)
    if diagnostics is not None:
        diagnostics.update(seasonal_road_network=seasonal_network,
                           seasonal_road_fraction=round(seasonal_fraction, 6))
        diagnostics.update(pale_road_fraction=round(road_fraction, 6),
                           purple_road_fraction=round(purple_fraction, 6),
                           purple_road_cells=len(purple_cells), map_view=view,
                           road_style="purple" if purple_roads else "pale" if road_fraction >= .01 else "unverified")
    if road_fraction < .01 and not purple_roads:
        return reject("road_network_missing")
    # A small middle-screen thumbnail prevents solid status/UI frames from
    # being treated as a map.  Do not inspect or retain the thumbnail.
    sample = image.crop((0, round(height * 0.15), width, round(height * 0.82))).resize((40, 60), _RESAMPLE)
    sample_rgb = sample.convert("RGB")
    green = 0
    colours: set[tuple[int, int, int]] = set()
    for y in range(60):
        for x in range(40):
            red, g, blue = sample_rgb.getpixel((x, y))
            colours.add((red // 32, g // 32, blue // 32))
            if g >= 65 and g > red * 1.06 and g >= blue * 0.92 and g - red >= 18:
                green += 1
    green_fraction = green / (40 * 60)
    if diagnostics is not None:
        diagnostics.update(green_fraction=round(green_fraction, 6), colour_bins=len(colours))
    return True if green_fraction >= 0.055 and len(colours) >= 10 else reject("map_texture_missing")


def _global_active(hue: int, saturation: int, value: int) -> bool:
    """Return whether a thumbnail pixel could belong to a coloured icon."""

    if value < 45 or saturation < 38:
        return False
    if 45 <= hue <= 104 and saturation >= 45:
        return False
    if 22 <= hue <= 52 and saturation < 155:
        return False
    return hue < 35 or hue >= 236 or 100 <= hue < 236


def _electric_global_active(hue: int, saturation: int, value: int) -> bool:
    """Return whether a thumbnail pixel can belong to a large yellow icon."""

    return value >= 150 and saturation >= 70 and 35 <= hue <= 44


def _electric_foreground_components(
    image: Image.Image,
    *,
    diagnostics: dict[str, Any] | None = None,
) -> list[tuple[int, int, int, int, int]]:
    """Find bounded large yellow components without changing the main search."""

    sample = image.resize((SEARCH_SAMPLE_WIDTH, SEARCH_SAMPLE_HEIGHT), _RESAMPLE).convert("HSV")
    min_y = round(SEARCH_SAMPLE_HEIGHT * 0.11)
    max_y = round(SEARCH_SAMPLE_HEIGHT * 0.81)
    active: set[tuple[int, int]] = set()
    for y in range(min_y, max_y + 1):
        for x in range(SEARCH_SAMPLE_WIDTH):
            hue, saturation, value = sample.getpixel((x, y))
            if _electric_global_active(hue, saturation, value):
                active.add((x, y))

    components: list[tuple[int, int, int, int, int]] = []
    raw_component_count = 0
    while active:
        start = active.pop()
        stack = [start]
        count = 1
        min_x = max_x = start[0]
        min_component_y = max_component_y = start[1]
        while stack:
            x, y = stack.pop()
            min_x = min(min_x, x)
            max_x = max(max_x, x)
            min_component_y = min(min_component_y, y)
            max_component_y = max(max_component_y, y)
            for neighbour_x in (x - 1, x, x + 1):
                for neighbour_y in (y - 1, y, y + 1):
                    neighbour = (neighbour_x, neighbour_y)
                    if neighbour in active:
                        active.remove(neighbour)
                        stack.append(neighbour)
                        count += 1
        component_height = max_component_y + 1 - min_component_y
        raw_component_count += 1
        if (
            count >= ELECTRIC_MIN_COMPONENT_PIXELS
            and component_height >= ELECTRIC_MIN_COMPONENT_HEIGHT
        ):
            components.append((count, min_x, min_component_y, max_x + 1, max_component_y + 1))
        elif diagnostics is not None:
            diagnostics["filter_rejections"]["component_below_large_minimum"] += 1
    components.sort(reverse=True)
    if diagnostics is not None:
        diagnostics["raw_component_count"] = raw_component_count
    return components[:MAX_COMPONENTS]


def _electric_search_boxes(
    image: Image.Image,
    *,
    diagnostics: dict[str, Any] | None = None,
) -> list[tuple[float, float, float, float]]:
    """Create bounded yellow-channel proposals around large components."""

    components = _electric_foreground_components(image, diagnostics=diagnostics)
    if diagnostics is not None:
        diagnostics["component_count"] = len(components)
    boxes: list[tuple[float, float, float, float]] = []
    seen: set[tuple[int, int, int]] = set()
    for _count, left, top, right, bottom in components:
        component_width = (right - left) / SEARCH_SAMPLE_WIDTH
        component_height = (bottom - top) / SEARCH_SAMPLE_HEIGHT
        centre_left = left / SEARCH_SAMPLE_WIDTH
        centre_top = top / SEARCH_SAMPLE_HEIGHT
        component_centres_x = (
            (0.25, 0.5, 0.75)
            if component_width > ELECTRIC_REFERENCE_BBOX["width"] * 1.25
            else (0.5,)
        )
        component_centres_y = (
            (0.35, 0.5, 0.65)
            if component_height > ELECTRIC_REFERENCE_BBOX["height"] * 1.5
            else (0.5,)
        )
        for fraction_x in component_centres_x:
            centre_x = centre_left + component_width * fraction_x
            for fraction_y in component_centres_y:
                centre_y = centre_top + component_height * fraction_y
                for scale in (0.90, 1.0, 1.10):
                    box = _clamp_box(centre_x, centre_y, scale)
                    key = tuple(round(value * 10_000) for value in box[:2] + (box[2],))
                    if key not in seen:
                        seen.add(key)
                        boxes.append(box)
                    if len(boxes) >= MAX_WINDOWS:
                        if diagnostics is not None:
                            diagnostics["proposal_count"] = len(boxes)
                        return boxes
    if diagnostics is not None:
        diagnostics["proposal_count"] = len(boxes)
    return boxes


def _localized_object_components(image: Image.Image, diagnostics: dict[str, Any]) -> list[dict[str, Any]]:
    """Locate compact foreground against nearby terrain, not a global hue grid.

    The local median removes broad terrain illumination. Closing small gaps
    keeps a textured cap together; removing thin features prevents roads from
    supplying object centres. This is object evidence, never size/type proof.
    """
    sample = image.resize((SEARCH_SAMPLE_WIDTH, SEARCH_SAMPLE_HEIGHT), _RESAMPLE).convert("HSV")
    pixels = list(sample.getdata())
    # A 25-pixel thumbnail median keeps nearby reference objects separable
    # while avoiding the quadratic cost of the former 41-pixel rank filter.
    # Purple-road frames retain the wider local baseline: their thin road
    # network otherwise joins adjacent labelled objects before the splitter
    # can recover them. The approved reference frames use the fast path.
    purple_road_frame = diagnostics.get("map_frame", {}).get("road_style") == "purple"
    background_filter_width = 41 if purple_road_frame else 25
    context_filter_width = 11 if purple_road_frame else 7
    background = list(sample.getchannel("V").filter(ImageFilter.MedianFilter(background_filter_width)).getdata())
    # Hue context is estimated on a smaller tile image. In ordinary green
    # terrain chromatic foreground already supplies contrast, including dark
    # objects; seasonal teal terrain additionally needs local HSV separation.
    context = sample.resize((55, 120), Image.Resampling.NEAREST)
    hues = list(context.getchannel("H").filter(ImageFilter.MedianFilter(context_filter_width)).resize(sample.size, Image.Resampling.NEAREST).getdata())
    saturations = list(context.getchannel("S").filter(ImageFilter.MedianFilter(context_filter_width)).resize(sample.size, Image.Resampling.NEAREST).getdata())
    signal = bytearray((_global_active(*pixel) or _electric_global_active(*pixel))
                       and (not _global_active(hue, saturation, value)
                            or abs(pixel[2] - value) >= 30
                            or min(abs(pixel[0] - hue), 256 - abs(pixel[0] - hue)) >= 20)
                       for pixel, hue, saturation, value in zip(pixels, hues, saturations, background))
    mask = Image.new("L", sample.size)
    mask.putdata([255 if value else 0 for value in signal])
    def close_object_gaps(value):
        return value.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.MinFilter(11)).filter(ImageFilter.MaxFilter(5))
    # Keep ordinary textured objects intact; an additional road-splitting pass
    # recovers objects joined by thin roads. It cannot replace stronger intact
    # components or populate a regular sampling grid over a rejected region.
    masks = (close_object_gaps(mask), close_object_gaps(mask.filter(ImageFilter.MinFilter(5)).filter(ImageFilter.MaxFilter(5))))
    width, height = sample.size
    # Keep the map body through the lower icon row. The navigation controls
    # begin below ~.90 on the supplied portrait frames, so .89 recovers the
    # visible lower clusters without treating the bottom UI as an object.
    y0, y1 = round(height * .11), round(height * .89)
    report: dict[str, Any] = {"method": "local_contrast_component_v1", "raw_component_count": 0,
        "accepted_component_count": 0, "review_component_count": 0, "rejections": {},
        "sample_size": [width, height],
        "minimum_value_contrast": 30, "minimum_hue_contrast": 20, "components": []}
    report["review_components"] = []
    diagnostics["object_localization"] = report
    components = []
    review_components = []
    for mask_index, object_mask in enumerate(masks):
        active = bytearray(object_mask.tobytes())
        active[:y0 * width] = bytes(y0 * width)
        active[(y1 + 1) * width:] = bytes(len(active) - (y1 + 1) * width)
        for seed in range(len(active)):
            if not active[seed]:
                continue
            active[seed] = 0
            pending, points = [seed], []
            while pending:
                point = pending.pop()
                points.append(point)
                x, y = point % width, point // width
                for yy in range(max(y0, y - 1), min(y1 + 1, y + 2)):
                    for xx in range(max(0, x - 1), min(width, x + 2)):
                        index = yy * width + xx
                        if active[index]:
                            active[index] = 0
                            pending.append(index)
            report["raw_component_count"] += 1
            left, right = min(p % width for p in points), max(p % width for p in points) + 1
            top, bottom = min(p // width for p in points), max(p // width for p in points) + 1
            component_width, component_height = right - left, bottom - top
            area = component_width * component_height
            fill = len(points) / area
            support = [p for p in points if signal[p]]
            contrast_fraction = len(support) / area
            support_hues = sorted(pixels[p][0] for p in support)
            support_saturations = sorted(pixels[p][1] for p in support)
            support_hue = support_hues[len(support_hues) // 2] if support_hues else None
            support_saturation = support_saturations[len(support_saturations) // 2] if support_saturations else None
            reference_width, reference_height = REFERENCE_BBOX["width"] * width, REFERENCE_BBOX["height"] * height
            reason = None
            if component_width < reference_width * .60 or component_height < reference_height * .35:
                reason = "component_below_object_extent"
            elif component_width > reference_width * 1.35 or component_height > reference_height * 1.40:
                reason = "road_or_terrain_extent"
            elif not .40 <= fill <= .92:
                reason = "component_shape_not_compact"
            elif contrast_fraction < .25:
                reason = "local_contrast_not_supported"
            bbox = {"x": left / width, "y": top / height,
                    "width": component_width / width, "height": component_height / height}
            if reason:
                report["rejections"][reason] = report["rejections"].get(reason, 0) + 1
                # Keep a bounded, type-less location clue for review.  Purple
                # road texture is explicitly excluded by hue so seasonal
                # route geometry cannot refill the old background grid.
                reviewable = (
                    component_width >= REVIEW_MIN_COMPONENT_WIDTH * width
                    and component_height >= REVIEW_MIN_COMPONENT_HEIGHT * height
                    and component_width <= REVIEW_MAX_COMPONENT_WIDTH * width
                    and component_height <= REVIEW_MAX_COMPONENT_HEIGHT * height
                    and REVIEW_MIN_COMPONENT_FILL <= fill <= 0.95
                    and contrast_fraction >= REVIEW_MIN_CONTRAST_FRACTION
                    and not (
                        purple_road_frame
                        and support_hue is not None
                        and PURPLE_ROAD_HUE_MIN <= support_hue <= PURPLE_ROAD_HUE_MAX
                        and (support_saturation or 0) >= 80
                    )
                )
                review_evidence = {
                    "method": "localized_object_review_v1",
                    "localized": True,
                    "segmentation_pass": "review_only_component",
                    "component_bbox": bbox,
                    "component_fill": round(fill, 6),
                    "contrast_fraction": round(contrast_fraction, 6),
                    "foreground_hue": support_hue,
                    "foreground_saturation": support_saturation,
                    "criteria": {
                        "compact_component": False,
                        "local_contrast": True,
                        "window_anchored": False,
                    },
                    "review_only": True,
                    "reason": reason,
                }
                if reviewable and not any(
                    _iou(bbox, existing["component_bbox"]) >= 0.20
                    for existing in review_components
                ):
                    review_components.append(review_evidence)
                continue
            ring = [pixels[yy * width + xx]
                    for yy in range(max(y0, top - 12), min(y1 + 1, bottom + 12))
                    for xx in range(max(0, left - 12), min(width, right + 12))
                    if not (left <= xx < right and top <= yy < bottom)]
            medians = [sorted(pixel[channel] for pixel in ring)[len(ring) // 2] for channel in range(3)]
            if any(_iou(bbox, existing["component_bbox"]) >= .20 for existing in components):
                continue
            evidence = {"method": "local_contrast_component_v1", "localized": True,
                "segmentation_pass": "intact_object" if mask_index == 0 else "thin_road_separated",
                "component_bbox": bbox, "component_fill": round(fill, 6),
                "contrast_fraction": round(contrast_fraction, 6),
                "background_hue": medians[0], "background_saturation": medians[1],
                "background_value": medians[2],
                "value_contrast": round(sum(abs(pixels[p][2] - background[p]) for p in support) / len(support), 6),
                "value_contrast_definition": "mean_absolute_value_difference",
                "hue_contrast": round(sum(min(abs(pixels[p][0] - hues[p]), 256 - abs(pixels[p][0] - hues[p])) for p in support) / len(support), 6),
                "contrast_rule": "foreground_vs_local_hsv",
                "criteria": {"compact_component": True, "local_contrast": True, "window_anchored": False}}
            components.append(evidence)
    components.sort(key=lambda item: item["component_bbox"]["width"] * item["component_bbox"]["height"], reverse=True)
    components = components[:MAX_COMPONENTS]
    report["accepted_component_count"] = len(components)
    review_components.sort(
        key=lambda item: item["component_bbox"]["width"] * item["component_bbox"]["height"],
        reverse=True,
    )
    report["review_component_count"] = len(review_components[:MAX_COMPONENTS])
    report["review_components"] = review_components[:MAX_COMPONENTS]
    report["components"] = components
    return components


def _object_evidence_for_box(box: tuple[float, float, float, float], components: list[dict[str, Any]]) -> dict[str, Any] | None:
    left, top, width, height = box
    edge_tolerance = 0.006
    matches = []
    for component in components:
        bbox = component["component_bbox"]
        # A scored window must enclose the localized object, not merely
        # overlap one end of a road or borrow a nearby object's evidence.
        if (left - edge_tolerance <= bbox["x"] and top - edge_tolerance <= bbox["y"]
                and bbox["x"] + bbox["width"] <= left + width + edge_tolerance
                and bbox["y"] + bbox["height"] <= top + height + edge_tolerance):
            matches.append(component)
    if len(matches) != 1:
        return None
    return {**matches[0], "criteria": {**matches[0]["criteria"], "window_anchored": True}}


def _profile_match_evidence(
    box: tuple[float, float, float, float],
    *,
    score: float,
    summary: dict[str, float],
    icon_type: str,
) -> dict[str, Any]:
    """Describe a bounded profile match when roads obscure segmentation.

    This is deliberately weaker than a connected-component proof.  It records
    that the window was bounded, foreground-supported, and matched a compact
    reference profile; it never asserts element certainty, target status, or
    size.  Callers keep ``size_verified`` false and still require human detail
    confirmation before any action.
    """

    return {
        "method": "reference_profile_window_v1",
        "localized": True,
        "segmentation_pass": "profile_match_fallback",
        "component_bbox": _bbox_for_box(box),
        "component_fill": None,
        "contrast_fraction": float(round(summary.get("foreground_fraction", 0.0), 6)),
        "value_contrast": None,
        "value_contrast_definition": "profile_window_foreground_fraction",
        "hue_contrast": None,
        "contrast_rule": "bounded_reference_profile_match",
        "criteria": {
            "compact_component": False,
            "local_contrast": True,
            "window_anchored": True,
        },
        "fallback_reason": "merged_road_or_overlay_component",
        "matched_type": icon_type,
        "matched_score": float(round(score, 6)),
    }


def _foreground_components(image: Image.Image) -> list[tuple[int, int, int, int, int]]:
    """Find coarse coloured regions in the map body.

    The thumbnail is only a search index; matching is done against the source
    image later.  Eight-neighbour components make an icon's cap/stem survive
    JPEG gaps while the y guard removes the status/navigation bars.
    """

    width, height = image.size
    sample = image.resize((SEARCH_SAMPLE_WIDTH, SEARCH_SAMPLE_HEIGHT), _RESAMPLE).convert("HSV")
    min_y = round(SEARCH_SAMPLE_HEIGHT * 0.11)
    max_y = round(SEARCH_SAMPLE_HEIGHT * 0.81)
    active: set[tuple[int, int]] = set()
    for y in range(min_y, max_y + 1):
        for x in range(SEARCH_SAMPLE_WIDTH):
            hue, saturation, value = sample.getpixel((x, y))
            if _global_active(hue, saturation, value):
                active.add((x, y))

    components: list[tuple[int, int, int, int, int]] = []
    while active:
        start = active.pop()
        stack = [start]
        count = 1
        min_x = max_x = start[0]
        min_component_y = max_component_y = start[1]
        while stack:
            x, y = stack.pop()
            if x < min_x:
                min_x = x
            if x > max_x:
                max_x = x
            if y < min_component_y:
                min_component_y = y
            if y > max_component_y:
                max_component_y = y
            for neighbour_x in (x - 1, x, x + 1):
                for neighbour_y in (y - 1, y, y + 1):
                    neighbour = (neighbour_x, neighbour_y)
                    if neighbour in active:
                        active.remove(neighbour)
                        stack.append(neighbour)
                        count += 1
        if count >= 3:
            components.append((count, min_x, min_component_y, max_x + 1, max_component_y + 1))
    components.sort(reverse=True)
    return components[:MAX_COMPONENTS]


def _clamp_box(center_x: float, center_y: float, scale: float) -> tuple[float, float, float, float]:
    """Build a reference-aspect search box and keep it inside the frame."""

    base_width = REFERENCE_BBOX["width"] * scale
    base_height = REFERENCE_BBOX["height"] * scale
    left = center_x - base_width / 2.0
    top = center_y - base_height / 2.0
    left = max(0.0, min(1.0 - base_width, left))
    top = max(0.0, min(1.0 - base_height, top))
    return left, top, base_width, base_height


def _legacy_search_boxes(
    image: Image.Image,
    *,
    diagnostics: dict[str, Any] | None = None,
) -> list[tuple[float, float, float, float]]:
    """Create bounded candidate windows around thumbnail components.

    ``diagnostics`` is an optional observation sink.  It does not participate
    in box generation, so the no-telemetry path retains the original helper
    contract and ordering.
    """

    width, height = image.size
    components = _foreground_components(image)
    if diagnostics is not None:
        diagnostics["component_count"] = len(components)
    boxes: list[tuple[float, float, float, float]] = []
    seen: set[tuple[int, int, int]] = set()

    # Larger components are more likely to be the large target.  A wide
    # component can contain a target plus a nearby ordinary icon, so sample a
    # few horizontal positions instead of only its centroid.
    for count, left, top, right, bottom in components:
        component_width = (right - left) / SEARCH_SAMPLE_WIDTH
        component_height = (bottom - top) / SEARCH_SAMPLE_HEIGHT
        centre_left = left / SEARCH_SAMPLE_WIDTH
        centre_top = top / SEARCH_SAMPLE_HEIGHT
        component_centres_x = (0.25, 0.5, 0.75) if component_width > REFERENCE_BBOX["width"] * 1.25 else (0.5,)
        component_centres_y = (0.35, 0.5, 0.65) if component_height > REFERENCE_BBOX["height"] * 1.5 else (0.5,)
        for fraction_x in component_centres_x:
            centre_x = centre_left + component_width * fraction_x
            for fraction_y in component_centres_y:
                centre_y = centre_top + component_height * fraction_y
                for scale in (0.90, 1.0, 1.10):
                    box = _clamp_box(centre_x, centre_y, scale)
                    key = tuple(round(value * 10_000) for value in box[:2] + (box[2],))
                    if key not in seen:
                        seen.add(key)
                        boxes.append(box)
                    if len(boxes) >= MAX_WINDOWS:
                        if diagnostics is not None:
                            diagnostics["proposal_count"] = len(boxes)
                        return boxes

    # Ensure the reference centre remains covered even if a highly compressed
    # frame broke its coloured component into tiny fragments.
    reference_centre = (
        REFERENCE_BBOX["x"] + REFERENCE_BBOX["width"] / 2.0,
        REFERENCE_BBOX["y"] + REFERENCE_BBOX["height"] / 2.0,
    )
    for scale in (0.90, 1.0, 1.10):
        box = _clamp_box(reference_centre[0], reference_centre[1], scale)
        key = tuple(round(value * 10_000) for value in box[:2] + (box[2],))
        if key not in seen:
            seen.add(key)
            boxes.append(box)
    if diagnostics is not None:
        diagnostics["proposal_count"] = len(boxes)
    return boxes


def _profile_fallback_candidates(
    image: Image.Image,
    diagnostics: dict[str, Any],
) -> list[tuple[float, dict[str, Any]]]:
    """Recover high-confidence profile windows from merged local components.

    The fallback is intentionally one-way: it may add a candidate only when
    the normal localized pass produced none and the old bounded windows have
    a strong, well-separated profile match.  It never relaxes the map gate,
    foreground gate, or score margin, and low-scoring windows remain in the
    diagnostics/archive path.
    """

    profiles = [profile for profile in _PROFILES if profile["type"] in MAIN_TYPES]
    if not profiles:
        return []
    legacy_diagnostics: dict[str, Any] = {}
    boxes = _legacy_search_boxes(image, diagnostics=legacy_diagnostics)
    accepted: list[tuple[float, dict[str, Any]]] = []
    for index, box in enumerate(boxes[:PROFILE_FALLBACK_MAX_WINDOWS]):
        if _is_clipped_edge_window(box):
            _record_rejection(diagnostics, "clipped_edge_window")
            _add_proposal_detail(diagnostics, {
                "bbox": _bbox_for_box(box),
                "rejection_reason": "clipped_edge_window",
            })
            continue
        if _is_shared_center_overlay(box):
            _record_rejection(diagnostics, "shared_center_overlay")
            _add_proposal_detail(diagnostics, {
                "bbox": _bbox_for_box(box),
                "rejection_reason": "shared_center_overlay",
            })
            continue
        patch, summary = _patch_for_box(image, box)
        diagnostics["proposal_count"] += 1
        if summary["foreground_fraction"] < MIN_FOREGROUND_FRACTION:
            _record_rejection(diagnostics, "foreground_below_minimum")
            _add_proposal_detail(diagnostics, {
                "bbox": _bbox_for_box(box),
                "foreground_fraction": float(round(summary["foreground_fraction"], 6)),
                "rejection_reason": "foreground_below_minimum",
            })
            continue
        ranked = sorted(
            ((_similarity(patch, summary, profile), profile) for profile in profiles),
            key=lambda pair: pair[0],
            reverse=True,
        )
        score, profile = ranked[0]
        second_score = ranked[1][0] if len(ranked) > 1 else 0.0
        diagnostics["scored_proposal_count"] += 1
        diagnostics["best_type_counts"][profile["type"]] += 1
        detail = {
            "bbox": _bbox_for_box(box),
            "best_type": profile["type"],
            "score": float(round(score, 6)),
            "source": "profile_match_fallback",
        }
        if score < MIN_SCORE or score < PROFILE_FALLBACK_MIN_SCORE:
            _record_rejection(diagnostics, "score_below_minimum")
            detail["rejection_reason"] = "score_below_minimum"
            _add_proposal_detail(diagnostics, detail)
            continue
        if score - second_score < MIN_SCORE_MARGIN:
            _record_rejection(diagnostics, "score_margin_below_minimum")
            detail["rejection_reason"] = "score_margin_below_minimum"
            _add_proposal_detail(diagnostics, detail)
            continue
        candidate = {
            "type": profile["type"],
            "score": float(round(score, 6)),
            "bbox": _bbox_for_box(box),
            "size_verified": False,
            "template_id": profile["template_id"],
            "object_evidence": _profile_match_evidence(
                box,
                score=score,
                summary=summary,
                icon_type=profile["type"],
            ),
        }
        accepted.append((score, candidate))
        diagnostics["accepted_proposal_count"] += 1
        detail["status"] = "accepted_before_nms"
        _add_proposal_detail(diagnostics, detail)
        diagnostics.setdefault("_fallback_details", {})[id(candidate)] = detail
    return accepted


def _search_boxes(
    image: Image.Image,
    *,
    diagnostics: dict[str, Any] | None = None,
    object_components: list[dict[str, Any]] | None = None,
) -> list[tuple[float, float, float, float]]:
    """Anchor every proposal to one localized object; never sample terrain grids."""
    if object_components is None:
        object_components = _localized_object_components(image, diagnostics if diagnostics is not None else {})
    boxes = []
    component_windows = []
    seen = set()
    for component in object_components:
        local_boxes = []
        bbox = component["component_bbox"]
        fit_scale = max(bbox["width"] / REFERENCE_BBOX["width"], bbox["height"] / REFERENCE_BBOX["height"])
        # Normalize the same compact object at several bounded image scales.
        # The old .90 floor diluted smaller caps with terrain after foreground
        # masking; reducing classification thresholds would admit backgrounds.
        # Extent/shape gates still operate on the actual connected component.
        scales = sorted({.75, .85, .90, 1., 1.10, 1.25, min(1.25, max(.75, fit_scale + 1e-6))})
        for scale in scales:
            box_width = REFERENCE_BBOX["width"] * scale
            box_height = REFERENCE_BBOX["height"] * scale
            if box_width < bbox["width"] or box_height < bbox["height"]:
                continue
            # Only registration uncertainty around this real component is
            # sampled. Every window must contain the same complete object.
            lefts = tuple(bbox["x"] + (bbox["width"] - box_width) * fraction
                          for fraction in (0., .25, .5, .75, 1.))
            tops = tuple(bbox["y"] + (bbox["height"] - box_height) * fraction
                         for fraction in (0., .25, .5))
            for left in lefts:
                for top in tops:
                    box = _clamp_box(left + box_width / 2, top + box_height / 2, scale)
                    key = tuple(round(value * 10000) for value in box)
                    if key not in seen and _object_evidence_for_box(box, object_components) is not None:
                        seen.add(key)
                        local_boxes.append(box)
                        if len(local_boxes) >= MAX_WINDOWS:
                            break
                if len(local_boxes) >= MAX_WINDOWS:
                    break
            if len(local_boxes) >= MAX_WINDOWS:
                break
        component_windows.append(local_boxes)
    # Round-robin keeps later objects represented when the global work budget
    # is exhausted. A large first component cannot consume every proposal.
    for position in range(max((len(items) for items in component_windows), default=0)):
        for items in component_windows:
            if position < len(items):
                boxes.append(items[position])
                if len(boxes) >= MAX_WINDOWS:
                    break
        if len(boxes) >= MAX_WINDOWS:
            break
    # Retain exact reference alignment only when an actual object supports it.
    for scale in (.90, 1., 1.10):
        box = _clamp_box(REFERENCE_BBOX["x"] + REFERENCE_BBOX["width"] / 2,
                         REFERENCE_BBOX["y"] + REFERENCE_BBOX["height"] / 2, scale)
        key = tuple(round(value * 10000) for value in box)
        if (len(boxes) < MAX_WINDOWS and key not in seen
                and _object_evidence_for_box(box, object_components) is not None):
            seen.add(key)
            boxes.append(box)
    if diagnostics is not None:
        diagnostics["component_count"] = len(object_components)
        diagnostics["proposal_count"] = len(boxes)
    return boxes


def _iou(first: dict[str, float], second: dict[str, float]) -> float:
    """Intersection over union for normalized top-left boxes."""

    first_right = first["x"] + first["width"]
    first_bottom = first["y"] + first["height"]
    second_right = second["x"] + second["width"]
    second_bottom = second["y"] + second["height"]
    overlap_width = max(0.0, min(first_right, second_right) - max(first["x"], second["x"]))
    overlap_height = max(0.0, min(first_bottom, second_bottom) - max(first["y"], second["y"]))
    intersection = overlap_width * overlap_height
    union = first["width"] * first["height"] + second["width"] * second["height"] - intersection
    return intersection / union if union > 0.0 else 0.0


def _is_clipped_edge_window(box: tuple[float, float, float, float]) -> bool:
    """Clamped edge templates cannot establish a safe, complete icon target."""
    left, _top, width, _height = box
    return left < 0.02 or left + width > 0.98


def _is_shared_center_overlay(box: tuple[float, float, float, float]) -> bool:
    """Reject a candidate made only from the known shared centre UI."""

    left, top, width, _height = box
    right = left + width
    return right > CENTRE_UI_X0 and left < CENTRE_UI_X1 and top >= CENTRE_UI_Y0


def _elapsed(start: float) -> float:
    return max(0.0, (time.perf_counter() - start) * 1000.0)


def _record_channel_rejection(
    diagnostics: dict[str, Any],
    channel: dict[str, Any],
    reason: str,
) -> None:
    """Increment both channel-local and aggregate rejection counters."""

    channel["filter_rejections"][reason] = channel["filter_rejections"].get(reason, 0) + 1
    _record_rejection(diagnostics, reason)


def _run_electric_channel(
    image: Image.Image,
    diagnostics: dict[str, Any],
) -> tuple[list[tuple[float, dict[str, Any]]], dict[int, dict[str, Any]]]:
    """Run the bounded yellow-only electric channel.

    The returned accepted windows are merged into the existing final NMS pass;
    the four original profiles are never ranked against this profile.
    """

    channel = diagnostics["channels"]["electric"]
    electric_profiles = [profile for profile in _PROFILES if profile["type"] == "electric"]
    channel["profiles_available"] = bool(electric_profiles)
    if not electric_profiles:
        return [], {}

    accepted: list[tuple[float, dict[str, Any]]] = []
    details_by_candidate_id: dict[int, dict[str, Any]] = {}
    for box in _electric_search_boxes(image, diagnostics=channel):
        if _is_clipped_edge_window(box):
            _record_channel_rejection(diagnostics, channel, "clipped_edge_window")
            _add_proposal_detail(channel, {"bbox": _bbox_for_box(box),
                                          "rejection_reason": "clipped_edge_window"})
            continue
        if _is_shared_center_overlay(box):
            _record_channel_rejection(diagnostics, channel, "shared_center_overlay")
            _add_proposal_detail(
                channel,
                {
                    "bbox": _bbox_for_box(box),
                    "rejection_reason": "shared_center_overlay",
                },
            )
            continue
        patch, summary = _electric_patch_for_box(image, box)
        if summary["foreground_fraction"] < ELECTRIC_MIN_FOREGROUND_FRACTION:
            _record_channel_rejection(diagnostics, channel, "foreground_below_minimum")
            _add_proposal_detail(
                channel,
                {
                    "bbox": _bbox_for_box(box),
                    "foreground_fraction": float(round(summary["foreground_fraction"], 6)),
                    "rejection_reason": "foreground_below_minimum",
                },
            )
            continue
        if summary["foreground_fraction"] > ELECTRIC_MAX_FOREGROUND_FRACTION:
            _record_channel_rejection(diagnostics, channel, "foreground_above_maximum")
            _add_proposal_detail(
                channel,
                {
                    "bbox": _bbox_for_box(box),
                    "foreground_fraction": float(round(summary["foreground_fraction"], 6)),
                    "rejection_reason": "foreground_above_maximum",
                },
            )
            continue
        ranked = sorted(
            (
                (_electric_similarity(patch, summary, profile), profile)
                for profile in electric_profiles
            ),
            key=lambda pair: pair[0],
            reverse=True,
        )
        score, profile = ranked[0]
        second_score = ranked[1][0] if len(ranked) > 1 else 0.0
        channel["scored_proposal_count"] += 1
        diagnostics["scored_proposal_count"] += 1
        channel["best_type_counts"]["electric"] += 1
        diagnostics["best_type_counts"]["electric"] += 1
        detail = {
            "bbox": _bbox_for_box(box),
            "best_type": "electric",
            "score": float(round(score, 6)),
        }
        if score < ELECTRIC_MIN_SCORE:
            _record_channel_rejection(diagnostics, channel, "score_below_minimum")
            detail["rejection_reason"] = "score_below_minimum"
            _add_proposal_detail(channel, detail)
            continue
        if score - second_score < ELECTRIC_MIN_SCORE_MARGIN:
            _record_channel_rejection(diagnostics, channel, "score_margin_below_minimum")
            detail["rejection_reason"] = "score_margin_below_minimum"
            _add_proposal_detail(channel, detail)
            continue
        candidate = {
            "type": "electric",
            "score": float(round(score, 6)),
            "bbox": _bbox_for_box(box),
            "size_verified": False,
            "template_id": profile["template_id"],
        }
        accepted.append((score, candidate))
        channel["accepted_proposal_count"] += 1
        detail["status"] = "accepted_before_nms"
        if _add_proposal_detail(channel, detail):
            details_by_candidate_id[id(candidate)] = detail
    return accepted, details_by_candidate_id


def _archive_legacy_candidates(image: Image.Image, candidates: list[dict[str, Any]], diagnostics: dict[str, Any]) -> None:
    """Retain bounded old-detector clues for review, never as object proposals.

    This compatibility archive makes low-contrast recall loss inspectable.
    The old broad-terrain grid can still appear here, explicitly unlocalized;
    it never feeds candidate indexes, taps, positive results or notifications.
    """
    legacy_diagnostics = _new_diagnostics()
    accepted = []
    profiles = [p for p in _PROFILES if p["type"] in MAIN_TYPES]
    boxes = _legacy_search_boxes(image, diagnostics=legacy_diagnostics)
    for box in boxes:
        if _is_clipped_edge_window(box) or _is_shared_center_overlay(box):
            continue
        patch, summary = _patch_for_box(image, box)
        if summary["foreground_fraction"] < MIN_FOREGROUND_FRACTION:
            continue
        ranked = sorted(((_similarity(patch, summary, p), p) for p in profiles), key=lambda pair: pair[0], reverse=True)
        score, profile = ranked[0]
        if score < MIN_SCORE or score - ranked[1][0] < MIN_SCORE_MARGIN:
            continue
        accepted.append({"bbox": _bbox_for_box(box), "best_type": profile["type"], "score": round(score, 6)})
    # Electric proposals dropped by object localization are equally reviewable.
    for item in diagnostics.get("_unanchored_electric", []):
        accepted.append(item)
    kept = []
    for component in diagnostics["object_localization"]["components"]:
        bbox = component["component_bbox"]
        if any(_iou(bbox, candidate["bbox"]) >= .20 for candidate in candidates):
            continue
        kept.append({"bbox": dict(bbox), "rejection_reason": "localized_object_unclassified", "tap_allowed": False})
    # Rejected extents that still have compact, non-road local contrast are
    # retained as type-less review clues. They never gain a score/type and
    # are never actionable; the caller must confirm any element/size from the
    # separate detail flow.
    for component in diagnostics["object_localization"].get("review_components", []):
        bbox = component["component_bbox"]
        if any(_iou(bbox, selected["bbox"]) >= .20 for selected in kept):
            continue
        if any(_iou(bbox, candidate["bbox"]) >= .20 for candidate in candidates):
            continue
        kept.append({
            "bbox": dict(bbox),
            "rejection_reason": "localized_object_unclassified",
            "tap_allowed": False,
        })
    for item in sorted(accepted, key=lambda item: item["score"], reverse=True):
        if any(_iou(item["bbox"], selected["bbox"]) >= NMS_IOU_THRESHOLD for selected in kept):
            continue
        if any(item["best_type"] == candidate["type"] and _iou(item["bbox"], candidate["bbox"]) >= NMS_IOU_THRESHOLD for candidate in candidates):
            continue
        box = tuple(item["bbox"][key] for key in ("x", "y", "width", "height"))
        anchored = _object_evidence_for_box(box, diagnostics["object_localization"]["components"])
        reason = "legacy_candidate_not_selected" if anchored else "object_window_unanchored"
        kept.append({**item, "rejection_reason": reason, "tap_allowed": False})
    diagnostics.pop("_unanchored_electric", None)
    diagnostics["legacy_archive"] = {"method": "legacy_unlocalized_proposals_v1", "proposal_count": len(boxes),
        "accepted_before_nms": len(accepted), "archived_count": len(kept[:20]), "truncated_count": max(0, len(kept) - 20)}
    diagnostics["archived_candidates"] = kept[:20]


def _marker_channel(image: Image.Image, diagnostics: dict[str, Any], *,
                    edge_candidates: bool = False) -> list[dict[str, Any]] | None:
    """Typed candidates from anchored map objects, or None without a model.

    Every mushroom carries an anchor (red dot or challenge timer); its size
    fixes the object's scale, and the classifier reads the effect overlay
    that separates element mushrooms from regular ones of the same colour.
    Edge-clipped objects stay review-only clues, as clipped windows always
    have.
    """

    from core.mushroom_marker_classifier import classify_marked_object, model_available
    from core.mushroom_marker_objects import marked_object_clues

    marker_diagnostics: dict[str, Any] = {}
    clues = marked_object_clues(image, marker_diagnostics)
    diagnostics["marked_objects"] = clues
    channel = {
        "method": marker_diagnostics.get("method"),
        "object_count": len(clues),
        "battle_timers": marker_diagnostics.get("battle_timers", 0),
        "rejections": marker_diagnostics.get("rejections", {}),
        "labels": {},
        "classified": [],
        "objects": [],
        "candidate_count": 0,
    }
    diagnostics["marker_channel"] = channel
    if not model_available():
        channel["model"] = "unavailable"
        return None
    candidates: list[dict[str, Any]] = []
    for clue in clues:
        verdict = classify_marked_object(image, clue)
        if verdict is None:
            continue
        label = verdict["label"]
        channel["labels"][label] = channel["labels"].get(label, 0) + 1
        if len(channel["classified"]) < MAX_DIAGNOSTIC_PROPOSAL_DETAILS:
            channel["classified"].append({"bbox": deepcopy(clue["bbox"]), "label": label,
                                          "score": verdict["score"], "anchor": clue.get("anchor")})
        # Every anchored object, regular ones included, for the label
        # collection mode.  It is never read as a candidate list elsewhere.
        channel["objects"].append({
            "bbox": deepcopy(clue["bbox"]), "marker_bbox": deepcopy(clue["marker_bbox"]),
            "anchor": clue.get("anchor"), "edge_clipped": bool(clue.get("edge_clipped")),
            "label": label, "score": verdict["score"],
        })
        if label not in ENABLED_TYPES:
            continue
        if clue.get("edge_clipped") and not edge_candidates:
            _record_rejection(diagnostics, "clipped_edge_window")
            _add_proposal_detail(diagnostics, {"bbox": deepcopy(clue["bbox"]), "best_type": label,
                                              "score": verdict["score"],
                                              "rejection_reason": "clipped_edge_window"})
            continue
        candidates.append({
            "type": label,
            "score": verdict["score"],
            "bbox": _bbox_for_box((clue["bbox"]["x"], clue["bbox"]["y"],
                                   clue["bbox"]["width"], clue["bbox"]["height"])),
            "size_verified": False,
            "template_id": MARKER_TEMPLATE_ID,
            "anchor": clue.get("anchor"),
            "marker_bbox": deepcopy(clue["marker_bbox"]),
            **({"edge_clipped": True, "tap_allowed": False} if clue.get("edge_clipped") else {}),
        })
    candidates.sort(key=lambda candidate: candidate["score"], reverse=True)
    channel["candidate_count"] = len(candidates)
    return candidates


def detect_element_icons(image_bytes: bytes, *, model: str = "marker", legacy: bool = True,
                         edge_candidates: bool = False) -> dict[str, Any]:
    """Return conservative candidates for the five supported icon types.

    ``model="marker"`` (default) emits anchored, classifier-typed candidates
    and keeps reference-window matches as review-only diagnostics.
    ``model="reference"`` returns the previous reference-window detector
    unchanged; it remains for regression tests and offline comparison.
    ``legacy=False`` (marker model only) skips the review-only reference
    windows; radar polls use it, since those windows are about a second of
    CPU per frame and decide nothing.
    ``edge_candidates=True`` (read-only radar) also reports elements cut by
    the screen edge, marked ``edge_clipped`` and never tap-allowed: radar
    taps nothing, and on the ground truth all 3 edge elements were typed
    correctly with no edge false positive (run 1d626038 lost a water to it).
    """

    if model not in ("marker", "reference"):
        raise ValueError("model must be 'marker' or 'reference'")
    result = _detect(image_bytes, use_marker=model == "marker", legacy=legacy or model != "marker",
                     edge_candidates=edge_candidates and model == "marker")
    if model == "reference":
        result["model_version"] = LEGACY_MODEL_VERSION
        if isinstance(result.get("diagnostics"), dict):
            result["diagnostics"]["model_version"] = LEGACY_MODEL_VERSION
    return result


def _detect(image_bytes: bytes, *, use_marker: bool, legacy: bool = True,
            edge_candidates: bool = False) -> dict[str, Any]:
    """Shared body of :func:`detect_element_icons`.

    ``image_bytes`` must contain a decodable image.  The return value is
    always JSON-like and follows the public contract.  It intentionally does
    not accept a filesystem path: callers that have a screenshot file must
    read it in their own explicitly authorized layer before passing bytes.
    """

    started = time.perf_counter()
    diagnostics = _new_diagnostics()
    if not isinstance(image_bytes, (bytes, bytearray, memoryview)):
        return _empty_result(
            reason="invalid_image_bytes",
            elapsed_ms=_elapsed(started),
            diagnostics=diagnostics,
        )
    try:
        raw_bytes = bytes(image_bytes)
    except (TypeError, ValueError):
        return _empty_result(
            reason="invalid_image_bytes",
            elapsed_ms=_elapsed(started),
            diagnostics=diagnostics,
        )
    if len(raw_bytes) > MAX_IMAGE_BYTES:
        return _empty_result(
            reason="image_bytes_too_large",
            elapsed_ms=_elapsed(started),
            diagnostics=diagnostics,
        )

    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            # Check the header dimensions before EXIF transpose or RGB
            # conversion can allocate a potentially hostile pixel buffer.
            header_width, header_height = opened.size
            if (
                header_width <= 0
                or header_height <= 0
                or header_width * header_height > MAX_IMAGE_PIXELS
            ):
                return _empty_result(
                    reason="image_pixels_too_large",
                    elapsed_ms=_elapsed(started),
                    diagnostics=diagnostics,
                )
            image = ImageOps.exif_transpose(opened).convert("RGB")
            image.load()
    except (OSError, ValueError, TypeError, SyntaxError, Image.DecompressionBombError):
        return _empty_result(
            reason="invalid_image",
            elapsed_ms=_elapsed(started),
            diagnostics=diagnostics,
        )

    diagnostics["map_frame"] = {}
    if not _map_state(image, diagnostics["map_frame"]):
        diagnostics["gates"]["map_frame"] = "rejected"
        return _empty_result(
            reason="not_a_portrait_map_frame",
            elapsed_ms=_elapsed(started),
            diagnostics=diagnostics,
        )
    diagnostics["gates"]["map_frame"] = "accepted"
    if use_marker:
        marker_candidates = _marker_channel(image, diagnostics, edge_candidates=edge_candidates)
    else:
        from core.mushroom_marker_objects import marked_object_clues
        diagnostics["marked_objects"] = marked_object_clues(image)
        marker_candidates = None
    if marker_candidates is not None and not legacy:
        diagnostics["legacy_archive"] = {"method": "legacy_unlocalized_proposals_v1", "skipped": True}
        diagnostics["candidate_count"] = len(marker_candidates)
        if not marker_candidates:
            return _empty_result(screen_state="map", reason="no_reference_match_size_unverified",
                                 elapsed_ms=_elapsed(started), diagnostics=diagnostics)
        return {"screen_state": "map", "outcome": "candidates", "reason": "reference_candidates_size_unverified",
                "candidates": marker_candidates, "elapsed_ms": float(round(_elapsed(started), 3)),
                "model_version": MODEL_VERSION, "reference_only": REFERENCE_ONLY, "diagnostics": diagnostics}
    if not _PROFILES:
        diagnostics["gates"]["reference_profiles"] = "unavailable"
        return _empty_result(
            screen_state="map",
            reason="reference_profiles_unavailable",
            elapsed_ms=_elapsed(started),
            diagnostics=diagnostics,
        )
    diagnostics["gates"]["reference_profiles"] = "available"

    object_components = _localized_object_components(image, diagnostics)
    reference_profiles = [profile for profile in _PROFILES if profile["type"] in MAIN_TYPES]
    accepted: list[tuple[float, dict[str, Any]]] = []
    proposal_details_by_candidate_id: dict[int, dict[str, Any]] = {}
    for box in _search_boxes(image, diagnostics=diagnostics, object_components=object_components):
        if _is_clipped_edge_window(box):
            _record_rejection(diagnostics, "clipped_edge_window")
            _add_proposal_detail(diagnostics, {"bbox": _bbox_for_box(box),
                                              "rejection_reason": "clipped_edge_window"})
            continue
        if _is_shared_center_overlay(box):
            _record_rejection(diagnostics, "shared_center_overlay")
            _add_proposal_detail(
                diagnostics,
                {
                    "bbox": _bbox_for_box(box),
                    "rejection_reason": "shared_center_overlay",
                },
            )
            continue
        patch, summary = _patch_for_box(image, box, _object_evidence_for_box(box, object_components))
        # This signal gate is what keeps the participant avatar, counter, map
        # waterways, and ordinary small nearby dots from becoming candidates
        # merely because their colours happen to be cool or warm.
        if summary["foreground_fraction"] < MIN_FOREGROUND_FRACTION:
            _record_rejection(diagnostics, "foreground_below_minimum")
            _add_proposal_detail(
                diagnostics,
                {
                    "bbox": _bbox_for_box(box),
                    "foreground_fraction": float(round(summary["foreground_fraction"], 6)),
                    "rejection_reason": "foreground_below_minimum",
                },
            )
            continue
        ranked = sorted(
            ((_similarity(patch, summary, profile), profile) for profile in reference_profiles),
            key=lambda pair: pair[0],
            reverse=True,
        )
        score, profile = ranked[0]
        second_score = ranked[1][0] if len(ranked) > 1 else 0.0
        diagnostics["scored_proposal_count"] += 1
        diagnostics["best_type_counts"][profile["type"]] += 1
        detail = {
            "bbox": _bbox_for_box(box),
            "best_type": profile["type"],
            "score": float(round(score, 6)),
        }
        if score < MIN_SCORE:
            _record_rejection(diagnostics, "score_below_minimum")
            detail["rejection_reason"] = "score_below_minimum"
            _add_proposal_detail(diagnostics, detail)
            continue
        if score - second_score < MIN_SCORE_MARGIN:
            _record_rejection(diagnostics, "score_margin_below_minimum")
            detail["rejection_reason"] = "score_margin_below_minimum"
            _add_proposal_detail(diagnostics, detail)
            continue
        candidate = {
            "type": profile["type"],
            "score": float(round(score, 6)),
            "bbox": _bbox_for_box(box),
            "size_verified": False,
            "template_id": profile["template_id"],
        }
        accepted.append((score, candidate))
        detail["status"] = "accepted_before_nms"
        if _add_proposal_detail(diagnostics, detail):
            proposal_details_by_candidate_id[id(candidate)] = detail

    electric_accepted, electric_details = _run_electric_channel(image, diagnostics)
    # A large electric icon can be found by the yellow component channel even
    # when the generic local-contrast component is clipped by a road/UI edge.
    # A strong profile match is sufficient for a review candidate, but never
    # for size verification or an automatic action.
    electric_profiles = [profile for profile in _PROFILES if profile["type"] == "electric"]
    if electric_profiles:
        for _score, candidate in electric_accepted:
            box = candidate["bbox"]
            if _object_evidence_for_box(
                (box["x"], box["y"], box["width"], box["height"]),
                object_components,
            ) is not None:
                continue
            electric_patch, electric_summary = _electric_patch_for_box(
                image,
                (box["x"], box["y"], box["width"], box["height"]),
            )
            if candidate["score"] < PROFILE_FALLBACK_MIN_SCORE:
                continue
            candidate["object_evidence"] = _profile_match_evidence(
                (box["x"], box["y"], box["width"], box["height"]),
                score=candidate["score"],
                summary=electric_summary,
                icon_type="electric",
            )
    accepted.extend(electric_accepted)
    localized = []
    for score, candidate in accepted:
        bbox = candidate["bbox"]
        evidence = candidate.get("object_evidence") or _object_evidence_for_box(
            (bbox["x"], bbox["y"], bbox["width"], bbox["height"]),
            object_components,
        )
        if evidence is None:
            _record_rejection(diagnostics, "object_window_unanchored")
            if candidate["type"] == "electric":
                diagnostics.setdefault("_unanchored_electric", []).append({"bbox": bbox,
                    "best_type": "electric", "score": candidate["score"]})
                detail = electric_details.get(id(candidate))
                if detail is not None:
                    detail["status"] = "rejected"
                    detail["rejection_reason"] = "object_window_unanchored"
            continue
        candidate["object_evidence"] = evidence
        # A road-splitting pass is useful recall evidence, but on a purple
        # seasonal map it is not enough to assign an element: the same pass
        # also isolates road texture. Keep the localized clue in the review
        # archive instead of allowing a weak background match into radar's
        # candidate list. Intact components and high-confidence profile
        # fallbacks remain eligible, so this is an evidence rule rather than
        # a global score/threshold increase.
        if (
            diagnostics.get("map_frame", {}).get("road_style") == "purple"
            and evidence.get("segmentation_pass") == "thin_road_separated"
            and candidate["score"] < PROFILE_FALLBACK_MIN_SCORE
        ):
            _record_rejection(diagnostics, "thin_road_separated_on_purple_terrain")
            detail = proposal_details_by_candidate_id.get(id(candidate))
            if detail is not None:
                detail["rejection_reason"] = "thin_road_separated_on_purple_terrain"
                detail.pop("status", None)
            continue
        localized.append((score, candidate))
    accepted = localized

    # If the local component pass produced no main candidates, or only a weak
    # thin-road hypothesis, try the high-score bounded profile windows. This
    # recovers labelled screenshots whose overlay merges the icon into terrain
    # while leaving the ordinary low-score background grid review-only.
    retry_profile = any(
        evidence.get("segmentation_pass") == "thin_road_separated"
        and score <= PROFILE_RETRY_MAX_SCORE
        for score, candidate in accepted
        for evidence in [candidate.get("object_evidence", {})]
    )
    if not accepted or retry_profile:
        accepted.extend(_profile_fallback_candidates(image, diagnostics))
    proposal_details_by_candidate_id.update(diagnostics.pop("_fallback_details", {}))
    proposal_details_by_candidate_id.update(electric_details)
    electric_channel = diagnostics["channels"]["electric"]
    diagnostics["component_count"] += electric_channel["component_count"]
    diagnostics["proposal_count"] += electric_channel["proposal_count"]

    # Keep the strongest non-overlapping windows.  A single icon often gives
    # multiple scale hypotheses; shared-component identity and NMS produce one candidate while
    # retaining separate nearby icons.
    accepted.sort(key=lambda pair: pair[0], reverse=True)
    diagnostics["accepted_proposal_count"] = len(accepted)
    electric_candidate_ids = {id(candidate) for _score, candidate in electric_accepted}
    candidates: list[dict[str, Any]] = []
    for index, (_score, candidate) in enumerate(accepted):
        if any(candidate["object_evidence"]["component_bbox"] == selected["object_evidence"]["component_bbox"]
               or _iou(candidate["bbox"], selected["bbox"]) >= NMS_IOU_THRESHOLD
               for selected in candidates):
            _record_rejection(diagnostics, "nms_overlap")
            if id(candidate) in electric_candidate_ids:
                electric_channel["filter_rejections"]["nms_overlap"] += 1
            detail = proposal_details_by_candidate_id.get(id(candidate))
            if detail is not None:
                detail["rejection_reason"] = "nms_overlap"
                detail.pop("status", None)
            continue
        candidates.append(candidate)
        diagnostics["accepted_type_counts"][candidate["type"]] += 1
        if id(candidate) in electric_candidate_ids:
            electric_channel["accepted_type_counts"]["electric"] += 1
        detail = proposal_details_by_candidate_id.get(id(candidate))
        if detail is not None:
            detail["status"] = "candidate"
        if len(candidates) >= 20:
            remaining = len(accepted) - index - 1
            if remaining > 0:
                diagnostics["filter_rejections"]["candidate_limit"] += remaining
                # The existing cap stops the NMS pass here.  If one of the
                # bounded details belongs to a later accepted proposal, say
                # so explicitly instead of leaving its pre-NMS status to be
                # mistaken for an evaluated candidate.
                for _remaining_score, remaining_candidate in accepted[index + 1:]:
                    if id(remaining_candidate) in electric_candidate_ids:
                        electric_channel["filter_rejections"]["candidate_limit"] += 1
                    remaining_detail = proposal_details_by_candidate_id.get(
                        id(remaining_candidate)
                    )
                    if remaining_detail is not None:
                        remaining_detail["status"] = "not_evaluated_candidate_limit"
                        remaining_detail.pop("rejection_reason", None)
            break
    electric_channel["candidate_count"] = sum(
        1 for candidate in candidates if id(candidate) in electric_candidate_ids
    )
    if not candidates:
        _archive_legacy_candidates(image, candidates, diagnostics)
    else:
        # Positive frames already have bounded candidates; avoid a second full
        # legacy scan on the hot path.  Review-only archives are still produced
        # for unknown/no-candidate frames where they are most useful.
        diagnostics["legacy_archive"] = {
            "method": "legacy_unlocalized_proposals_v1",
            "proposal_count": 0,
            "accepted_before_nms": 0,
            "archived_count": 0,
            "truncated_count": 0,
        }
        diagnostics["archived_candidates"] = []
    if marker_candidates is not None:
        # The anchored model is authoritative.  Reference-window matches are
        # kept for review only: on reviewed screenshots three in four of them
        # landed on a regular mushroom or on empty map.
        diagnostics["legacy_candidates"] = [
            {key: deepcopy(candidate[key]) for key in ("type", "score", "bbox", "template_id") if key in candidate}
            | {"tap_allowed": False, "model_version": LEGACY_MODEL_VERSION}
            for candidate in candidates
        ]
        candidates = marker_candidates
    diagnostics["candidate_count"] = len(candidates)
    if not candidates:
        return _empty_result(
            screen_state="map",
            reason="no_reference_match_size_unverified",
            elapsed_ms=_elapsed(started),
            diagnostics=diagnostics,
        )
    return {
        "screen_state": "map",
        "outcome": "candidates",
        "reason": "reference_candidates_size_unverified",
        "candidates": candidates,
        "elapsed_ms": float(round(_elapsed(started), 3)),
        "model_version": MODEL_VERSION,
        "reference_only": REFERENCE_ONLY,
        "diagnostics": diagnostics,
    }


__all__ = ["detect_element_icons"]
