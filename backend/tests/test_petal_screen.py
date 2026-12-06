"""Regression cases derived from the iPhone petal picker observed 2026-09-07."""
import importlib.util
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
spec = importlib.util.spec_from_file_location("petal_probe", Path(__file__).parents[2] / "scripts/petal_probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def line(text, x, y, confidence=1, width=.04):
    return dict(text=text, x=x, y=y, confidence=confidence, width=width, height=.018)


class PetalScreenTests(unittest.TestCase):
    def frame(self, offset=0):
        return {"lines": [line("大家一起", .73, .24),
            line("約1400朵花的步行距離／還剩14分鐘", .20, .27, .5),
            line("230", .12, .536 + offset),  # nectar, must not be stock
            line("235", .42, .536 + offset),
            line("84", .220, .642 + offset),
            line("89", .525, .642 + offset),
            line("白色花瓣", .126, .690 + offset, width=.145),
            line("黃色花瓣", .428, .690 + offset, width=.145),
            line("紅色花瓣", .730, .690 + offset, width=.145),
            line("黃色洋桔梗", .730, .93 + offset, width=.18)]}

    def test_reads_petals_not_nectar_and_excludes_rare(self):
        result = probe.read_menu(self.frame())
        self.assertTrue(result["valid"])
        self.assertEqual(result["cards"]["白色花瓣"]["count"], 84)
        self.assertEqual(result["cards"]["黃色花瓣"]["count"], 89)
        self.assertIsNone(result["cards"]["紅色花瓣"]["count"])
        self.assertNotIn("黃色洋桔梗", result["cards"])

    def test_scrolling_keeps_numeric_pairing(self):
        self.assertEqual(probe.read_menu(self.frame(-.12))["cards"]["黃色花瓣"]["count"], 89)

    def test_black_frame_not_a_menu(self):
        self.assertFalse(probe.read_menu({"lines": []})["valid"])

    def test_missing_anchors_prevent_action(self):
        frame = self.frame()
        frame["lines"] = frame["lines"][2:]
        self.assertFalse(probe.read_menu(frame)["valid"])

    def test_ambiguous_and_low_confidence_count_are_unknown(self):
        frame = self.frame()
        frame["lines"].append(line("8", .225, .641))
        self.assertIsNone(probe.read_menu(frame)["cards"]["白色花瓣"]["count"])
        frame = self.frame()
        frame["lines"][4]["confidence"] = .5
        self.assertIsNone(probe.read_menu(frame)["cards"]["白色花瓣"]["count"])

    def test_duplicate_target_labels_prevent_action(self):
        frame = self.frame()
        frame["lines"].append(line("黃色花瓣", .428, .7, width=.145))
        self.assertFalse(probe.read_menu(frame)["valid"])

    def test_badge_roi_reads_whole_number_and_keeps_unknown_unknown(self):
        self.assertEqual(probe.badge_reading({"lines":[line("77",.22,.64)]}), (77,1))
        self.assertEqual(probe.badge_reading({"lines":[]}), (None,0))
        self.assertEqual(probe.badge_reading({"lines":[line("77",.22,.64,.5)]}), (None,0))

    def test_ambiguous_or_invalid_confidence_badge_is_rejected(self):
        self.assertEqual(probe.badge_reading({"lines":[line("7",.22,.64),line("7",.24,.64)]}), (None,0))
        for confidence in (float("nan"),float("inf"),1.1):
            self.assertEqual(probe.badge_reading({"lines":[line("77",.22,.64,confidence)]}), (None,0))


if __name__ == "__main__":
    unittest.main()
