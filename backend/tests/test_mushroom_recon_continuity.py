"""Reconnaissance keeps clues and skips only proven pre-dispatch failures."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from core.device_automation import DeviceAutomationRegistry
from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE
from core.mushroom_planner import preview_plan
from core.mushroom_navigation import NavigationError
from core.mushroom_session import MushroomFinderService
from tests.test_mushroom_candidate_noop import clear_frame
from tests.test_mushroom_candidate_roundtrip import candidate, frame


class ReconControllerTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_capture_read_retries_without_any_action_replay(self):
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 100.)
        getter = AsyncMock(side_effect=[TimeoutError(), b'fresh-image'])
        controller._device = SimpleNamespace(screen=SimpleNamespace(get_screenshot=getter))
        controller.check = AsyncMock()
        with patch('core.mushroom_controller.image_metadata', return_value={
                'width': 100, 'height': 200, 'screenshot_hash': 'fresh'}), patch(
                'core.mushroom_controller.inspect_screen', new=AsyncMock(return_value={
                    'ocr': {'width': 100, 'height': 200, 'lines': []},
                    'icon_detection': {'screen_state': 'map', 'candidates': []}})), patch(
                'core.mushroom_controller.asyncio.sleep', new=AsyncMock()):
            captured = await controller._capture(point={}, epoch=1, gps_ack_at=99., mode='map')
        self.assertEqual(captured['frame_hash'], 'fresh')
        self.assertEqual(getter.await_count, 2)
        self.assertEqual(controller._tap_attempts, 0)
        self.assertEqual(controller.diagnostics['read_recovery_count'], 1)
        self.assertEqual(controller.diagnostics['read_recovery_state'], 'recovered')

    async def test_identity_or_connection_failures_are_not_retried(self):
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace())
        controller.check = AsyncMock(side_effect=MushroomControllerError('device_connection_changed'))
        with self.assertRaisesRegex(MushroomControllerError, 'device_connection_changed'):
            await controller._capture(point={}, epoch=1, gps_ack_at=99., mode='map')
        self.assertEqual(controller.check.await_count, 1)

    async def test_unchanged_map_may_advance_only_with_clear_navigation_proof(self):
        for clear in (True, False):
            with self.subTest(clear=clear):
                c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 102.4)
                before, first, after = [clear_frame(t) for t in (100., 101., 102.)]
                c._before_move_frame, c._before_move_fingerprint = before, 'before'
                if not clear:
                    after['ocr']['lines'] = [{'text': '挑戰完成', 'confidence': 1}]
                c._capture = AsyncMock(return_value=first)
                c._stable_map_frames = AsyncMock(return_value=(after, [first, after]))
                c._refresh_map_view = AsyncMock(return_value=(after, [first, after]))
                c.probe_candidate = AsyncMock()
                report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=90.)
                self.assertEqual(report['result']['reason'], 'map_refresh_unverified')
                self.assertIs(report['evidence']['map_navigation_verified'], clear)
                self.assertEqual(report['result']['pending_candidates'], [])
                self.assertFalse(report['result']['game_location_verified'])
                c.probe_candidate.assert_not_awaited()

    async def test_read_only_pre_tap_recovery_requires_fresh_clear_bound_maps(self):
        for fault in (None, 'tap_dispatched', 'wrong_epoch', 'overlay', 'stale', 'hash', 'stop'):
            with self.subTest(fault=fault):
                c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 102.4)
                first, after = clear_frame(101.), clear_frame(102.)
                c._stable_map_frames = AsyncMock(return_value=(after, [first, after]))
                c._post_tap = AsyncMock()
                if fault == 'tap_dispatched':
                    c._tap_attempts = 1
                elif fault == 'wrong_epoch':
                    after['context']['location_epoch'] = 2
                elif fault == 'overlay':
                    after['ocr']['lines'] = [{'text': '挑戰完成', 'confidence': 1}]
                elif fault == 'stop':
                    c._stop_event.set()
                elif fault == 'stale':
                    c._clock = lambda: 110.
                with patch('core.mushroom_controller.run_image_ocr', new=AsyncMock(return_value={
                        'screenshot_hash': 'wrong' if fault == 'hash' else after['frame_hash'],
                        'ocr': after['ocr']})):
                    if fault:
                        with self.assertRaises(MushroomControllerError):
                            await c._recover_pre_tap_candidate(point={}, epoch=1,
                                gps_ack_at=90., tap_attempts_before=0)
                        self.assertTrue(c._action_blocked)
                    else:
                        restored = await c._recover_pre_tap_candidate(point={}, epoch=1,
                            gps_ack_at=90., tap_attempts_before=0)
                        self.assertIs(restored, after)
                        self.assertFalse(c._action_blocked)
                c._post_tap.assert_not_awaited()

    async def test_changed_candidate_skips_only_after_no_dispatch_and_recovery(self):
        safe_faults = {'candidate_changed', 'candidate_score_unverified', 'candidate_outside_calibrated_map'}
        for fault in (*sorted(safe_faults), 'tap_delivery_uncertain', 'dispatched_then_changed'):
            with self.subTest(fault=fault):
                fire, water = candidate('fire', .2), candidate('water', .6)
                initial = frame('initial', [fire, water])
                returned = frame('returned', [water])
                c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1000.)
                c._capture = AsyncMock(return_value=initial)
                c._stable_map_frames = AsyncMock(return_value=(initial, [initial, initial]))
                c._phone_frame_reason = lambda *a, **k: None
                calls = 0
                async def probe(**kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        if fault == 'dispatched_then_changed':
                            c._tap_attempts += 1
                        if fault in safe_faults - {'candidate_changed'}:
                            raise NavigationError(fault)
                        raise MushroomControllerError('candidate_changed' if fault != 'tap_delivery_uncertain' else fault)
                    return frame('detail', [])
                c.probe_candidate = AsyncMock(side_effect=probe)
                c._recover_pre_tap_candidate = AsyncMock(return_value=returned)
                c._confirmed_details = AsyncMock(return_value=(frame('detail', []),
                    {'outcome': 'no_target', 'reason': 'ordinary'}))
                c._return_to_map = AsyncMock(return_value=returned)
                with patch('core.mushroom_controller.is_calibrated', return_value=True), patch(
                        'core.mushroom_controller.candidate_policy', return_value=(.47, 3)):
                    report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=999.)
                if fault in safe_faults:
                    self.assertEqual(c.probe_candidate.await_count, 2)
                    c._recover_pre_tap_candidate.assert_awaited_once()
                    self.assertFalse(c._action_blocked)
                    self.assertTrue(report['evidence']['navigation_roundtrip_verified'])
                    self.assertEqual(report['result']['pending_candidates'][0]['reason'], fault)
                else:
                    self.assertEqual(c.probe_candidate.await_count, 1)
                    c._recover_pre_tap_candidate.assert_not_awaited()
                    self.assertTrue(c._action_blocked)
                self.assertEqual(report['result']['outcome'], 'unknown')

    async def test_inspection_limit_preserves_unread_candidate_clues(self):
        candidates = [candidate('fire', .1 + i * .15) for i in range(4)]
        initial = frame('initial', candidates)
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1000.)
        c._capture = AsyncMock(return_value=initial)
        c._stable_map_frames = AsyncMock(return_value=(initial, [initial, initial]))
        c._phone_frame_reason = lambda *a, **k: None
        c.probe_candidate = AsyncMock(return_value=frame('detail', []))
        c._confirmed_details = AsyncMock(return_value=(frame('detail', []),
            {'outcome': 'no_target', 'reason': 'ordinary'}))
        c._return_to_map = AsyncMock(return_value=initial)
        with patch('core.mushroom_controller.is_calibrated', return_value=True), patch(
                'core.mushroom_controller.candidate_policy', return_value=(.47, 1)):
            report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=999.)
        self.assertEqual(c.probe_candidate.await_count, 1)
        self.assertEqual(report['result']['outcome'], 'unknown')
        self.assertEqual(len(report['result']['pending_candidates']), 3)
        self.assertEqual(len(report['evidence']['observed_icon_candidates']), 4)
        self.assertTrue(report['evidence']['navigation_roundtrip_verified'])


class ReconBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_preflight_read_recovers_without_location_write(self):
        service = MushroomFinderService()
        service._session_id = 'a' * 32
        service._sleep = AsyncMock()
        calls = 0

        async def operation():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise MushroomControllerError('wda_request_failed')
            return 'ready'

        self.assertEqual(await service._read_only_retry('preflight_before_gps', operation), 'ready')
        self.assertEqual(calls, 2)
        self.assertEqual(service._read_recovery_count, 1)
        self.assertEqual(service._read_recovery_state, 'recovered')

    def test_status_exposes_authoritative_time_phase_and_session_summary(self):
        now = [25.]
        service = MushroomFinderService(monotonic=lambda: now[0], clock=lambda: 1_000. + now[0])
        service._plan = {
            'limits': {'max_duration_seconds': 60},
            'cities': [{'id': 'alpha'}, {'id': 'beta'}],
            'points': [{'id': 'alpha:seed'}],
        }
        service._session_id = 'a' * 32
        service._started_at, service._started_monotonic = 1_000., 10.
        service._scan_deadline = 70.
        service._current = {'id': 'repeat-2-a', 'base_point_id': 'alpha:seed',
                            'scan_pass': 2, 'city_name': 'Alpha'}
        service._results = [
            {'point_id': 'alpha:seed', 'city_id': 'alpha', 'outcome': 'unknown',
             'observed_icon_candidates': [{'type': 'electric'}]},
            {'point_id': 'beta:seed', 'city_id': 'beta', 'outcome': 'found'},
        ]
        status = service.status()
        self.assertEqual(status['elapsed_seconds'], 15.)
        self.assertEqual(status['remaining_seconds'], 45.)
        self.assertEqual(status['duration_seconds'], 60)
        self.assertEqual(status['scan_phase'], 'revisit')
        self.assertEqual(status['cities_visited_count'], 2)
        self.assertEqual(status['candidate_count'], 1)
        self.assertEqual(status['planned_point_count'], 1)
        self.assertEqual(status['planned_points_visited_count'], 1)

        service._emit('completed', 'scan_time_budget_complete')
        now[0] = 50.
        completed = service.status()
        self.assertEqual(completed['elapsed_seconds'], 15.)
        self.assertIsNotNone(completed['finished_at'])

    def test_plan_can_include_one_hundred_cities_for_thirty_minutes(self):
        plan = preview_plan([{'name': str(i), 'lat': 25. + i * .003, 'lng': 121.} for i in range(100)],
            {'max_cities': 100, 'max_points': 100, 'points_per_city': 1, 'max_duration_seconds': 1800})
        self.assertEqual(len(plan['cities']), 100)
        self.assertEqual(len(plan['points']), 100)

    def test_forty_two_city_plan_gives_every_city_a_surrounding_point(self):
        plan = preview_plan(
            [{'id': f'c{i}', 'name': str(i), 'lat': 25. + i * .003, 'lng': 121.}
             for i in range(42)],
            {'max_cities': 100, 'max_points': 100, 'points_per_city': 5,
             'offset_meters': 250, 'max_duration_seconds': 1800},
        )
        refinement_cities = {point['city_id'] for point in plan['points']
                             if point['kind'] == 'refinement'}
        self.assertEqual(refinement_cities, {f'c{i}' for i in range(42)})

    async def test_live_plan_revisits_bounded_points_until_deadline(self):
        now = [0.]
        registry = DeviceAutomationRegistry()
        service = MushroomFinderService(
            registry=registry,
            monotonic=lambda: now[0],
            clock=lambda: 100.,
            preflight=AsyncMock(),
            write_point=AsyncMock(return_value={'gps_ack_at': 100., 'position_sequence': 1}),
        )
        await service.preview(
            [{'id': 'a', 'name': 'Alpha', 'lat': 25., 'lng': 121.}],
            {'max_cities': 1, 'max_points': 1, 'points_per_city': 1,
             'max_duration_seconds': 30},
        )
        service._dry_run, service._udid = False, TARGET_DEVICE
        service._lease = registry.acquire(TARGET_DEVICE)
        service._sleep = AsyncMock()
        service._scan_deadline = 25.

        async def inspect(**kwargs):
            now[0] += 10.
            return {
                'result': {'outcome': 'no_target', 'reason': 'no_candidates',
                           'items': [], 'density_count': None},
                'evidence': {'captured_at': 100., 'location_epoch': kwargs['epoch'],
                             'device_udid': TARGET_DEVICE},
            }

        observer = SimpleNamespace(
            check=AsyncMock(), prepare_frame=AsyncMock(return_value={'screen_state': 'map'}),
            inspect_candidates=inspect, _action_blocked=False,
        )
        try:
            await service._run_points(service._plan, observer, 0, 3)
            self.assertEqual(service.write_point.await_count, 3)
            self.assertEqual(service._reason, 'scan_time_budget_complete')
            self.assertEqual(
                [entry['point_id'] for entry in service._results],
                ['a:seed', service._results[1]['point_id'], service._results[2]['point_id']],
            )
            self.assertEqual([entry.get('scan_pass') for entry in service._results], [None, 2, 3])
            self.assertTrue(all(entry.get('base_point_id') == 'a:seed'
                                for entry in service._results[1:]))
            self.assertEqual(len({entry['point_id'] for entry in service._results}), 3)
            coordinates = [
                (entry['coordinate']['lat'], entry['coordinate']['lng'])
                for entry in service._results
            ]
            self.assertEqual(len(set(coordinates)), len(coordinates))
            self.assertNotEqual(coordinates[0], coordinates[1])
            self.assertNotEqual(coordinates[1], coordinates[2])
        finally:
            registry.release(TARGET_DEVICE, service._lease)

    async def test_deadline_finishes_current_point_without_new_gps(self):
        now = [0.]
        registry = DeviceAutomationRegistry()
        service = MushroomFinderService(registry=registry, monotonic=lambda: now[0], clock=lambda: 100.,
            preflight=AsyncMock(), write_point=AsyncMock(return_value={'gps_ack_at': 100., 'position_sequence': 1}))
        await service.preview([{'name': str(i), 'lat': 25. + i * .01, 'lng': 121.} for i in range(2)],
            {'max_cities': 2, 'max_points': 2, 'points_per_city': 1})
        service._dry_run, service._udid = False, TARGET_DEVICE
        service._lease = registry.acquire(TARGET_DEVICE)
        service._sleep = AsyncMock()
        service._scan_deadline = 1800.
        async def inspect(**kwargs):
            now[0] = 1801.
            return {'result': {'outcome': 'unknown', 'reason': 'candidate_details_unverified',
                    'items': [], 'density_count': None},
                'evidence': {'captured_at': 100., 'location_epoch': kwargs['epoch'],
                    'device_udid': TARGET_DEVICE, 'navigation_roundtrip_verified': True}}
        observer = SimpleNamespace(check=AsyncMock(), prepare_frame=AsyncMock(return_value={'screen_state': 'map'}),
            inspect_candidates=inspect, _action_blocked=False)
        try:
            await service._run_points(service._plan, observer, 0, 3)
            self.assertEqual(service.write_point.await_count, 1)
            self.assertEqual(len(service._results), 1)
            self.assertEqual(service._state, 'completed')
            self.assertEqual(service._reason, 'scan_time_budget_complete')
        finally:
            registry.release(TARGET_DEVICE, service._lease)


if __name__ == '__main__':
    unittest.main()
