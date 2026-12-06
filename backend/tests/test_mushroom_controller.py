"""Hardware-free tests for the single-owner mushroom controller."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.mushroom_controller import (
    ManagedMushroomController,
    MushroomControllerError,
    TARGET_DEVICE,
    validate_navigation_profile,
)
from core.mushroom_navigation import build_draft_profile
from core.mushroom_observer import ObservationError


def _ocr(*labels):
    return {
        "width": 1179,
        "height": 2556,
        "lines": [
            {
                "text": text,
                "confidence": 0.99,
                "x": 0.1,
                "y": 0.1 + index * 0.1,
                "width": 0.3,
                "height": 0.04,
            }
            for index, text in enumerate(labels)
        ],
    }


DETAILS_OCR = _ocr("大型火焰蘑菇", "總工作量", "參加")


def _detection(candidates=None):
    return {
        "screen_state": "map",
        "outcome": "candidates" if candidates else "none",
        "reason": "fixture",
        "candidates": list(candidates or []),
        "model_version": "fixture-reference",
        "reference_only": True,
    }


def _candidate():
    return {
        "type": "fire",
        "score": 0.91,
        "bbox": {"x": 0.30, "y": 0.30, "width": 0.10, "height": 0.08},
        "size_verified": False,
    }


def _profile(*, calibrated=False):
    profile = build_draft_profile(
        udid=TARGET_DEVICE,
        map_frame_hash="map-before",
        details_frame_hash="details-before",
        back_region=[0.02, 0.02, 0.22, 0.18],
        return_point=[0.10, 0.10],
    )
    if calibrated:
        profile.pop("calibration_draft", None)
        profile["calibration"] = {
            "map_frame_hash": "map-before",
            "details_frame_hash": "details-before",
            "return_frame_hash": "map-after",
            "return_point": [0.10, 0.10],
            "captured_at": 1000.0,
        }
    return profile


class FakeScreen:
    def __init__(self, values):
        self.values = list(values)
        self.get_screenshot = AsyncMock(side_effect=self.values)


class FakeDevice:
    def __init__(self, values, *, tap_error=None):
        self.screen = FakeScreen(values)
        self.check = AsyncMock()
        self.tap_normalized = AsyncMock(side_effect=tap_error)
        self.client = SimpleNamespace()
        self.session = "fixture-session"


class FakeContext:
    def __init__(self, device):
        self.device = device
        self.entered = 0
        self.exited = 0

    async def __aenter__(self):
        self.entered += 1
        return self.device

    async def __aexit__(self, *_args):
        self.exited += 1


class MushroomControllerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.images = [b"frame-map", b"frame-details", b"frame-map-after", b"frame-map-refresh"]
        self.metadata = {
            value: {
                "width": 1179,
                "height": 2556,
                "screenshot_hash": hashlib.sha256(value).hexdigest(),
            }
            for value in self.images
        }

    def _screen(self, *, map_detection=True, details=False, empty=False):
        if details:
            return {"ocr": DETAILS_OCR}
        return {
            "ocr": {"width": 1179, "height": 2556, "lines": []},
            "icon_detection": _detection([] if empty else [_candidate()]) if map_detection else None,
        }

    def _controller(self, values, responses, *, profile=None, tap_error=None):
        device = FakeDevice(values, tap_error=tap_error)
        context = FakeContext(device)

        def factory(*_args):
            return context

        def inspect(_data, *, mode="auto"):
            return responses.pop(0) if responses else self._screen(details=mode == "details")

        patches = [
            patch("core.mushroom_controller.image_metadata", side_effect=lambda value: self.metadata[value]),
            patch("core.mushroom_controller.inspect_screen", side_effect=inspect),
            patch("core.mushroom_controller.run_image_ocr", new=AsyncMock(return_value={"ocr": {"lines": []}})),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        ticks = itertools.count(1000.0, .001)
        return ManagedMushroomController(
            TARGET_DEVICE,
            SimpleNamespace(),
            profile,
            connect_factory=factory,
            clock=lambda: next(ticks),
        ), context, device

    async def test_context_owner_enters_checks_and_exits_once(self):
        controller, context, device = self._controller([self.images[0]], [self._screen()])
        async with controller:
            await controller.check()
            self.assertFalse(controller.cleanup_verified)
        self.assertEqual(context.entered, 1)
        self.assertEqual(context.exited, 1)
        self.assertTrue(controller.cleanup_verified)
        self.assertGreaterEqual(device.check.await_count, 2)

    async def test_wrong_device_is_rejected_before_connect(self):
        called = False

        def factory(*_args):
            nonlocal called
            called = True
            raise AssertionError("must not connect")

        controller = ManagedMushroomController("wrong", SimpleNamespace(), connect_factory=factory)
        with self.assertRaisesRegex(MushroomControllerError, "device_not_allowed"):
            await controller.__aenter__()
        self.assertFalse(called)

    async def test_prepare_frame_is_capture_only_without_profile(self):
        controller, _context, device = self._controller([self.images[0]], [self._screen()], profile=None)
        async with controller:
            frame = await controller.prepare_frame()
        self.assertTrue(frame["prepare_ready"])
        self.assertEqual(frame["screen_state"], "map")
        self.assertEqual(frame["icon_candidates"][0]["type"], "fire")
        device.tap_normalized.assert_not_awaited()

    async def test_wrong_frame_hash_cannot_probe(self):
        controller, _context, device = self._controller(
            [self.images[0]], [self._screen()], profile=_profile()
        )
        async with controller:
            await controller.prepare_frame()
            with self.assertRaisesRegex(MushroomControllerError, "frame_not_owned"):
                await controller.probe_candidate(frame_hash="foreign", candidate_index=0)
        device.tap_normalized.assert_not_awaited()

    async def test_probe_revalidates_map_and_reads_large_details(self):
        controller, _context, device = self._controller(
            [self.images[0], self.images[3], self.images[1]],
            [self._screen(), self._screen(), self._screen(details=True)],
            profile=_profile(),
        )
        async with controller:
            map_frame = await controller.prepare_frame()
            details = await controller.probe_candidate(
                frame_hash=map_frame["frame_hash"], candidate_index=0
            )
        self.assertEqual(details["details_evidence"]["valid"], True)
        self.assertEqual(details["ocr"]["lines"][0]["text"], "大型火焰蘑菇")
        self.assertEqual(device.tap_normalized.await_count, 1)
        x, y = device.tap_normalized.await_args.args
        self.assertAlmostEqual(x, 0.35)
        self.assertAlmostEqual(y, 0.34)

    async def test_profileless_calibration_probe_creates_only_a_draft(self):
        controller, _context, device = self._controller(
            [self.images[0], self.images[3], self.images[1]],
            [self._screen(), self._screen(), self._screen(details=True)],
            profile=None,
        )
        async with controller:
            frame = await controller.prepare_frame()
            details = await controller.probe_candidate(
                frame_hash=frame["frame_hash"], candidate_index=0
            )
        self.assertIsNotNone(controller.profile)
        self.assertFalse(controller.calibrated)
        self.assertTrue(details["details_evidence"]["valid"])
        self.assertEqual(device.tap_normalized.await_count, 1)

    async def test_stop_before_probe_is_fail_closed(self):
        controller, _context, device = self._controller(
            [self.images[0], self.images[3]], [self._screen(), self._screen()], profile=_profile()
        )
        async with controller:
            frame = await controller.prepare_frame()
            controller.request_stop()
            with self.assertRaisesRegex(MushroomControllerError, "action_blocked"):
                await controller.probe_candidate(frame_hash=frame["frame_hash"], candidate_index=0)
        device.tap_normalized.assert_not_awaited()

    async def test_uncertain_tap_is_never_replayed(self):
        controller, _context, device = self._controller(
            [self.images[0], self.images[3]],
            [self._screen(), self._screen()],
            profile=_profile(),
            tap_error=RuntimeError("lost response"),
        )
        async with controller:
            frame = await controller.prepare_frame()
            with self.assertRaisesRegex(MushroomControllerError, "tap_delivery_uncertain"):
                await controller.probe_candidate(frame_hash=frame["frame_hash"], candidate_index=0)
            with self.assertRaisesRegex(MushroomControllerError, "action_blocked"):
                await controller.probe_candidate(frame_hash=frame["frame_hash"], candidate_index=0)
        self.assertEqual(device.tap_normalized.await_count, 1)

    async def test_calibrate_return_requires_trusted_region_and_verifies_map(self):
        controller, _context, device = self._controller(
            [self.images[1], self.images[3], self.images[2], self.images[2]],
            [self._screen(details=True), self._screen(details=True), self._screen(), self._screen()],
            profile=_profile(),
        )
        async with controller:
            details = await controller.capture_details(point=None, epoch=None, gps_ack_at=None)
            calibrated = await controller.calibrate_return(
                frame_hash=details["frame_hash"], x=0.10, y=0.10
            )
        self.assertIn("calibration", calibrated["profile"])
        self.assertTrue(controller.calibrated)
        self.assertEqual(calibrated["frame"]["screen_state"], "map")
        device.tap_normalized.assert_awaited_once_with(0.10, 0.10)

    async def test_calibrate_return_cannot_hit_join_area(self):
        controller, _context, device = self._controller(
            [self.images[1]], [self._screen(details=True)], profile=_profile()
        )
        async with controller:
            details = await controller.capture_details()
            with self.assertRaisesRegex(MushroomControllerError, "outside_trusted_region"):
                await controller.calibrate_return(frame_hash=details["frame_hash"], x=0.8, y=0.8)
        device.tap_normalized.assert_not_awaited()

    async def test_prepare_details_is_not_mislabeled_as_map(self):
        controller, _context, _device = self._controller(
            [self.images[0]], [self._screen(details=True)], profile=None
        )
        async with controller:
            frame = await controller.prepare_frame()
        self.assertFalse(frame["prepare_ready"])
        self.assertNotEqual(frame["screen_state"], "map")

    async def test_no_candidates_returns_no_target_not_unknown(self):
        controller, _context, _device = self._controller(
            [self.images[0], self.images[0]],
            [self._screen(empty=True), self._screen(empty=True)],
            profile=_profile(calibrated=True)
        )
        async with controller:
            result = await controller.inspect_candidates(
                point={"id": "p"}, epoch=1, gps_ack_at=999.0
            )
        self.assertEqual(result["result"]["outcome"], "no_target")
        self.assertEqual(result["result"]["reason"], "no_reference_candidates_in_verified_map")
        self.assertEqual(result["evidence"]["game_location_verified"], False)

    async def test_inspect_requires_ack_but_prepare_does_not(self):
        controller, _context, device = self._controller([], [], profile=_profile(calibrated=True))
        async with controller:
            result = await controller.inspect_candidates(
                point={"id": "p"}, epoch=1, gps_ack_at=None
            )
        self.assertEqual(result["result"]["reason"], "phone_gps_ack_missing")
        device.screen.get_screenshot.assert_not_awaited()

    async def test_uncalibrated_profile_blocks_scan_but_not_prepare(self):
        controller, _context, device = self._controller(
            [self.images[0], self.images[0]], [self._screen(), self._screen()], profile=_profile()
        )
        async with controller:
            result = await controller.inspect_candidates(
                point={"id": "p"}, epoch=1, gps_ack_at=999.0
            )
        self.assertEqual(result["result"]["reason"], "navigation_profile_not_calibrated")
        device.tap_normalized.assert_not_awaited()

    async def test_profile_validator_rejects_wrong_device_and_accepts_evidence_profile(self):
        with self.assertRaisesRegex(ObservationError, "device_mismatch"):
            validate_navigation_profile(_profile(calibrated=True), "other")
        validated = validate_navigation_profile(_profile(calibrated=True), TARGET_DEVICE)
        self.assertEqual(validated["device_udid"], TARGET_DEVICE)

    async def test_full_inspection_keeps_map_binding_distinct_from_location_proof(self):
        controller, _context, device = self._controller(
            [self.images[0], self.images[3], self.images[3], self.images[1], self.images[1], self.images[2], self.images[2]],
            [self._screen(), self._screen(), self._screen(), self._screen(details=True), self._screen(details=True), self._screen(), self._screen()],
            profile=_profile(calibrated=True),
        )
        import itertools
        ticks = itertools.count(1000, .01)
        controller._clock = lambda: next(ticks)
        async with controller:
            result = await controller.inspect_candidates(
                point={"id": "p"}, epoch=4, gps_ack_at=999.0
            )
        self.assertEqual(result["result"]["outcome"], "found")
        self.assertTrue(result["evidence"]["map_detail_binding_verified"])
        self.assertFalse(result["evidence"]["game_location_verified"])
        self.assertGreaterEqual(len(result["evidence"]["frame_hashes"]), 4)
        self.assertEqual(device.tap_normalized.await_count, 2)  # candidate, trusted back
    async def test_chinese_type_without_size_stays_unknown_and_returns_safely(self):
        details = {"ocr": _ocr("火焰蘑菇", "總工作量", "參加")}
        controller, _context, device = self._controller(
            [self.images[0], self.images[3], self.images[3], self.images[1], self.images[1], self.images[2], self.images[2]],
            [self._screen(), self._screen(), self._screen(), details, details, self._screen(), self._screen()],
            profile=_profile(calibrated=True),
        )
        async with controller:
            report = await controller.inspect_candidates(point={"id": "p"}, epoch=4, gps_ack_at=999.0)
        self.assertEqual(report["result"]["outcome"], "unknown")
        self.assertTrue(report["evidence"]["navigation_roundtrip_verified"])
        self.assertFalse(report["entries"][0]["title_agreement"]["verified"])
        self.assertEqual(device.tap_normalized.await_count, 2)
        # Only the candidate and calibrated back point, never the join anchor.
        self.assertEqual(device.tap_normalized.await_args_list[-1].args, (.1, .1))

    async def test_disagreeing_chinese_titles_do_not_confirm_target(self):
        controller, _context, device = self._controller(
            [self.images[0], self.images[3], self.images[3], self.images[1], self.images[1], self.images[2], self.images[2]],
            [self._screen(), self._screen(), self._screen(),
             {"ocr": _ocr("大型火焰蘑菇", "總工作量", "參加")},
             {"ocr": _ocr("一般火焰蘑菇", "總工作量", "參加")},
             self._screen(), self._screen()],
            profile=_profile(calibrated=True),
        )
        async with controller:
            report = await controller.inspect_candidates(point={"id": "p"}, epoch=4, gps_ack_at=999.0)
        self.assertEqual(report["result"]["outcome"], "unknown")
        self.assertTrue(report["evidence"]["navigation_roundtrip_verified"])
        self.assertFalse(report["entries"][0]["title_agreement"]["verified"])
        self.assertEqual(device.tap_normalized.await_count, 2)

if __name__ == "__main__":
    unittest.main()
