import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from core.device_automation import DeviceAutomationRegistry
from core.mushroom_session import MushroomFinderService, FinderError


class SemanticUnknownTests(unittest.IsolatedAsyncioTestCase):
    async def run_points(self, *, safe=True, blocked=False, reason='candidate_details_unverified', map_ready=False):
        registry = DeviceAutomationRegistry()
        service = MushroomFinderService(registry=registry, clock=lambda: 100.,
            preflight=AsyncMock(), write_point=AsyncMock(return_value={'gps_ack_at': 100., 'position_sequence': 1}))
        preview = await service.preview([{'id': str(i), 'name': str(i), 'lat': 25.+i*.01, 'lng': 121.}
            for i in range(3)], {'max_cities': 3, 'max_points': 3, 'points_per_city': 1})
        service._dry_run, service._udid = False, 'target_device'
        service._lease = registry.acquire('target_device')
        service._sleep = AsyncMock()
        async def inspect_candidates(**kwargs):
            return {'result': {'outcome': 'unknown', 'reason': reason, 'items': [], 'density_count': None},
                'evidence': {'captured_at': 100., 'location_epoch': kwargs['epoch'],
                    'device_udid': 'target_device', 'navigation_roundtrip_verified': safe,
                    'map_navigation_verified': map_ready}}
        observer = SimpleNamespace(check=AsyncMock(), prepare_frame=AsyncMock(return_value={'screen_state':'map'}),
            inspect_candidates=inspect_candidates, _action_blocked=blocked)
        self.service = service
        try:
            await service._run_points(service._plan, observer, 0, 2)
        finally:
            registry.release('target_device', service._lease)
        return service

    async def test_safe_returns_continue_without_turning_unknown_into_negative(self):
        service = await self.run_points()
        self.assertEqual(len(service._results), 3)
        self.assertEqual(service._state, 'completed')
        self.assertTrue(all(item['outcome'] == 'unknown' for item in service._results))

    async def test_unverified_navigation_still_stops_at_unknown_limit(self):
        with self.assertRaisesRegex(FinderError, 'too_many_unknown_frames'):
            await self.run_points(safe=False)
        self.assertEqual(len(self.service._results), 2)

    async def test_stale_map_cannot_use_semantic_unknown_exception(self):
        with self.assertRaisesRegex(FinderError, 'too_many_unknown_frames'):
            await self.run_points(reason='phone_frame_stale')

    async def test_action_barrier_wins_even_with_safe_flag(self):
        with self.assertRaises(FinderError):
            await self.run_points(blocked=True)
        self.assertEqual(len(self.service._results), 1)

    async def test_clear_map_without_location_refresh_can_continue_without_candidates(self):
        service = await self.run_points(safe=False, reason='map_refresh_unverified', map_ready=True)
        self.assertEqual(len(service._results), 3)
        self.assertEqual(service._state, 'completed')
        self.assertTrue(all(item['outcome'] == 'unknown' for item in service._results))
        self.assertTrue(all(item['game_location_verified'] is False for item in service._results))

    async def test_unverified_map_cannot_use_geographic_unknown_exception(self):
        with self.assertRaisesRegex(FinderError, 'too_many_unknown_frames'):
            await self.run_points(safe=False, reason='map_refresh_unverified')

    async def test_clear_flag_cannot_override_action_barrier_or_stale_frame(self):
        for reason in ('phone_frame_stale', 'map_refresh_unverified'):
            with self.subTest(reason=reason), self.assertRaises(FinderError):
                await self.run_points(safe=False, reason=reason, map_ready=True,
                    blocked=reason == 'map_refresh_unverified')


class FoundPublicationGateTests(unittest.IsolatedAsyncioTestCase):
    async def setup_live(self, *, roundtrip=None, blocked=False):
        registry = DeviceAutomationRegistry()
        service = MushroomFinderService(
            registry=registry,
            clock=lambda: 100.,
            preflight=AsyncMock(),
            write_point=AsyncMock(return_value={"gps_ack_at": 100., "position_sequence": 1}),
        )
        await service.preview(
            [{"id": "one", "name": "One", "lat": 25., "lng": 121.}],
            {"max_cities": 1, "max_points": 1, "points_per_city": 1},
        )
        service._dry_run, service._udid = False, "target_device"
        service._lease = registry.acquire("target_device")
        service._sleep = AsyncMock()

        class InspectObserver:
            def __init__(self):
                self._action_blocked = blocked

            async def check(self):
                return None

            async def inspect_candidates(self, **kwargs):
                evidence = {
                    "captured_at": 100.,
                    "location_epoch": kwargs["epoch"],
                    "device_udid": "target_device",
                }
                if roundtrip is not None:
                    evidence["navigation_roundtrip_verified"] = roundtrip
                return {
                    "result": {
                        "outcome": "found",
                        "screen_state": "map",
                        "reason": "target_found_map_card_phone",
                        "items": [{"target": True, "size": "large", "type": "fire"}],
                        "density_count": 1,
                    },
                    "evidence": evidence,
                }

        observer = InspectObserver()
        return service, registry, observer

    async def test_missing_roundtrip_proof_never_records_found(self):
        service, registry, observer = await self.setup_live(roundtrip=None)
        try:
            with self.assertRaisesRegex(FinderError, "found_roundtrip_unverified"):
                await service._run_points(service._plan, observer, 0, 2)
            self.assertEqual(service._results, [])
        finally:
            registry.release("target_device", service._lease)

    async def test_action_barrier_never_records_found_even_with_roundtrip_proof(self):
        service, registry, observer = await self.setup_live(roundtrip=True, blocked=True)
        try:
            with self.assertRaisesRegex(FinderError, "found_action_blocked"):
                await service._run_points(service._plan, observer, 0, 2)
            self.assertEqual(service._results, [])
        finally:
            registry.release("target_device", service._lease)

    async def test_live_inspect_found_records_only_with_both_gates(self):
        service, registry, observer = await self.setup_live(roundtrip=True, blocked=False)
        try:
            await service._run_points(service._plan, observer, 0, 2)
            self.assertEqual(len(service._results), 1)
            self.assertEqual(service._results[0]["outcome"], "found")
            self.assertTrue(service._results[0]["navigation_roundtrip_verified"])
        finally:
            registry.release("target_device", service._lease)

    async def test_legacy_observe_path_is_not_required_to_supply_roundtrip_proof(self):
        service, registry, _ = await self.setup_live(roundtrip=None, blocked=False)

        class LegacyObserver:
            _action_blocked = False

            async def check(self):
                return None

        service._observe = AsyncMock(return_value=(
            {
                "outcome": "found",
                "screen_state": "mushroom_details",
                "reason": "legacy_found",
                "items": [{"target": True, "size": "large", "type": "fire"}],
                "density_count": 1,
            },
            {"captured_at": 100., "location_epoch": 1, "device_udid": "target_device"},
        ))
        try:
            await service._run_points(service._plan, LegacyObserver(), 0, 2)
            self.assertEqual(service._results[0]["outcome"], "found")
            self.assertNotIn("navigation_roundtrip_verified", service._results[0])
        finally:
            registry.release("target_device", service._lease)
