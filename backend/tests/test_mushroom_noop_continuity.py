"""Routing/session regressions for verified empty-map taps (synthetic only)."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.device_automation import DeviceAutomationRegistry
from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE
from core.mushroom_session import MushroomFinderService, FinderError
from tests.test_mushroom_candidate_noop import clear_frame
from tests.test_mushroom_candidate_roundtrip import candidate, frame


class NoopContinuityTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_routes_acknowledged_empty_tap_without_full_details(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 102.4)
        before, after = clear_frame(102.), clear_frame(102.2)
        after['candidate_map_noop'] = {'verified': True, 'tap_replayed': False}
        c._fresh_map_frame = AsyncMock(return_value=(before, before['candidate']))
        c._post_tap = AsyncMock()
        c._details_after_candidate = AsyncMock(side_effect=MushroomControllerError('details_frame_unverified'))
        c._recover_candidate_map_noop = AsyncMock(return_value=after)
        with patch('core.mushroom_controller.is_calibrated', return_value=True), patch(
                'core.mushroom_controller.run_image_ocr', new=AsyncMock(return_value={'ocr': before['ocr']})):
            result = await c.probe_candidate(frame_hash=before['frame_hash'], candidate_index=0)
        self.assertTrue(result['candidate_map_noop']['verified'])
        self.assertFalse(result['details_evidence']['valid'])
        c._post_tap.assert_awaited_once()
        c._recover_candidate_map_noop.assert_awaited_once()

    async def test_noop_does_not_skip_remaining_candidate(self):
        fire, water = candidate('fire', .2), candidate('water', .6)
        first = frame('first', [fire, water])
        returned = frame('returned', [water, fire])
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1000.)
        c._capture = AsyncMock(return_value=first)
        c._stable_map_frames = AsyncMock(return_value=(first, [first, first]))
        c._phone_frame_reason = lambda *args, **kwargs: None
        noop, other = frame('noop', []), frame('other', [])
        noop['candidate_map_noop'] = {'verified': True, 'tap_replayed': False}
        c.probe_candidate = AsyncMock(side_effect=[noop, other])
        c._confirmed_details = AsyncMock(side_effect=[
            (noop, {'outcome': 'unknown', 'reason': 'candidate_tap_no_callout'}),
            (other, {'outcome': 'no_target', 'reason': 'non_target'})])
        c._return_to_map = AsyncMock(return_value=returned)
        with patch('core.mushroom_controller.is_calibrated', return_value=True), patch(
                'core.mushroom_controller.candidate_policy', return_value=(.47, 3)):
            report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=999.)
        self.assertEqual(c.probe_candidate.await_count, 2)
        self.assertEqual(c.probe_candidate.await_args_list[1].kwargs['frame_hash'], 'returned')
        self.assertEqual(report['result']['outcome'], 'unknown')
        self.assertEqual(report['result']['reason'], 'candidate_details_unverified')
        self.assertTrue(report['evidence']['navigation_roundtrip_verified'])
        self.assertFalse(c._action_blocked)

    async def run_four_points(self, blocked):
        registry = DeviceAutomationRegistry()
        service = MushroomFinderService(registry=registry, clock=lambda: 100.,
            preflight=AsyncMock(), write_point=AsyncMock(return_value={'gps_ack_at': 100., 'position_sequence': 1}))
        await service.preview([{'id': str(i), 'name': str(i), 'lat': 25. + i * .01, 'lng': 121.}
            for i in range(4)], {'max_cities': 4, 'max_points': 4, 'points_per_city': 1})
        service._dry_run, service._udid = False, TARGET_DEVICE
        service._lease = registry.acquire(TARGET_DEVICE)
        service._sleep = AsyncMock()
        async def inspect(**kwargs):
            return {'result': {'outcome': 'unknown', 'reason': 'candidate_details_unverified', 'items': [], 'density_count': None},
                'evidence': {'captured_at': 100., 'location_epoch': kwargs['epoch'],
                    'device_udid': TARGET_DEVICE, 'navigation_roundtrip_verified': True}}
        observer = SimpleNamespace(check=AsyncMock(), prepare_frame=AsyncMock(return_value={'screen_state': 'map'}),
            inspect_candidates=inspect, _action_blocked=blocked)
        self.service = service
        try:
            await service._run_points(service._plan, observer, 0, 3)
        finally:
            registry.release(TARGET_DEVICE, service._lease)
        return service

    async def test_four_safe_unknowns_continue_past_three_unknown_limit(self):
        service = await self.run_four_points(False)
        self.assertEqual(service._state, 'completed')
        self.assertEqual(service.write_point.await_count, 4)
        self.assertTrue(all(item['outcome'] == 'unknown' for item in service._results))

    async def test_action_barrier_stops_before_second_gps_write(self):
        with self.assertRaises(FinderError):
            await self.run_four_points(True)
        self.assertEqual(self.service.write_point.await_count, 1)
