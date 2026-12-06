"""A budget ending with no fresh radar evidence is not successful scanning."""
import unittest
from core.mushroom_controller import MushroomControllerError
from tests.test_mushroom_resilient_scan import FakeClock, RadarObserver, make_service, start_plan


class NoProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_unreadable_no_target_payload_is_retained_as_unknown(self):
        clock = FakeClock()
        observer = RadarObserver(clock, result={
            'outcome': 'no_target', 'screen_state': 'unknown',
            'reason': 'screen_unverified', 'items': [], 'density_count': None,
        })
        service = make_service(clock, observer)
        await start_plan(service, duration=30, max_unknown_streak=1)
        self.assertEqual(service._results[0]['outcome'], 'unknown')
        self.assertEqual(service._results[0]['reason'], 'screen_unverified')
        self.assertEqual(service.status()['unknown_count'], 1)
        self.assertEqual(service.status()['found_count'], 0)

    async def test_short_deadline_preserves_read_failure_and_needs_attention(self):
        clock = FakeClock()
        observer = RadarObserver(clock)
        async def unreadable():
            raise MushroomControllerError('device_locked_or_unknown')
        observer.check = unreadable
        service = make_service(clock, observer)
        await start_plan(service, duration=30)
        self.assertEqual(service.status()['state'], 'needs_attention')
        self.assertEqual(service.status()['failure_reason'], 'device_locked_or_unknown')
        self.assertEqual(service._test_writes, [])

    async def test_consecutive_invalid_refresh_stops_at_unknown_limit(self):
        clock = FakeClock()
        class Invalid(RadarObserver):
            async def inspect_candidates(self, **kwargs):
                report = await super().inspect_candidates(**kwargs)
                report['evidence']['radar_observation_verified'] = False
                report['result']['reason'] = 'map_refresh_unverified'
                return report
        service = make_service(clock, Invalid(clock))
        await start_plan(service, max_unknown_streak=3)
        self.assertEqual(service.status()['state'], 'needs_attention')
        self.assertEqual(service.status()['failure_reason'], 'map_refresh_unverified')
        self.assertEqual(len(service._test_writes), 3)
        self.assertEqual(len({point['id'] for _, point in service._test_writes}), 3)
        self.assertEqual(service.status()['valid_observation_count'], 0)

    async def test_valid_read_resets_invalid_streak(self):
        clock = FakeClock()
        class Alternating(RadarObserver):
            async def inspect_candidates(self, **kwargs):
                report = await super().inspect_candidates(**kwargs)
                if len(self.inspect_calls) % 2:
                    report['evidence']['radar_observation_verified'] = False
                    report['result']['reason'] = 'map_refresh_unverified'
                return report
        observer = Alternating(clock, advance_per_observation=10)
        service = make_service(clock, observer)
        await start_plan(service, duration=90, max_unknown_streak=2)
        self.assertEqual(service.status()['state'], 'completed')
        self.assertGreater(service.status()['valid_observation_count'], 1)
        self.assertGreater(len(observer.inspect_calls), 2)

    async def test_resume_history_cannot_hide_no_new_valid_evidence(self):
        clock = FakeClock()
        class Resumed(RadarObserver):
            async def __aenter__(self):
                service._results.append({'point_id': 'old-point', 'city_id': 'old-city', 'density_count': None, 'search_mode': 'radar',
                    'radar_observation_verified': True, 'map_navigation_verified': True,
                    'outcome': 'unknown', 'items': [], 'observed_at': clock.time()})
                return self
            async def check(self):
                clock.advance(31)
                raise TimeoutError()
        service = make_service(clock, Resumed(clock))
        await start_plan(service, duration=30)
        self.assertEqual(service.status()['valid_observation_count'], 1)
        self.assertEqual(service.status()['state'], 'needs_attention')
        self.assertEqual(service.status()['failure_reason'], 'read_operation_timeout')
        self.assertEqual(service._test_writes, [])

    async def test_late_first_map_has_explicit_no_observations_reason(self):
        clock = FakeClock()
        class Late(RadarObserver):
            async def before_move(self, **kwargs):
                clock.advance(31)
                return await super().before_move(**kwargs)
        service = make_service(clock, Late(clock))
        await start_plan(service, duration=30)
        self.assertEqual(service.status()['state'], 'needs_attention')
        self.assertEqual(service.status()['failure_reason'], 'no_valid_observations')
        self.assertEqual(service._test_writes, [])

    async def test_exhausted_resumed_plan_without_new_observations_is_not_complete(self):
        clock = FakeClock()
        class Exhausted(RadarObserver):
            async def __aenter__(self):
                for point in service._plan['points']:
                    service._results.append({'point_id': point['id'], 'city_id': point['city_id'],
                        'density_count': None, 'search_mode': 'radar', 'radar_observation_verified': True,
                        'map_navigation_verified': True, 'outcome': 'unknown', 'items': [],
                        'observed_at': clock.time()})
                return self
        service = make_service(clock, Exhausted(clock))
        service._next_revisit_point = lambda plan: None
        await start_plan(service, duration=30)
        self.assertEqual(service.status()['state'], 'needs_attention')
        self.assertEqual(service.status()['failure_reason'], 'no_valid_observations')
        self.assertEqual(service._test_writes, [])
