"""A transient foreground query may recover by GETs, never by UI replay."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE
from core.mushroom_observer import GAME
from tests.test_mushroom_candidate_noop import clear_frame


def mismatch():
    return RuntimeError('active_app_mismatch')


class ForegroundRecheckTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, checks):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace())
        c._entered = True
        c._device = SimpleNamespace(check=AsyncMock(side_effect=checks), tap_normalized=AsyncMock(),
            client=SimpleNamespace(_request_json=AsyncMock(return_value={'value': {'bundleId': 'com.apple.springboard'}})))
        return c

    async def test_transient_mismatch_requires_two_new_successes(self):
        c = self.controller([mismatch(), None, None])
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            await c.check()
        self.assertEqual(c._device.check.await_count, 3)
        record = c.diagnostics['foreground_recheck']
        self.assertTrue(record['recovered'])
        self.assertTrue(record['reads_only'])
        self.assertEqual(record['snapshot']['timing'], 'after_mismatch')
        self.assertEqual(record['snapshot']['bundle_id'], 'com.apple.springboard')
        c._device.client._request_json.assert_awaited_once_with('GET', '/wda/activeAppInfo', None)
        c._device.tap_normalized.assert_not_awaited()

    async def test_repeated_mismatch_waits_until_owned_stop_without_clearing_barrier(self):
        c = self.controller([])
        c._action_blocked = True
        calls = 0
        async def checker():
            nonlocal calls
            calls += 1
            if calls == 4:
                c.request_stop()
            raise mismatch()
        c._device.check = AsyncMock(side_effect=checker)
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            with self.assertRaisesRegex(MushroomControllerError, 'action_blocked'):
                await c.check()
        self.assertFalse(c.diagnostics['foreground_recheck']['recovered'])
        self.assertEqual(c._device.check.await_count, 4)
        self.assertEqual(c.diagnostics['foreground_recheck']['attempt_count'], 3)
        self.assertTrue(c._action_blocked)

    async def test_one_success_after_another_mismatch_is_not_enough(self):
        c = self.controller([])
        outcomes = [mismatch(), None, mismatch(), None]
        async def checker():
            outcome = outcomes.pop(0)
            if not outcomes:
                c.request_stop()
            if outcome:
                raise outcome
        c._device.check = AsyncMock(side_effect=checker)
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            with self.assertRaisesRegex(MushroomControllerError, 'action_blocked'):
                await c.check()
        self.assertFalse(c.diagnostics['foreground_recheck']['recovered'])
        self.assertEqual(c.diagnostics['foreground_recheck']['attempt_count'], 3)

    async def test_other_health_faults_are_not_retried(self):
        for code in ('device_locked_or_unknown', 'runner_exited', 'wda_request_failed'):
            c = self.controller([RuntimeError(code)])
            with self.assertRaisesRegex(MushroomControllerError, code):
                await c.check()
            self.assertNotIn('foreground_recheck', c.diagnostics)
            c._device.check.assert_awaited_once()

    async def test_lock_during_recheck_stops_immediately(self):
        c = self.controller([mismatch(), RuntimeError('device_locked_or_unknown')])
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            with self.assertRaisesRegex(MushroomControllerError, 'device_locked_or_unknown'):
                await c.check()
        self.assertEqual(c._device.check.await_count, 2)

    async def test_stopped_or_cancelled_never_recovers(self):
        c = self.controller([mismatch()])
        c.request_stop()
        with self.assertRaisesRegex(MushroomControllerError, 'action_blocked'):
            await c.check()
        c._device.client._request_json.assert_not_awaited()
        c = self.controller([mismatch(), asyncio.CancelledError()])
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            with self.assertRaises(asyncio.CancelledError):
                await c.check()
        self.assertFalse(c.diagnostics['foreground_recheck']['recovered'])

    async def test_success_does_not_refresh_old_image_timestamp_or_send_tap(self):
        now = [100.2]
        c = self.controller([mismatch(), None, None])
        c._clock = lambda: now[0]
        calls = 0
        async def checker():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise mismatch()
            if calls == 3:
                now[0] = 107.
        c._device.check = checker
        owned = {'captured_at': 100., 'context': {}, 'frame_hash': 'a' * 64}
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            with self.assertRaisesRegex(MushroomControllerError, 'stale_frame'):
                await c._post_tap(owned, {'x': .2, 'y': .3})
        c._device.tap_normalized.assert_not_awaited()
        self.assertEqual(owned['captured_at'], 100.)

    async def test_client_only_path_still_checks_lock_and_exact_bundle(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace())
        c._entered = True
        values = [False, {'bundleId': 'other.app'}, {'bundleId': 'other.app'},
            False, {'bundleId': GAME}, False, {'bundleId': GAME}]
        client = SimpleNamespace(_request_json=AsyncMock(side_effect=[{'value': value} for value in values]))
        c._device = SimpleNamespace(client=client)
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            await c.check()
        self.assertTrue(c.diagnostics['foreground_recheck']['recovered'])
        self.assertTrue(all(call.args[0] == 'GET' for call in client._request_json.await_args_list))

    async def test_recent_but_pre_recovery_image_cannot_authorize_a_tap(self):
        c = self.controller([mismatch(), None, None])
        c._clock = lambda: 100.3
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            with self.assertRaisesRegex(MushroomControllerError, 'stale_frame'):
                await c._post_tap({'captured_at': 100., 'context': {}}, {'x': .2, 'y': .3})
        c._device.tap_normalized.assert_not_awaited()

    async def test_capture_is_repeated_after_read_only_foreground_recovery(self):
        for repeated in (False, True):
            c = self.controller([])
            now, checks = [100.], [0]
            c._clock = lambda: now[0]
            async def check():
                checks[0] += 1
                if checks[0] == 2 or (repeated and checks[0] == 4):
                    now[0] += .5
                    c._foreground_recovered_at = now[0]
            c.check = check
            image = clear_frame(100.)['image_bytes']
            c._device.screen = SimpleNamespace(get_screenshot=AsyncMock(return_value=image))
            with patch('core.mushroom_controller.inspect_screen', new=AsyncMock(return_value={
                    'ocr': {'width': 1179, 'height': 2556, 'lines': []},
                    'icon_detection': {'screen_state': 'map', 'candidates': []}})):
                captured = await c.capture()
                self.assertGreaterEqual(captured['capture_started_at'], c._foreground_recovered_at)
            self.assertEqual(c._device.screen.get_screenshot.await_count, 3 if repeated else 2)
            self.assertEqual(c.diagnostics['read_recovery_count'], 1)
