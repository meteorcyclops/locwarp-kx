"""Pure-read radar contracts for the mushroom controller.

These tests use captured-frame doubles only.  They assert the gesture boundary
and evidence gates without starting WDA, touching GPS, or writing a store.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image
from tests.test_mushroom_map_state_regressions import _draw_map_texture, _draw_compass

from core.mushroom_controller import (
    ManagedMushroomController,
    MushroomControllerError,
    TARGET_DEVICE,
)


class _HangingEntryContext:
    """A context whose WDA entry never completes unless cancelled."""

    def __init__(self):
        self.entered = False
        self.cancelled = False
        self.closed = False

    async def __aenter__(self):
        self.entered = True
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    async def __aexit__(self, *_):
        self.closed = True
        return False


def _candidate(index: int = 0, x: float = .25) -> dict:
    return {
        "index": index,
        "type": "fire",
        "score": .91,
        "bbox": {"x": x, "y": .4, "width": .1, "height": .07},
        "tap": {"x": x + .05, "y": .435},
    }


def _map_png() -> bytes:
    image = Image.new("RGB", (1179, 2556), (84, 170, 80))
    _draw_map_texture(image)
    _draw_compass(image)
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def _frame(captured: float, candidates: list[dict] | None = None, *, mode: str = "birdseye") -> dict:
    image_bytes = _map_png()
    digest = hashlib.sha256(image_bytes + str(captured).encode()).hexdigest()
    candidates = list(candidates or [])
    return {
        "frame_hash": digest,
        "screenshot_hash": digest,
        "image_bytes": image_bytes,
        "captured_at": captured,
        "analysis_finished_at": captured + .01,
        "capture_started_at": captured,
        "stability_checked_at": captured + .02,
        "screen_state": "map",
        "map_view_evidence": {"mode": mode},
        "icon_candidates": candidates,
        "icon_detection": {
            "screen_state": "map",
            "model_version": "test-icons",
            "candidates": candidates,
        },
        "ocr": {"width": 1179, "height": 2556, "lines": []},
        "context": {
            "source": "phone",
            "device_udid": TARGET_DEVICE,
            "expected_udid": TARGET_DEVICE,
            "app_verified": True,
            "location_epoch": 1,
            "expected_epoch": 1,
            "gps_ack_at": 90.,
            "captured_at": captured,
        },
        "point": {"id": "radar"},
        "map_fingerprint": "map-" + digest,
    }


class MushroomRadarControllerTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, *, profile=None, now: float = 102.0):
        controller = ManagedMushroomController(
            TARGET_DEVICE,
            SimpleNamespace(),
            profile=profile,
            clock=lambda: now,
        )
        controller._phone_frame_reason = lambda *args, **kwargs: None
        controller._device = SimpleNamespace(tap_normalized=AsyncMock())
        return controller

    async def test_radar_startup_timeout_cancels_hanging_entry_and_closes_context(self):
        context = _HangingEntryContext()
        controller = ManagedMushroomController(
            TARGET_DEVICE,
            SimpleNamespace(),
            connect_factory=lambda *_args: context,
        )
        controller.read_only_scan = True

        with patch(
            "core.mushroom_controller.RADAR_CONTROLLER_STARTUP_TIMEOUT_SECONDS",
            .01,
        ), self.assertRaisesRegex(MushroomControllerError, "controller_startup_timeout"):
            await controller.__aenter__()

        self.assertTrue(context.entered)
        self.assertTrue(context.cancelled)
        self.assertTrue(context.closed)
        self.assertTrue(controller.cleanup_verified)
        self.assertFalse(controller._entered)
        self.assertEqual(
            controller.diagnostics["controller_wait_reason"],
            "controller_startup_timeout",
        )
        self.assertEqual(controller._tap_attempts, 0)

    async def test_radar_foreign_connection_still_fails_fast_before_startup_timeout(self):
        foreign = SimpleNamespace(udid="foreign-device")
        manager = SimpleNamespace(_connection_for=lambda _udid: foreign)
        factory = AsyncMock()
        controller = ManagedMushroomController(
            TARGET_DEVICE,
            SimpleNamespace(device_manager=manager),
            connect_factory=factory,
        )
        controller.read_only_scan = True

        with self.assertRaisesRegex(MushroomControllerError, "device_identity_unverified"):
            await controller.__aenter__()

        factory.assert_not_awaited()
        self.assertEqual(controller._tap_attempts, 0)

    async def test_radar_keeps_candidates_unknown_without_profile_or_gestures(self):
        candidate = _candidate()
        first = _frame(100., [candidate])
        stable = _frame(101., [candidate])
        stable["icon_detection"]["diagnostics"] = {
            "proposal_details": [{
                "bbox": {"x": .0, "y": .4, "width": .08, "height": .07},
                "best_type": "fire",
                "score": .72,
                "rejection_reason": "clipped_edge_window",
            }]
        }
        controller = self.controller(profile=None, now=110.)
        controller._capture = AsyncMock(return_value=first)
        controller._stable_map_frames = AsyncMock(return_value=(stable, [first, stable]))
        controller.probe_candidate = AsyncMock(side_effect=AssertionError("radar probe"))
        controller._refresh_map_view = AsyncMock(side_effect=AssertionError("radar refresh"))
        controller._return_to_map = AsyncMock(side_effect=AssertionError("radar return"))

        with patch("core.mushroom_controller.is_calibrated", side_effect=AssertionError("profile gate")), \
                patch("core.mushroom_clear_map.radar_map_evidence", return_value={"valid": True}):
            report = await controller.inspect_candidates(
                point={"id": "p"}, epoch=1, gps_ack_at=90., inspect_details=False,
            )

        self.assertEqual(report["result"]["outcome"], "unknown")
        self.assertEqual(report["result"]["reason"], "radar_candidates_observed")
        annotated = report["result"]["icon_candidates"][0]
        self.assertEqual({k: v for k, v in annotated.items() if k != "temporal_evidence"}, candidate)
        self.assertEqual(annotated["temporal_evidence"], {
            "method": "same_epoch_mutual_match_v1", "consistent": True, "frame_count": 2})
        self.assertNotIn("temporal_evidence", candidate)
        self.assertEqual(len(report["result"]["pending_candidates"]), 1)
        self.assertFalse(report["result"]["pending_candidates"][0]["tap_allowed"])
        self.assertEqual(
            report["evidence"]["detector_rejected_candidates"][0]["rejection_reason"],
            "clipped_edge_window",
        )
        self.assertFalse(report["evidence"]["detector_rejected_candidates"][0]["tap_allowed"])
        self.assertTrue(report["evidence"]["radar_observation_verified"])
        self.assertTrue(report["evidence"]["map_navigation_verified"])
        self.assertFalse(report["evidence"]["navigation_roundtrip_verified"])
        controller.probe_candidate.assert_not_awaited()
        controller._refresh_map_view.assert_not_awaited()
        controller._return_to_map.assert_not_awaited()
        controller._device.tap_normalized.assert_not_awaited()

    async def test_radar_archives_unlocalized_clues_without_making_them_candidates(self):
        first, last = _frame(100.), _frame(101.)
        rejected = {"bbox": {"x": .2, "y": .3, "width": .1, "height": .1},
                    "best_type": "poison", "score": .7,
                    "rejection_reason": "object_window_unanchored", "tap_allowed": True}
        localized = {"bbox": {"x": .6, "y": .4, "width": .1, "height": .1},
                     "rejection_reason": "localized_object_unclassified", "tap_allowed": False}
        last["icon_detection"]["diagnostics"] = {"archived_candidates": [localized] + [rejected] * 30}
        controller = self.controller(now=110.)
        controller._capture = AsyncMock(return_value=first)
        controller._stable_map_frames = AsyncMock(return_value=(last, [first, last]))
        controller.probe_candidate = AsyncMock(side_effect=AssertionError("archive must never tap"))
        with patch("core.mushroom_clear_map.radar_map_evidence", return_value={"valid": True}):
            report = await controller.inspect_candidates(point={"id": "p"}, epoch=1,
                                                         gps_ack_at=90., inspect_details=False)
        self.assertEqual(report["result"]["outcome"], "no_target")
        self.assertEqual(report["result"].get("icon_candidates", []), [])
        self.assertEqual(report["result"].get("pending_candidates", []), [])
        archive = report["evidence"]["detector_rejected_candidates"]
        self.assertEqual(len(archive), 2)
        self.assertEqual(archive[0]["rejection_reason"], "localized_object_unclassified")
        self.assertNotIn("best_type", archive[0])
        self.assertEqual(archive[1]["rejection_reason"], "object_window_unanchored")
        self.assertTrue(all(item["tap_allowed"] is False for item in archive))
        self.assertTrue(rejected["tap_allowed"])
        controller.probe_candidate.assert_not_awaited()
        controller._device.tap_normalized.assert_not_awaited()

    async def test_radar_empty_map_keeps_scoped_no_target(self):
        first = _frame(100.)
        stable = _frame(101.)
        controller = self.controller(profile=None, now=110.)
        controller._capture = AsyncMock(return_value=first)
        controller._stable_map_frames = AsyncMock(return_value=(stable, [first, stable]))

        with patch("core.mushroom_clear_map.radar_map_evidence", return_value={"valid": True}):
            report = await controller.inspect_candidates(
                point={"id": "p"}, epoch=1, gps_ack_at=90., inspect_details=False,
            )

        self.assertEqual(report["result"]["outcome"], "no_target")
        self.assertEqual(report["result"]["reason"], "no_reference_candidates_in_verified_map")
        self.assertTrue(report["result"]["radar_observation_verified"])
        self.assertTrue(report["evidence"]["map_navigation_verified"])
        self.assertEqual(report["evidence"]["observed_icon_candidates"], [])
        self.assertEqual(report["result"].get("pending_candidates", []), [])

    async def test_radar_unchanged_map_does_not_refresh_and_keeps_clue(self):
        # The old map's element is never this point's clue: polls continue
        # (read-only) until the original deadline, then the point is closed
        # as unrefreshed (recording 1d626038).
        candidate = _candidate()
        before = _frame(99., [candidate])
        first = _frame(100., [candidate])
        stable = _frame(101., [candidate])
        controller = self.controller(profile=None, now=102.)
        controller._before_move_frame = before
        controller._before_move_fingerprint = "before"
        controller._capture = AsyncMock(return_value=first)
        controller._stable_map_frames = AsyncMock(return_value=(stable, [first, stable]))
        controller._refresh_map_view = AsyncMock(side_effect=AssertionError("radar refresh"))
        clock = {"now": 102.}
        controller._clock = lambda: clock["now"]

        async def advance(*_):
            clock["now"] += 1.
        controller._wait_for_empty_map_poll = AsyncMock(side_effect=advance)

        with patch("core.mushroom_controller._map_distance", return_value=0.), \
                patch("core.mushroom_clear_map.radar_map_evidence", return_value={"valid": True}):
            report = await controller.inspect_candidates(
                point={"id": "p"}, epoch=1, gps_ack_at=90., inspect_details=False,
            )

        self.assertEqual(report["result"]["reason"], "map_refresh_unverified")
        self.assertEqual(report["evidence"]["candidate_wait_mode"], "deadline_empty")
        self.assertEqual(report["result"].get("icon_candidates", []), [])
        self.assertEqual(report["result"].get("pending_candidates", []), [])
        self.assertNotIn("observed_icon_candidates", report["evidence"])
        self.assertFalse(report["result"]["radar_observation_verified"])
        self.assertTrue(report["evidence"]["map_navigation_verified"])
        self.assertFalse(report["evidence"]["navigation_roundtrip_verified"])
        controller._refresh_map_view.assert_not_awaited()
        controller._device.tap_normalized.assert_not_awaited()

    async def test_old_map_candidate_waits_for_changed_map_without_any_gesture(self):
        before = _frame(99., [_candidate()])
        first = _frame(100., [_candidate()])
        fresh_first, fresh_stable = _frame(105., [_candidate()]), _frame(106., [_candidate()])
        controller = self.controller(now=102.)
        controller._before_move_frame = before
        controller._before_move_fingerprint = 'before'
        controller._capture = AsyncMock(side_effect=[first, first, fresh_first])
        controller._stable_map_frames = AsyncMock(return_value=(fresh_stable, [fresh_first, fresh_stable]))
        controller._refresh_map_view = AsyncMock(side_effect=AssertionError('radar gesture'))
        clock = {'now': 102.}
        controller._clock = lambda: clock['now']

        async def advance(*_):
            clock['now'] += 1.
        controller._wait_for_empty_map_poll = AsyncMock(side_effect=advance)

        def distance(_before, after):
            return .20 if after in (fresh_first, fresh_stable) else 0.
        with patch('core.mushroom_controller._map_distance', side_effect=distance), \
                patch('core.mushroom_clear_map.radar_map_evidence', return_value={'valid': True}):
            report = await controller.inspect_candidates(point={'id':'p'}, epoch=1, gps_ack_at=90., inspect_details=False)
        # The old-map element neither ended the wait nor became this point's
        # clue; the changed map did.
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'early_candidate')
        self.assertEqual(report['evidence']['early_candidate_at'], 105.)
        self.assertTrue(report['evidence']['radar_observation_verified'])
        self.assertEqual(controller._capture.await_count, 3)
        controller._refresh_map_view.assert_not_awaited()
        controller._device.tap_normalized.assert_not_awaited()

    async def test_radar_overlay_cannot_be_verified_or_tapped(self):
        candidate = _candidate()
        first = _frame(100., [candidate])
        stable = _frame(101., [candidate])
        controller = self.controller(profile=None)
        controller._capture = AsyncMock(return_value=first)
        controller._stable_map_frames = AsyncMock(return_value=(stable, [first, stable]))
        controller.probe_candidate = AsyncMock(side_effect=AssertionError("radar probe"))

        with patch("core.mushroom_clear_map.radar_map_evidence", return_value={
                "valid": False, "reason": "dark_map_card_detected"}):
            report = await controller.inspect_candidates(
                point={"id": "p"}, epoch=1, gps_ack_at=90., inspect_details=False,
            )

        self.assertEqual(report["result"]["reason"], "dark_map_card_detected")
        self.assertEqual(report["result"].get("icon_candidates", []), [])
        self.assertEqual(report["result"].get("pending_candidates", []), [])
        self.assertNotIn("observed_icon_candidates", report["evidence"])
        self.assertFalse(report["evidence"]["radar_observation_verified"])
        self.assertFalse(report["evidence"]["map_navigation_verified"])
        controller.probe_candidate.assert_not_awaited()
        controller._device.tap_normalized.assert_not_awaited()

    async def test_radar_binding_failure_drops_candidates_from_result(self):
        candidate = _candidate()
        first = _frame(100., [candidate])
        stable = _frame(101., [candidate])
        stable["context"]["location_epoch"] = 2
        stable["context"]["expected_epoch"] = 2
        controller = self.controller(profile=None)
        controller._phone_frame_reason = controller.__class__._phone_frame_reason.__get__(controller)
        controller._capture = AsyncMock(return_value=first)
        controller._stable_map_frames = AsyncMock(return_value=(stable, [first, stable]))

        report = await controller.inspect_candidates(
            point={"id": "p"}, epoch=1, gps_ack_at=90., inspect_details=False,
        )

        self.assertEqual(report["result"]["reason"], "frame_binding_unverified")
        self.assertEqual(report["result"].get("icon_candidates", []), [])
        self.assertEqual(report["result"].get("pending_candidates", []), [])
        self.assertNotIn("observed_icon_candidates", report["evidence"])
        self.assertFalse(report["evidence"]["radar_observation_verified"])
        self.assertFalse(report["evidence"]["map_navigation_verified"])
        controller._device.tap_normalized.assert_not_awaited()

    async def test_radar_re_raises_allowlisted_capture_fault_for_session_retry(self):
        controller = self.controller(profile=None)
        controller._capture = AsyncMock(side_effect=MushroomControllerError("screenshot_timeout"))

        with self.assertRaisesRegex(MushroomControllerError, "screenshot_timeout"):
            await controller.inspect_candidates(
                point={"id": "p"}, epoch=1, gps_ack_at=90., inspect_details=False,
            )
        controller._device.tap_normalized.assert_not_awaited()

    async def test_radar_unstable_map_propagates_to_bounded_read_recovery(self):
        controller = self.controller(profile=None)
        controller._capture = AsyncMock(side_effect=MushroomControllerError("map_frame_not_stable"))
        with self.assertRaisesRegex(MushroomControllerError, "map_frame_not_stable"):
            await controller.inspect_candidates(point={"id": "p"}, epoch=1,
                gps_ack_at=90., inspect_details=False)
        controller._device.tap_normalized.assert_not_awaited()

    async def test_real_stability_loop_records_why_loaded_frames_are_not_stable(self):
        controller = self.controller(profile=None)
        first = _frame(100.)
        first["screen_state"] = "unknown"
        first["icon_detection"]["reason"] = "not_a_portrait_map_frame"
        frames = []
        for index in range(8):
            current = _frame(101. + index)
            current["screen_state"] = "unknown"
            current["icon_detection"]["reason"] = "not_a_portrait_map_frame"
            frames.append(current)
        controller._capture = AsyncMock(side_effect=frames)
        with patch("core.mushroom_controller.asyncio.sleep", new=AsyncMock()):
            with self.assertRaisesRegex(MushroomControllerError, "map_frame_not_stable"):
                await controller._stable_map_frames(point=None, epoch=None, gps_ack_at=None, first=first)
        diagnostic = controller.diagnostics["map_stability"]
        self.assertEqual(diagnostic["attempts"], 8)
        self.assertEqual(diagnostic["valid_map_count"], 0)
        self.assertEqual(diagnostic["last_screen_state"], "unknown")
        self.assertEqual(diagnostic["last_map_reason"], "not_a_portrait_map_frame")
        self.assertEqual(diagnostic["result"], "not_stable")
        controller._device.tap_normalized.assert_not_awaited()

    async def test_before_move_read_only_requires_clear_birdseye_without_tap(self):
        first = _frame(100.)
        stable = _frame(101.)
        controller = self.controller(profile=None)
        controller.read_only_scan = True
        controller._capture = AsyncMock(return_value=first)
        controller._stable_map_frames = AsyncMock(return_value=(stable, [first, stable]))

        with patch("core.mushroom_clear_map.radar_map_evidence", return_value={"valid": True}):
            prepared = await controller.before_move(
                point={"id": "p"}, epoch=1, gps_ack_at=90., allow_navigation=False,
            )

        self.assertTrue(prepared["radar_map_ready"])
        self.assertTrue(prepared["prepare_ready"])
        controller._device.tap_normalized.assert_not_awaited()

    async def test_before_move_wrong_view_stops_without_switch_gesture(self):
        first = _frame(100., mode="walking")
        controller = self.controller(profile=None)
        controller.read_only_scan = True
        controller._capture = AsyncMock(return_value=first)

        with self.assertRaisesRegex(MushroomControllerError, "map_view_unverified"):
            await controller.before_move(
                point={"id": "p"}, epoch=1, gps_ack_at=90., allow_navigation=False,
            )
        controller._device.tap_normalized.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
