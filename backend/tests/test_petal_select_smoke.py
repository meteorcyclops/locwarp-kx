"""Pure safety gates for the bounded ordinary-petal selection smoke."""

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

from PIL import Image


SCRIPT_DIR = Path(__file__).parents[2] / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
MODULE_PATH = SCRIPT_DIR / "petal_select_smoke.py"
SPEC = importlib.util.spec_from_file_location("petal_select_smoke", MODULE_PATH)
SELECT = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = SELECT
SPEC.loader.exec_module(SELECT)


SIZE = {"width": 393, "height": 852}


def result(*, observed_at=1000.0, target_count=89, target_confidence=0.95,
           target_tap=(0.50, 0.70), ocr_width=1179, ocr_height=2556,
           selected="白色花瓣"):
    return {
        "observed_at": observed_at,
        "ocr": {"width": ocr_width, "height": ocr_height},
        "menu": {
            "valid": True,
            "selected": selected,
            "cards": {
                "白色花瓣": {
                    "count": 84,
                    "confidence": 0.95,
                    "tap": [0.20, 0.70],
                },
                "黃色花瓣": {
                    "count": target_count,
                    "confidence": target_confidence,
                    "tap": list(target_tap),
                },
            },
        },
    }


class PetalSelectSmokeTests(unittest.TestCase):
    def assert_gate_error(self, payload, message):
        with self.assertRaisesRegex(ValueError, message):
            SELECT.checked_target(
                payload,
                target="黃色花瓣",
                source="白色花瓣",
                now=1000.5,
                size=SIZE,
            )

    def test_valid_target_returns_wda_point_coordinates(self):
        point = SELECT.checked_target(
            result(),
            target="黃色花瓣",
            source="白色花瓣",
            now=1000.5,
            size=SIZE,
        )

        self.assertEqual(point, {"x": 196.5, "y": 596.4})

    def test_stale_frame_is_rejected(self):
        self.assert_gate_error(result(observed_at=994.5), "screen_or_target_unverified")

    def test_nan_timestamp_is_rejected(self):
        self.assert_gate_error(result(observed_at=float("nan")), "screen_or_target_unverified")

    def test_incorrect_ocr_or_window_dimensions_are_rejected(self):
        self.assert_gate_error(result(ocr_width=1178), "screen_or_target_unverified")
        with self.assertRaisesRegex(ValueError, "screen_or_target_unverified"):
            SELECT.checked_target(
                result(),
                target="黃色花瓣",
                source="白色花瓣",
                now=1000.5,
                size={"width": 1179, "height": 2556},
            )

    def test_rare_or_unknown_flower_is_rejected(self):
        payload = result()
        payload["menu"]["cards"]["紅色花瓣"] = {
            "count": 10,
            "confidence": 0.99,
            "tap": [0.80, 0.70],
        }
        with self.assertRaisesRegex(ValueError, "screen_or_target_unverified"):
            SELECT.checked_target(
                payload,
                target="紅色花瓣",
                source="白色花瓣",
                now=1000.5,
                size=SIZE,
            )

        with self.assertRaisesRegex(ValueError, "screen_or_target_unverified"):
            SELECT.checked_target(
                result(),
                target="未知花瓣",
                source="白色花瓣",
                now=1000.5,
                size=SIZE,
            )

    def test_zero_or_low_confidence_stock_is_rejected(self):
        self.assert_gate_error(result(target_count=0), "target_stock_unverified")
        self.assert_gate_error(result(target_confidence=0.89), "target_stock_unverified")

    def test_nan_or_off_card_tap_is_rejected(self):
        self.assert_gate_error(result(target_tap=(float("nan"), 0.70)), "target_outside_calibrated_label")
        self.assert_gate_error(result(target_tap=(0.80, 0.70)), "target_outside_calibrated_label")
        self.assert_gate_error(result(target_tap=(0.50, 0.50)), "target_outside_calibrated_label")

    def test_idle_reference_rejects_black_and_wrong_size_images(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            black_a = directory / "black-a.png"
            black_b = directory / "black-b.png"
            Image.new("RGB", (1179, 2556), (0, 0, 0)).save(black_a)
            Image.new("RGB", (1179, 2556), (0, 0, 0)).save(black_b)
            self.assertFalse(SELECT.idle_matches(black_a, black_b))

            square = directory / "square.png"
            Image.new("RGB", (100, 100), (255, 255, 255)).save(square)
            self.assertFalse(SELECT.idle_matches(square, square))


if __name__ == "__main__":
    unittest.main()
