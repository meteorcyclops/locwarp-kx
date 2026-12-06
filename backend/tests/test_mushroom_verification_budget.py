"""Gesture confirmation deadlines retain ownership and never replay a tap."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE


class VerificationBudgetTests(unittest.IsolatedAsyncioTestCase):
    def controller(self):
        candidate = {'type': 'fire', 'score': .9,
                     'bbox': {'x': .2, 'y': .4, 'width': .1, 'height': .06}}
        frame = {'frame_hash': 'map', 'screen_state': 'map', 'captured_at': 1000,
                 'image_bytes': b'fixture', 'icon_candidates': [candidate],
                 'icon_detection': {'screen_state': 'map', 'candidates': [candidate]}}
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1000)
        c._capture = AsyncMock(return_value=frame)
        c._stable_map_frames = AsyncMock(return_value=(frame, [frame, frame]))
        c._phone_frame_reason = lambda *args, **kwargs: None
        c._confirmed_details = AsyncMock(return_value=(frame, {'outcome': 'found'}))
        c._return_to_map = AsyncMock(return_value=frame)
        for target, value in [('is_calibrated', True), ('candidate_policy', (.47, 3)),
                              ('VERIFIED_CANDIDATE_TIMEOUT_SECONDS', .01)]:
            mocked = patch('core.mushroom_controller.' + target,
                           **({'new': value} if isinstance(value, float) else {'return_value': value}))
            mocked.start()
            self.addCleanup(mocked.stop)
        return c, frame

    async def test_timeout_stops_whole_candidate_flow_and_blocks_next_location(self):
        c, _ = self.controller()
        c.probe_candidate = AsyncMock(side_effect=lambda **kwargs: None)
        async def blocked(**kwargs):
            await asyncio.Future()
        c.probe_candidate.side_effect = blocked
        report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=999)
        self.assertEqual(report['result']['reason'], 'candidate_verification_timeout')
        self.assertEqual(report['result']['outcome'], 'unknown')
        self.assertEqual(c.probe_candidate.await_count, 1)
        c._confirmed_details.assert_not_awaited()
        c._return_to_map.assert_not_awaited()
        with self.assertRaisesRegex(RuntimeError, 'action_blocked'):
            await c.before_move()

    async def test_cancellation_suppressor_keeps_owner_pending_and_cannot_report_found(self):
        c, frame = self.controller()
        cancelled = asyncio.Event()
        release = asyncio.Event()
        async def stubborn(**kwargs):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                return frame
        c.probe_candidate = AsyncMock(side_effect=stubborn)
        task = asyncio.create_task(c.inspect_candidates(point={}, epoch=1, gps_ack_at=999))
        try:
            await asyncio.wait_for(cancelled.wait(), .5)
            self.assertFalse(task.done())  # The owning scan cannot exit/clean up.
            self.assertEqual(c.diagnostics['controller_wait_reason'], 'candidate_verification_timeout')
            self.assertEqual(c.diagnostics['candidate_verification']['state'], 'timed_out_waiting_for_quiescence')
            with self.assertRaisesRegex(RuntimeError, 'action_blocked'):
                await c.before_move()
        finally:
            release.set()
        report = await asyncio.wait_for(task, .5)
        self.assertEqual(report['result']['outcome'], 'unknown')
        self.assertEqual(report['result']['reason'], 'candidate_verification_timeout')
        c._return_to_map.assert_not_awaited()
        self.assertEqual(c.probe_candidate.await_count, 1)

    async def test_external_cancel_remains_cancellation_not_a_retryable_result(self):
        c, _ = self.controller()
        c.probe_candidate = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await c.inspect_candidates(point={}, epoch=1, gps_ack_at=999)
        self.assertTrue(c._stop_event.is_set())
        c._return_to_map.assert_not_awaited()

    async def test_return_to_map_is_inside_same_deadline(self):
        c, frame = self.controller()
        c.probe_candidate = AsyncMock(return_value=frame)
        async def blocked(*args):
            await asyncio.Future()
        c._return_to_map.side_effect = blocked
        report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=999)
        self.assertEqual(report['result']['outcome'], 'unknown')
        self.assertEqual(report['evidence']['candidate_failure']['stage'], 'return_to_map')
        self.assertEqual(report['result']['reason'], 'candidate_verification_timeout')
        self.assertEqual(c._return_to_map.await_count, 1)
        self.assertFalse(report['evidence'].get('navigation_roundtrip_verified', False))

    async def test_timeout_reason_survives_late_details_action_gate(self):
        c, frame = self.controller()
        async def stubborn(**kwargs):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return frame
        c.probe_candidate = AsyncMock(side_effect=stubborn)
        c._confirmed_details.side_effect = MushroomControllerError('action_blocked')
        report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=999)
        self.assertEqual(report['result']['reason'], 'candidate_verification_timeout')
        self.assertEqual(report['result']['outcome'], 'unknown')
        self.assertTrue(c._action_blocked)
        c._return_to_map.assert_not_awaited()
