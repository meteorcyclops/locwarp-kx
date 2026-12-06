"""Hardware-free tests for the scoped five-element mushroom policy."""

from __future__ import annotations

import unittest

from core.mushroom_targets import TARGET_SCOPE, classify_four_elements, classify_target_scope


def _line(
    text: str,
    *,
    confidence: float = 1.0,
    x: float = 0.10,
    y: float = 0.10,
    width: float = 0.30,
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


def _ocr(*texts: str, confidence: float = 1.0) -> dict:
    return {
        "width": 1179,
        "height": 2556,
        "lines": [
            _line(text, confidence=confidence, y=0.08 + number * 0.09)
            for number, text in enumerate(texts)
        ],
    }


def _details(label: str, *, workload: str = "總工作量", join: str = "參加") -> dict:
    return _ocr(label, workload, join)


def _list(
    *labels: str,
    complete: str | None = None,
    expedition: str = "遠征",
    mushroom_ui: str = "蘑菇列表",
) -> dict:
    values = [expedition, mushroom_ui, *labels]
    if complete is not None:
        values.append(complete)
    return _ocr(*values)


PHONE_CONTEXT = {
    "source": "phone",
    "device_udid": "TARGET_DEVICE-1",
    "expected_udid": "TARGET_DEVICE-1",
    "location_epoch": 7,
    "expected_epoch": 7,
    "captured_at": 100.0,
    "gps_ack_at": 100.0,
    "app_verified": True,
}


class MushroomTargetPolicyTests(unittest.TestCase):
    def assertFound(self, result: dict, mushroom_type: str) -> None:
        self.assertEqual(result["outcome"], "found")
        self.assertTrue(any(item["target"] for item in result["items"]))
        self.assertEqual(
            next(item for item in result["items"] if item["target"])["type"],
            mushroom_type,
        )

    def test_scope_is_exactly_the_five_requested_elements(self):
        self.assertEqual(TARGET_SCOPE, ("fire", "crystal", "water", "poison", "electric"))

    def test_historical_classifier_import_is_the_canonical_classifier(self):
        self.assertIs(classify_four_elements, classify_target_scope)

    def test_large_fire_details_is_target(self):
        self.assertFound(classify_four_elements(_details("大型火焰蘑菇")), "fire")

    def test_large_crystal_details_is_target(self):
        self.assertFound(classify_four_elements(_details("大型水晶蘑菇")), "crystal")

    def test_large_water_english_details_is_target(self):
        self.assertFound(
            classify_four_elements(_details("Large Water Mushroom", workload="Total workload", join="Join")),
            "water",
        )

    def test_large_poison_details_is_target(self):
        self.assertFound(classify_four_elements(_details("大型毒蘑菇")), "poison")

    def test_large_color_details_is_valid_but_out_of_scope(self):
        result = classify_four_elements(_details("大型紅色蘑菇"))
        self.assertEqual(result["outcome"], "no_target")
        self.assertEqual(result["screen_state"], "mushroom_details")
        self.assertFalse(result["items"][0]["target"])
        self.assertEqual(result["items"][0]["type"], "red")

    def test_large_electric_details_is_target(self):
        result = classify_four_elements(
            _details("Large Electric Mushroom", workload="Total workload", join="Join")
        )
        self.assertEqual(result["outcome"], "found")
        self.assertTrue(result["items"][0]["target"])
        self.assertEqual(result["items"][0]["type"], "electric")

    def test_ordinary_four_element_details_is_not_target(self):
        result = classify_four_elements(_details("普通火焰蘑菇"))
        self.assertEqual(result["outcome"], "no_target")
        self.assertFalse(result["items"][0]["target"])

    def test_giant_four_element_details_is_not_target(self):
        result = classify_four_elements(
            _details("Giant Fire Mushroom", workload="Total workload", join="Join")
        )
        self.assertEqual(result["outcome"], "no_target")
        self.assertEqual(result["items"][0]["size"], "giant")
        self.assertFalse(result["items"][0]["target"])

    def test_incomplete_list_with_only_large_color_is_unknown(self):
        result = classify_four_elements(_list("大型紅色蘑菇"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "out_of_scope_incomplete_list")
        self.assertEqual(result["screen_state"], "mushroom_list")
        self.assertIsNone(result["density_count"])
        self.assertEqual(result["items"][0]["type"], "red")
        self.assertFalse(result["items"][0]["target"])

    def test_complete_list_with_only_out_of_scope_items_is_no_target(self):
        result = classify_four_elements(_list("大型紅色蘑菇", complete="全部"))
        self.assertEqual(result["outcome"], "no_target")
        self.assertEqual(result["screen_state"], "mushroom_list")
        self.assertEqual(result["density_count"], 1)

    def test_in_scope_item_is_positive_even_in_incomplete_list(self):
        result = classify_four_elements(_list("大型火焰蘑菇"))
        self.assertFound(result, "fire")
        self.assertIsNone(result["density_count"])

    def test_complete_mixed_list_is_positive_and_counts_visible_items(self):
        result = classify_four_elements(
            _list("大型紅色蘑菇", "大型水蘑菇", complete="全部")
        )
        self.assertFound(result, "water")
        self.assertEqual(result["density_count"], 2)
        self.assertFalse(result["items"][0]["target"])
        self.assertTrue(result["items"][1]["target"])

    def test_incomplete_list_of_ordinary_items_remains_generic_unknown(self):
        result = classify_four_elements(_list("普通紅色蘑菇", "小型火焰蘑菇"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "incomplete_mushroom_list")

    def test_missing_expedition_evidence_stays_unknown(self):
        result = classify_four_elements(
            _ocr("蘑菇列表", "大型火焰蘑菇", "大型紅色蘑菇")
        )
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["screen_state"], "unknown")

    def test_missing_mushroom_list_evidence_stays_unknown(self):
        result = classify_four_elements(
            _ocr("遠征", "大型火焰蘑菇", "大型紅色蘑菇")
        )
        self.assertEqual(result["outcome"], "unknown")

    def test_phone_wrong_udid_stays_blocked_unknown(self):
        context = dict(PHONE_CONTEXT, device_udid="OTHER")
        result = classify_four_elements(
            _details("大型火焰蘑菇"), context=context, now=104.0
        )
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["screen_state"], "blocked")
        self.assertEqual(result["reason"], "phone_udid_mismatch")

    def test_phone_stale_frame_stays_blocked_unknown(self):
        context = dict(PHONE_CONTEXT, captured_at=94.0, gps_ack_at=94.0)
        result = classify_four_elements(
            _details("大型火焰蘑菇"), context=context, now=100.0
        )
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["screen_state"], "blocked")
        self.assertEqual(result["reason"], "phone_frame_stale")

    def test_phone_missing_ack_stays_blocked_unknown(self):
        context = dict(PHONE_CONTEXT, gps_ack_at=None)
        result = classify_four_elements(
            _details("大型火焰蘑菇"), context=context, now=104.0
        )
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["screen_state"], "blocked")
        self.assertEqual(result["reason"], "phone_gps_ack_missing")

    def test_low_confidence_target_stays_unknown(self):
        result = classify_four_elements(
            {
                "width": 1179,
                "height": 2556,
                "lines": [
                    _line("大型火焰蘑菇", confidence=0.89),
                    _line("總工作量", y=0.20),
                    _line("參加", y=0.30),
                ],
            }
        )
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "low_confidence_mushroom_label")

    def test_malformed_bbox_stays_unknown(self):
        result = classify_four_elements(
            {"width": 1179, "height": 2556, "lines": [_line("大型火焰蘑菇", x=-0.1)]}
        )
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "malformed_bbox_0")

    def test_giant_substring_contradiction_stays_unknown(self):
        result = classify_four_elements(
            _details("Giant Large Fire Mushroom", workload="Total workload", join="Join")
        )
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "ambiguous_labels")

    def test_single_name_without_screen_evidence_stays_unknown(self):
        result = classify_four_elements(_ocr("大型火焰蘑菇"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["items"], [])

    def test_offline_context_never_claims_phone_verified(self):
        result = classify_four_elements(
            _details("大型火焰蘑菇"), context={"source": "offline", "app_verified": True}
        )
        self.assertFound(result, "fire")
        self.assertIn("offline", result["reason"])


if __name__ == "__main__":
    unittest.main()
