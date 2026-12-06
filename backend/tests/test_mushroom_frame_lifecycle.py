"""Offline regressions for capture provenance and slow-OCR action boundaries."""
import asyncio
import hashlib
import io
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE
from core.mushroom_observer import ObservationError, _prepare_ocr_frame, inspect_screen, map_candidate_result


def candidate():
    return {"index": 0, "type": "fire", "score": .95,
            "bbox": {"x": .3, "y": .4, "width": .1, "height": .08},
            "tap": {"x": .35, "y": .44}}


def frame(name="map", captured=100., analysis=None):
    digest = hashlib.sha256(name.encode()).hexdigest()
    return {"frame_hash": digest, "screenshot_hash": digest, "image_bytes": name.encode(),
            "captured_at": captured, "analysis_finished_at": captured if analysis is None else analysis,
            "screen_state": "map", "icon_candidates": [candidate()],
            "icon_detection": {"screen_state": "map", "candidates": [candidate()]},
            "context": {"source": "phone", "device_udid": TARGET_DEVICE, "expected_udid": TARGET_DEVICE,
                        "app_verified": True, "location_epoch": 1, "expected_epoch": 1,
                        "gps_ack_at": 90., "captured_at": captured}}


class FrameLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def controller(self):
        self.now = 100.
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: self.now)
        c._entered = True
        c._device = SimpleNamespace(check=AsyncMock(), tap_normalized=AsyncMock())
        return c

    async def test_same_hash_remains_two_independently_checked_captures(self):
        c = self.controller()
        first, second = frame(captured=100.), frame(captured=100.5)
        async def capture(**kwargs):
            self.now = 101.
            return second
        c._capture = AsyncMock(side_effect=capture)
        with patch("core.mushroom_controller.asyncio.sleep", new=AsyncMock()):
            latest, frames = await c._stable_map_frames(point={}, epoch=1, gps_ack_at=90., first=first)
        self.assertIs(latest, second)
        self.assertEqual(frames, [first, second])
        self.assertEqual(latest["stability_frame_hashes"], [first["frame_hash"]] * 2)
        records = latest["stability_captures"]
        self.assertEqual([r["captured_at"] for r in records], [100., 100.5])
        self.assertEqual([r["checked_at"] for r in records], [100., 101.])

    async def test_historical_first_proof_does_not_expire_after_next_capture(self):
        c = self.controller()
        first, second = frame(captured=99.), frame(captured=105.)
        async def capture(**kwargs):
            self.now = 106.
            return second
        c._capture = AsyncMock(side_effect=capture)
        with patch("core.mushroom_controller.asyncio.sleep", new=AsyncMock()), \
                patch.object(c, "_phone_frame_reason", wraps=c._phone_frame_reason) as check:
            latest, frames = await c._stable_map_frames(point={}, epoch=1, gps_ack_at=90., first=first)
        self.assertEqual(check.call_count, 2)
        self.assertIs(latest, second)
        self.assertEqual([f["stability_checked_at"] for f in frames], [100., 106.])
        self.assertFalse(c._fresh(first))
        self.assertTrue(c._fresh(latest))

    async def test_stale_initial_capture_is_replaced_by_two_fresh_reads(self):
        c = self.controller()
        c._capture = AsyncMock(side_effect=[frame(captured=99.), frame(captured=100.)])
        with patch("core.mushroom_controller.asyncio.sleep", new=AsyncMock()):
            latest, frames = await c._stable_map_frames(point={}, epoch=1, gps_ack_at=90., first=frame(captured=94.))
        self.assertEqual(c._capture.await_count, 2)
        self.assertEqual([f["captured_at"] for f in frames], [99., 100.])

    async def test_capture_epoch_mismatch_is_not_retried_as_slow_processing(self):
        c = self.controller()
        c._capture = AsyncMock()
        first = frame()
        first["context"]["location_epoch"] = 2
        with self.assertRaisesRegex(MushroomControllerError, "frame_binding_unverified"):
            await c._stable_map_frames(point={}, epoch=1, gps_ack_at=90., first=first)
        c._capture.assert_not_awaited()

    async def test_stability_rejects_equal_or_reversed_capture_times(self):
        for captured in (100., 99.):
            c = self.controller()
            c._capture = AsyncMock(return_value=frame(captured=captured))
            with patch("core.mushroom_controller.asyncio.sleep", new=AsyncMock()):
                with self.assertRaisesRegex(MushroomControllerError, "map_capture_time_order_invalid"):
                    await c._stable_map_frames(point={}, epoch=1, gps_ack_at=90., first=frame())
            c._device.tap_normalized.assert_not_awaited()

    async def test_candidate_error_evidence_selects_one_complete_capture(self):
        c = self.controller()
        stable, error = frame("stable", 98., 99.), frame("error", 100., 101.)
        c._capture = AsyncMock(return_value=stable)
        c._stable_map_frames = AsyncMock(return_value=(stable, [stable, stable]))
        async def probe(**kwargs):
            self.now = 102.
            c._last_frame = error
            raise MushroomControllerError("stale_frame")
        c.probe_candidate = AsyncMock(side_effect=probe)
        with patch("core.mushroom_controller.is_calibrated", return_value=True), \
                patch("core.mushroom_controller.candidate_policy", return_value=(.47, 3)):
            report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=90.)
        evidence = report["evidence"]
        self.assertEqual(report["result"]["outcome"], "unknown")
        self.assertTrue(c._action_blocked)
        self.assertEqual(report["image_bytes"], b"error")
        self.assertEqual((evidence["captured_at"], evidence["analysis_finished_at"], evidence["observed_at"]), (100., 101., 102.))
        self.assertEqual(evidence["screenshot_hash"], error["frame_hash"])
        self.assertIn(error["frame_hash"], evidence["frame_hashes"])
        self.assertEqual(evidence["selected_capture"]["frame_hash"], error["frame_hash"])
        self.assertEqual(evidence["stability_frame_hashes"], [stable["frame_hash"]] * 2)

    async def test_slow_ocr_reads_new_identity_matched_frame_before_single_tap(self):
        c = self.controller()
        refreshed = frame("refreshed", 105.1)
        c._fresh_map_frame = AsyncMock(return_value=(refreshed, candidate()))
        c._details_after_candidate = AsyncMock(return_value={})
        calls = []
        async def ocr(data, **kwargs):
            calls.append(data)
            self.now = 105.1 if len(calls) == 1 else 106.
            return {"ocr": {"lines": []}}
        with patch("core.mushroom_controller.run_image_ocr", side_effect=ocr), \
                patch("core.mushroom_callout.callout_evidence", return_value={"valid": False}):
            result = await c._open_candidate(frame(), candidate())
        self.assertEqual(calls, [b"map", b"refreshed"])
        c._fresh_map_frame.assert_awaited_once()
        c._device.tap_normalized.assert_awaited_once_with(.35, .44)
        self.assertEqual(result["candidate"], candidate())
        self.assertIs(c._details_after_candidate.call_args.args[0], refreshed)

    async def test_both_ocr_reads_stale_never_tap(self):
        c = self.controller()
        c._fresh_map_frame = AsyncMock(return_value=(frame("second", 105.1), candidate()))
        async def ocr(data, **kwargs):
            self.now += 5.1
            return {"ocr": {"lines": []}}
        with patch("core.mushroom_controller.run_image_ocr", side_effect=ocr):
            with self.assertRaisesRegex(MushroomControllerError, "stale_frame"):
                await c._open_candidate(frame(), candidate())
        c._device.tap_normalized.assert_not_awaited()
        self.assertTrue(c._action_blocked)

    async def test_ocr_49_seconds_keeps_single_fresh_tap(self):
        c = self.controller()
        c._details_after_candidate = AsyncMock(return_value={})
        async def ocr(data, **kwargs):
            self.now = 104.9
            return {"ocr": {"lines": []}}
        with patch("core.mushroom_controller.run_image_ocr", side_effect=ocr), \
                patch("core.mushroom_callout.callout_evidence", return_value={"valid": False}):
            await c._open_candidate(frame(), candidate())
        c._device.tap_normalized.assert_awaited_once()

    async def test_device_check_cannot_expire_frame_then_tap_or_ignore_stop(self):
        for stop in (False, True):
            c = self.controller()
            async def check():
                if stop:
                    c.request_stop()
                else:
                    self.now = 105.1
            c.check = AsyncMock(side_effect=check)
            with self.assertRaisesRegex(MushroomControllerError, "action_blocked" if stop else "stale_frame"):
                await c._post_tap(frame(), {"x": .35, "y": .44})
            c._device.tap_normalized.assert_not_awaited()

    async def test_ocr_timeout_or_cancel_keeps_barrier_without_tap(self):
        for error in (ObservationError("ocr_timeout"), asyncio.CancelledError()):
            c = self.controller()
            with patch("core.mushroom_controller.run_image_ocr", new=AsyncMock(side_effect=error)):
                with self.assertRaises(type(error)):
                    await c._open_candidate(frame(), candidate())
            self.assertTrue(c._action_blocked)
            c._device.tap_normalized.assert_not_awaited()

    async def test_pre_ack_capture_cannot_tap_even_when_clock_makes_it_recent(self):
        c = self.controller()
        self.now = 89.
        with self.assertRaisesRegex(MushroomControllerError, "phone_frame_future"):
            await c._post_tap(frame(captured=89.), {"x": .35, "y": .44})
        c._device.tap_normalized.assert_not_awaited()
        self.now = 91.
        with self.assertRaisesRegex(MushroomControllerError, "phone_frame_before_gps_ack"):
            await c._post_tap(frame(captured=89.), {"x": .35, "y": .44})
        c._device.tap_normalized.assert_not_awaited()

    def test_clock_regression_and_mixed_capture_metadata_are_not_fresh_evidence(self):
        c = self.controller()
        for value, reason in ((frame(analysis=101.), "phone_frame_time_order_invalid"),
                              (frame(analysis=99.), "phone_frame_time_order_invalid")):
            self.assertEqual(c._phone_frame_reason(value, epoch=1, gps_ack_at=90.), reason)
        mixed = frame()
        mixed["captured_at"] = 99.
        self.assertEqual(c._phone_frame_reason(mixed, epoch=1, gps_ack_at=90.), "frame_binding_unverified")

    async def test_missing_profiles_never_becomes_a_ready_negative_map(self):
        output = io.BytesIO()
        Image.new("RGB", (120, 240), "green").save(output, format="PNG")
        detection = {"screen_state": "map", "candidates": [], "reason": "reference_profiles_unavailable"}
        with patch("core.mushroom_icons.detect_element_icons", return_value=detection):
            with self.assertRaisesRegex(ObservationError, "icon_profiles_unavailable"):
                await inspect_screen(output.getvalue(), mode="map")

    def test_map_candidate_scope_includes_electric_but_never_verifies_size(self):
        result = map_candidate_result({"screen_state": "map", "candidates": [{"type": "electric"}]})
        self.assertIn("electric", result["target_scope"])
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["items"], [])


class OCRPreparationTests(unittest.TestCase):
    def test_upright_png_and_jpeg_preserve_exact_source_bytes(self):
        for format in ("PNG", "JPEG"):
            output = io.BytesIO()
            Image.new("RGB", (120, 240), "green").save(output, format=format)
            source = output.getvalue()
            with tempfile.TemporaryDirectory() as directory:
                path, metadata = _prepare_ocr_frame(source, directory)
                self.assertEqual(path.read_bytes(), source)
            self.assertEqual((metadata["width"], metadata["height"]), (120, 240))
            self.assertEqual(metadata["screenshot_hash"], hashlib.sha256(source).hexdigest())

    def test_rotated_jpeg_normalizes_pixels_but_keeps_original_hash(self):
        output = io.BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        Image.new("RGB", (120, 240), "green").save(output, format="JPEG", exif=exif)
        source = output.getvalue()
        with tempfile.TemporaryDirectory() as directory:
            path, metadata = _prepare_ocr_frame(source, directory)
            self.assertNotEqual(path.read_bytes(), source)
            with Image.open(path) as normalized:
                self.assertEqual(normalized.size, (240, 120))
                self.assertNotIn(274, normalized.getexif())
        self.assertEqual((metadata["width"], metadata["height"]), (240, 120))
        self.assertEqual(metadata["screenshot_hash"], hashlib.sha256(source).hexdigest())
