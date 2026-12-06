"""Regression tests for an ordinary-poison map name card.

The card is a map-callout observation only.  These tests intentionally do not
open a details page, send a phone action, or exercise a live notification.
"""

from __future__ import annotations

import unittest

from core.mushroom_callout import callout_evidence, classify_map_callout, is_readable_map_callout
from tests.test_mushroom_soft_callout import card_frame


def ordinary_poison_card(confidence: float) -> dict:
    frame = card_frame(confidence=confidence)
    frame["ocr"]["lines"][3].update(text="一般 毒蘑菇", confidence=confidence)
    return frame


class OrdinaryPoisonMapCalloutRegressionTests(unittest.TestCase):
    def test_high_confidence_ordinary_poison_is_non_target_without_details(self) -> None:
        frame = ordinary_poison_card(.99)
        evidence = callout_evidence(frame, selected_point=frame["candidate"]["tap"])

        self.assertTrue(evidence["valid"])
        self.assertTrue(is_readable_map_callout(evidence))
        item = classify_map_callout(evidence)
        self.assertIsNotNone(item)
        self.assertEqual(item["label"], "一般 毒蘑菇")
        self.assertEqual(item["size"], "normal")
        self.assertEqual(item["type"], "poison")
        self.assertFalse(item["target"])
        self.assertNotIn("outcome", item)
        self.assertNotIn("found", item)
        self.assertFalse(frame["details_evidence"]["valid"])

    def test_low_confidence_ordinary_poison_stays_pending_not_large_or_confirmed(self) -> None:
        for confidence in (.50, .89):
            with self.subTest(confidence=confidence):
                frame = ordinary_poison_card(confidence)
                evidence = callout_evidence(frame, selected_point=frame["candidate"]["tap"])

                # The complete title is readable for navigation at the .45
                # floor, but the map classifier still requires .90.
                self.assertTrue(evidence["valid"])
                self.assertTrue(is_readable_map_callout(evidence))
                self.assertIsNone(classify_map_callout(evidence))


if __name__ == "__main__":
    unittest.main()
