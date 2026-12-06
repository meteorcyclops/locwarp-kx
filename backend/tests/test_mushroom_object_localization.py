"""Object/background regressions. Profile reconstructions are reference-fit only."""
import io
import os
import unittest
from pathlib import Path
from PIL import Image, ImageDraw
from core.mushroom_icons import _PROFILES, REFERENCE_BBOX, _iou, detect_element_icons
from tests.test_mushroom_dark_map import dark_map
from tests.test_mushroom_map_state_regressions import _map_fixture
from tests.test_mushroom_seasonal_roads import CASES, seasonal_map


def detect(image):
    data = io.BytesIO()
    image.save(data, format='PNG')
    return detect_element_icons(data.getvalue(), model='reference')


def profile_fixture(kind, *, dark=True, brightness=1., scale=1., x=.60, y=.42, image=None):
    """Reconstruct only stored descriptor pixels; not an independent true photo."""
    profile = next(p for p in _PROFILES if p['type'] == kind)
    image = image if image is not None else dark_map() if dark else _map_fixture(compass=True, white_detail_card=False)
    patch, mask = Image.new('HSV', (24, 18)), Image.new('L', (24, 18))
    for index in range(24 * 18):
        active, hue, saturation, value = profile['patch'][index * 4:index * 4 + 4]
        patch.putpixel((index % 24, index // 24), (hue, saturation, min(255, round(value * brightness))))
        mask.putpixel((index % 24, index // 24), 255 if active else 0)
    size = (round(image.width * REFERENCE_BBOX['width'] * scale), round(image.height * REFERENCE_BBOX['height'] * scale))
    image.paste(patch.convert('RGB').resize(size), (round(x * image.width), round(y * image.height)), mask.resize(size))
    return image, {'x': x, 'y': y, 'width': size[0] / image.width, 'height': size[1] / image.height}


def matches(candidate, box, kind=None):
    return (kind is None or candidate.get('type', candidate.get('best_type')) == kind) and _iou(candidate['bbox'], box) >= .35


class ObjectLocalizationTests(unittest.TestCase):
    def test_empty_seasonal_maps_have_no_primary_candidates_but_keep_review_archive(self):
        for name, image in [('dark_map', dark_map())] + [(name, seasonal_map(color, width)) for name, color, width in CASES]:
            with self.subTest(name=name):
                result = detect(image)
                self.assertEqual(result['screen_state'], 'map')
                self.assertEqual(result['candidates'], [])
                archive = result['diagnostics']['archived_candidates']
                self.assertGreater(len(archive), 0)
                self.assertLessEqual(len(archive), 20)
                self.assertTrue(all(item['tap_allowed'] is False for item in archive))
                self.assertTrue(all(item['rejection_reason'] == 'object_window_unanchored' for item in archive))
                self.assertEqual(result['diagnostics']['object_localization']['accepted_component_count'], 0)

    def test_compact_non_mushroom_distractors_are_not_primary_candidates(self):
        for shape, color in [('ellipse', (180, 85, 200)), ('rectangle', (240, 210, 65)), ('seedling', (85, 180, 80))]:
            with self.subTest(shape=shape):
                image = dark_map()
                draw = ImageDraw.Draw(image)
                b = (int(.62 * image.width), int(.42 * image.height), int(.77 * image.width), int(.47 * image.height))
                if shape == 'ellipse':
                    draw.ellipse(b, fill=color)
                elif shape == 'rectangle':
                    draw.rectangle(b, fill=color)
                else:
                    draw.line((int(.69 * image.width), b[1], int(.69 * image.width), int(.48 * image.height)), fill=color, width=12)
                    draw.ellipse((b[0], b[1], int(.7 * image.width), int(.45 * image.height)), fill=color)
                    draw.ellipse((int(.68 * image.width), b[1], b[2], int(.45 * image.height)), fill=color)
                self.assertEqual(detect(image)['candidates'], [])

    def test_five_reference_fit_types_localize_on_light_and_dark_terrain(self):
        for dark in (False, True):
            for profile in _PROFILES:
                with self.subTest(dark=dark, kind=profile['type']):
                    image, box = profile_fixture(profile['type'], dark=dark)
                    result = detect(image)
                    candidates = [c for c in result['candidates'] if matches(c, box, profile['type'])]
                    self.assertEqual(len(candidates), 1, result['diagnostics'])
                    evidence = candidates[0]['object_evidence']
                    self.assertTrue(evidence['localized'])
                    self.assertTrue(all(evidence['criteria'].values()))
                    self.assertGreaterEqual(evidence['contrast_fraction'], .25)
                    self.assertFalse(candidates[0]['size_verified'])

    def test_supported_reference_fit_scales_remain_localized(self):
        for scale in (.9, 1.1):
            for profile in _PROFILES:
                with self.subTest(scale=scale, kind=profile['type']):
                    image, box = profile_fixture(profile['type'], scale=scale)
                    result = detect(image)
                    self.assertTrue(any(matches(c, box, profile['type']) for c in result['candidates']), result['diagnostics'])

    def test_low_contrast_legacy_clues_are_reviewable_even_if_primary_rejects(self):
        for kind, brightness, dark in (('poison', .6, True), ('poison', .8, True), ('water', .6, False)):
            with self.subTest(kind=kind, brightness=brightness, dark=dark):
                image, box = profile_fixture(kind, brightness=brightness, dark=dark)
                result = detect(image)
                primary = [c for c in result['candidates'] if matches(c, box, kind)]
                archived = [c for c in result['diagnostics']['archived_candidates'] if matches(c, box, kind)]
                self.assertTrue(primary or archived)
                self.assertTrue(all(c['tap_allowed'] is False for c in archived))

    def test_separate_adjacent_objects_are_not_merged_by_nms(self):
        image, fire_box = profile_fixture('fire', x=.10, y=.30)
        image, water_box = profile_fixture('water', x=.34, y=.30, image=image)
        result = detect(image)
        self.assertTrue(any(matches(c, fire_box, 'fire') for c in result['candidates']))
        self.assertTrue(any(matches(c, water_box, 'water') for c in result['candidates']))


@unittest.skipUnless(os.environ.get('LOCWARP_HALLOWEEN_FIXTURE'), 'private original fixture not supplied')
class PrivateObjectLocalizationTests(unittest.TestCase):
    def test_existing_real_object_location_not_element_or_size_confirmation(self):
        with Image.open(os.environ['LOCWARP_HALLOWEEN_FIXTURE']) as opened:
            image = opened.convert('RGB')
        # Visually reviewed object region on the existing original, not the new
        # Mac session. The element and large/small label have no ground truth.
        expected = {'x': .64, 'y': .317, 'width': .175, 'height': .061}
        result = detect(image)
        self.assertEqual(len(result['candidates']), 1)
        self.assertTrue(matches(result['candidates'][0], expected))
        self.assertFalse(result['candidates'][0]['size_verified'])
        crop = image.crop((round(.64 * image.width), round(.317 * image.height), round(.815 * image.width), round(.378 * image.height)))
        moved = dark_map()
        moved.paste(crop, (round(.12 * image.width), round(.45 * image.height)))
        relocated = detect(moved)
        target = {'x': .12, 'y': .45, 'width': crop.width / image.width, 'height': crop.height / image.height}
        self.assertTrue(any(matches(c, target) for c in relocated['candidates']))
