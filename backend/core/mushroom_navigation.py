"""Pure safety gates for the mushroom map/details navigation flow.

This module deliberately has no device, WDA, GPS, OCR subprocess, or file I/O.
It defines the small calibration profile consumed by
``ManagedMushroomController``.  A profile is a piece of evidence, not a
permission flag: a navigation profile is considered calibrated only when it
contains a map frame, a details frame, and a post-return map frame captured by
the controller itself.
"""

from __future__ import annotations

import math
from copy import deepcopy
from typing import Any, Mapping


PROFILE_VERSION = "mushroom-navigation-profile-v1"
SCREEN_WIDTH = 393
SCREEN_HEIGHT = 852
MAX_FRAME_AGE_SECONDS = 5.0
ALLOWED_ELEMENT_TYPES = frozenset({"fire", "crystal", "water", "poison", "electric"})
DEFAULT_CANDIDATE_REGION = (0.02, 0.08, 0.96, 0.78)
# iPhone 393x852 logical screen, measured from the real challenge detail page
# on 2026-09-14: the isolated back button is bottom-left, far from Join and
# the bottom-right navigation button. Calibration cannot widen this band.
DEFAULT_BACK_REGION = (0.02, 0.875, 0.18, 0.08)
DEFAULT_RETURN_POINT = (0.10, 0.915)


class NavigationError(ValueError):
    """Closed navigation/profile reason exposed to callers."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _hash(value: Any) -> bool:
    # The controller supplies SHA-256 hashes.  Tests and a calibration UI may
    # use opaque non-empty identifiers, so the pure gate only requires a
    # bounded string and does not infer trust from its spelling.
    return isinstance(value, str) and 1 <= len(value) <= 256


def normalize_box(value: Any) -> tuple[float, float, float, float] | None:
    """Normalize ``[x, y, width, height]`` or its dictionary equivalent."""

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


def _logical_size(profile: Mapping[str, Any]) -> tuple[int, int] | None:
    raw = profile.get("logical_size", profile.get("screen"))
    if not isinstance(raw, Mapping):
        return None
    width, height = raw.get("width"), raw.get("height")
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        return None
    return width, height


def _device_udid(profile: Mapping[str, Any]) -> str | None:
    value = profile.get("device_udid", profile.get("udid"))
    return value if isinstance(value, str) and value else None


def _same_udid(left: Any, right: Any) -> bool:
    """Compare device identities without making hex-letter casing meaningful."""

    return (
        isinstance(left, str)
        and isinstance(right, str)
        and bool(left)
        and bool(right)
        and left.casefold() == right.casefold()
    )


def _candidate_region(profile: Mapping[str, Any]) -> tuple[float, float, float, float] | None:
    mapping = profile.get("map")
    if not isinstance(mapping, Mapping):
        mapping = profile.get("candidate")
    if isinstance(mapping, Mapping):
        value = mapping.get("candidate_region", mapping.get("region"))
        if value is None:
            value = DEFAULT_CANDIDATE_REGION
    else:
        value = DEFAULT_CANDIDATE_REGION
    return normalize_box(value)


def _details_anchors(profile: Mapping[str, Any]) -> dict[str, tuple[str, ...]] | None:
    details = profile.get("details")
    if not isinstance(details, Mapping):
        return None
    raw = details.get("required_anchors", details.get("anchors"))
    if not isinstance(raw, Mapping):
        return None
    result: dict[str, tuple[str, ...]] = {}
    for key in ("workload", "join"):
        values = raw.get(key)
        if isinstance(values, str):
            values = (values,)
        if not isinstance(values, (list, tuple)) or not values:
            return None
        clean = tuple(value.strip() for value in values if isinstance(value, str) and value.strip())
        if not clean:
            return None
        result[key] = clean
    return result


def _back_region(profile: Mapping[str, Any]) -> tuple[float, float, float, float] | None:
    details = profile.get("details")
    if isinstance(details, Mapping) and details.get("back_region") is not None:
        return normalize_box(details.get("back_region"))
    returning = profile.get("return")
    if isinstance(returning, Mapping):
        return normalize_box(returning.get("region"))
    return None


def _return_point(profile: Mapping[str, Any]) -> tuple[float, float] | None:
    details = profile.get("details")
    returning = profile.get("return")
    value = details.get("return_point") if isinstance(details, Mapping) else None
    if value is None and isinstance(returning, Mapping):
        value = returning.get("point")
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    if any(not _number(item) or not 0.0 <= float(item) <= 1.0 for item in value):
        return None
    return float(value[0]), float(value[1])


def profile_reason(
    profile: Any,
    *,
    udid: str,
    logical_size: tuple[int, int] = (SCREEN_WIDTH, SCREEN_HEIGHT),
    require_calibrated: bool = False,
) -> str | None:
    """Return a closed reason, or ``None`` when the profile is structurally valid."""

    if not isinstance(profile, Mapping):
        return "navigation_profile_missing"
    if profile.get("profile_version") != PROFILE_VERSION:
        return "navigation_profile_version_invalid"
    if not _same_udid(_device_udid(profile), udid):
        return "navigation_profile_device_mismatch"
    if _logical_size(profile) != tuple(logical_size):
        return "navigation_profile_screen_mismatch"
    mapping = profile.get("map")
    if not isinstance(mapping, Mapping) or mapping.get("screen_state") != "map":
        return "navigation_map_evidence_missing"
    if _candidate_region(profile) is None:
        return "navigation_candidate_region_invalid"
    if _details_anchors(profile) is None:
        return "navigation_details_anchors_missing"
    back_region = _back_region(profile)
    if back_region is None:
        return "navigation_back_region_missing"
    details = profile.get("details")
    if not isinstance(details, Mapping):
        return "navigation_details_invalid"
    # Calibration must explicitly identify a non-participating region.  This
    # prevents a caller from turning an arbitrary point into a back button.
    if details.get("back_action") != "back_only":
        return "navigation_back_action_unverified"
    if details.get("participation_safe") is not True:
        return "navigation_participation_safety_unverified"
    if _return_point(profile) is None:
        return "navigation_return_point_missing"
    candidate = profile.get("candidate", {})
    if candidate is not None and not isinstance(candidate, Mapping):
        return "navigation_candidate_policy_invalid"
    if isinstance(candidate, Mapping):
        maximum = candidate.get("max_candidates", 3)
        if type(maximum) is not int or not 1 <= maximum <= 8:
            return "navigation_candidate_policy_invalid"
    calibration = profile.get("calibration")
    if require_calibrated:
        if not isinstance(calibration, Mapping):
            return "navigation_profile_not_calibrated"
        for key in ("map_frame_hash", "details_frame_hash", "return_frame_hash"):
            if not _hash(calibration.get(key)):
                return "navigation_calibration_evidence_missing"
        if _return_point({"return": {"point": calibration.get("return_point")}}) is None:
            return "navigation_calibration_return_point_missing"
    return None


def is_calibrated(profile: Any, *, udid: str, logical_size: tuple[int, int] = (SCREEN_WIDTH, SCREEN_HEIGHT)) -> bool:
    return profile_reason(profile, udid=udid, logical_size=logical_size, require_calibrated=True) is None


def candidate_policy(profile: Mapping[str, Any]) -> tuple[float, int]:
    candidate = profile.get("candidate")
    if not isinstance(candidate, Mapping):
        return 0.47, 3
    minimum = candidate.get("min_score", 0.47)
    maximum = candidate.get("max_candidates", 3)
    if not _number(minimum) or not 0.0 <= float(minimum) <= 1.0:
        raise NavigationError("navigation_candidate_policy_invalid")
    if type(maximum) is not int or not 1 <= maximum <= 8:
        raise NavigationError("navigation_candidate_policy_invalid")
    return float(minimum), maximum


def point_in_box(point: Any, box: Any) -> bool:
    if not isinstance(point, (list, tuple)) or len(point) != 2:
        return False
    if any(not _number(item) for item in point):
        return False
    normalized = normalize_box(box)
    if normalized is None:
        return False
    x, y, width, height = normalized
    px, py = float(point[0]), float(point[1])
    return x <= px <= x + width and y <= py <= y + height


def candidate_for_index(
    detection: Mapping[str, Any],
    index: Any,
    *,
    profile: Mapping[str, Any],
    frame_hash: str,
    allowed_types: frozenset[str] = ALLOWED_ELEMENT_TYPES,
) -> dict[str, Any]:
    """Validate one fresh icon candidate and return its safe tap point.

    ``allowed_types`` widens only the type gate (label collection also opens
    regular mushrooms); region, score, size and frame gates are unchanged.
    """

    if not _hash(frame_hash):
        raise NavigationError("candidate_frame_hash_missing")
    if type(index) is not int or index < 0:
        raise NavigationError("candidate_index_invalid")
    candidates = detection.get("candidates") if isinstance(detection, Mapping) else None
    if not isinstance(candidates, list) or index >= len(candidates):
        raise NavigationError("candidate_not_found")
    candidate = candidates[index]
    if not isinstance(candidate, Mapping):
        raise NavigationError("candidate_malformed")
    icon_type = candidate.get("type")
    if icon_type not in allowed_types:
        raise NavigationError("candidate_type_unverified")
    box = normalize_box(candidate.get("bbox"))
    if box is None:
        raise NavigationError("candidate_bbox_invalid")
    minimum, _maximum = candidate_policy(profile)
    score = candidate.get("score")
    if not _number(score) or float(score) < minimum or float(score) > 1.0:
        raise NavigationError("candidate_score_unverified")
    region = _candidate_region(profile)
    if (region is None or not point_in_box((box[0], box[1]), region)
            or not point_in_box((box[0] + box[2], box[1] + box[3]), region)):
        raise NavigationError("candidate_outside_calibrated_map")
    if candidate.get("size_verified") is True:
        # A reference-fit icon must never be silently relabelled as large by a
        # navigation adapter.  A separately verified details OCR result is the
        # only source of target size.
        raise NavigationError("candidate_size_claim_untrusted")
    return {
        "candidate_id": f"{icon_type}:{index}",
        "index": index,
        "type": icon_type,
        "score": float(score),
        "bbox": {"x": box[0], "y": box[1], "width": box[2], "height": box[3]},
        "frame_hash": frame_hash,
        "tap": {"x": box[0] + box[2] / 2.0, "y": box[1] + box[3] / 2.0},
        "size_verified": False,
        "coordinate_verified": False,
    }


def details_anchor_evidence(ocr: Any, profile: Mapping[str, Any]) -> dict[str, Any]:
    """Extract only explicit high-confidence details anchors from OCR."""

    anchors = _details_anchors(profile)
    if anchors is None or not isinstance(ocr, Mapping) or not isinstance(ocr.get("lines"), list):
        return {"valid": False, "reason": "details_anchors_unavailable", "anchors": {}}
    found: dict[str, list[dict[str, Any]]] = {"workload": [], "join": []}
    for line in ocr["lines"]:
        if not isinstance(line, Mapping) or not _number(line.get("confidence")) or float(line["confidence"]) < 0.90:
            continue
        text = line.get("text")
        if not isinstance(text, str):
            continue
        compact = "".join(text.casefold().split())
        for key, aliases in anchors.items():
            if any(compact == "".join(alias.casefold().split()) or compact.startswith("".join(alias.casefold().split())) for alias in aliases):
                found[key].append(dict(line))
    valid = bool(found["workload"] and found["join"])
    if not valid:
        from core.mushroom_idle_details import idle_navigation_evidence
        idle = idle_navigation_evidence(ocr)
        if idle.get("valid"):
            return {**idle, "reason": "idle_details_navigation_verified"}
    return {
        "valid": valid,
        "reason": "details_anchors_verified" if valid else "details_anchors_missing",
        "anchors": found,
    }


def build_draft_profile(
    *,
    udid: str,
    map_frame_hash: str,
    details_frame_hash: str,
    back_region: Any,
    return_point: Any,
    logical_size: tuple[int, int] = (SCREEN_WIDTH, SCREEN_HEIGHT),
    candidate_region: Any = DEFAULT_CANDIDATE_REGION,
    required_anchors: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a structurally valid, not-yet-calibrated profile draft."""

    anchors = required_anchors or {
        "workload": ("總工作量", "总工作量", "大家的合計工作力", "total workload"),
        "join": ("參加", "参加", "join"),
    }
    profile = {
        "profile_version": PROFILE_VERSION,
        "device_udid": udid,
        "logical_size": {"width": logical_size[0], "height": logical_size[1]},
        "map": {"screen_state": "map", "candidate_region": list(candidate_region)},
        "candidate": {"min_score": 0.47, "max_candidates": 3},
        "details": {
            "required_anchors": deepcopy(dict(anchors)),
            "back_region": list(back_region),
            "return_point": list(return_point),
            "back_action": "back_only",
            "participation_safe": True,
        },
        "calibration_draft": {
            "map_frame_hash": map_frame_hash,
            "details_frame_hash": details_frame_hash,
        },
    }
    reason = profile_reason(profile, udid=udid, logical_size=logical_size)
    if reason is not None:
        raise NavigationError(reason)
    return profile


def bootstrap_profile(udid: str) -> dict[str, Any]:
    """Return a non-calibrated candidate/details evidence profile.

    It is used only during the app's first calibration pass.  It deliberately
    has no back-region or calibration evidence, so it cannot pass
    ``profile_reason(..., require_calibrated=True)`` or start a scan.
    """

    return {
        "profile_version": PROFILE_VERSION,
        "device_udid": udid,
        "logical_size": {"width": SCREEN_WIDTH, "height": SCREEN_HEIGHT},
        "map": {"screen_state": "map", "candidate_region": list(DEFAULT_CANDIDATE_REGION)},
        "candidate": {"min_score": 0.47, "max_candidates": 3},
        "details": {
            "required_anchors": {
                "workload": ("總工作量", "总工作量", "大家的合計工作力", "total workload"),
                "join": ("參加", "参加", "join"),
            },
        },
    }


__all__ = [
    "ALLOWED_ELEMENT_TYPES",
    "DEFAULT_BACK_REGION",
    "DEFAULT_CANDIDATE_REGION",
    "DEFAULT_RETURN_POINT",
    "MAX_FRAME_AGE_SECONDS",
    "NavigationError",
    "PROFILE_VERSION",
    "SCREEN_HEIGHT",
    "SCREEN_WIDTH",
    "build_draft_profile",
    "bootstrap_profile",
    "candidate_for_index",
    "candidate_policy",
    "details_anchor_evidence",
    "is_calibrated",
    "normalize_box",
    "point_in_box",
    "profile_reason",
]
