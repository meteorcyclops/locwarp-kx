"""Hardware-free tests for the intermediate mushroom callout gate."""

from __future__ import annotations

from copy import deepcopy
import io
import unittest

from PIL import Image, ImageDraw

from core.mushroom_callout import (
    MAX_HORIZONTAL_OCR_EDGE_CLIP,
    callout_dismissal_evidence,
    callout_evidence,
    classify_map_callout,
)


class MushroomCalloutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Geometry was measured from supervised iPhone acceptance. Recreate
        # the background and sanitized OCR here so CI needs no private photo
        # or machine-specific absolute path. Actual-photo acceptance is logged
        # separately in the task artifacts.
        image = Image.new("RGB", (1179, 2556), (70, 170, 60))
        ImageDraw.Draw(image).rectangle((109, 980, 470, 1120), fill=(25, 35, 20))
        output = io.BytesIO()
        image.save(output, "PNG")
        cls.image_bytes = output.getvalue()
        cls.reference = {"ocr": {"lines": [{}, {}, {},
            {"text": "一般 灰色蘑菇", "confidence": .5, "x": .1194, "y": .3908, "width": .2108, "height": .0178},
            {"text": "測試地點名稱", "confidence": 1., "x": .1069, "y": .4084, "width": .2327, "height": .0176},
            {"text": "＞", "confidence": .3, "x": .3459, "y": .4026, "width": .0377, "height": .0145},
        ]}}

    def frame(self):
        frame = deepcopy(self.reference)
        frame["image_bytes"] = self.image_bytes
        return frame

    def edge_frame(
        self,
        *,
        title="一般 水晶蘑菇",
        confidence=.95,
        dark=True,
        arrow=True,
        cta=False,
    ):
        """Recreate the observed left-clipped iPhone map callout.

        The tiny negative x values are real OCR output from the card touching
        the screen edge, not a licence to accept an arbitrary off-screen box.
        Keep this fixture deliberately close to the observed geometry so the
        test exercises the normalization and every downstream safety gate.
        """
        image = Image.new("RGB", (1179, 2556), (70, 170, 60))
        if dark:
            ImageDraw.Draw(image).rectangle((0, 980, 470, 1120), fill=(25, 35, 20))
        output = io.BytesIO()
        image.save(output, "PNG")
        lines = [
            {
                "text": title,
                "confidence": confidence,
                "x": -0.0002769,
                "y": .3908,
                "width": .2108,
                "height": .0178,
            },
            {
                "text": "Chiesa di Deserto",
                "confidence": 1.,
                "x": -0.0002238,
                "y": .4084,
                "width": .2327,
                "height": .0176,
            },
        ]
        if arrow:
            lines.append({
                "text": "＞",
                "confidence": .3,
                "x": .3459,
                "y": .4026,
                "width": .0377,
                "height": .0145,
            })
        if cta:
            lines.append({
                "text": "參加",
                "confidence": .99,
                "x": .12,
                "y": .421,
                "width": .08,
                "height": .012,
            })
        return {"image_bytes": output.getvalue(), "ocr": {"lines": lines}}

    def test_reference_black_callout_is_valid_without_screen_state_hint(self):
        frame = self.frame()
        frame["screen_state"] = "unknown"
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertTrue(result["valid"])
        self.assertEqual(result["reason"], "callout_verified")
        self.assertEqual(result["title"], "一般 灰色蘑菇")
        self.assertAlmostEqual(result["label_confidence"], 0.5)
        self.assertGreater(result["box"]["width"], 0.25)
        self.assertGreater(result["box"]["height"], 0.04)
        self.assertGreater(result["tap"]["x"], 0.34)
        self.assertLess(result["tap"]["x"], 0.40)

    def test_missing_mushroom_word_is_rejected(self):
        frame = self.frame()
        frame["ocr"]["lines"][3]["text"] = "一般 灰色"
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "mushroom_label_missing")

    def test_unknown_mushroom_prefix_is_rejected_by_exact_grammar(self):
        frame = self.frame()
        frame["ocr"]["lines"][3]["text"] = "神秘大奇怪蘑菇"
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "mushroom_label_missing")

    def test_event_card_is_navigation_only_not_an_element_target(self):
        from core.mushroom_targets import classify_four_elements
        frame = self.frame()
        frame["ocr"]["lines"][3]["text"] = "一般 華麗蘑菇"
        self.assertTrue(callout_evidence(frame, selected_point={"x": .24, "y": .481})["valid"])
        self.assertNotEqual(classify_four_elements(frame["ocr"])["outcome"], "found")

    def test_low_label_confidence_is_rejected_even_with_black_card(self):
        frame = self.frame()
        frame["ocr"]["lines"][3]["confidence"] = 0.44
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "mushroom_label_confidence_low")

    def test_card_outside_map_body_is_rejected(self):
        frame = self.frame()
        for index in (3, 4, 5):
            frame["ocr"]["lines"][index]["y"] += 0.50
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.981})

        self.assertFalse(result["valid"])

    def test_bright_background_is_not_a_callout(self):
        frame = self.frame()
        image = Image.new("RGB", (1179, 2556), (225, 225, 225))
        output = io.BytesIO()
        image.save(output, format="PNG")
        frame["image_bytes"] = output.getvalue()
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "callout_background_not_dark")

    def test_participation_label_cannot_be_a_mushroom_callout(self):
        frame = self.frame()
        frame["ocr"]["lines"][3]["text"] = "一般 參加蘑菇"
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "mushroom_label_forbidden")

    def test_participation_text_inside_card_invalidates_the_whole_card(self):
        frame = self.frame()
        frame["ocr"]["lines"].append({
            "text": "參加",
            "confidence": 0.99,
            "x": 0.12,
            "y": 0.421,
            "width": 0.08,
            "height": 0.012,
        })
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "mushroom_label_forbidden")

    def test_selected_point_must_be_below_and_near_the_card(self):
        frame = self.frame()
        result = callout_evidence(frame, selected_point={"x": 0.80, "y": 0.20})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "callout_selected_point_mismatch")

    def test_clipped_place_name_is_allowed_only_with_inside_title_and_arrow(self):
        frame = self.frame()
        frame['ocr']['lines'] = [
            {'text': '一般水蘑菇', 'confidence': .5, 'x': .034, 'y': .70, 'width': .174, 'height': .02},
            {'text': 'Chiesa di Ponso', 'confidence': .5, 'x': 0., 'y': .722, 'width': .236, 'height': .016},
            {'text': '＞', 'confidence': .5, 'x': .26, 'y': .715, 'width': .02, 'height': .014}]
        image = Image.new('RGB', (1179, 2556), (70, 170, 60))
        ImageDraw.Draw(image).rectangle((0, 1750, 355, 1940), fill=(25, 35, 20))
        output = io.BytesIO()
        image.save(output, 'PNG')
        frame['image_bytes'] = output.getvalue()
        result = callout_evidence(frame, selected_point={'x': .139, 'y': .795})
        self.assertTrue(result['valid'])
        self.assertEqual(result['box']['x'], 0.)
        # An exact edge-aligned title is now valid; only an overflow beyond
        # the explicit OCR clipping tolerance must remain rejected.
        frame['ocr']['lines'][0]['x'] = -(MAX_HORIZONTAL_OCR_EDGE_CLIP + .001)
        self.assertFalse(callout_evidence(frame, selected_point={'x': .139, 'y': .795})['valid'])

    def test_centered_title_over_wrapped_left_aligned_place(self):
        frame = self.frame()
        frame['ocr']['lines'] = [
            {'text': '一般水蘑菇', 'confidence': .5, 'x': .282, 'y': .348, 'width': .174, 'height': .016},
            {'text': 'Ufficio Postale Di S.', 'confidence': .5, 'x': .183, 'y': .368, 'width': .283, 'height': .016},
            {'text': 'Elena', 'confidence': 1., 'x': .183, 'y': .393, 'width': .08, 'height': .016},
            {'text': '＞', 'confidence': .5, 'x': .582, 'y': .37, 'width': .015, 'height': .018}]
        image = Image.new('RGB', (1179, 2556), (70, 170, 60))
        ImageDraw.Draw(image).rectangle((190, 865, 725, 1070), fill=(25, 35, 20))
        output = io.BytesIO()
        image.save(output, 'PNG')
        frame['image_bytes'] = output.getvalue()
        self.assertTrue(callout_evidence(frame, selected_point={'x': .384, 'y': .468})['valid'])
        frame['ocr']['lines'][1]['x'] = .02
        frame['ocr']['lines'][1]['width'] = .10
        self.assertFalse(callout_evidence(frame, selected_point={'x': .384, 'y': .468})['valid'])

    def test_tiny_left_edge_clip_is_accepted_for_navigation_and_dismissal(self):
        frame = self.edge_frame()

        evidence = callout_evidence(frame, selected_point={"x": .24, "y": .481})
        self.assertTrue(evidence["valid"])
        self.assertEqual(evidence["reason"], "callout_verified")
        self.assertEqual(evidence["title_bbox"]["x"], 0.0)
        self.assertEqual(evidence["title_bbox"]["width"], .210523)

        dismissal = callout_dismissal_evidence(
            frame, selected_point={"x": .24, "y": .481}
        )
        self.assertFalse(dismissal["valid"])
        self.assertTrue(dismissal["dismissal_eligible"])
        self.assertEqual(dismissal["purpose"], "selected_icon_dismissal")
        self.assertIsNone(dismissal["tap"])

    def test_left_edge_normal_mushroom_is_a_non_target_map_item(self):
        evidence = callout_evidence(
            self.edge_frame(title="一般 水晶蘑菇", confidence=.95),
            selected_point={"x": .24, "y": .481},
        )
        item = classify_map_callout(evidence)

        self.assertIsNotNone(item)
        self.assertEqual(item["size"], "normal")
        self.assertEqual(item["type"], "crystal")
        self.assertFalse(item["target"])

    def test_negative_clip_beyond_tolerance_is_rejected(self):
        frame = self.edge_frame()
        frame["ocr"]["lines"][0]["x"] = -(MAX_HORIZONTAL_OCR_EDGE_CLIP + .001)

        result = callout_evidence(frame, selected_point={"x": .24, "y": .481})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "mushroom_label_missing")

    def test_left_edge_support_does_not_weaken_callout_safety_gates(self):
        cases = [
            (
                self.edge_frame(cta=True),
                {"x": .24, "y": .481},
                "mushroom_label_forbidden",
            ),
            (
                self.edge_frame(dark=False),
                {"x": .24, "y": .481},
                "callout_background_not_dark",
            ),
            (
                self.edge_frame(arrow=False),
                {"x": .24, "y": .481},
                "callout_arrow_missing",
            ),
            (
                self.edge_frame(),
                {"x": .80, "y": .20},
                "callout_selected_point_mismatch",
            ),
        ]
        for frame, selected_point, reason in cases:
            with self.subTest(reason=reason):
                result = callout_evidence(frame, selected_point=selected_point)
                self.assertFalse(result["valid"])
                self.assertEqual(result["reason"], reason)


if __name__ == "__main__":
    unittest.main()
