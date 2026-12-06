import unittest
from PIL import Image, ImageDraw
from core.mushroom_map_view import map_view_evidence


def fixture(*modes, size=(1179, 2556), bottom=True):
    image = Image.new("RGB", size, (50, 140, 90))
    draw = ImageDraw.Draw(image)
    for mode in modes:
        x0, x1 = (.406, .490) if mode == "walking" else (.507, .590)
        for y0, y1 in ((.894, .896), (.930, .932)) if bottom else ((.894, .896),):
            draw.rectangle((round(x0*size[0]), round(y0*size[1]), round(x1*size[0]), round(y1*size[1])), fill="white")
    return image


class MapViewTests(unittest.TestCase):
    def test_each_selected_mode(self):
        for mode in ("walking", "birdseye"):
            self.assertEqual(map_view_evidence(fixture(mode))["mode"], mode)

    def test_reference_size(self):
        self.assertEqual(map_view_evidence(fixture("birdseye", size=(869, 1884)))["mode"], "birdseye")

    def test_both_selected_is_unknown(self):
        self.assertEqual(map_view_evidence(fixture("walking", "birdseye"))["mode"], "unknown")

    def test_no_border_is_unknown(self):
        self.assertEqual(map_view_evidence(fixture())["mode"], "unknown")

    def test_one_edge_is_insufficient(self):
        self.assertEqual(map_view_evidence(fixture("walking", bottom=False))["mode"], "unknown")

    def test_full_white_is_unknown(self):
        self.assertEqual(map_view_evidence(Image.new("RGB", (1179, 2556), "white"))["mode"], "unknown")

    def test_wrong_layout_is_unknown(self):
        self.assertEqual(map_view_evidence(fixture("birdseye", size=(2556, 1179)))["mode"], "unknown")
