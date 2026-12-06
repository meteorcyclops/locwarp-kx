"""Synthetic glyph regressions, independent of private phone screenshots."""
import sys
import tempfile
import unittest
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).parents[2] / 'scripts'))
from petal_zero import ZERO, ZERO_SCROLLED, ZERO_CATALOG, _catalog_zero_shape_score, zero_badge

# Numeric badge only from the confirmed yellow-zero failure; never a new
# production template. This raster phase scored .9303 against old templates.
YELLOW_ZERO_REGRESSION = (
    ".........#.........", "......#######......", "....###########....",
    "...#############...", "..######...#####...", "..#####.....#####..",
    ".#####.......#####.", ".####........#####.", ".####.........####.",
    "#####.........####.", "#####.........#####", "#####.........#####",
    "#####.........#####", "#####.........#####", "#####.........#####",
    "#####.........#####", "#####.........####.", ".####.........####.",
    ".####........#####.", ".#####.......#####.", "..#####.....#####..",
    "..######...#####...", "...#############...", "....###########....",
    "......#######......",
)


class ZeroGlyphTests(unittest.TestCase):
    def test_subpixel_zero_requires_closed_centered_hole_and_edge_match(self):
        mask = lambda rows: {(x,y) for y,row in enumerate(rows)
                             for x,c in enumerate(row) if c == '#'}
        actual = mask(YELLOW_ZERO_REGRESSION)
        templates = [mask(rows) for rows in (ZERO, ZERO_SCROLLED, *ZERO_CATALOG)]
        self.assertLess(max(len(actual & t)/len(actual | t) for t in templates), .94)
        self.assertGreaterEqual(_catalog_zero_shape_score(actual, templates), .99)
        variants = {
            'split_hole_eight': actual | {(x,12) for x in range(19)},
            'open_loop': actual - {(x,y) for x in range(19) for y in range(11,14)},
            'off_center_six': actual | {(x,y) for x in range(19) for y in range(5,12)},
            'solid': {(x,y) for x in range(19) for y in range(25)},
            'blank': set(),
        }
        for name, points in variants.items():
            with self.subTest(name=name):
                self.assertIsNone(_catalog_zero_shape_score(points, templates))

    def test_failed_yellow_zero_raster_full_field_and_positive_prefix(self):
        with tempfile.TemporaryDirectory() as folder:
            for prefix in ('', '1', '10'):
                image = Image.new('RGB', (1179,2556), 'white')
                for y,row in enumerate(YELLOW_ZERO_REGRESSION):
                    for x,c in enumerate(row):
                        if c == '#': image.putpixel((1064+x,1644+y), (40,40,40))
                if prefix:
                    ImageDraw.Draw(image).text((1010,1640), prefix,
                                              font=ImageFont.load_default(size=25), fill=(40,40,40))
                path = Path(folder)/'yellow-zero.png'; image.save(path)
                score = zero_badge(path,(.803459,.69985465),catalog_badge=True)
                if prefix: self.assertIsNone(score)
                else: self.assertGreaterEqual(score, .99)

    def render(self, folder, kind='zero'):
        image = Image.new('RGB', (1179,2556), 'white')
        for j,row in enumerate(ZERO):
            for i,pixel in enumerate(row):
                if pixel == '#' and kind != 'blank':
                    image.putpixel((1006+i,1644+j), (40,40,40))
        if kind == 'eight':
            for i in range(6,15):
                for j in range(11,14):
                    image.putpixel((1006+i,1644+j), (40,40,40))
        if kind == 'ten':
            for i in range(4):
                for j in range(25):
                    image.putpixel((990+i,1644+j), (40,40,40))
        if kind == 'filled':
            for i in range(19):
                for j in range(25):
                    image.putpixel((1006+i,1644+j), (40,40,40))
        path = Path(folder)/'fixture.png'
        image.save(path)
        return path

    def test_exact_zero_is_not_missing_ocr(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(zero_badge(self.render(folder),(.803459,.69985465)),1)

    def test_blank_eight_ten_or_solid_cannot_be_zero(self):
        with tempfile.TemporaryDirectory() as folder:
            for kind in ('blank','eight','ten','filled'):
                with self.subTest(kind=kind):
                    self.assertIsNone(zero_badge(self.render(folder,kind),(.803459,.69985465)))

    def test_wrong_size_or_offscreen_remains_unknown(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.render(folder)
            self.assertIsNone(zero_badge(path,(.1,.2)))
            Image.new('RGB',(393,852),'white').save(path)
            self.assertIsNone(zero_badge(path,(.803459,.69985465)))

    def test_other_digits_cannot_match_zero(self):
        # Independent font, every 1-9 glyph plus multi-digit suffix-zero cases.
        # Forced 19x25 normalization makes this harder than size rejection.
        font=ImageFont.load_default(size=40)
        with tempfile.TemporaryDirectory() as folder:
            for digit in '123456789':
                with self.subTest(digit=digit):
                    ink=Image.new('L',(80,80),0)
                    ImageDraw.Draw(ink).text((4,4),digit,font=font,fill=255)
                    ink=ink.crop(ink.getbbox()).resize((19,25))
                    image=Image.new('RGB',(1179,2556),'white')
                    image.paste((40,40,40),(1006,1644,1025,1669),ink)
                    path=Path(folder)/'digit.png'; image.save(path)
                    self.assertIsNone(zero_badge(path,(.803459,.69985465)))
                    self.assertIsNone(zero_badge(path,(.803459,.69985465),catalog_badge=True))

    def test_wide_catalog_zero_variants_reject_positive_suffix_zero(self):
        with tempfile.TemporaryDirectory() as folder:
            for template in ZERO_CATALOG:
                for positive in (False,True):
                    image=Image.new('RGB',(1179,2556),'white')
                    for j,row in enumerate(template):
                        for i,ink in enumerate(row):
                            if ink=='#':image.putpixel((1064+i,1644+j),(40,40,40))
                    if positive:
                        ImageDraw.Draw(image).rectangle((1048,1644,1051,1668),fill=(40,40,40))
                    path=Path(folder)/'catalog-zero.png';image.save(path)
                    score=zero_badge(path,(.803459,.69985465),catalog_badge=True)
                    if positive:self.assertIsNone(score)
                    else:self.assertGreaterEqual(score,.94)

    def test_wide_catalog_does_not_accept_blank_or_other_digits(self):
        with tempfile.TemporaryDirectory() as folder:
            for kind in ('blank','eight','ten','filled'):
                self.assertIsNone(zero_badge(self.render(folder,kind),(.803459,.69985465),catalog_badge=True))

    def test_first_visible_catalog_row_accepts_zero_but_not_header_or_ten(self):
        with tempfile.TemporaryDirectory() as folder:
            for y in (.466, .62, .85):
                for positive in (False, True):
                    image = Image.new('RGB', (1179,2556), 'white')
                    top = round((y-.054)*2556)
                    for j,row in enumerate(ZERO_CATALOG[-1]):
                        for i,ink in enumerate(row):
                            if ink == '#':
                                image.putpixel((310+i,top+j), (40,40,40))
                    if positive:
                        ImageDraw.Draw(image).rectangle((290,top,293,top+24),fill=(40,40,40))
                    path = Path(folder)/'catalog-row-zero.png'
                    image.save(path)
                    score = zero_badge(path,(.197,y),catalog_badge=True)
                    if positive:
                        self.assertIsNone(score)
                    else:
                        self.assertGreaterEqual(score,.94)
                    self.assertIsNone(zero_badge(path,(.197,.40),catalog_badge=True))
                    if y == .466:
                        self.assertIsNone(zero_badge(path,(.197,y)))
