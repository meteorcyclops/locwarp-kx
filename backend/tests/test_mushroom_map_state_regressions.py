"""Regression tests for distinguishing the map from mushroom detail screens.

These cases are deliberately synthetic.  The map gate must not infer "map"
from green pixels alone: a mushroom detail screen can retain a green map
header while putting a large white detail card below it.  A real map must also
contain the small red/white compass in the top-right map chrome.
"""

from __future__ import annotations

import unittest
from io import BytesIO

from PIL import Image, ImageDraw

from core.mushroom_icons import _map_state, detect_element_icons


WIDTH = 1179
HEIGHT = 2556


def _encode(image: Image.Image) -> bytes:
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _draw_map_texture(image: Image.Image, *, purple_roads=False, include_roads=True) -> None:
    """Add varied map colours and roads without adding an icon-shaped target."""

    draw = ImageDraw.Draw(image)
    width, height = image.size
    # Broad roads make the fixture resemble a map while leaving ample green
    # texture for the existing colour gate.
    roads = [
        [(0, int(height * .28)), (int(width * .27), int(height * .35)),
         (int(width * .53), int(height * .30)), (width, int(height * .42))],
        [(int(width * .06), height), (int(width * .25), int(height * .71)),
         (int(width * .48), int(height * .52)), (int(width * .78), int(height * .22)),
         (width, 0)],
        [(0, int(height * .76)), (int(width * .35), int(height * .66)),
         (int(width * .70), int(height * .73)), (width, int(height * .62))],
    ]
    for points in roads if include_roads else []:
        draw.line(points, fill=(174, 108, 185) if purple_roads else (226, 218, 174), width=22, joint="curve")
        draw.line(points, fill=(188, 119, 196) if purple_roads else (244, 237, 207), width=8, joint="curve")

    # Small varied parcels/vegetation prevent the positive fixture from being
    # a uniform green screen and make the synthetic map stable under resize.
    colours = ((58, 139, 70), (91, 181, 88), (117, 193, 102), (42, 126, 83),
               (201, 211, 126), (104, 157, 67), (72, 169, 115))
    for row, y in enumerate(range(int(height * .18), int(height * .94), 96)):
        for column, x in enumerate(range(24, width, 113)):
            colour = colours[(row * 5 + column * 3) % len(colours)]
            draw.rectangle((x, y, x + 24, y + 14), fill=colour)


def _draw_compass(image: Image.Image) -> None:
    """Draw an unmistakable red/white compass in the required top-right band."""

    draw = ImageDraw.Draw(image)
    width, height = image.size
    cx = round(width * .90)
    cy = round(height * .105)
    radius = 56
    draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius),
                 fill=(40, 104, 62), outline=(248, 248, 248), width=5)
    white = (248, 248, 248)
    red = (224, 42, 42)
    # Opposing red/white needles leave substantial pixels of both colours in
    # the normalized (.84,.075)-(.96,.135) crop, even after JPEG-like resize.
    draw.polygon(((cx, cy - 47), (cx - 15, cy), (cx, cy)), fill=white)
    draw.polygon(((cx, cy), (cx + 15, cy), (cx, cy + 47)), fill=white)
    draw.polygon(((cx, cy - 47), (cx + 15, cy), (cx, cy)), fill=red)
    draw.polygon(((cx, cy), (cx - 15, cy), (cx, cy + 47)), fill=red)
    draw.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), fill=white)


def _map_fixture(*, compass: bool, white_detail_card: bool) -> Image.Image:
    image = Image.new("RGB", (WIDTH, HEIGHT), (76, 164, 78))
    _draw_map_texture(image)
    if compass:
        _draw_compass(image)
    if white_detail_card:
        draw = ImageDraw.Draw(image)
        card_top = int(HEIGHT * .62)
        draw.rectangle((0, card_top, WIDTH, HEIGHT), fill=(248, 248, 248))
        # A dark action button and text-like bars make this a detail-card
        # fixture rather than a merely blank white footer.
        draw.rounded_rectangle((int(WIDTH * .16), int(HEIGHT * .77),
                                int(WIDTH * .84), int(HEIGHT * .86)),
                               radius=18, fill=(56, 116, 214))
        draw.rectangle((int(WIDTH * .27), int(HEIGHT * .69),
                       int(WIDTH * .70), int(HEIGHT * .705)), fill=(70, 70, 70))
    return image


class MushroomMapStateRegressionTests(unittest.TestCase):
    def test_textured_grass_loading_screen_is_not_a_loaded_map(self) -> None:
        image = Image.new("RGB", (WIDTH, HEIGHT), (80, 178, 90))
        draw = ImageDraw.Draw(image)
        for i in range(20):
            draw.rectangle((i * 52, 400, i * 52 + 40, 1900), fill=(60 + i * 4, 155 + i * 3, 70 + i * 2))
        _draw_compass(image)
        self.assertFalse(_map_state(image))

    def test_green_upper_white_detail_card_is_not_map_even_with_compass(self) -> None:
        image = _map_fixture(compass=True, white_detail_card=True)

        self.assertFalse(_map_state(image))
        result = detect_element_icons(_encode(image))
        self.assertEqual(result["screen_state"], "unknown")
        self.assertEqual(result["candidates"], [])

    def test_green_scene_without_top_right_compass_is_not_map(self) -> None:
        image = _map_fixture(compass=False, white_detail_card=False)

        self.assertFalse(_map_state(image))
        result = detect_element_icons(_encode(image))
        self.assertEqual(result["screen_state"], "unknown")
        self.assertEqual(result["candidates"], [])

    def test_textured_map_with_red_white_compass_is_map(self) -> None:
        image = _map_fixture(compass=True, white_detail_card=False)

        self.assertTrue(_map_state(image))
        result = detect_element_icons(_encode(image))
        self.assertEqual(result["screen_state"], "map")
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["candidates"], [])


if __name__ == "__main__":
    unittest.main()
