"""Purple-road theme regressions. Synthetic fixtures, not target accuracy."""
import io
import hashlib
import os
from pathlib import Path
import unittest
from PIL import Image, ImageDraw
from core.mushroom_icons import _map_state, detect_element_icons
from core.mushroom_map_view import map_view_evidence
from core.mushroom_clear_map import _dark_component, clear_map_evidence, radar_map_evidence
from tests.test_mushroom_map_state_regressions import _draw_map_texture, _draw_compass


def dark_map(*, view='birdseye', compass=True, roads=True):
    image = Image.new('RGB', (1179, 2556), (66, 112, 100))
    _draw_map_texture(image, purple_roads=True, include_roads=roads)
    # An irregular near-threshold terrain fragment, not a rectangular card.
    ImageDraw.Draw(image).polygon(((450, 250), (650, 250), (650, 285),
                                  (485, 285), (485, 400), (450, 400)), fill=(64, 101, 95))
    if compass:
        _draw_compass(image)
    if view in {'birdseye', 'walking'}:
        draw = ImageDraw.Draw(image)
        x0, x1 = (.406, .490) if view == 'walking' else (.507, .590)
        for y0, y1 in ((.894, .896), (.930, .932)):
            draw.rectangle((round(x0*1179), round(y0*2556), round(x1*1179), round(y1*2556)), fill='white')
    return image


def frame(image, *, lines=None):
    output = io.BytesIO()
    image.save(output, format='PNG')
    raw = output.getvalue()
    detection = detect_element_icons(raw)
    return {'image_bytes': raw, 'screen_state': detection['screen_state'],
            'icon_detection': detection, 'map_view_evidence': map_view_evidence(image),
            'ocr': {'lines': lines or []}}


class PurpleRoadMapTests(unittest.TestCase):
    def test_sparse_terrain_with_small_label_outline_is_not_a_radar_card(self):
        image = dark_map()
        # Thin outline pixels connect to a sparse L-shaped terrain fragment.
        # Their total area cannot form a card even though their proportion
        # exceeds ten percent of this small mixed patch.
        ImageDraw.Draw(image).rectangle((470, 255, 545, 280), fill=(100, 100, 100))
        self.assertIsNotNone(_dark_component(image, adaptive_terrain=True))
        self.assertIsNone(_dark_component(image, adaptive_terrain=True,
                                         radar_sparse_terrain=True))
        self.assertTrue(radar_map_evidence(frame(image))['valid'])

    def test_sparse_neutral_overlay_with_card_sized_area_stays_blocked(self):
        image = dark_map()
        ImageDraw.Draw(image).polygon(((150, 900), (800, 900), (800, 970),
                                      (200, 970), (200, 1100), (150, 1100)),
                                     fill=(100, 100, 100))
        self.assertIsNotNone(_dark_component(image, adaptive_terrain=True,
                                            radar_sparse_terrain=True))
        result = radar_map_evidence(frame(image))
        self.assertFalse(result['valid'])
        self.assertEqual(result['reason'], 'dark_map_card_detected')

    def test_purple_roads_are_loaded_map_with_explicit_birdseye_only(self):
        evidence = {}
        self.assertTrue(_map_state(dark_map(), evidence))
        self.assertEqual(evidence['road_style'], 'purple')
        self.assertGreaterEqual(evidence['purple_road_cells'], 6)
        for kwargs in ({'view': None}, {'view': 'walking'}, {'compass': False}, {'roads': False}):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(_map_state(dark_map(**kwargs)))

    def test_one_purple_object_is_not_a_road_network(self):
        image = dark_map(roads=False)
        ImageDraw.Draw(image).ellipse((350, 750, 550, 1050), fill=(184, 112, 191))
        self.assertFalse(_map_state(image))

    def test_white_detail_card_is_not_a_map(self):
        image = dark_map()
        ImageDraw.Draw(image).rectangle((0, 1580, 1179, 2556), fill=(248, 248, 248))
        self.assertFalse(_map_state(image))

    def test_radar_accepts_dark_terrain_but_default_post_tap_gate_is_unchanged(self):
        data = frame(dark_map())
        self.assertEqual(data['screen_state'], 'map')
        self.assertTrue(radar_map_evidence(data)['valid'])
        self.assertTrue(radar_map_evidence(data)['radar_dark_terrain'])
        self.assertFalse(clear_map_evidence(data)['valid'])

    def test_dark_cards_and_result_text_still_block_radar(self):
        for color in ((20, 25, 20), (60, 60, 60), (95, 95, 95), (50, 80, 55), (50, 80, 70),
                      (96, 96, 96), (100, 100, 100), (105, 100, 100), (64, 101, 95)):
            with self.subTest(color=color):
                image = dark_map()
                ImageDraw.Draw(image).rectangle((150, 900, 800, 1100), fill=color)
                result = radar_map_evidence(frame(image))
                self.assertFalse(result['valid'])
                self.assertEqual(result['reason'], 'dark_map_card_detected')
        for text in ('大 電蘑菇', '參加', '挑戰完成', '領獎'):
            self.assertFalse(radar_map_evidence(frame(dark_map(), lines=[{'text': text, 'confidence': .1}]))['valid'])

    def test_theme_metadata_cannot_enable_adaptation_without_pixel_proof(self):
        image = dark_map(roads=False)
        ImageDraw.Draw(image).rectangle((150, 900, 800, 1100), fill=(95, 95, 95))
        data = frame(image)
        data['screen_state'] = 'map'
        data['icon_detection']['diagnostics']['map_frame'] = {'road_style': 'purple'}
        result = radar_map_evidence(data)
        self.assertFalse(result['valid'])
        self.assertEqual(result['reason'], 'map_pixels_unverified')

    def test_stale_map_metadata_cannot_authorize_unloaded_pixels(self):
        for kwargs in ({'roads': False}, {'compass': False}, {'view': 'walking'}):
            with self.subTest(kwargs=kwargs):
                data = frame(dark_map(**kwargs))
                data['screen_state'] = 'map'
                data['map_view_evidence'] = {'mode': 'birdseye'}
                self.assertFalse(radar_map_evidence(data)['valid'])


LIVE_FAILURE_FRAME = os.environ.get('LOCWARP_RADAR_CARD_FAILURE_FRAME')


@unittest.skipUnless(LIVE_FAILURE_FRAME, 'private radar card-failure frame not supplied')
class LiveRadarTerrainRegressionTests(unittest.TestCase):
    def test_oct5_saved_failure_is_clear_radar_but_injected_cards_still_block(self):
        raw = Path(LIVE_FAILURE_FRAME).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         '73e014a9c2fb464888b6c0949e7976efaa8e90c6e354f7c627cc3a77ebe4d15d')
        with Image.open(io.BytesIO(raw)) as opened:
            image = opened.convert('RGB')
        self.assertTrue(radar_map_evidence(frame(image))['valid'])
        # A passing clear-map check does not establish the mushroom's type or
        # size; do not assert target accuracy from this screenshot.
        for color in ((20, 25, 20), (95, 95, 95), (100, 100, 100), (64, 101, 95)):
            with self.subTest(color=color):
                overlay = image.copy()
                ImageDraw.Draw(overlay).rectangle((150, 900, 800, 1100), fill=color)
                self.assertIsNotNone(_dark_component(overlay, adaptive_terrain=True,
                                                    radar_sparse_terrain=True))
                result = radar_map_evidence(frame(overlay))
                self.assertFalse(result['valid'])
                # The original map may fail the earlier pixel-map gate when
                # an overlay covers its roads. Both outcomes must fail closed.
                self.assertIn(result['reason'], ('dark_map_card_detected',
                                                'screen_state_not_map',
                                                'map_pixels_unverified'))



class SeasonalTerrainCardTests(unittest.TestCase):
    """Radar run 1c4aa7bc74fa stopped on mottled dark ground read as a card."""

    @staticmethod
    def ground(extra=None):
        image = Image.new('RGB', (1179, 2556), (72, 114, 106))   # lighter seasonal ground
        draw = ImageDraw.Draw(image)
        for y in range(215, 575, 12):                            # mottled darker band
            for x in range(250, 1140, 12):
                if (x // 12 + y // 12) % 2 == 0:
                    draw.rectangle((x, y, x + 11, y + 11), fill=(56, 96, 90))
        if extra:
            extra(draw)
        return image

    def seasonal_card(self, image):
        return (_dark_component(image, dark_limit=60, radar_card_shape=True)
                or _dark_component(image, dark_limit=95, radar_card_shape=True, seasonal_overlay=True)
                or _dark_component(image, radar_card_shape=True, seasonal_overlay=True))

    def test_mottled_ground_band_is_not_a_card(self):
        image = self.ground()
        self.assertIsNotNone(_dark_component(image, radar_card_shape=True))  # the old 105 gate fires
        self.assertIsNone(self.seasonal_card(image))

    def test_cards_on_that_ground_still_count(self):
        for name, extra in (
                ('near_black', lambda d: d.rounded_rectangle((300, 900, 820, 1040), 30, fill=(18, 24, 24))),
                ('solid_grey', lambda d: d.rectangle((300, 900, 820, 1040), fill=(95, 95, 95))),
                ('neutral_l_shape', lambda d: d.polygon(((150, 900), (800, 900), (800, 970), (200, 970),
                                                        (200, 1100), (150, 1100)), fill=(100, 100, 100)))):
            with self.subTest(name=name):
                self.assertIsNotNone(self.seasonal_card(self.ground(extra)))


RADAR_GROUND_FRAME = os.environ.get('LOCWARP_RADAR_SEASONAL_GROUND_FRAME')


@unittest.skipUnless(RADAR_GROUND_FRAME, 'private seasonal-ground frame not supplied')
class LiveSeasonalGroundRegressionTests(unittest.TestCase):
    def test_oct9_ground_band_is_a_clear_radar_map(self):
        raw = Path(RADAR_GROUND_FRAME).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         'e718faf4c681c50fdd6c63a46e3f67497df58cd0a02fc921801e293599fc05e2')
        self.assertTrue(radar_map_evidence(frame(Image.open(io.BytesIO(raw)).convert('RGB')))['valid'])
