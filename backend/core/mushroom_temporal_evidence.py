"""Read-only per-candidate temporal support, never a target or gesture verdict."""
from collections.abc import Mapping
from copy import deepcopy
import math

from core.mushroom_candidate_tracking import matching_candidate_index
from core.mushroom_candidate_tracking import _intersection_over_union, _centre_distance
from core.mushroom_navigation import normalize_box
from core.mushroom_marker_objects import METHOD as MARKER_METHOD


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def temporal_review_clues(frames, *, observation_verified):
    """Publish only mutually unique, same-epoch review objects from two frames.

    No template label/score/tap coordinate may cross this channel. A rejected
    match remains in raw diagnostics instead of becoming a new-point result.
    """
    if observation_verified is not True or not isinstance(frames, list) or len(frames) != 2:
        return []
    contexts = [frame.get('context') if isinstance(frame, Mapping) else None for frame in frames]
    if not all(isinstance(c, Mapping) for c in contexts):
        return []
    times = [frame.get('captured_at') for frame in frames]
    old, new = contexts
    if not (all(_finite(t) for t in times) and times[0] < times[1]
            and all(c.get('source') == 'phone' and c.get('app_verified') is True
                    and isinstance(c.get('device_udid'), str) and bool(c['device_udid'].strip())
                    and c.get('device_udid') == c.get('expected_udid')
                    and type(c.get('location_epoch')) is int and type(c.get('expected_epoch')) is int
                    and c['location_epoch'] == c['expected_epoch'] and _finite(c.get('gps_ack_at'))
                    for c in contexts)
            and all(old.get(k) == new.get(k) for k in ('device_udid', 'location_epoch', 'gps_ack_at'))
            and all(c.get('captured_at') == t and c['gps_ack_at'] <= t for c, t in zip(contexts, times))):
        return []
    collections = []
    for frame in frames:
        detection = frame.get('icon_detection')
        diagnostics = detection.get('diagnostics') if isinstance(detection, Mapping) else None
        clues = diagnostics.get('marked_objects') if isinstance(diagnostics, Mapping) else None
        if not isinstance(clues, list) or len(clues) > 12:
            return []
        parsed = []
        for clue in clues:
            if (not isinstance(clue, Mapping) or clue.get('method') != MARKER_METHOD
                    or clue.get('review_only') is not True or clue.get('tap_allowed') is not False
                    or clue.get('size_verified') is not False):
                return []
            box = normalize_box(clue.get('bbox'))
            if box is None:
                return []
            parsed.append((clue, box))
        collections.append(parsed)
    previous, current = collections
    def matches(box, values):
        return [i for i, (_, other) in enumerate(values)
                if _intersection_over_union(box, other) >= .45 and _centre_distance(box, other) <= .08]
    kept = []
    for index, (clue, box) in enumerate(current):
        match = matches(box, previous)
        if len(match) != 1 or matches(previous[match[0]][1], current) != [index]:
            continue
        kept.append({
            'bbox': dict(zip(('x', 'y', 'width', 'height'), box)),
            'method': MARKER_METHOD, 'review_only': True,
            'tap_allowed': False, 'size_verified': False,
            'edge_clipped': clue.get('edge_clipped') is True,
            'temporal_evidence': {'method': 'same_epoch_mutual_review_v1',
                                  'consistent': True, 'frame_count': 2},
        })
    return kept


def temporal_candidates(candidates, frames, *, observation_verified):
    """Annotate copies only after the caller's fresh, clear, same-epoch map gate.

    Mutual unique matching prevents borrowing one old object for two new ones.
    Equal image hashes are allowed: distinct capture times can show a still map.
    This is consistency, not proof of a mushroom, element, size or exact location.
    """
    copied = deepcopy(candidates)
    valid = observation_verified is True and isinstance(frames, list) and len(frames) == 2
    previous = []
    if valid:
        first, last = frames
        contexts = [f.get('context') if isinstance(f, Mapping) else None for f in frames]
        valid = all(isinstance(c, Mapping) for c in contexts)
        if valid:
            old, new = contexts
            times = [f.get('captured_at') for f in frames]
            valid = (all(_finite(t) for t in times) and times[0] < times[1]
                     and all(c.get('source') == 'phone' and c.get('app_verified') is True
                             and isinstance(c.get('device_udid'), str) and bool(c['device_udid'].strip())
                             and c.get('device_udid') == c.get('expected_udid')
                             and type(c.get('location_epoch')) is int
                             and type(c.get('expected_epoch')) is int
                             and c.get('location_epoch') == c.get('expected_epoch')
                             and _finite(c.get('gps_ack_at')) for c in contexts)
                     and all(old.get(k) == new.get(k) for k in ('device_udid', 'location_epoch', 'gps_ack_at'))
                     and all(c.get('captured_at') == t and c['gps_ack_at'] <= t for c, t in zip(contexts, times)))
            first_detection, last_detection = first.get('icon_detection'), last.get('icon_detection')
            previous = first_detection.get('candidates') if isinstance(first_detection, Mapping) else None
            current = last_detection.get('candidates') if isinstance(last_detection, Mapping) else None
            valid = valid and isinstance(previous, list) and current == candidates
    for index, candidate in enumerate(copied):
        if not isinstance(candidate, dict):
            continue
        match = matching_candidate_index(candidate, previous) if valid else None
        consistent = match is not None and matching_candidate_index(previous[match], candidates) == index
        candidate['temporal_evidence'] = {
            'method': 'same_epoch_mutual_match_v1',
            'consistent': consistent,
            'frame_count': 2 if valid else 0,
        }
    return copied
