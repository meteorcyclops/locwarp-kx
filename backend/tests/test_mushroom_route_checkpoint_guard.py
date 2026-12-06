"""Durable route candidates block mushroom GPS without being consumed."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI
from api import mushrooms
from core.device_automation import DeviceAutomationRegistry
from core.mushroom_session import MushroomFinderService
from core.simulation_engine import SimulationEngine
from services.route_checkpoint import RouteCheckpointStore, make_checkpoint
from tests.test_mushroom_resilient_scan import MemoryStore


class RouteCheckpointGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_start_rejects_saved_candidates_before_observer_or_gps(self):
        for state in ('starting', 'navigating', 'paused', 'idle'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'route_checkpoint.json'
                store = RouteCheckpointStore(path)
                candidate = make_checkpoint('offline-phone', {
                    'kind': 'navigate', 'args': {'lat': 25., 'lng': 121.},
                    'session_id': 'old-route', 'checkpoint_revision': 7,
                    'checkpoint_created_at': '2000-01-01T00:00:00+00:00',
                    'position_sequence': 42, 'paused': state == 'paused',
                }, state=state)
                candidate['updated_at'] = '2000-01-01T00:00:00+00:00'
                self.assertTrue(store.save(candidate))
                before = path.read_bytes()
                # Real disk reload and engine getter, with no device adapter.
                store = RouteCheckpointStore(path)
                engine = SimulationEngine(SimpleNamespace(), udid='offline-phone', checkpoint_store=store)
                registry = DeviceAutomationRegistry()
                observer_factory = Mock(side_effect=AssertionError('observer must not start'))
                write = AsyncMock(side_effect=AssertionError('GPS must not dispatch'))
                service = MushroomFinderService(preflight=mushrooms._preflight,
                    observer_factory=observer_factory, controller_factory=observer_factory, write_point=write,
                    registry=registry, store=MemoryStore())
                app_state = SimpleNamespace(simulation_engines={'offline-phone': engine},
                    device_manager=SimpleNamespace(_connection_for=lambda _: object()), group_sync=None)
                plan = await service.preview([{'id': 'city', 'name': 'City', 'lat': 25., 'lng': 121.}],
                    {'max_cities': 1, 'max_points': 1, 'points_per_city': 1, 'max_duration_seconds': 30})
                app = FastAPI()
                app.include_router(mushrooms.router)
                with patch.object(mushrooms, 'service', service), \
                        patch.object(mushrooms, 'automation_registry', registry), \
                        patch.object(mushrooms, '_state', return_value=app_state), \
                        patch('api.location._assert_device_enabled'):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://offline') as client:
                        response = await client.post('/api/mushrooms/start', json={
                            'plan_id': plan['plan_id'], 'udid': 'offline-phone', 'dry_run': False,
                            'confirmed': True, 'acknowledge_gps_risk': True, 'search_mode': 'radar'})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()['detail']['code'], 'saved_route_checkpoint_present')
                observer_factory.assert_not_called()
                write.assert_not_awaited()
                self.assertEqual(service._gps_write_attempts, 0)
                self.assertEqual(registry.status(), [])
                self.assertEqual(engine.get_route_checkpoint(), candidate)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(RouteCheckpointStore(path).get('OFFLINE-PHONE'), candidate)
