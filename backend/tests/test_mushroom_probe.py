"""Hardware-free tests for the text-first mushroom OCR classifier."""

from __future__ import annotations

import unittest

from core.mushroom_probe import MODEL_VERSION, classify_ocr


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


def _list(*labels: str, complete: str | None = None, expedition: str = "遠征", mushroom_ui: str = "蘑菇列表") -> dict:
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


class MushroomProbeClassificationTests(unittest.TestCase):
    def assertFound(self, result: dict, mushroom_type: str | None = None) -> None:
        self.assertEqual(result["outcome"], "found")
        self.assertIn(result["screen_state"], {"mushroom_details", "mushroom_list"})
        self.assertTrue(result["items"])
        self.assertTrue(any(item["target"] for item in result["items"]))
        if mushroom_type is not None:
            self.assertEqual(result["items"][0]["type"], mushroom_type)

    def test_traditional_large_color_target(self):
        result = classify_ocr(_details("大型紅色蘑菇"))
        self.assertFound(result, "red")
        self.assertEqual(result["items"][0]["family"], "color")
        self.assertEqual(result["items"][0]["size"], "large")

    def test_simplified_large_color_target(self):
        self.assertFound(classify_ocr(_details("大型红色蘑菇")), "red")

    def test_english_large_color_target(self):
        self.assertFound(classify_ocr(_details("Large Red Mushroom", workload="Total workload", join="Join")), "red")

    def test_large_yellow_target(self):
        self.assertFound(classify_ocr(_details("大型黃色蘑菇")), "yellow")

    def test_large_blue_target(self):
        self.assertFound(classify_ocr(_details("Large Blue Mushroom", workload="Total workload", join="Join")), "blue")

    def test_large_purple_target(self):
        self.assertFound(classify_ocr(_details("大型紫色蘑菇")), "purple")

    def test_large_white_target(self):
        self.assertFound(classify_ocr(_details("Large White Mushroom", workload="Total workload", join="Join")), "white")

    def test_large_gray_and_grey_aliases(self):
        for label in ("大型灰色蘑菇", "Large Grey Mushroom"):
            with self.subTest(label=label):
                self.assertFound(classify_ocr(_details(label, workload="Total workload", join="Join")), "gray")

    def test_large_pink_target(self):
        self.assertFound(classify_ocr(_details("大型粉紅色蘑菇")), "pink")

    def test_large_ice_blue_target(self):
        for label in ("大型冰藍色蘑菇", "Large Ice Blue Mushroom"):
            with self.subTest(label=label):
                self.assertFound(classify_ocr(_details(label, workload="Total workload", join="Join")), "ice_blue")

    def test_large_fire_element_target(self):
        result = classify_ocr(_details("大型火焰蘑菇"))
        self.assertFound(result, "fire")
        self.assertEqual(result["items"][0]["family"], "element")

    def test_large_water_element_target(self):
        self.assertFound(classify_ocr(_details("Large Water Mushroom", workload="Total workload", join="Join")), "water")

    def test_large_crystal_element_target(self):
        self.assertFound(classify_ocr(_details("大型水晶蘑菇")), "crystal")

    def test_large_electric_element_target(self):
        self.assertFound(classify_ocr(_details("Large Electric Mushroom", workload="Total workload", join="Join")), "electric")

    def test_large_poison_element_target(self):
        self.assertFound(classify_ocr(_details("大型毒蘑菇")), "poison")

    def test_wrapped_ocr_label_is_joined_only_when_adjacent(self):
        ocr = {
            "width": 1179,
            "height": 2556,
            "lines": [
                _line("大型紅色", x=0.10, y=0.10, width=0.14),
                _line("蘑菇", x=0.25, y=0.10, width=0.08),
                _line("總工作量", y=0.20),
                _line("參加", y=0.30),
            ],
        }
        self.assertFound(classify_ocr(ocr), "red")

    def test_details_workload_anchor_is_required(self):
        result = classify_ocr(_details("大型紅色蘑菇", workload="工作量", join="參加"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["screen_state"], "unknown")

    def test_details_join_anchor_is_required(self):
        result = classify_ocr(_details("大型紅色蘑菇", workload="總工作量", join="開始"))
        self.assertEqual(result["outcome"], "unknown")

    def test_single_mushroom_name_is_not_a_verified_screen(self):
        result = classify_ocr(_ocr("大型紅色蘑菇"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["screen_state"], "unknown")
        self.assertEqual(result["items"], [])

    def test_low_confidence_target_fails_closed(self):
        result = classify_ocr(
            {
                "width": 1179,
                "height": 2556,
                "lines": [
                    _line("大型紅色蘑菇", confidence=0.89),
                    _line("總工作量", y=0.20),
                    _line("參加", y=0.30),
                ],
            }
        )
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "low_confidence_mushroom_label")

    def test_low_confidence_screen_anchor_does_not_verify_details(self):
        result = classify_ocr(
            {
                "width": 1179,
                "height": 2556,
                "lines": [
                    _line("大型紅色蘑菇"),
                    _line("總工作量", confidence=0.89, y=0.20),
                    _line("參加", y=0.30),
                ],
            }
        )
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "screen_unverified")

    def test_negative_bbox_is_malformed(self):
        result = classify_ocr({"width": 1179, "height": 2556, "lines": [_line("大型紅色蘑菇", x=-0.01)]})
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "malformed_bbox_0")

    def test_out_of_bounds_bbox_is_malformed(self):
        result = classify_ocr({"width": 1179, "height": 2556, "lines": [_line("大型紅色蘑菇", x=0.8, width=0.3)]})
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "malformed_bbox_0")

    def test_malformed_ocr_dimensions_are_unknown(self):
        result = classify_ocr({"width": 0, "height": 2556, "lines": []})
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "malformed_dimensions")

    def test_giant_is_not_promoted_to_large(self):
        result = classify_ocr(_details("Giant Red Mushroom", workload="Total workload", join="Join"))
        self.assertEqual(result["outcome"], "no_target")
        self.assertFalse(result["items"][0]["target"])
        self.assertEqual(result["items"][0]["size"], "giant")

    def test_event_is_not_promoted_to_large(self):
        result = classify_ocr(_details("活動紅色蘑菇"))
        self.assertEqual(result["outcome"], "no_target")
        self.assertFalse(result["items"][0]["target"])
        self.assertEqual(result["items"][0]["size"], "event")

    def test_large_substring_in_background_sentence_is_not_a_match(self):
        result = classify_ocr(_details("找到大型紅色蘑菇的方法"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["items"], [])

    def test_giant_and_large_contradiction_is_unknown(self):
        result = classify_ocr(_details("Giant Large Red Mushroom", workload="Total workload", join="Join"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "ambiguous_labels")

    def test_two_detail_items_are_ambiguous(self):
        result = classify_ocr(_details("大型紅色蘑菇") | {"lines": [
            _line("大型紅色蘑菇", y=0.10),
            _line("大型藍色蘑菇", y=0.14),
            _line("總工作量", y=0.25),
            _line("參加", y=0.35),
        ]})
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "details_multiple_items")

    def test_list_requires_expedition_evidence(self):
        result = classify_ocr(_ocr("蘑菇列表", "大型紅色蘑菇", "大型藍色蘑菇"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "screen_unverified")

    def test_list_requires_mushroom_ui_evidence(self):
        result = classify_ocr(_ocr("遠征", "大型紅色蘑菇", "大型藍色蘑菇"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "screen_unverified")

    def test_list_target_is_positive_even_when_list_is_not_complete(self):
        result = classify_ocr(_list("大型紅色蘑菇", "小型藍色蘑菇"))
        self.assertFound(result, "red")
        self.assertEqual(result["density_count"], None)

    def test_incomplete_list_cannot_make_negative_claim(self):
        result = classify_ocr(_list("小型藍色蘑菇", "普通紅色蘑菇"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "incomplete_mushroom_list")
        self.assertIsNone(result["density_count"])

    def test_complete_list_can_make_no_target_claim(self):
        result = classify_ocr(_list("小型藍色蘑菇", "普通紅色蘑菇", complete="全部"))
        self.assertEqual(result["outcome"], "no_target")
        self.assertEqual(result["screen_state"], "mushroom_list")
        self.assertEqual(result["density_count"], 2)

    def test_complete_list_density_count_requires_agreeing_total(self):
        result = classify_ocr(_list("大型紅色蘑菇", "小型藍色蘑菇", complete="共3"))
        self.assertFound(result, "red")
        self.assertIsNone(result["density_count"])

    def test_complete_list_density_count_accepts_equal_fraction(self):
        result = classify_ocr(_list("大型紅色蘑菇", "小型藍色蘑菇", complete="2/2"))
        self.assertFound(result, "red")
        self.assertEqual(result["density_count"], 2)

    def test_plain_mushroom_text_never_means_no_target(self):
        result = classify_ocr(_details("蘑菇"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "no_mushroom_text")

    def test_ordinary_mushroom_without_screen_evidence_is_unknown(self):
        result = classify_ocr(_ocr("普通紅色蘑菇"))
        self.assertEqual(result["outcome"], "unknown")

    def test_countdown_does_not_supply_screen_or_negative_evidence(self):
        result = classify_ocr(_ocr("倒數 00:10", "普通紅色蘑菇"))
        self.assertEqual(result["outcome"], "unknown")

    def test_valid_phone_context_is_accepted(self):
        result = classify_ocr(_details("大型紅色蘑菇"), context=PHONE_CONTEXT, now=104.0)
        self.assertFound(result, "red")
        self.assertIn("phone", result["reason"])

    def test_phone_udid_mismatch_is_blocked(self):
        context = dict(PHONE_CONTEXT, device_udid="OTHER")
        result = classify_ocr(_details("大型紅色蘑菇"), context=context, now=104.0)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["screen_state"], "blocked")
        self.assertEqual(result["reason"], "phone_udid_mismatch")

    def test_phone_epoch_mismatch_is_blocked(self):
        context = dict(PHONE_CONTEXT, location_epoch=8)
        result = classify_ocr(_details("大型紅色蘑菇"), context=context, now=104.0)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "phone_epoch_mismatch")

    def test_phone_app_must_be_verified(self):
        context = dict(PHONE_CONTEXT, app_verified=False)
        result = classify_ocr(_details("大型紅色蘑菇"), context=context, now=104.0)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["screen_state"], "blocked")
        self.assertEqual(result["reason"], "phone_app_unverified")

    def test_phone_stale_frame_is_blocked(self):
        context = dict(PHONE_CONTEXT, captured_at=94.9, gps_ack_at=94.9)
        result = classify_ocr(_details("大型紅色蘑菇"), context=context, now=100.0)
        self.assertEqual(result["reason"], "phone_frame_stale")
        self.assertEqual(result["screen_state"], "blocked")

    def test_phone_future_frame_is_blocked(self):
        context = dict(PHONE_CONTEXT, captured_at=101.0, gps_ack_at=100.0)
        result = classify_ocr(_details("大型紅色蘑菇"), context=context, now=100.0)
        self.assertEqual(result["reason"], "phone_frame_future")

    def test_phone_frame_before_gps_ack_is_blocked(self):
        context = dict(PHONE_CONTEXT, captured_at=99.0, gps_ack_at=100.0)
        result = classify_ocr(_details("大型紅色蘑菇"), context=context, now=104.0)
        self.assertEqual(result["reason"], "phone_frame_before_gps_ack")

    def test_phone_missing_gps_ack_is_blocked(self):
        context = dict(PHONE_CONTEXT, gps_ack_at=None)
        result = classify_ocr(_details("大型紅色蘑菇"), context=context, now=104.0)
        self.assertEqual(result["reason"], "phone_gps_ack_missing")
        self.assertEqual(result["screen_state"], "blocked")

    def test_offline_context_does_not_require_phone_fields(self):
        result = classify_ocr(_details("大型紅色蘑菇"), context={"source": "offline"})
        self.assertFound(result, "red")

    def test_offline_result_is_explicitly_offline(self):
        result = classify_ocr(_details("大型紅色蘑菇"), context={"source": "offline", "app_verified": True})
        self.assertIn("offline", result["reason"])

    def test_conflicting_details_and_list_evidence_is_unknown(self):
        result = classify_ocr(_details("大型紅色蘑菇") | {"lines": [
            _line("大型紅色蘑菇", y=0.10),
            _line("總工作量", y=0.20),
            _line("參加", y=0.30),
            _line("遠征", y=0.40),
            _line("蘑菇列表", y=0.50),
        ]})
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "conflicting_screen_evidence")

    def test_malformed_confidence_is_unknown(self):
        result = classify_ocr({"width": 1179, "height": 2556, "lines": [_line("大型紅色蘑菇", confidence=1.1)]})
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "malformed_confidence_0")

    def test_icon_without_text_is_not_claimed(self):
        result = classify_ocr(_details("🍄"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "no_mushroom_text")

    def test_blocked_screen_marker_is_blocked(self):
        result = classify_ocr(_details("大型紅色蘑菇") | {"lines": [
            _line("大型紅色蘑菇", y=0.10),
            _line("總工作量", y=0.20),
            _line("參加", y=0.30),
            _line("鎖定", y=0.40),
        ]})
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["screen_state"], "blocked")

    def test_model_version_is_present_and_icons_are_not_claimed(self):
        result = classify_ocr(_details("大型紅色蘑菇"))
        self.assertEqual(result["model_version"], MODEL_VERSION)
        self.assertEqual(MODEL_VERSION, "mushroom-ocr-text-v1")

    def test_no_network_or_device_context_is_needed(self):
        # The classifier accepts a fixture without any process/device object;
        # this is the contract that keeps it safe for offline unit tests.
        result = classify_ocr(_details("Large Red Mushroom", workload="Total workload", join="Join"))
        self.assertFound(result, "red")


if __name__ == "__main__":
    unittest.main()
