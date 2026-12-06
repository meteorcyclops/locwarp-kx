"""Conservative identity matching for mushroom candidates across map frames.

The detector does not provide a stable object id.  A refreshed frame may also
reorder its candidate array, so an old array index is not an identity signal.
This module keeps the replacement policy deliberately small and pure: a
candidate may be reused only when its exact element type and normalized box
remain geometrically close, and exactly one refreshed candidate qualifies.

No device, screenshot, OCR, network, or filesystem access belongs here.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from core.mushroom_navigation import ALLOWED_ELEMENT_TYPES, normalize_box


# Keep this aligned with the existing pre-tap candidate guard.  IoU protects
# against borrowing a nearby icon when two boxes are close; the centre bound
# rejects large translations that can still have overlap because of wide
# detector windows.
MIN_CANDIDATE_IOU = 0.45
MAX_CANDIDATE_CENTER_DISTANCE = 0.08


def _candidate_geometry(
    candidate: Any,
    allowed_types: frozenset[str] = ALLOWED_ELEMENT_TYPES,
) -> tuple[str, tuple[float, float, float, float]] | None:
    """Return the trusted type/box pair, or ``None`` for a malformed entry."""

    if not isinstance(candidate, Mapping):
        return None
    icon_type = candidate.get("type")
    # Do not accept aliases, enum-like values, or truthy non-strings.  The
    # four detector labels are the complete identity namespace.
    if type(icon_type) is not str or icon_type not in allowed_types:
        return None
    box = normalize_box(candidate.get("bbox"))
    if box is None:
        return None
    return icon_type, box


def _intersection_over_union(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
) -> float:
    first_x, first_y, first_width, first_height = first
    second_x, second_y, second_width, second_height = second
    overlap_width = max(
        0.0,
        min(first_x + first_width, second_x + second_width) - max(first_x, second_x),
    )
    overlap_height = max(
        0.0,
        min(first_y + first_height, second_y + second_height) - max(first_y, second_y),
    )
    overlap = overlap_width * overlap_height
    union = first_width * first_height + second_width * second_height - overlap
    return overlap / union if union > 0.0 else 0.0


def _centre_distance(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
) -> float:
    first_centre = (first[0] + first[2] / 2.0, first[1] + first[3] / 2.0)
    second_centre = (second[0] + second[2] / 2.0, second[1] + second[3] / 2.0)
    return math.hypot(first_centre[0] - second_centre[0], first_centre[1] - second_centre[1])


def matching_candidate_index(
    original_candidate: Any,
    refreshed_candidates: Sequence[Any],
    allowed_types: frozenset[str] = ALLOWED_ELEMENT_TYPES,
) -> int | None:
    """Find the sole safe refreshed index corresponding to an old candidate.

    ``None`` is returned for an invalid original, a non-sequence refresh, a
    malformed refreshed candidate, no geometric match, or more than one
    match.  Every refreshed entry must satisfy the same four-label and bbox
    contract; a valid entry with a different label is simply not eligible for
    this exact-type match.

    The old list position is never consulted.  A match requires the same exact
    label, IoU >= :data:`MIN_CANDIDATE_IOU`, and normalized Euclidean centre
    distance <= :data:`MAX_CANDIDATE_CENTER_DISTANCE`.
    """

    original = _candidate_geometry(original_candidate, allowed_types)
    if original is None:
        return None
    original_type, original_box = original

    if isinstance(refreshed_candidates, (str, bytes, bytearray)) or not isinstance(refreshed_candidates, Sequence):
        return None

    matches: list[int] = []
    for index, candidate in enumerate(refreshed_candidates):
        parsed = _candidate_geometry(candidate, allowed_types)
        if parsed is None:
            return None
        candidate_type, candidate_box = parsed
        if candidate_type != original_type:
            continue
        if (
            _intersection_over_union(original_box, candidate_box) >= MIN_CANDIDATE_IOU
            and _centre_distance(original_box, candidate_box) <= MAX_CANDIDATE_CENTER_DISTANCE
        ):
            matches.append(index)
            if len(matches) > 1:
                # Ambiguity is unsafe even if a later candidate is malformed;
                # stop without exposing a guessed index.
                return None

    return matches[0] if len(matches) == 1 else None


__all__ = [
    "MAX_CANDIDATE_CENTER_DISTANCE",
    "MIN_CANDIDATE_IOU",
    "matching_candidate_index",
]
