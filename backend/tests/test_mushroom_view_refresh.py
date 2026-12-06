import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE


def frame(mode, identifier='first'):
    return {'frame_hash': identifier, 'screen_state': 'map' if mode == 'birdseye' else 'unknown',
        'map_view_evidence': {'mode': mode}, 'context': {'device_udid': TARGET_DEVICE, 'location_epoch': 7, 'gps_ack_at': 1000},
        'point': {'lat': 45.2, 'lng': 11.6}, 'captured_at': 1000}


class MapRefreshTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, initial):
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1000)
        controller._last_frame = initial
        controller._post_tap = AsyncMock()
        return controller

    async def test_single_tap_then_verified_walking_releases_barrier(self):
        initial = frame('birdseye')
        controller = self.controller(initial)
        controller._capture = AsyncMock(return_value=frame('walking', 'after'))
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            result = await controller.switch_map_view(initial, 'walking')
        self.assertEqual(result['map_view_evidence']['mode'], 'walking')
        controller._post_tap.assert_awaited_once_with(initial, {'x': .445, 'y': .915})
        self.assertFalse(controller._action_blocked)
        self.assertEqual(controller._capture.call_args.kwargs['epoch'], 7)

    async def test_verified_walking_can_return_to_birdseye(self):
        initial = frame('walking')
        controller = self.controller(initial)
        controller._capture = AsyncMock(return_value=frame('birdseye', 'after'))
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            await controller.switch_map_view(initial, 'birdseye')
        controller._post_tap.assert_awaited_once_with(initial, {'x': .55, 'y': .915})

    async def test_unknown_view_never_taps(self):
        initial = frame('unknown')
        controller = self.controller(initial)
        with self.assertRaisesRegex(MushroomControllerError, 'map_view_unverified'):
            await controller.switch_map_view(initial, 'walking')
        controller._post_tap.assert_not_called()

    async def test_old_frame_never_taps(self):
        initial = frame('birdseye')
        controller = self.controller(frame('birdseye', 'new'))
        with self.assertRaisesRegex(MushroomControllerError, 'frame_not_owned'):
            await controller.switch_map_view(initial, 'walking')
        controller._post_tap.assert_not_called()

    async def test_caller_cannot_replace_owned_mode_with_same_hash(self):
        initial = frame('birdseye')
        controller = self.controller(initial)
        tampered = frame('walking')
        with self.assertRaisesRegex(MushroomControllerError, 'map_view_unverified'):
            await controller.switch_map_view(tampered, 'birdseye')
        controller._post_tap.assert_not_called()

    async def test_uncertain_post_never_retried(self):
        initial = frame('birdseye')
        controller = self.controller(initial)
        controller._post_tap.side_effect = MushroomControllerError('tap_delivery_uncertain')
        controller._capture = AsyncMock()
        with self.assertRaisesRegex(MushroomControllerError, 'tap_delivery_uncertain'):
            await controller.switch_map_view(initial, 'walking')
        controller._post_tap.assert_awaited_once()
        controller._capture.assert_not_called()

    async def test_unchanged_view_reads_bounded_and_never_replays(self):
        initial = frame('birdseye')
        controller = self.controller(initial)
        async def tap(*args):
            controller._action_blocked = True
        controller._post_tap.side_effect = tap
        controller._capture = AsyncMock(return_value=initial)
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            with self.assertRaisesRegex(MushroomControllerError, 'map_view_transition_unverified'):
                await controller.switch_map_view(initial, 'walking')
        controller._post_tap.assert_awaited_once()
        self.assertEqual(controller._capture.await_count, 6)
        self.assertTrue(controller._action_blocked)

    async def test_birdseye_border_without_map_is_insufficient(self):
        initial = frame('walking')
        controller = self.controller(initial)
        invalid = frame('birdseye', 'after')
        invalid['screen_state'] = 'unknown'
        controller._capture = AsyncMock(return_value=invalid)
        with patch('core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            with self.assertRaisesRegex(MushroomControllerError, 'map_view_transition_unverified'):
                await controller.switch_map_view(initial, 'birdseye')
