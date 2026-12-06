"""Offline batching/timing regressions for the petal probe."""

import asyncio
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
import petal_probe as probe  # noqa: E402


def text(value, x, y, width=.04, height=.018):
    return {"text": str(value), "x": x, "y": y, "width": width,
            "height": height, "confidence": 1}


class BatchOCR:
    def __init__(self):
        self.calls = []

    def __call__(self, _helper, _out, roi=None, rois=None):
        self.calls.append((roi, rois))
        if roi is None and rois is None:
            lines = [text("大家一起", .73, .235),
                     text("步行距離", .20, .27),
                     text(4, .58, .23)]
            for x, flower in ((.20, "白色花瓣"), (.50, "黃色花瓣"),
                              (.80, "紅色花瓣"), (.20, "藍色花瓣")):
                y = .691 if flower != "藍色花瓣" else .928
                lines.extend((text(flower, x-.072, y, .144),
                              text(4, x-.02, y-.048)))
            return {"width": 1179, "height": 2556, "roi_supported": True,
                    "lines": lines}
        self.assert_batch(rois)
        # ``run_ocr`` unwraps the helper's {"batch": [...]} protocol before
        # returning, so this mock returns the same Python-level contract.
        return [self._roi_result(item) for item in rois]

    @staticmethod
    def assert_batch(rois):
        if not isinstance(rois, list) or not rois:
            raise AssertionError("expected a non-empty ROI batch")

    @staticmethod
    def _roi_result(roi):
        x, y, width, height = roi
        if abs(x - .55) < .02:
            return {"lines": [text(4, .58, .23)]}
        return {"lines": [text(4, x, y)]}


class Screenshot:
    async def get_screenshot(self):
        await asyncio.sleep(.002)
        data = io.BytesIO()
        Image.new("RGB", (1179, 2556), (230, 245, 242)).save(data, format="PNG")
        return data.getvalue()


class PetalProbePerfTests(unittest.IsolatedAsyncioTestCase):
    async def test_secondary_rois_are_batched_and_timings_keep_capture_age(self):
        fixture = BatchOCR()
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(probe, "run_ocr", side_effect=fixture):
            result = await probe.capture(Screenshot(), "unused",
                                         Path(folder) / "frame.png")

        # Full frame plus one primary and one narrow batch: no per-card helper
        # process fan-out, while low-count corroboration remains intact.
        self.assertEqual(len(fixture.calls), 3)
        self.assertIsNone(fixture.calls[0][0])
        self.assertTrue(all(rois is not None for _, rois in fixture.calls[1:]))
        self.assertEqual(result["observed_at"], result["capture_started"])
        self.assertLessEqual(result["capture_started"], result["captured_at"])
        self.assertLessEqual(result["analysis_started"], result["analysis_finished"])
        self.assertGreater(result["ocr_duration_ms"], 0)
        self.assertGreaterEqual(result["total_duration_ms"], result["ocr_duration_ms"])
        for card in result["menu"]["cards"].values():
            self.assertEqual(card["count"], 4)
            self.assertTrue(card["count_confirmed"])


if __name__ == "__main__":
    unittest.main()
