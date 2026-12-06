"""Black-box regression tests for the current large five-element scope.

The game label commonly appears as ``大`` followed by a colour/element name,
not necessarily as ``大型``.  These fixtures keep the label on one OCR line;
normal whitespace (including a full-width space) must not change its high
confidence classification.
"""

from __future__ import annotations

import unittest

from core.mushroom_targets import classify_four_elements


def _line(
    text: str,
    *,
    confidence: float = 0.96,
    y: float = 0.10,
    x: float = 0.10,
    width: float = 0.34,
    height: float = 0.03,
) -> dict:
    return {
        "text": text,
        "confidence": confidence,
        "x": x,
        "y": y,
        "width": width,
        "height": height,
    }


def _details(label: str, *, label_confidence: float = 0.96) -> dict:
    return {
        "width": 1179,
        "height": 2556,
        "lines": [
            _line(label, confidence=label_confidence, y=0.10),
            _line("大家的合計工作力", y=0.30, width=0.42),
            _line("參加", y=0.40, width=0.12),
        ],
    }


class MushroomLargeLabelTests(unittest.TestCase):
    def assert_large_target(self, label: str, expected_type: str) -> None:
        result = classify_four_elements(_details(label))
        self.assertEqual(result["outcome"], "found", result)
        targets = [item for item in result["items"] if item.get("target") is True]
        self.assertEqual(len(targets), 1, result)
        self.assertEqual(targets[0]["size"], "large")
        self.assertEqual(targets[0]["type"], expected_type)

    def test_large_element_labels_use_the_common_short_size_marker(self) -> None:
        cases = {
            "大 火蘑菇": "fire",
            "大 火焰蘑菇": "fire",
            "大 水晶蘑菇": "crystal",
            "大 水蘑菇": "water",
            "大 毒蘑菇": "poison",
            "大 電蘑菇": "electric",
        }
        for label, expected_type in cases.items():
            with self.subTest(label=label):
                self.assert_large_target(label, expected_type)

    def test_same_line_normal_and_full_width_spaces_are_normalized(self) -> None:
        for label in ("大 火蘑菇", "大　火蘑菇", "大  火焰蘑菇"):
            with self.subTest(label=label):
                self.assert_large_target(label, "fire")

    def test_large_electric_english_and_spacing_variants_are_targets(self) -> None:
        for label in ("大　電蘑菇", "大  電氣 蘑菇", "Large Electric Mushroom"):
            with self.subTest(label=label):
                result = classify_four_elements(_details(label))
                self.assertEqual(result["outcome"], "found", result)
                self.assertEqual(result["items"][0]["type"], "electric")
                self.assertTrue(result["items"][0]["target"])

    def test_callout_location_suffix_is_not_invented_as_a_details_label(self) -> None:
        result = classify_four_elements(_details("大 電蘑菇 / Chiesa di Deserto"))
        self.assertEqual(result["outcome"], "unknown", result)
        self.assertEqual(result["reason"], "ambiguous_labels", result)

    def test_missing_large_marker_is_not_found(self) -> None:
        result = classify_four_elements(_details("火蘑菇"))
        self.assertNotEqual(result["outcome"], "found", result)

    def test_ordinary_marker_is_not_found(self) -> None:
        result = classify_four_elements(_details("一般 火蘑菇"))
        self.assertNotEqual(result["outcome"], "found", result)
        self.assertEqual(result["outcome"], "no_target", result)

    def test_small_marker_is_not_found(self) -> None:
        result = classify_four_elements(_details("小 火蘑菇"))
        self.assertNotEqual(result["outcome"], "found", result)
        self.assertEqual(result["outcome"], "no_target", result)

    def test_low_confidence_large_label_is_not_found(self) -> None:
        result = classify_four_elements(_details("大 火蘑菇", label_confidence=0.5))
        self.assertNotEqual(result["outcome"], "found", result)
        self.assertEqual(result["reason"], "low_confidence_mushroom_label", result)


if __name__ == "__main__":
    unittest.main()
