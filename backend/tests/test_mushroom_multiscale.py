"""RC4 anchored scale regression, independent of legacy terrain-grid matches."""
import unittest
from PIL import Image
from core import mushroom_icons as icons
from tests.test_mushroom_object_localization import profile_fixture, detect, matches


class AnchoredScaleTests(unittest.TestCase):
    def test_smaller_fire_retains_correct_type_at_two_registrations(self):
        for x, y in ((.60, .42), (.32, .35)):
            with self.subTest(x=x, y=y):
                image, box = profile_fixture('fire', scale=.9, x=x, y=y)
                candidates = detect(image)['candidates']
                self.assertEqual(len(candidates), 1)
                self.assertTrue(matches(candidates[0], box, 'fire'))
                self.assertTrue(all(candidates[0]['object_evidence']['criteria'].values()))
                self.assertFalse(candidates[0]['size_verified'])

    def test_dim_poison_keeps_legacy_ninety_percent_registration(self):
        image, box = profile_fixture('poison', dark=False, brightness=.6)
        candidates = detect(image)['candidates']
        self.assertTrue(any(matches(c, box, 'poison') for c in candidates))

    def test_one_component_has_only_one_candidate_across_widely_different_scales(self):
        image, box = profile_fixture('water', scale=.75)
        candidates = detect(image)['candidates']
        self.assertEqual(len(candidates), 1)
        self.assertTrue(matches(candidates[0], box, 'water'))

    def test_supported_enlarged_types_remain_object_anchored(self):
        for kind in ('fire', 'water', 'poison', 'electric'):
            with self.subTest(kind=kind):
                image, box = profile_fixture(kind, scale=1.25)
                candidates = detect(image)['candidates']
                self.assertTrue(any(matches(c, box, kind) for c in candidates))
                self.assertTrue(all(c['object_evidence']['localized'] for c in candidates))

    def test_window_budget_covers_every_separate_object(self):
        # More registration hypotheses than the global cap; later objects must
        # receive windows without relaxing complete-component containment.
        components = [{'component_bbox': {'x': x, 'y': y, 'width': .12, 'height': .04},
                       'criteria': {'compact_component': True, 'local_contrast': True, 'window_anchored': False}}
                      for y in (.20, .40, .65) for x in (.08, .36, .72)]
        boxes = icons._search_boxes(Image.new('RGB', (100, 200)), object_components=components)
        self.assertEqual(len(boxes), icons.MAX_WINDOWS)
        represented = set()
        for box in boxes:
            evidence = icons._object_evidence_for_box(box, components)
            self.assertIsNotNone(evidence)
            represented.add(tuple(evidence['component_bbox'].values()))
        self.assertEqual(len(represented), len(components))
