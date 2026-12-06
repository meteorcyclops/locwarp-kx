"""Numeric and geometric gates for ordinary-petal switch targets."""

import math
import sys
import unittest
from pathlib import Path


SCRIPTS = Path(__file__).parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from petal_targets import FLOWERS, checked_switch_target


SIZE = {"width": 393, "height": 852}


def result(*, observed_at=1000.0, selected="白色花瓣", source_count=84,
           source_confidence=0.95, target="黃色花瓣", target_count=89,
           target_confidence=0.95, target_tap=None, header_remaining=None,
           planting=True, valid=True):
    taps = {
        "白色花瓣": [.20, .70],
        "黃色花瓣": [.50, .70],
        "紅色花瓣": [.80, .70],
        "藍色花瓣": [.20, .70],
    }
    if target_tap is not None:
        taps[target] = list(target_tap)
    cards = {
        flower: {
            "count": 84 if flower == "白色花瓣" else 89,
            "confidence": .95,
            "tap": taps[flower],
        }
        for flower in FLOWERS
    }
    cards["白色花瓣"].update(count=source_count, confidence=source_confidence)
    cards[target].update(count=target_count, confidence=target_confidence)
    if header_remaining is None:
        header_remaining = cards[selected]["count"]
    return {
        "observed_at": observed_at,
        "ocr": {"width": 1179, "height": 2556},
        "menu": {
            "valid": valid,
            "selected": selected,
            "planting": planting,
            "header_remaining": header_remaining,
            "cards": cards,
        },
    }


class PetalTargetGateTests(unittest.TestCase):
    def assert_gate(self, payload, reason, *, target="黃色花瓣", source="白色花瓣"):
        with self.assertRaisesRegex(ValueError, reason):
            checked_switch_target(payload, target=target, source=source,
                                  now=1000.5, size=SIZE)

    def test_valid_red_target_uses_the_red_column(self):
        point = checked_switch_target(result(target="紅色花瓣", target_tap=(.80, .70)),
                                      target="紅色花瓣", source="白色花瓣",
                                      now=1000.5, size=SIZE)
        self.assertEqual(point, {"x": .80 * 393, "y": .70 * 852})

    def test_valid_blue_target_is_inside_inventory_and_away_from_back(self):
        point = checked_switch_target(result(target="藍色花瓣", target_tap=(.20, .70)),
                                      target="藍色花瓣", source="白色花瓣",
                                      now=1000.5, size=SIZE)
        self.assertEqual(point, {"x": .20 * 393, "y": .70 * 852})
        self.assert_gate(result(target="藍色花瓣", target_tap=(.20, .92)),
                         "target_outside_calibrated_label", target="藍色花瓣")

    def test_red_target_in_wrong_column_is_rejected(self):
        self.assert_gate(result(target="紅色花瓣", target_tap=(.50, .70)),
                         "target_outside_calibrated_label", target="紅色花瓣")

    def test_zero_noninteger_or_low_confidence_target_is_rejected(self):
        self.assert_gate(result(target_count=0), "target_stock_insufficient")
        self.assert_gate(result(target_count=5.0), "target_stock_unverified")
        self.assert_gate(result(target_confidence=.89), "target_stock_unverified")
        self.assert_gate(result(target_confidence=float("nan")), "target_stock_unverified")

    def test_bad_source_confidence_and_header_mismatch_are_rejected(self):
        self.assert_gate(result(source_confidence=.89), "target_stock_unverified")
        self.assert_gate(result(header_remaining=83), "source_header_mismatch")

    def test_missing_rare_or_unknown_target_cannot_be_tapped(self):
        payload = result()
        del payload["menu"]["cards"]["紅色花瓣"]
        self.assert_gate(payload, "target_stock_unverified", target="紅色花瓣")
        self.assert_gate(result(), "screen_or_target_unverified", target="黃色洋桔梗")

    def test_stale_wrong_screen_selection_and_nonplanting_are_rejected(self):
        self.assert_gate(result(observed_at=994.5), "screen_or_target_unverified")
        self.assert_gate(result(observed_at=float("nan")), "screen_or_target_unverified")
        self.assert_gate(result(selected="紅色花瓣"), "screen_or_target_unverified")
        self.assert_gate(result(planting=False), "screen_or_target_unverified")
        self.assert_gate(result(valid=False), "screen_or_target_unverified")

    def test_invalid_dimensions_and_nonfinite_coordinates_are_rejected(self):
        payload = result()
        payload["ocr"]["width"] = 1178
        self.assert_gate(payload, "screen_or_target_unverified")

        payload = result(target_tap=(float("nan"), .70))
        self.assert_gate(payload, "target_outside_calibrated_label")
        payload = result(target_tap=(.50, float("inf")))
        self.assert_gate(payload, "target_outside_calibrated_label")


if __name__ == "__main__":
    unittest.main()
