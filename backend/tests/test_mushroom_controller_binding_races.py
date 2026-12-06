"""Connection changes and stop while reads are pending must close action gates."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE
from core.mushroom_observer import GAME


class ControllerBindingRaceTests(unittest.IsolatedAsyncioTestCase):
    def controller(self):
        connection = SimpleNamespace(udid=TARGET_DEVICE)
        live = [connection]
        app = SimpleNamespace(device_manager=SimpleNamespace(_connection_for=lambda udid: live[0]))
        c = ManagedMushroomController(TARGET_DEVICE, app, clock=lambda: 1.)
        c._entered = True
        c._connection = connection
        c._device = SimpleNamespace(check=AsyncMock(), tap_normalized=AsyncMock())
        return c, live

    async def test_disconnect_or_replacement_during_check_blocks_tap(self):
        for replacement in (None, SimpleNamespace(udid=TARGET_DEVICE)):
            with self.subTest(replacement=replacement):
                c, live = self.controller()
                async def change():
                    live[0] = replacement
                c._device.check.side_effect = change
                with self.assertRaisesRegex(MushroomControllerError, 'device_connection_changed'):
                    await c._post_tap({'captured_at': 1., 'context': {}}, {'x': .3, 'y': .3})
                c._device.tap_normalized.assert_not_awaited()

    async def test_same_connection_changed_identity_during_check_blocks_tap(self):
        c, live = self.controller()
        async def change():
            live[0].udid = 'different-device'
        c._device.check.side_effect = change
        with self.assertRaisesRegex(MushroomControllerError, 'device_identity_unverified'):
            await c._post_tap({'captured_at': 1., 'context': {}}, {'x': .3, 'y': .3})
        c._device.tap_normalized.assert_not_awaited()

    async def test_fallback_foreground_response_cannot_validate_replaced_connection(self):
        c, live = self.controller()
        async def request(method, path, payload):
            if path.endswith('locked'):
                return {'value': False}
            live[0] = SimpleNamespace(udid=TARGET_DEVICE)
            return {'value': {'bundleId': GAME}}
        c._device = SimpleNamespace(client=SimpleNamespace(_request_json=AsyncMock(side_effect=request)))
        with self.assertRaisesRegex(MushroomControllerError, 'device_connection_changed'):
            await c.check()

    async def test_stop_during_return_validation_cannot_clear_barrier(self):
        c, _ = self.controller()
        c._action_blocked = True  # The trusted back tap has already been sent.
        frame = {'screen_state': 'map', 'frame_hash': 'post-return', 'captured_at': 1.}
        c._capture = AsyncMock(return_value=frame)
        async def finish_after_stop(**kwargs):
            c.request_stop()
            return frame, [frame, frame]
        c._stable_map_frames = AsyncMock(side_effect=finish_after_stop)
        with self.assertRaisesRegex(MushroomControllerError, 'action_blocked'):
            await c._stable_map_after({'context': {}, 'point': {}})
        self.assertTrue(c._action_blocked)
        with self.assertRaisesRegex(MushroomControllerError, 'action_blocked'):
            await c.before_move()

    async def test_stopped_controller_cannot_prepare_next_location(self):
        c, _ = self.controller()
        c.request_stop()
        c._capture = AsyncMock(side_effect=AssertionError('must not read after stop'))
        with self.assertRaisesRegex(MushroomControllerError, 'action_blocked'):
            await c.before_move()
        c._capture.assert_not_awaited()
