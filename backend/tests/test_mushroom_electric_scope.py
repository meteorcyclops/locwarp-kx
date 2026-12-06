"""Hardware-free acceptance tests for the five-element electric scope."""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock

from core.mushroom_navigation import ALLOWED_ELEMENT_TYPES, candidate_for_index
from core.mushroom_session import MushroomFinderService
from core.mushroom_targets import TARGET_SCOPE, classify_four_elements, classify_target_scope


def _line(text: str, *, confidence: float = 1.0, y: float = 0.1) -> dict:
    return {
        "text": text,
        "confidence": confidence,
        "x": 0.10,
        "y": y,
        "width": 0.35,
        "height": 0.03,
    }


def _details(label: str, *, confidence: float = 1.0) -> dict:
    return {
        "width": 1179,
        "height": 2556,
        "lines": [
            _line(label, confidence=confidence, y=0.10),
            _line("總工作量", y=0.30),
            _line("參加", y=0.40),
        ],
    }


class ElectricScopeTests(unittest.TestCase):
    def test_canonical_scope_has_five_types_and_old_import_is_compatible(self) -> None:
        self.assertEqual(TARGET_SCOPE, ("fire", "crystal", "water", "poison", "electric"))
        self.assertIs(classify_four_elements, classify_target_scope)

    def test_large_electric_chinese_and_english_spacing_is_target(self) -> None:
        for label in ("大 電蘑菇", "大　電氣 蘑菇", "Large Electric Mushroom"):
            with self.subTest(label=label):
                result = classify_target_scope(_details(label))
                self.assertEqual(result["outcome"], "found", result)
                self.assertEqual(result["target_scope"], list(TARGET_SCOPE))
                self.assertEqual(result["items"][0]["type"], "electric")
                self.assertTrue(result["items"][0]["target"])

    def test_normal_and_color_electric_candidates_are_not_targets(self) -> None:
        for label in ("普通 電蘑菇", "大 紅色蘑菇"):
            with self.subTest(label=label):
                result = classify_target_scope(_details(label))
                self.assertEqual(result["outcome"], "no_target", result)
                self.assertFalse(result["items"][0]["target"])

    def test_low_confidence_electric_label_remains_unknown(self) -> None:
        result = classify_target_scope(_details("大 電蘑菇", confidence=0.89))
        self.assertEqual(result["outcome"], "unknown", result)
        self.assertEqual(result["reason"], "low_confidence_mushroom_label")
        self.assertFalse(any(item.get("target") is True for item in result["items"]))

    def test_candidate_navigation_accepts_electric_without_promoting_size(self) -> None:
        self.assertIn("electric", ALLOWED_ELEMENT_TYPES)
        detection = {
            "screen_state": "map",
            "candidates": [{
                "type": "electric",
                "score": 0.95,
                "bbox": {"x": 0.30, "y": 0.40, "width": 0.10, "height": 0.08},
            }],
        }
        candidate = candidate_for_index(detection, 0, profile={}, frame_hash="f" * 64)
        self.assertEqual(candidate["type"], "electric")
        self.assertEqual(candidate["frame_hash"], "f" * 64)
        self.assertFalse(candidate["size_verified"])
        self.assertEqual(candidate["tap"], {"x": 0.35, "y": 0.44})


class SessionFiveTargetTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _cities() -> list[dict]:
        return [
            {"id": f"city-{index}", "name": f"City {index}", "lat": 25.0 + index * 0.01, "lng": 121.0}
            for index in range(5)
        ]

    async def _run_with_types(self, types: list[str]) -> MushroomFinderService:
        values = iter(types)

        def classifier(_ocr, **_kwargs):
            mushroom_type = next(values)
            return {
                "outcome": "found",
                "screen_state": "mushroom_details",
                "reason": "synthetic_target",
                "items": [{
                    "size": "large",
                    "type": mushroom_type,
                    "target": True,
                    "bbox": [0.1, 0.1, 0.2, 0.1],
                }],
                "density_count": None,
            }

        service = MushroomFinderService(classifier=classifier, clock=lambda: 100.0)
        await service.preview(
            self._cities(),
            {"max_cities": 5, "max_points": 5, "points_per_city": 1, "max_duration_seconds": 30},
        )
        service._dry_run = True
        service._sleep = AsyncMock()
        await service._run_points(service._plan, None, 0, 3)
        return service

    async def test_all_five_unique_targets_stop_with_scope_completion(self) -> None:
        service = await self._run_with_types(["fire", "crystal", "water", "poison", "electric"])
        self.assertEqual(len(service._results), 5)
        self.assertEqual(service._state, "completed")
        self.assertEqual(service._reason, "all_target_scope_seen_in_synthetic_fixtures")

    async def test_four_targets_do_not_stop_before_electric(self) -> None:
        service = await self._run_with_types(["fire", "crystal", "water", "poison", "fire"])
        self.assertEqual(len(service._results), 5)
        self.assertEqual(service._state, "completed")
        self.assertEqual(service._reason, "dry_run_complete")


if __name__ == "__main__":
    unittest.main()
