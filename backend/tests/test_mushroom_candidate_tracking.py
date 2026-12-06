"""Pure regression tests for matching mushroom candidates after a refresh."""

from __future__ import annotations

import unittest

from core.mushroom_candidate_tracking import matching_candidate_index


def _candidate(
    icon_type: str = "fire",
    *,
    x: float = 0.30,
    y: float = 0.30,
    width: float = 0.10,
    height: float = 0.08,
) -> dict[str, object]:
    return {
        "type": icon_type,
        "score": 0.91,
        "bbox": {"x": x, "y": y, "width": width, "height": height},
        "size_verified": False,
    }


class MushroomCandidateTrackingTests(unittest.TestCase):
    def test_reordered_candidates_use_geometry_not_old_index(self) -> None:
        original = _candidate("fire")
        refreshed = [_candidate("crystal", x=0.70), _candidate("fire", x=0.315)]

        self.assertEqual(matching_candidate_index(original, refreshed), 1)

    def test_small_animation_shift_still_matches(self) -> None:
        original = _candidate()
        refreshed = [_candidate(x=0.318, y=0.306)]

        self.assertEqual(matching_candidate_index(original, refreshed), 0)

    def test_disappeared_candidate_returns_none(self) -> None:
        self.assertIsNone(matching_candidate_index(_candidate(), []))

    def test_two_equally_close_candidates_are_ambiguous(self) -> None:
        original = _candidate()
        refreshed = [_candidate(x=0.312), _candidate(x=0.320)]

        self.assertIsNone(matching_candidate_index(original, refreshed))

    def test_different_type_cannot_match_by_geometry(self) -> None:
        original = _candidate("fire")
        refreshed = [_candidate("water")]

        self.assertIsNone(matching_candidate_index(original, refreshed))

    def test_invalid_original_bbox_fails_closed(self) -> None:
        original = _candidate(width=-0.01)

        self.assertIsNone(matching_candidate_index(original, [_candidate()]))

    def test_invalid_recognized_refreshed_bbox_fails_closed(self) -> None:
        original = _candidate()
        refreshed = [_candidate(width=1.1)]

        self.assertIsNone(matching_candidate_index(original, refreshed))

    def test_adjacent_far_candidate_is_not_borrowed(self) -> None:
        original = _candidate()
        refreshed = [_candidate(x=0.48)]

        self.assertIsNone(matching_candidate_index(original, refreshed))

    def test_close_candidate_with_unknown_type_is_not_eligible(self) -> None:
        original = _candidate("fire")
        refreshed = [{**_candidate("mushroom"), "bbox": original["bbox"]}]

        self.assertIsNone(matching_candidate_index(original, refreshed))

    def test_malformed_refreshed_entry_fails_closed(self) -> None:
        original = _candidate()

        self.assertIsNone(matching_candidate_index(original, [None, _candidate(x=0.31)]))

    def test_nonfinite_bbox_fails_closed(self) -> None:
        original = _candidate()
        refreshed = [_candidate(x=float("nan"))]

        self.assertIsNone(matching_candidate_index(original, refreshed))

    def test_non_sequence_refresh_fails_closed(self) -> None:
        self.assertIsNone(matching_candidate_index(_candidate(), {"0": _candidate()}))


if __name__ == "__main__":
    unittest.main()
