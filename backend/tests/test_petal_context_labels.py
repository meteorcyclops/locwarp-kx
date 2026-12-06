"""Focused regressions for the bounded contextual label retry.

The observer and OCR batch runner are mocked.  These tests do not open the
saved image, start an OCR process, contact a phone, or infer a flower from a
grid position.
"""

from copy import deepcopy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch


SOURCE = Path(__file__).parents[2]
sys.path[:0] = [str(SOURCE / "scripts"), str(SOURCE / "backend")]

import petal_catalog_probe as probe  # noqa: E402
import petal_probe  # noqa: E402
import petal_zero  # noqa: E402


NAME = "藍色花瓣"
ROW_Y = 0.7950581394612919


def _line(text, confidence=1.0):
    return {
        "text": text,
        "confidence": confidence,
        "x": 0.1243261,
        "y": 0.7874,
        "width": 0.1418,
        "height": 0.0156,
    }


def _slot(*, raw=True, count=19, count_confidence=1.0):
    slot = {
        "name": None,
        "column": 0,
        "row_y": ROW_Y,
        "state": "unread",
        "identity_confidence": 0,
        "count": count,
        "confidence": count_confidence,
        "count_confirmed": True if isinstance(count, int) else False,
        "count_status": "confirmed" if isinstance(count, int) else "unread",
        "count_conflict": False,
        "count_candidates": [count] if isinstance(count, int) else [],
        "count_source": "badge_roi" if isinstance(count, int) else "unread",
        "count_roi": [0.205, ROW_Y - 0.070, 0.140, 0.040],
        "tap": [0.20, ROW_Y],
    }
    if raw:
        slot.update(
            raw_label=NAME,
            raw_label_bbox=[0.1225, 0.7861, 0.2705, 0.8040],
            raw_label_confidence=0.3000000119,
        )
    return slot


def _catalog(slot):
    return {"valid": True, "cards": {}, "slots": [slot]}


def _refined_catalog():
    slot = _slot()
    slot.update(
        name=NAME,
        state="read",
        identity_confidence=1.0,
        label_bbox=[0.1243, 0.7872, 0.2661, 0.8028],
    )
    card = {
        "count": 19,
        "confidence": 1.0,
        "identity_confidence": 1.0,
        "count_confirmed": True,
        "count_status": "confirmed",
        "count_candidates": [19],
        "count_source": "badge_roi",
        "tap": [0.20, ROW_Y],
        "bbox": [0.05, 0.625, 0.35, 0.830],
        "action_safe": True,
        "tap_safe": True,
        "row_y": ROW_Y,
        "column": 0,
        "slot_state": "read",
    }
    return {"valid": True, "cards": {NAME: card}, "slots": [slot]}


def _frame():
    return {
        "ocr": {"lines": []},
        "menu": {},
        "total_duration_ms": 0.0,
        "ocr_duration_ms": 0.0,
    }


class ContextLabelTests(IsolatedAsyncioTestCase):
    async def _observe(self, slot, contextual_lines, *, refined=False):
        frame = _frame()
        phone = SimpleNamespace(
            ocr=object(),
            observe_catalog_base=AsyncMock(return_value=frame),
        )
        # First result is the existing narrow/local label cell.  The second
        # result is the contextual retry; a real promotion must add its exact
        # literal to a fresh parse_catalog call.
        batch = AsyncMock(side_effect=[
            [{"lines": [_line(NAME, 0.5)]}],
            [{"lines": contextual_lines}],
        ])
        parsed = [_catalog(deepcopy(slot))]
        if refined:
            parsed.append(_refined_catalog())
        with patch.object(probe, "parse_catalog", side_effect=parsed) as parse, \
             patch.object(petal_probe, "run_ocr_batch", batch), \
             patch.object(petal_zero, "zero_badge", return_value=None):
            result = await probe.observe_catalog(
                phone, "saved-frame.png", inventory_only=True,
                refine_names=True,
            )
        return result, parse, batch

    def test_context_roi_is_same_cell_with_bounded_vertical_context(self):
        slot = _slot()
        self.assertEqual(
            probe._context_label_roi(slot),
            (0.05, ROW_Y - 0.036, 0.300, 0.075),
        )

    async def test_weak_raw_label_and_count19_promote_only_matching_context_literal(self):
        result, parse, batch = await self._observe(
            _slot(), [_line(NAME, 1.0)], refined=True,
        )
        self.assertIn(NAME, result["catalog"]["cards"])
        self.assertEqual(batch.await_count, 2)
        self.assertEqual(batch.await_args_list[0].args[2][0][3], 0.054)
        self.assertEqual(batch.await_args_list[1].args[2][0],
                         (0.05, ROW_Y - 0.036, 0.300, 0.075))
        self.assertEqual(parse.call_count, 2)
        added_lines = parse.call_args_list[1].args[0]["lines"]
        self.assertEqual([line["text"] for line in added_lines], [NAME])
        self.assertEqual(added_lines[0]["confidence"], 1.0)

    async def test_context_weak_label_is_rejected_without_added_literal(self):
        result, parse, batch = await self._observe(
            _slot(), [_line(NAME, 0.5)],
        )
        self.assertNotIn(NAME, result["catalog"]["cards"])
        self.assertEqual(batch.await_count, 2)
        self.assertEqual(parse.call_count, 1)

    async def test_context_different_literal_is_rejected_without_guessing(self):
        result, parse, batch = await self._observe(
            _slot(), [_line("紅色花瓣", 1.0)],
        )
        self.assertNotIn(NAME, result["catalog"]["cards"])
        self.assertEqual(batch.await_count, 2)
        self.assertEqual(parse.call_count, 1)

    async def test_multiple_context_text_lines_are_rejected(self):
        result, parse, batch = await self._observe(
            _slot(), [_line(NAME, 1.0), _line("紅色花瓣", 1.0)],
        )
        self.assertNotIn(NAME, result["catalog"]["cards"])
        self.assertEqual(batch.await_count, 2)
        self.assertEqual(parse.call_count, 1)

    async def test_no_raw_label_or_unknown_count_does_not_schedule_context_retry(self):
        cases = (
            ("no raw label", _slot(raw=False, count=19)),
            ("unknown count", _slot(raw=True, count=None)),
        )
        for label, slot in cases:
            with self.subTest(label=label):
                result, parse, batch = await self._observe(
                    slot, [_line(NAME, 1.0)],
                )
                self.assertNotIn(NAME, result["catalog"]["cards"])
                self.assertEqual(batch.await_count, 1)
                self.assertEqual(parse.call_count, 1)


if __name__ == "__main__":
    import unittest

    unittest.main()
