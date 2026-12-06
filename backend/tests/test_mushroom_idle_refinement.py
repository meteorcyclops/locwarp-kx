"""Hardware-independent tests for idle-sheet OCR refinement boundaries."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from core.mushroom_idle_details import (
    idle_details_evidence,
    idle_details_refinement_eligible,
    idle_navigation_evidence,
)
from core.mushroom_observer import ObservationError, _refine_idle_join_from_path
from core.mushroom_targets import classify_four_elements
from tests.test_mushroom_idle_details import _ocr


WIDTH, HEIGHT = 1179, 2556
METADATA = {
    "width": WIDTH,
    "height": HEIGHT,
    "screenshot_hash": "a" * 64,
}
FAKE_FRAME_PATH = Path("frame.png")
FAKE_HELPER = "/app-owned/locwarp-petal-ocr"
JOIN_BBOX = (0.421, 0.670, 0.170, 0.028)


def _with_dimensions(ocr):
    result = deepcopy(ocr)
    result.update(width=WIDTH, height=HEIGHT)
    return result


def _line(text, confidence=0.95, bbox=JOIN_BBOX):
    x, y, width, height = bbox
    return {
        "text": text,
        "confidence": confidence,
        "x": x,
        "y": y,
        "width": width,
        "height": height,
    }


def _join_roi(*, text="參加", confidence=0.95, bbox=JOIN_BBOX,
              width=WIDTH, height=HEIGHT):
    return {
        "width": width,
        "height": height,
        "method": "accurate",
        "compute": "cpu",
        "lines": [_line(text, confidence, bbox)],
    }


class MushroomIdleRefinementTests(unittest.IsolatedAsyncioTestCase):
    def _full_frame(self, *, title="一般 火蘑菇", title_confidence=0.50,
                    join="砂參加", join_confidence=0.30,
                    description="只有不怕火的紅色皮克敏可以摧毀火蘑菇。"):
        return _with_dimensions(_ocr(
            title=title,
            title_confidence=title_confidence,
            join=join,
            join_confidence=join_confidence,
            description=description,
        ))

    async def _refine(self, full, responses):
        runner = AsyncMock(side_effect=responses)
        with patch("core.mushroom_observer._run_ocr_helper", runner):
            refined, diagnostics = await _refine_idle_join_from_path(
                full,
                path=FAKE_FRAME_PATH,
                metadata=METADATA,
                helper=FAKE_HELPER,
            )
        return refined, diagnostics, runner

    def test_raw_low_confidence_fire_idle_geometry_is_refinement_eligible(self):
        full = self._full_frame()
        result = idle_details_refinement_eligible(full)

        self.assertTrue(result["eligible"])
        self.assertFalse(result["valid"])
        self.assertEqual(result["anchors"]["title"][0]["confidence"], 0.5)
        self.assertEqual(result["anchors"]["join"][0]["confidence"], 0.3)

    async def test_two_high_confidence_join_rois_replace_join_only(self):
        full = self._full_frame()
        refined, diagnostics, runner = await self._refine(
            full,
            [_join_roi(), _join_roi()],
        )

        self.assertEqual(diagnostics["status"], "refined")
        self.assertEqual(diagnostics["agreement_count"], 2)
        self.assertEqual(runner.await_count, 2)
        self.assertEqual(
            runner.await_args_list[0].kwargs["arguments"],
            ("--roi", "0.50", "0.65", "0.13", "0.08"),
        )
        self.assertEqual(
            runner.await_args_list[1].kwargs["arguments"],
            ("--roi", "0.49", "0.64", "0.15", "0.10"),
        )
        self.assertEqual(refined["lines"][1]["confidence"], 0.5)
        self.assertEqual(refined["lines"][1]["text"], "一般 火蘑菇")
        self.assertEqual(refined["lines"][3]["text"], "參加")
        self.assertEqual(refined["lines"][3]["confidence"], 0.95)

    async def test_any_bad_roi_keeps_original_join_and_title(self):
        bad_responses = {
            "low_confidence": _join_roi(confidence=0.89),
            "ocr_error": ObservationError("ocr_failed"),
            "text_mismatch": _join_roi(text="加入"),
            "dimension_mismatch": _join_roi(width=WIDTH - 1),
            "wrong_position": _join_roi(bbox=(0.01, 0.01, 0.10, 0.02)),
        }
        for name, bad in bad_responses.items():
            for bad_index in (0, 1):
                with self.subTest(case=name, bad_index=bad_index):
                    full = self._full_frame()
                    responses = [_join_roi(), _join_roi()]
                    responses[bad_index] = bad
                    refined, diagnostics, runner = await self._refine(full, responses)

                    self.assertEqual(diagnostics["status"], "unverified")
                    self.assertEqual(refined, full)
                    self.assertEqual(refined["lines"][1]["confidence"], 0.5)
                    self.assertEqual(refined["lines"][3]["text"], "砂參加")
                    self.assertEqual(refined["lines"][3]["confidence"], 0.3)
                    self.assertGreaterEqual(runner.await_count, 1)

    async def test_noneligible_layout_never_calls_join_roi(self):
        full = self._full_frame(title="一般 灰色蘑菇")
        runner = AsyncMock(return_value=_join_roi())
        with patch("core.mushroom_observer._run_ocr_helper", runner):
            refined, diagnostics = await _refine_idle_join_from_path(
                full,
                path=FAKE_FRAME_PATH,
                metadata=METADATA,
                helper=FAKE_HELPER,
            )

        self.assertEqual(diagnostics, {"status": "skipped"})
        self.assertEqual(refined, full)
        runner.assert_not_awaited()

    def test_navigation_can_be_valid_while_classifier_remains_unknown(self):
        full = self._full_frame(join="參加", join_confidence=1.0)
        navigation = idle_navigation_evidence(full)
        classified = classify_four_elements(full, context={})

        self.assertTrue(navigation["valid"])
        self.assertEqual(classified["outcome"], "unknown")
        self.assertEqual(classified["reason"], "low_confidence_mushroom_label")
        self.assertEqual(full["lines"][1]["confidence"], 0.5)

    async def test_observed_electric_requires_real_join_roi_agreement(self):
        full = self._full_frame(title="大 電蘑菇", title_confidence=1.0,
            description="只有不怕電的黃色皮克敏可以摧毀電蘑菇。")
        self.assertTrue(idle_details_refinement_eligible(full)["eligible"])
        self.assertFalse(idle_details_evidence(full)["valid"])
        self.assertNotEqual(classify_four_elements(full, context={})["outcome"], "found")
        refined, diagnostics, _ = await self._refine(full, [_join_roi(), _join_roi()])
        self.assertEqual(diagnostics["agreement_count"], 2)
        self.assertTrue(idle_details_evidence(refined)["valid"])
        result = classify_four_elements(refined, context={})
        self.assertEqual(result["outcome"], "found")
        self.assertEqual(result["items"][0]["type"], "electric")
        self.assertEqual(refined["lines"][1]["confidence"], 1.0)
        for description in ("只有會游泳的藍色皮克敏可以摧毀水蘑菇。", "未知電蘑菇描述"):
            mismatched = self._full_frame(title="大 電蘑菇", title_confidence=1.0,
                description=description, join="參加", join_confidence=1.0)
            self.assertFalse(idle_details_evidence(mismatched)["valid"])
            self.assertNotEqual(classify_four_elements(mismatched, context={})["outcome"], "found")

    def test_strict_idle_classifier_keeps_scope_and_unknown_prose_closed(self):
        for title, expected in (
            ("一般 火蘑菇", "no_target"),
            ("大型 火蘑菇", "found"),
        ):
            with self.subTest(title=title):
                full = self._full_frame(
                    title=title,
                    title_confidence=1.0,
                    join="參加",
                    join_confidence=1.0,
                )
                self.assertTrue(idle_details_evidence(full)["valid"])
                classified = classify_four_elements(full, context={})
                self.assertEqual(classified["outcome"], expected)
                self.assertEqual(classified["screen_state"], "mushroom_details")

        unknown_prose = self._full_frame(
            title="大型 火蘑菇",
            title_confidence=1.0,
            join="參加",
            join_confidence=1.0,
            description="這是一段未知蘑菇說明。",
        )
        self.assertFalse(idle_details_evidence(unknown_prose)["valid"])
        classified = classify_four_elements(unknown_prose, context={})
        self.assertEqual(classified["outcome"], "unknown")
        self.assertEqual(classified["reason"], "unread_mushroom_label")


if __name__ == "__main__":
    unittest.main()
