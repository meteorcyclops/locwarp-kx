"""Hardware-free tests for callout OCR refinement and non-target hints."""

from __future__ import annotations

import io
import unittest

from PIL import Image, ImageDraw

from core.mushroom_callout import (
    callout_evidence,
    callout_refinement_evidence,
    classify_map_callout,
    classify_non_target_callout,
    is_known_non_target_callout_label,
    is_readable_map_callout,
)


class MushroomCalloutRefinementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        image = Image.new("RGB", (1179, 2556), (70, 170, 60))
        ImageDraw.Draw(image).rectangle((109, 980, 470, 1120), fill=(25, 35, 20))
        output = io.BytesIO()
        image.save(output, "PNG")
        cls.image_bytes = output.getvalue()

    def frame(self, *, title="一般 華麗蘑菇", confidence=.30):
        return {
            "image_bytes": self.image_bytes,
            "ocr": {"lines": [
                {"text": title, "confidence": confidence,
                 "x": .1194, "y": .3908, "width": .2108, "height": .0178},
                {"text": "Chiesa di Bagnolo", "confidence": .5,
                 "x": .1069, "y": .4084, "width": .2327, "height": .0176},
                {"text": "＞", "confidence": .3,
                 "x": .3459, "y": .4026, "width": .0377, "height": .0145},
            ]},
        }

    def test_refinement_is_eligible_at_point_three_but_never_valid_or_actionable(self):
        result = callout_refinement_evidence(self.frame(), selected_point={"x": .24, "y": .481})

        self.assertTrue(result["eligible"])
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "callout_refinement_eligible")
        self.assertEqual(result["title_index"], 0)
        self.assertEqual(result["title_bbox"], {
            "x": .1194, "y": .3908, "width": .2108, "height": .0178,
        })
        self.assertIsNone(result["tap"])
        self.assertNotIn("target", result)

    def test_default_gate_keeps_point_four_five_floor(self):
        result = callout_evidence(self.frame(), selected_point={"x": .24, "y": .481})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "mushroom_label_confidence_low")

    def test_refinement_reuses_geometry_background_cta_and_selected_point_gates(self):
        cases = []

        bright = self.frame()
        bright_image = Image.new("RGB", (1179, 2556), (225, 225, 225))
        bright_output = io.BytesIO()
        bright_image.save(bright_output, "PNG")
        bright["image_bytes"] = bright_output.getvalue()
        cases.append((bright, {"x": .24, "y": .481}, "callout_background_not_dark"))

        forbidden = self.frame()
        forbidden["ocr"]["lines"].append({
            "text": "參加", "confidence": .99,
            "x": .12, "y": .421, "width": .08, "height": .012,
        })
        cases.append((forbidden, {"x": .24, "y": .481}, "mushroom_label_forbidden"))
        cases.append((self.frame(), {"x": .80, "y": .20}, "callout_selected_point_mismatch"))

        for frame, point, reason in cases:
            with self.subTest(reason=reason):
                result = callout_refinement_evidence(frame, selected_point=point)
                self.assertFalse(result["eligible"])
                self.assertFalse(result["valid"])
                self.assertEqual(result["reason"], reason)
                self.assertIsNone(result["tap"])

    def test_strong_callout_keeps_tap_and_exposes_title_geometry(self):
        frame = self.frame(confidence=.90)
        result = callout_evidence(frame, selected_point={"x": .24, "y": .481})

        self.assertTrue(result["valid"])
        self.assertEqual(result["reason"], "callout_verified")
        self.assertEqual(result["title_index"], 0)
        self.assertIsInstance(result["title_bbox"], dict)
        self.assertIsInstance(result["tap"], dict)

    def test_navigation_hint_accepts_point_five_but_is_not_a_no_target_result(self):
        evidence = callout_evidence(
            self.frame(confidence=.50), selected_point={"x": .24, "y": .481}
        )

        self.assertTrue(is_known_non_target_callout_label(evidence))
        self.assertNotIn("outcome", evidence)
        self.assertIsNone(classify_non_target_callout({**evidence, "label_confidence": .50}))

    def test_strict_non_target_classifier_accepts_only_exact_high_conf_title(self):
        for title in ("一般 華麗蘑菇", "一般华丽蘑菇", "一般　華麗 蘑菇"):
            with self.subTest(title=title):
                evidence = callout_evidence(
                    self.frame(title=title, confidence=1.0),
                    selected_point={"x": .24, "y": .481},
                )
                item = classify_non_target_callout(evidence)
                self.assertEqual(item, {
                    "label": title,
                    "size": "normal",
                    "type": "event",
                    "family": "event",
                    "target": False,
                    "confidence": 1.0,
                    "title_bbox": [.1194, .3908, .2108, .0178],
                })
                self.assertNotIn("outcome", item)
                self.assertFalse(item["target"])

    def test_strict_non_target_classifier_rejects_low_confidence_refinement_and_non_exact_text(self):
        low = callout_evidence(
            self.frame(confidence=.89), selected_point={"x": .24, "y": .481}
        )
        self.assertIsNone(classify_non_target_callout(low))
        self.assertFalse(is_known_non_target_callout_label({**low, "label_confidence": .30}))

        for title in (
            "大 華麗蘑菇",
            "巨大 華麗蘑菇",
            "一般 華麗菇",
            "一般 華麗蘑菇說明",
            "一般 灰色蘑菇",
        ):
            with self.subTest(title=title):
                evidence = callout_evidence(
                    self.frame(title=title, confidence=1.0),
                    selected_point={"x": .24, "y": .481},
                )
                self.assertIsNone(classify_non_target_callout(evidence))
                self.assertFalse(is_known_non_target_callout_label(evidence))

    def test_refinement_evidence_cannot_be_promoted_by_classifier(self):
        evidence = callout_refinement_evidence(
            self.frame(confidence=1.0), selected_point={"x": .24, "y": .481}
        )

        self.assertTrue(evidence["eligible"])
        self.assertFalse(evidence["valid"])
        self.assertIsNone(classify_non_target_callout(evidence))
        self.assertFalse(is_known_non_target_callout_label(evidence))

    def test_map_classifier_accepts_only_high_conf_large_five_element_targets(self):
        expected = {
            "大 火蘑菇": "fire",
            "大 水晶蘑菇": "crystal",
            "大 水蘑菇": "water",
            "大 毒蘑菇": "poison",
            "大 電蘑菇": "electric",
            "Large Electric Mushroom": "electric",
        }
        for title, mushroom_type in expected.items():
            with self.subTest(title=title):
                evidence = callout_evidence(
                    self.frame(title=title, confidence=.90),
                    selected_point={"x": .24, "y": .481},
                )
                self.assertTrue(is_readable_map_callout(evidence))
                item = classify_map_callout(evidence)
                self.assertIsNotNone(item)
                self.assertEqual(item["type"], mushroom_type)
                self.assertEqual(item["size"], "large")
                self.assertTrue(item["target"])
                self.assertEqual(item["bbox"], [.1194, .3908, .2108, .0178])
                self.assertEqual(item["title_bbox"], item["bbox"])
                self.assertNotIn("outcome", item)
                self.assertNotIn("found", item)

    def test_map_classifier_returns_exact_normal_and_out_of_scope_items(self):
        expected = {
            "一般 火蘑菇": ("normal", "fire"),
            "一般 水晶蘑菇": ("normal", "crystal"),
            "一般 水蘑菇": ("normal", "water"),
            "一般 毒蘑菇": ("normal", "poison"),
            "一般 電蘑菇": ("normal", "electric"),
            "普通灰色蘑菇": ("normal", "gray"),
            "Normal Fire Mushroom": ("normal", "fire"),
            "大 灰色蘑菇": ("large", "gray"),
            "大 紅色蘑菇": ("large", "red"),
        }
        for title, (size, mushroom_type) in expected.items():
            with self.subTest(title=title):
                evidence = callout_evidence(
                    self.frame(title=title, confidence=1.0),
                    selected_point={"x": .24, "y": .481},
                )
                self.assertTrue(is_readable_map_callout(evidence))
                item = classify_map_callout(evidence)
                self.assertIsNotNone(item)
                self.assertEqual(item["size"], size)
                self.assertEqual(item["type"], mushroom_type)
                self.assertFalse(item["target"])
                self.assertEqual(item["bbox"], [.1194, .3908, .2108, .0178])
                self.assertNotIn("outcome", item)

    def test_map_classifier_keeps_readable_but_subthreshold_title_pending(self):
        for confidence in (.45, .50, .89):
            with self.subTest(confidence=confidence):
                evidence = callout_evidence(
                    self.frame(title="大 電蘑菇", confidence=confidence),
                    selected_point={"x": .24, "y": .481},
                )
                self.assertTrue(is_readable_map_callout(evidence))
                self.assertIsNone(classify_map_callout(evidence))

    def test_map_classifier_preserves_exact_ordinary_huali_event_as_non_target(self):
        for title in ("一般 華麗蘑菇", "一般华丽蘑菇", "一般　華麗 蘑菇"):
            with self.subTest(title=title):
                evidence = callout_evidence(
                    self.frame(title=title, confidence=.90),
                    selected_point={"x": .24, "y": .481},
                )
                self.assertTrue(is_readable_map_callout(evidence))
                item = classify_map_callout(evidence)
                self.assertIsNotNone(item)
                self.assertEqual(item["size"], "normal")
                self.assertEqual(item["type"], "event")
                self.assertFalse(item["target"])
                self.assertEqual(item["bbox"], [.1194, .3908, .2108, .0178])
                self.assertNotIn("outcome", item)

    def test_map_classifier_fails_closed_for_unknown_invalid_or_refinement_evidence(self):
        self.assertFalse(is_readable_map_callout({}))
        self.assertIsNone(classify_map_callout({}))

        unknown = callout_evidence(
            self.frame(title="神秘大奇怪蘑菇", confidence=1.0),
            selected_point={"x": .24, "y": .481},
        )
        self.assertFalse(unknown["valid"])
        self.assertFalse(is_readable_map_callout(unknown))
        self.assertIsNone(classify_map_callout(unknown))

        refinement = callout_refinement_evidence(
            self.frame(title="大 電蘑菇", confidence=.30),
            selected_point={"x": .24, "y": .481},
        )
        self.assertTrue(refinement["eligible"])
        self.assertFalse(refinement["valid"])
        self.assertFalse(is_readable_map_callout(refinement))
        self.assertIsNone(classify_map_callout(refinement))


if __name__ == "__main__":
    unittest.main()
