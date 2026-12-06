"""Offline tests for the fail-closed idle mushroom details evidence gate."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from core.mushroom_idle_details import (
    idle_details_evidence,
    idle_navigation_evidence,
    idle_details_refinement_eligible,
)


REAL_FRAME_OCR = Path(
    "/Users/USER/locwarp-fixtures/work/"
    "target_device-city-scan-05/frame-009.json"
)


def _line(text, confidence=1.0, bbox=(0.0, 0.0, 0.1, 0.02)):
    x, y, width, height = bbox
    return {
        "text": text,
        "confidence": confidence,
        "x": x,
        "y": y,
        "width": width,
        "height": height,
    }


def _ocr(*, title="一般 火蘑菇", title_confidence=1.0,
         description="只有不怕火的紅色皮克敏可以摧毀火蘑菇。",
         description_confidence=1.0, strength="3,850,200",
         strength_confidence=1.0, join="參加", join_confidence=1.0,
         shift=0.0):
    return {
        "lines": [
            _line(strength, strength_confidence, (0.012, 0.442 + shift, 0.387, 0.043)),
            _line(title, title_confidence, (0.305, 0.566 + shift, 0.375, 0.035)),
            _line(description, description_confidence, (0.107, 0.616 + shift, 0.786, 0.020)),
            _line(join, join_confidence, (0.421, 0.670 + shift, 0.170, 0.028)),
        ]
    }


class MushroomIdleDetailsTests(unittest.TestCase):
    def test_strict_positive_has_exact_description_index(self):
        result = idle_details_evidence(_ocr())
        self.assertTrue(result["valid"])
        self.assertEqual(result["description_indices"], [2])
        self.assertEqual(result["anchors"]["description"][0]["index"], 2)
        self.assertNotIn("workload", result["anchors"])
        self.assertNotIn("總工作量", result["anchors"])

    def test_large_fire_title_is_still_an_exact_supported_title(self):
        result = idle_details_evidence(_ocr(title="大型 火蘑菇"))
        self.assertTrue(result["valid"])

    def test_real_frame_is_refinement_only_until_title_and_join_are_reocrd(self):
        if not REAL_FRAME_OCR.exists():
            self.skipTest("real offline fixture is not present")
        with REAL_FRAME_OCR.open(encoding="utf-8") as stream:
            ocr = json.load(stream)["ocr"]
        strict = idle_details_evidence(ocr)
        eligible = idle_details_refinement_eligible(ocr)
        self.assertFalse(strict["valid"])
        self.assertFalse(strict["anchors"]["title"][0]["confidence"] >= 0.90)
        self.assertFalse(strict["anchors"]["join"][0]["confidence"] >= 0.90)
        self.assertTrue(eligible["eligible"])
        self.assertFalse(eligible["valid"])
        self.assertEqual(eligible["description_indices"], [5])
        self.assertEqual(eligible["anchors"]["description"][0]["index"], 5)

    def test_missing_description_fails_closed(self):
        data = _ocr()
        data["lines"].pop(2)
        result = idle_details_evidence(data)
        self.assertFalse(result["valid"])
        self.assertEqual(result["description_indices"], [])

    def test_low_confidence_description_is_not_raised_or_accepted(self):
        result = idle_details_evidence(_ocr(description_confidence=0.89))
        self.assertFalse(result["valid"])
        self.assertEqual(result["anchors"]["description"][0]["confidence"], 0.89)
        self.assertFalse(idle_details_refinement_eligible(_ocr(description_confidence=0.89))["eligible"])

    def test_title_and_join_below_strict_threshold_are_not_valid(self):
        result = idle_details_evidence(_ocr(title_confidence=0.50, join_confidence=0.30))
        self.assertFalse(result["valid"])
        self.assertTrue(idle_details_refinement_eligible(_ocr(
            title_confidence=0.50, join_confidence=0.30
        ))["eligible"])

    def test_navigation_accepts_exact_low_confidence_title_but_not_join(self):
        result = idle_navigation_evidence(_ocr(title_confidence=0.50, join_confidence=1.0))
        self.assertTrue(result["valid"])
        self.assertNotIn("tap", result)
        self.assertNotIn("target", result)
        self.assertFalse(idle_navigation_evidence(_ocr(
            title_confidence=0.50, join_confidence=0.30
        ))["valid"])

    def test_navigation_title_below_its_exact_label_floor_is_rejected(self):
        result = idle_navigation_evidence(_ocr(title_confidence=0.29, join_confidence=1.0))
        self.assertFalse(result["valid"])

    def test_observed_water_sheet_can_return_without_certifying_low_title(self):
        data = _ocr(title="一般 水蘑菇", title_confidence=.30, strength_confidence=.50,
            description="只有會游泳的藍色皮克敏可以摧毀水蘑菇。")
        self.assertTrue(idle_navigation_evidence(data)["valid"])
        self.assertFalse(idle_details_evidence(data)["valid"])
        data['lines'][1]['text'] = '一般火蘑菇'
        self.assertFalse(idle_navigation_evidence(data)["valid"])

    def test_other_mushroom_title_is_rejected(self):
        result = idle_details_evidence(_ocr(title="一般 灰色蘑菇"))
        self.assertFalse(result["valid"])

    def test_type_inconsistent_description_is_rejected(self):
        result = idle_details_evidence(_ocr(description="只有藍色皮克敏可以摧毀水蘑菇。"))
        self.assertFalse(result["valid"])

    def test_number_without_thousands_separators_is_not_strength_anchor(self):
        result = idle_details_evidence(_ocr(strength="3850200"))
        self.assertFalse(result["valid"])

    def test_card_or_status_bar_geometry_is_rejected(self):
        data = _ocr()
        # Exact words in a card/status location do not become details-sheet
        # evidence merely because the OCR text is good.
        for line in data["lines"]:
            line["y"] -= 0.30
        result = idle_details_evidence(data)
        self.assertFalse(result["valid"])

    def test_arbitrary_join_prefix_is_rejected(self):
        result = idle_details_evidence(_ocr(join="票券參加"))
        self.assertFalse(result["valid"])

    def test_ticket_icon_ocr_prefix_is_the_only_permitted_prefix(self):
        result = idle_details_evidence(_ocr(join="砂參加"))
        self.assertTrue(result["valid"])

    def test_wrong_vertical_order_is_rejected(self):
        data = _ocr()
        data["lines"][2]["y"] = 0.54
        result = idle_details_evidence(data)
        self.assertFalse(result["valid"])

    def test_invalid_bbox_fails_closed(self):
        data = _ocr()
        data["lines"][1]["width"] = 0.0
        result = idle_details_evidence(data)
        self.assertFalse(result["valid"])

    def test_duplicate_exact_anchor_is_ambiguous(self):
        data = _ocr()
        data["lines"].append(_line("參加", 1.0, (0.45, 0.69, 0.10, 0.02)))
        result = idle_details_evidence(data)
        self.assertFalse(result["valid"])

    def test_refinement_is_never_a_valid_action_gate(self):
        result = idle_details_refinement_eligible(_ocr(
            title_confidence=0.50, join_confidence=0.30
        ))
        self.assertTrue(result["eligible"])
        self.assertFalse(result["valid"])
        self.assertNotIn("tap", result)
        self.assertNotIn("target", result)


if __name__ == "__main__":
    unittest.main()
