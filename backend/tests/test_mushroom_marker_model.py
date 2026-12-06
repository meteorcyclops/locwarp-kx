"""Anchored marker model: contract, safety and reference-screenshot checks.

Accuracy on real play is measured separately by
``scripts/mushroom_marker_dataset.py evaluate`` against hand-reviewed
screenshots; these tests pin the public contract and failure behaviour.
"""
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from core import mushroom_marker_classifier as classifier
from core.mushroom_icons import LEGACY_MODEL_VERSION, MARKER_TEMPLATE_ID, MODEL_VERSION, detect_element_icons
from core.mushroom_marker_objects import METHOD, marked_object_clues
from tests.test_mushroom_seasonal_roads import seasonal_map

REFERENCE_DIR = Path(os.environ.get("LOCWARP_MUSHROOM_REFERENCE_DIR", "/Users/USER/Downloads"))
REFERENCES = {
    "water": REFERENCE_DIR / "S__32776195_0.jpg",
    "poison": REFERENCE_DIR / "S__32776196_0.jpg",
    "fire": REFERENCE_DIR / "S__32776197_0.jpg",    # challenge timer, under the avatar
    "crystal": REFERENCE_DIR / "S__32776198_0.jpg",
}


def _png(image):
    data = io.BytesIO()
    image.save(data, format="PNG")
    return data.getvalue()


def _map():
    return seasonal_map((124, 91, 188))


def _mushroom(draw, cx, cy, *, anchor="red_dot", pill=True, sector=.25):
    """Draw an anchor at (cx, cy) and a warm cap cluster below it (1179 px wide)."""
    radius = 18
    if anchor == "red_dot":
        draw.ellipse((cx - radius - 3, cy - radius - 3, cx + radius + 3, cy + radius + 3), fill="white")
        draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(255, 88, 92))
    else:
        draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill="white")
        draw.pieslice((cx - radius, cy - radius, cx + radius, cy + radius), -90, -90 + 360 * sector,
                      fill=(240, 80, 80))
        if pill:
            draw.rounded_rectangle((cx + radius + 6, cy - 15, cx + radius + 90, cy + 15), 14,
                                   fill=(54, 130, 102))
    draw.ellipse((cx - 55, cy + 40, cx + 55, cy + 80), fill=(238, 187, 80))
    draw.rectangle((cx - 30, cy + 70, cx + 32, cy + 110), fill=(225, 201, 123))
    draw.ellipse((cx - 70, cy + 70, cx - 30, cy + 108), fill=(210, 178, 70))


def _verdict(label, score=1.0):
    return {"label": label, "score": score, "votes": 3, "nearest_distance": .01,
            "feature_version": classifier.FEATURE_VERSION}


class MarkerAnchorTests(unittest.TestCase):
    def test_red_dot_and_challenge_timer_anchor_objects(self):
        image = _map()
        draw = ImageDraw.Draw(image)
        _mushroom(draw, 300, 700)
        _mushroom(draw, 800, 1500, anchor="battle_timer")
        clues = marked_object_clues(image)
        self.assertEqual(sorted(clue["anchor"] for clue in clues), ["battle_timer", "red_dot"])
        for clue in clues:
            self.assertEqual(clue["method"], METHOD)
            self.assertTrue(clue["review_only"])
            self.assertFalse(clue["tap_allowed"])
            self.assertFalse(clue["size_verified"])
            self.assertNotIn("type", clue)

    def test_timer_without_participant_pill_or_red_sector_is_not_an_anchor(self):
        # A large red sector is itself a rimmed red dot; a small one needs the pill.
        for kwargs in ({"pill": False, "sector": .06}, {"sector": 0}):
            with self.subTest(**kwargs):
                image = _map()
                _mushroom(ImageDraw.Draw(image), 800, 1500, anchor="battle_timer", **kwargs)
                self.assertEqual(marked_object_clues(image), [])

    def test_avatar_heading_arrow_is_not_a_timer(self):
        image = _map()
        draw = ImageDraw.Draw(image)
        # White arrow left of the avatar's teal ring, as drawn by the game.
        draw.polygon(((520, 1210), (560, 1250), (520, 1290)), fill="white")
        draw.ellipse((560, 1220, 640, 1300), outline=(54, 130, 102), width=10)
        self.assertEqual(marked_object_clues(image), [])


class MarkerModelContractTests(unittest.TestCase):
    def test_signature_and_model_argument(self):
        with self.assertRaises(ValueError):
            detect_element_icons(b"", model="other")
        self.assertEqual(detect_element_icons(b"not-an-image")["reason"], "invalid_image")

    def test_regular_classification_never_becomes_a_candidate(self):
        image = _map()
        _mushroom(ImageDraw.Draw(image), 300, 700)
        with patch("core.mushroom_marker_classifier.classify_marked_object", return_value=_verdict("regular")):
            result = detect_element_icons(_png(image))
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["model_version"], MODEL_VERSION)
        channel = result["diagnostics"]["marker_channel"]
        self.assertEqual(channel["labels"], {"regular": 1})
        self.assertEqual(channel["candidate_count"], 0)
        json.dumps(result)

    def test_element_candidate_fields_and_review_only_legacy(self):
        image = _map()
        _mushroom(ImageDraw.Draw(image), 300, 700)
        with patch("core.mushroom_marker_classifier.classify_marked_object", return_value=_verdict("fire", .9)):
            result = detect_element_icons(_png(image))
        self.assertEqual(len(result["candidates"]), 1)
        candidate = result["candidates"][0]
        self.assertEqual(set(candidate), {"type", "score", "bbox", "size_verified", "template_id",
                                          "anchor", "marker_bbox"})
        self.assertEqual(candidate["type"], "fire")
        self.assertEqual(candidate["template_id"], MARKER_TEMPLATE_ID)
        self.assertIs(candidate["size_verified"], False)
        self.assertEqual(result["outcome"], "candidates")
        for legacy in result["diagnostics"]["legacy_candidates"]:
            self.assertIs(legacy["tap_allowed"], False)
            self.assertEqual(legacy["model_version"], LEGACY_MODEL_VERSION)
        json.dumps(result)

    def test_edge_clipped_element_stays_a_review_clue(self):
        image = _map()
        _mushroom(ImageDraw.Draw(image), 1170, 900)
        with patch("core.mushroom_marker_classifier.classify_marked_object", return_value=_verdict("water")):
            result = detect_element_icons(_png(image))
        self.assertEqual(result["candidates"], [])
        reasons = [d.get("rejection_reason") for d in result["diagnostics"]["proposal_details"]]
        self.assertIn("clipped_edge_window", reasons)

    def test_radar_reports_edge_elements_as_non_tappable_candidates(self):
        # Run 13a66105 lost a water mushroom at the screen edge; radar taps
        # nothing, so it now reports it, flagged so no tap path can use it.
        image = _map()
        _mushroom(ImageDraw.Draw(image), 1170, 900)
        with patch("core.mushroom_marker_classifier.classify_marked_object", return_value=_verdict("water")):
            result = detect_element_icons(_png(image), legacy=False, edge_candidates=True)
        self.assertEqual([c["type"] for c in result["candidates"]], ["water"])
        self.assertIs(result["candidates"][0]["edge_clipped"], True)
        self.assertIs(result["candidates"][0]["tap_allowed"], False)

    def test_missing_model_falls_back_to_reference_windows(self):
        image = _map()
        _mushroom(ImageDraw.Draw(image), 300, 700)
        data = _png(image)
        reference = detect_element_icons(data, model="reference")
        with patch("core.mushroom_marker_classifier._PROTOTYPES", []):
            result = detect_element_icons(data)
        self.assertEqual(result["diagnostics"]["marker_channel"]["model"], "unavailable")
        self.assertEqual(result["candidates"], reference["candidates"])
        self.assertNotIn("legacy_candidates", result["diagnostics"])


class MarkerClassifierTests(unittest.TestCase):
    def test_prototypes_cover_every_label(self):
        self.assertTrue(classifier.model_available())
        labels = {label for label, _features in classifier._PROTOTYPES}
        self.assertEqual(labels, set(classifier.LABELS))

    def test_prototypes_ship_with_the_frozen_backend(self):
        spec = (Path(__file__).parents[1] / "locwarp-backend.spec").read_text(encoding="utf-8")
        self.assertIn("data/mushroom_icons/marker_prototypes.json", spec)

    def test_without_marker_geometry_there_is_no_verdict(self):
        self.assertIsNone(classifier.classify_marked_object(_map(), {"bbox": {}}))

    def test_avatar_pixels_are_masked(self):
        image = _map()
        marker = {"x": .48, "y": .44, "width": .03, "height": .014}
        before = classifier.window_features(image, marker)
        ImageDraw.Draw(image).ellipse((560, 1250, 620, 1310), fill=(255, 0, 255))
        self.assertEqual(classifier.window_features(image, marker), before)

    def test_split_vote_is_reported_as_regular(self):
        features = [0.0] * classifier.FEATURE_LENGTH
        prototypes = [("fire", tuple(features)), ("electric", tuple(features)), ("regular", tuple(features))]
        with patch.object(classifier, "_PROTOTYPES", prototypes), \
                patch.object(classifier, "window_features", return_value=features):
            verdict = classifier.classify_marked_object(_map(), {"marker_bbox": {"x": .3, "y": .3, "width": .03, "height": .014}})
        self.assertEqual(verdict["label"], "regular")


@unittest.skipUnless(all(path.exists() for path in REFERENCES.values()),
                     "reference screenshots unavailable; set LOCWARP_MUSHROOM_REFERENCE_DIR")
class ReferenceScreenshotTests(unittest.TestCase):
    def test_each_reference_element_is_typed_once(self):
        for label, path in REFERENCES.items():
            with self.subTest(label=label):
                candidates = detect_element_icons(path.read_bytes())["candidates"]
                self.assertEqual([c["type"] for c in candidates], [label])
                self.assertFalse(candidates[0]["size_verified"])

    def test_fire_under_the_avatar_is_anchored_by_its_challenge_timer(self):
        candidate = detect_element_icons(REFERENCES["fire"].read_bytes())["candidates"][0]
        self.assertEqual(candidate["anchor"], "battle_timer")


if __name__ == "__main__":
    unittest.main()
