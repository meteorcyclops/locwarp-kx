"""Regression tests for the non-consuming inventory refinement passes.

These tests deliberately replace both the saved-frame observer and OCR batch
runner.  They exercise only the merge policy: no phone, WDA session, worker,
or image/OCR process is started.
"""

from copy import deepcopy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch


SOURCE = Path(__file__).parents[2]
sys.path[:0] = [str(SOURCE / "scripts"), str(SOURCE / "backend")]

import petal_catalog_probe as probe  # noqa: E402
import petal_probe  # noqa: E402
import petal_zero  # noqa: E402


NAME = "白色花瓣"


def _frame():
    return {
        "ocr": {"lines": []},
        "menu": {},
        "total_duration_ms": 0.0,
        "ocr_duration_ms": 0.0,
    }


def _reading(value=None, confidence=1.0):
    if value is None:
        return {"lines": []}
    return {
        "lines": [{
            "text": str(value),
            "confidence": confidence,
            "x": 0.24,
            "y": 0.64,
            "width": 0.03,
            "height": 0.012,
        }]
    }


def _catalog(count, *, status="observed", confirmed=False):
    card = {
        "name": NAME,
        "column": 0,
        "row_y": 0.70,
        "count": count,
        "confidence": 1.0 if count is not None else 0.0,
        "count_confirmed": confirmed,
        "count_status": status,
        "count_conflict": status == "conflict",
        "count_candidates": [count] if isinstance(count, int) else [],
        "count_source": "full_frame" if count is not None else "unread",
        "tap": [0.20, 0.70],
    }
    return {
        "valid": True,
        "cards": {NAME: card},
        "slots": [deepcopy(card)],
    }


def _phone(frame):
    return SimpleNamespace(
        ocr=object(),
        observe_catalog_base=AsyncMock(return_value=frame),
    )


class InventoryRefineTests(IsolatedAsyncioTestCase):
    async def _observe(self, catalog, readings):
        phone = _phone(_frame())
        # ``run_ocr_batch`` returns one reading per requested ROI.  These
        # scenarios have exactly one slot, so each scripted turn is a
        # one-element aligned batch rather than a bare OCR dictionary.
        batch = AsyncMock(side_effect=[[reading] for reading in readings])
        with patch.object(probe, "parse_catalog", return_value=catalog), \
             patch.object(petal_probe, "run_ocr_batch", batch), \
             patch.object(petal_zero, "zero_badge", return_value=None):
            result = await probe.observe_catalog(
                phone, "saved-frame.png", inventory_only=True,
                refine_names=False,
            )
        return result, phone, batch

    async def test_full9_wide9_never_reaches_narrow_crop(self):
        """A complete first pass must protect a real orchid/9 from .110 crop."""
        result, phone, batch = await self._observe(
            _catalog(9), [_reading(9)],
        )
        card = result["catalog"]["cards"][NAME]
        self.assertEqual(card["count"], 9)
        self.assertTrue(card["count_confirmed"])
        self.assertEqual(batch.await_count, 1)
        rois = batch.await_args.args[2]
        self.assertEqual(len(rois), 1)
        self.assertAlmostEqual(rois[0][2], 0.140)
        self.assertNotAlmostEqual(rois[0][2], 0.110)
        phone.observe_catalog_base.assert_awaited_once_with("saved-frame.png")

    async def test_full2_blank_wide_then_narrow2_confirms_same_frame(self):
        """A blank wide read keeps the witness; same-value narrow read confirms it."""
        result, _, batch = await self._observe(
            _catalog(2), [_reading(), _reading(2)],
        )
        card = result["catalog"]["cards"][NAME]
        self.assertEqual(card["count"], 2)
        self.assertTrue(card["count_confirmed"])
        self.assertEqual(card["count_status"], "confirmed")
        self.assertEqual(batch.await_count, 2)
        first_rois = batch.await_args_list[0].args[2]
        second_rois = batch.await_args_list[1].args[2]
        self.assertAlmostEqual(first_rois[0][2], 0.140)
        self.assertAlmostEqual(second_rois[0][2], 0.110)

    async def test_blank_never_promotes_zero(self):
        """No numeric witness and no zero-shape evidence remain unknown."""
        result, _, batch = await self._observe(
            _catalog(None, status="unread"), [_reading(), _reading()],
        )
        card = result["catalog"]["cards"][NAME]
        self.assertIsNone(card["count"])
        self.assertFalse(card["count_confirmed"])
        self.assertEqual(card["count_status"], "unread")
        self.assertNotEqual(card.get("count_source"), "zero_glyph")
        self.assertEqual(batch.await_count, 2)


class InventoryMergeTests(TestCase):
    def test_full73_blank_then3_is_conflict_and_not_confirmed(self):
        card = {
            "count": 73,
            "confidence": 1.0,
            "count_confirmed": False,
            "count_status": "observed",
            "count_candidates": [73],
        }
        slot = {}
        probe._merge_count(card, slot, None, 0.0)
        self.assertIsNone(card["count"])
        self.assertFalse(card["count_confirmed"])

        probe._merge_count(card, slot, 3, 1.0)
        self.assertIsNone(card["count"])
        self.assertFalse(card["count_confirmed"])
        self.assertEqual(card["count_status"], "conflict")
        self.assertTrue(card["count_conflict"])
        self.assertEqual(card["count_candidates"], [73, 3])


if __name__ == "__main__":
    import unittest

    unittest.main()
