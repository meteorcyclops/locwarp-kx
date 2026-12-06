"""Synthetic seasonal road coverage, not real-device or target accuracy."""
import os
import unittest
from PIL import Image, ImageChops, ImageDraw
from core.mushroom_icons import _map_state
from core.mushroom_clear_map import clear_map_evidence, radar_map_evidence
from tests.test_mushroom_dark_map import dark_map, frame


def seasonal_map(color, width=22):
    image = dark_map(roads=False)
    draw = ImageDraw.Draw(image)
    for index, color_patch in enumerate(((58, 139, 70), (117, 193, 102),
                                          (201, 211, 126), (72, 169, 115))):
        x = 70 + index * 260
        draw.rectangle((x, 650, x + 90, 730), fill=color_patch)
    # Two connected diagonal roads spanning the map, including sparse tiles.
    draw.line([(0, 450), (1179, 1950)], fill=color, width=width)
    draw.line([(0, 1950), (1179, 450)], fill=color, width=width)
    return image


CASES = (("violet", (124, 91, 188), 22),
         ("magenta", (200, 90, 145), 22),
         ("dim", (90, 55, 99), 22),
         ("sparse", (174, 108, 185), 6),
         ("sparse_violet", (124, 91, 188), 6))


class SeasonalRoadTests(unittest.TestCase):
    def test_hue_brightness_and_sparse_roads(self):
        for name, color, width in CASES:
            with self.subTest(name=name):
                image = seasonal_map(color, width)
                diagnostic = {}
                self.assertTrue(_map_state(image, diagnostic), diagnostic)
                self.assertEqual(diagnostic['road_style'], 'purple')
                self.assertTrue(radar_map_evidence(frame(image))['valid'])
                # Improved radar/map recognition must not relax post-tap proof.
                self.assertFalse(clear_map_evidence(frame(image))['valid'])

    def test_scattered_purple_objects_are_not_roads(self):
        image = dark_map(roads=False)
        draw = ImageDraw.Draw(image)
        for x in (100, 400, 700, 1000):
            for y in (450, 850, 1250, 1650):
                draw.ellipse((x, y, x + 60, y + 60), fill=(124, 91, 188))
        self.assertFalse(_map_state(image))

    def test_filled_purple_panel_and_unrelated_hues_are_not_roads(self):
        image = dark_map(roads=False)
        ImageDraw.Draw(image).rectangle((200, 500, 950, 1500), fill=(124, 91, 188))
        self.assertFalse(_map_state(image))
        for color in ((55, 75, 190), (190, 55, 55)):
            self.assertFalse(_map_state(seasonal_map(color)))

    def test_hollow_ui_borders_are_not_road_networks(self):
        for shape in ('rectangle', 'rounded_rectangle', 'ellipse'):
            with self.subTest(shape=shape):
                image = seasonal_map((66, 112, 100))
                draw = ImageDraw.Draw(image)
                getattr(draw, shape)((180, 450, 1000, 1800),
                                     outline=(124, 91, 188), width=12)
                self.assertFalse(_map_state(image))
                self.assertFalse(radar_map_evidence(frame(image))['valid'])

    def test_ui_overlays_and_unloaded_screens_remain_blocked(self):
        for name, color, width in CASES:
            for kind in ('dark_card', 'white_card', 'no_compass', 'walking'):
                with self.subTest(name=name, kind=kind):
                    image = seasonal_map(color, width)
                    draw = ImageDraw.Draw(image)
                    if kind == 'dark_card':
                        draw.rectangle((150, 900, 800, 1100), fill=(95, 95, 95))
                    elif kind == 'white_card':
                        draw.rectangle((0, 1580, 1179, 2556), fill=(248, 248, 248))
                    elif kind == 'no_compass':
                        draw.rectangle((990, 190, 1140, 350), fill=(66, 112, 100))
                    else:
                        draw.rectangle((460, 2260, 710, 2420), fill=(66, 112, 100))
                        for y0, y1 in ((.894, .896), (.930, .932)):
                            draw.rectangle((round(.406*1179), round(y0*2556),
                                            round(.490*1179), round(y1*2556)), fill='white')
                    self.assertFalse(radar_map_evidence(frame(image))['valid'])


# Private originals stay outside the source tree. These in-memory transforms
# are controlled perturbations of one capture, not additional real captures.
PRIVATE_FIXTURE = os.environ.get('LOCWARP_HALLOWEEN_FIXTURE')


def recolor_seasonal_roads(image, color):
    hue, saturation, value = image.convert('HSV').split()
    mask = ImageChops.multiply(hue.point(lambda h: 255 if 181 <= h <= 239 else 0),
                               saturation.point(lambda s: 255 if s >= 45 else 0))
    mask = ImageChops.multiply(mask, value.point(lambda v: 255 if v >= 85 else 0))
    return Image.composite(Image.new('RGB', image.size, color), image, mask)


@unittest.skipUnless(PRIVATE_FIXTURE, 'private original fixture not supplied')
class PrivateHalloweenRoadTests(unittest.TestCase):
    def test_original_and_controlled_road_colour_variants(self):
        with Image.open(PRIVATE_FIXTURE) as opened:
            original = opened.convert('RGB')
        images = [('original', original)] + [
            (name, recolor_seasonal_roads(original, color))
            for name, color, _ in CASES[:3]]
        for name, image in images:
            with self.subTest(name=name):
                data = frame(image)
                self.assertEqual(data['screen_state'], 'map')
                radar = radar_map_evidence(data)
                if name == 'dim':
                    # Very dim roads join real dark terrain. Keep this
                    # ambiguous case blocked until card safety is proven.
                    self.assertFalse(radar['valid'])
                    self.assertEqual(radar['reason'], 'dark_map_card_detected')
                else:
                    self.assertTrue(radar['valid'])
                self.assertFalse(clear_map_evidence(data)['valid'])
                # Every perturbed positive is paired with an inserted card.
                for color in ((20, 25, 20), (95, 95, 95), (64, 101, 95)):
                    obscured = image.copy()
                    ImageDraw.Draw(obscured).rectangle((150, 900, 800, 1100), fill=color)
                    self.assertFalse(radar_map_evidence(frame(obscured))['valid'])
