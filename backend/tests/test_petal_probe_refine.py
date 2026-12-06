"""Mock OCR pipeline regressions (not a real-device acceptance claim)."""
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).parents[2] / 'scripts'))
import petal_probe as probe


def text(value,x,y,width=.04):
    return dict(text=str(value),x=x,y=y,width=width,height=.018,confidence=1)


class RefineTests(unittest.IsolatedAsyncioTestCase):
    async def capture(self, *, full=4, wide=4, narrow=4, header=None, header_roi=None):
        lines=[text('大家一起',.73,.235),text('步行距離',.20,.27),
               text('白色花瓣',.128,.691,.144),text('黃色花瓣',.428,.691,.144),
               text(88,.53,.646)]
        if full is not None: lines.append(text(full,.23,.646))
        if header is not None: lines.append(text(header,.58,.23))
        image=Image.new('RGB',(1179,2556),(230,245,242))
        ImageDraw.Draw(image).rectangle((100,1800,350,1900),fill='white')
        data=io.BytesIO(); image.save(data,format='PNG')
        class Screenshot:
            async def get_screenshot(self): return data.getvalue()
        async def ocr(helper,out,roi=None):
            if roi is None:
                return dict(width=1179,height=2556,roi_supported=True,lines=lines)
            if roi[0] == .55: value=header_roi
            elif roi[0] < .3: value=narrow if roi[3] == .025 else wide
            else: value=88
            return {'lines':[] if value is None else [text(value,roi[0],roi[1])]}
        with tempfile.TemporaryDirectory() as folder, patch.object(probe,'run_ocr',side_effect=ocr):
            return (await probe.capture(Screenshot(),'unused',Path(folder)/'frame.png'))['menu']

    async def test_missing_header_preserves_selection_and_independent_count(self):
        for count in (5,4,3):
            with self.subTest(count=count):
                menu=await self.capture(full=None,wide=count,narrow=count)
                self.assertEqual(menu['selected'],'白色花瓣')
                self.assertEqual(menu['selection_evidence'],'unique_card_highlight')
                self.assertTrue(menu['cards']['白色花瓣']['count_confirmed'])
                self.assertIsNone(menu['header_remaining'])

    async def test_full_frame_and_roi_disagreement_is_not_silently_overwritten(self):
        menu=await self.capture(full=14,wide=4,narrow=4)
        self.assertIsNone(menu['cards']['白色花瓣']['count'])
        self.assertEqual(menu['cards']['白色花瓣']['count_source'],'roi_conflict')

    async def test_two_roi_disagreement_is_unknown(self):
        menu=await self.capture(full=None,wide=4,narrow=3)
        self.assertIsNone(menu['cards']['白色花瓣']['count'])
        self.assertFalse(menu['cards']['白色花瓣']['count_confirmed'])

    async def test_header_conflict_is_exposed(self):
        menu=await self.capture(header=2,header_roi=12)
        self.assertTrue(menu['header_conflict'])

    async def test_roi_header_can_recover_absent_full_frame(self):
        menu=await self.capture(header_roi=4)
        self.assertEqual(menu['header_remaining'],4)
        self.assertFalse(menu['header_conflict'])

    async def test_one_read_alone_is_not_corroboration(self):
        menu=await self.capture(full=None,wide=None,narrow=4)
        self.assertEqual(menu['cards']['白色花瓣']['count'],4)
        self.assertFalse(menu['cards']['白色花瓣']['count_confirmed'])

    async def test_zero_fallback_never_overrides_a_readable_positive_count_or_conflict(self):
        with patch.object(probe,'zero_badge',return_value=1):
            menu=await self.capture(full=14,wide=14,narrow=14)
            self.assertEqual(menu['cards']['白色花瓣']['count'],14)
            menu=await self.capture(full=None,wide=4,narrow=3)
            self.assertIsNone(menu['cards']['白色花瓣']['count'])
