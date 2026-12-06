"""Offline tests for calibrated ordinary-petal label ROI recovery."""

import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image


SCRIPTS = Path(__file__).parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import petal_probe as probe  # noqa: E402


FLOWERS = probe.FLOWERS
COL_X = probe.COL_X
ROW_GAP = probe.ROW_GAP


def line(text, x, y, *, confidence=1.0, width=.04, height=.018):
    return {"text": str(text), "x": x, "y": y, "confidence": confidence,
            "width": width, "height": height}


class OCRFixture:
    def __init__(self, *, missing=(), low_conf=(), rare=None, misaligned=None,
                 duplicate=None, no_grid=False, base=.691, recover=True):
        self.missing = set(missing)
        self.low_conf = set(low_conf)
        self.rare = rare
        self.misaligned = misaligned
        self.duplicate = duplicate
        self.no_grid = no_grid
        self.base = base
        self.recover = recover
        self.label_roi_calls = []

    def _label_position(self, flower):
        index = FLOWERS.index(flower)
        y = self.base + (ROW_GAP if flower == "藍色花瓣" else 0)
        x = COL_X[flower] - .072
        if flower == self.misaligned:
            x += .10
        return x, y

    def _full(self):
        lines = [line("大家一起", .73, .235, width=.04),
                 line("步行距離", .20, .27, confidence=.98)]
        for flower in FLOWERS:
            if flower in self.missing:
                continue
            x, y = self._label_position(flower)
            confidence = .88 if flower in self.low_conf else .98
            lines.append(line(flower, x, y, confidence=confidence, width=.144))
            lines.append(line("84", COL_X[flower] - .02, y - .048,
                              confidence=.98))
        # Keep a number in the missing label's normal slot: it must only pair
        # after a literal label is recovered, never create a card by itself.
        for flower in self.missing:
            _, y = self._label_position(flower)
            lines.append(line("84", COL_X[flower] - .02, y - .048,
                              confidence=.98))
        if self.rare:
            _, y = self._label_position(self.rare)
            lines.append(line("黃色洋桔梗", COL_X[self.rare] - .09, y,
                              confidence=.98, width=.18))
        if self.duplicate:
            x, y = self._label_position(self.duplicate)
            lines.append(line(self.duplicate, x + .03, y,
                              confidence=.98, width=.144))
        if self.no_grid:
            lines = [item for item in lines if item["text"] != "步行距離"]
        return {"width": 1179, "height": 2556, "roi_supported": True,
                "lines": lines}

    def _label_roi(self, roi):
        center = (roi[0] + probe.LABEL_ROI_WIDTH / 2,
                  roi[1] + .023)
        candidates = [
            flower for flower in FLOWERS
            if abs(center[0] - COL_X[flower]) <= .01
            and abs(center[1] - (self.base + (ROW_GAP if flower == "藍色花瓣" else 0) + .009)) <= .02
        ]
        self.label_roi_calls.append((roi, candidates[0] if len(candidates) == 1 else None))
        if not self.recover or len(candidates) != 1:
            return {"width": 1179, "height": 2556, "lines": []}
        flower = candidates[0]
        x, y = self._label_position(flower)
        return {"width": 1179, "height": 2556,
                "lines": [line(flower, x, y, confidence=.96, width=.144)]}

    def __call__(self, _helper, _out, roi=None):
        if roi is None:
            return self._full()
        if abs(roi[2] - probe.LABEL_ROI_WIDTH) < .001:
            return self._label_roi(roi)
        if abs(roi[0] - .55) < .02:
            return {"width": 1179, "height": 2556,
                    "lines": [line("84", .58, .23, confidence=.98)]}
        # Count ROIs are deliberately stable and agree with the full frame.
        return {"width": 1179, "height": 2556,
                "lines": [line("84", roi[0], roi[1], confidence=.98)]}


class FakeScreenshot:
    async def get_screenshot(self):
        image = Image.new("RGB", (1179, 2556), (230, 245, 242))
        data = io.BytesIO()
        image.save(data, format="PNG")
        return data.getvalue()


class PetalLabelRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def capture(self, fixture):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "frame.png"
            with patch.object(probe, "run_ocr", side_effect=fixture), \
                    patch.object(probe, "read_menu", wraps=probe.read_menu) as read_menu:
                menu = (await probe.capture(FakeScreenshot(), "unused", output))["menu"]
            return menu, read_menu.call_count, fixture.label_roi_calls

    async def test_yellow_missing_or_low_confidence_label_is_recovered(self):
        for mode, kwargs in (("missing", {"missing": ("黃色花瓣",)}),
                             ("low_conf", {"low_conf": ("黃色花瓣",)})):
            with self.subTest(mode=mode):
                menu, read_calls, roi_calls = await self.capture(OCRFixture(**kwargs))
                self.assertIn("黃色花瓣", menu["cards"])
                self.assertEqual(menu["cards"]["黃色花瓣"]["count"], 84)
                self.assertEqual(menu["cards"]["黃色花瓣"]["full_frame_count"], 84)
                self.assertTrue(menu["cards"]["黃色花瓣"]["count_confirmed"])
                self.assertEqual(read_calls, 2)  # initial parse + one merged parse
                self.assertEqual([flower for _, flower in roi_calls], ["黃色花瓣"])

    async def test_recovery_supports_each_flower_at_normal_and_scrolled_rows(self):
        for base in (.691, .570):
            for missing in FLOWERS:
                with self.subTest(base=base, missing=missing):
                    menu, read_calls, roi_calls = await self.capture(
                        OCRFixture(missing=(missing,), base=base))
                    self.assertIn(missing, menu["cards"])
                    self.assertEqual(menu["cards"][missing]["count"], 84)
                    self.assertEqual(read_calls, 2)
                    self.assertEqual([flower for _, flower in roi_calls], [missing])

    async def test_rare_misaligned_duplicate_and_no_grid_never_supplement(self):
        cases = (
            ("rare", OCRFixture(missing=("黃色花瓣",), rare="黃色花瓣")),
            ("misaligned", OCRFixture(missing=("黃色花瓣",), misaligned="白色花瓣")),
            ("duplicate", OCRFixture(missing=("黃色花瓣",), duplicate="白色花瓣")),
            ("no_grid", OCRFixture(missing=("黃色花瓣",), no_grid=True)),
        )
        for name, fixture in cases:
            with self.subTest(case=name):
                menu, read_calls, roi_calls = await self.capture(fixture)
                self.assertNotIn("黃色花瓣", menu["cards"])
                self.assertEqual(read_calls, 1)
                self.assertEqual(roi_calls, [])

    async def test_number_alone_does_not_create_a_card_or_change_other_counts(self):
        fixture = OCRFixture(missing=("黃色花瓣",), recover=False)
        menu, read_calls, roi_calls = await self.capture(fixture)
        self.assertNotIn("黃色花瓣", menu["cards"])
        self.assertEqual(menu["cards"]["白色花瓣"]["count"], 84)
        self.assertEqual(menu["cards"]["紅色花瓣"]["count"], 84)
        self.assertEqual(menu["cards"]["藍色花瓣"]["count"], 84)
        self.assertEqual(read_calls, 1)
        self.assertEqual(len(roi_calls), 1)
        self.assertEqual(roi_calls[0][1], "黃色花瓣")

    async def test_low_confidence_typo_requires_exact_high_confidence_roi_not_an_alias(self):
        class TypoFixture(OCRFixture):
            def _full(self):
                result = super()._full()
                x, y = self._label_position('藍色花瓣')
                result['lines'].append(line('衁色花瓣', x, y, confidence=.5, width=.144))
                return result
        recovered, _, _ = await self.capture(TypoFixture(missing=('藍色花瓣',)))
        self.assertEqual(recovered['cards']['藍色花瓣']['count'], 84)
        unknown, _, _ = await self.capture(TypoFixture(missing=('藍色花瓣',), recover=False))
        self.assertNotIn('藍色花瓣', unknown['cards'])


if __name__ == "__main__":
    unittest.main()
