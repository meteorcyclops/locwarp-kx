"""The location snapshot endpoint is a pure read of current engine state."""

import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api import location
from models.schemas import Coordinate, SimulationState, SimulationStatus


class _FakeEngine:
    def __init__(self, status, *, location_active=None, route_offset=0.0, speed_mps=None):
        self.status = status
        self.status_calls = 0
        self.location_service = SimpleNamespace(_active=location_active)
        self.distance_remaining = status.distance_remaining
        self._route_offset_remaining = route_offset
        self._current_speed_mps = status.speed_mps if speed_mps is None else speed_mps

    def get_status(self):
        self.status_calls += 1
        return self.status


class LocationSnapshotApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = FastAPI()
        self.app.include_router(location.router)
        self.client = AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_returns_all_current_engines_with_normalized_identity(self):
        status = SimulationStatus(
            state=SimulationState.LOOPING,
            current_position=Coordinate(lat=25.03, lng=121.56),
            progress=0.25,
            is_paused=False,
        )
        engine = _FakeEngine(status)
        state = SimpleNamespace(
            simulation_engines={"SAB-Phone": engine},
            _primary_udid="SAB-Phone",
            # The snapshot endpoint must not touch these hardware-facing
            # objects.  Raising here makes an accidental scan obvious.
            device_manager=SimpleNamespace(
                discover_devices=AsyncMock(side_effect=AssertionError("I/O")),
                get_location_service=AsyncMock(side_effect=AssertionError("I/O")),
            ),
        )

        with patch.dict(sys.modules, {"main": SimpleNamespace(app_state=state)}):
            with patch.object(
                location, "_engine", AsyncMock(side_effect=AssertionError("lazy engine"))
            ):
                response = await self.client.get("/api/location/snapshot")

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["primary_udid"], "sab-phone")
        self.assertEqual(len(payload["devices"]), 1)
        self.assertEqual(payload["devices"][0]["udid"], "sab-phone")
        self.assertEqual(payload["devices"][0]["state"], "looping")
        self.assertEqual(
            payload["devices"][0]["current_position"],
            {"lat": 25.03, "lng": 121.56},
        )
        self.assertEqual(payload["devices"][0]["progress"], 0.25)
        self.assertIsNone(payload["devices"][0]["location_active"])
        self.assertEqual(payload["devices"][0]["leg_distance_remaining"], 0.0)
        self.assertEqual(payload["devices"][0]["leg_eta_seconds"], 0.0)
        self.assertEqual(engine.status_calls, 1)

    async def test_includes_location_active_and_whole_route_metrics(self):
        status = SimulationStatus(
            state=SimulationState.LOOPING,
            current_position=Coordinate(lat=25.03, lng=121.56),
            speed_mps=2.0,
            distance_remaining=10.0,
            eta_seconds=5.0,
        )
        engine = _FakeEngine(status, location_active=False, route_offset=30.0)
        state = SimpleNamespace(
            simulation_engines={"SAB": engine},
            _primary_udid="SAB",
        )
        with patch.dict(sys.modules, {"main": SimpleNamespace(app_state=state)}):
            response = await self.client.get("/api/location/snapshot")

        self.assertEqual(response.status_code, 200, response.text)
        device = response.json()["devices"][0]
        # get_status() is the leg view, while the endpoint mirrors the
        # position-update aggregate when future legs are pending.
        self.assertEqual(device["leg_distance_remaining"], 10.0)
        self.assertEqual(device["leg_eta_seconds"], 5.0)
        self.assertEqual(device["distance_remaining"], 40.0)
        self.assertEqual(device["eta_seconds"], 20.0)
        self.assertFalse(device["location_active"])

    async def test_restored_idle_engine_keeps_position_and_inactive_evidence(self):
        # Restore intentionally leaves the engine's cached position intact;
        # the inactive flag tells the UI not to treat it as a live fix.
        status = SimulationStatus(
            state=SimulationState.IDLE,
            current_position=Coordinate(lat=25.04, lng=121.57),
        )
        engine = _FakeEngine(status, location_active=False)
        state = SimpleNamespace(
            simulation_engines={"TARGET_DEVICE": engine},
            _primary_udid="TARGET_DEVICE",
        )
        with patch.dict(sys.modules, {"main": SimpleNamespace(app_state=state)}):
            response = await self.client.get("/api/location/snapshot")

        device = response.json()["devices"][0]
        self.assertEqual(device["state"], "idle")
        self.assertEqual(device["current_position"], {"lat": 25.04, "lng": 121.57})
        self.assertFalse(device["location_active"])

    async def test_empty_engine_registry_is_empty_without_discovery(self):
        state = SimpleNamespace(
            simulation_engines={},
            _primary_udid=None,
            device_manager=SimpleNamespace(
                discover_devices=AsyncMock(side_effect=AssertionError("I/O")),
            ),
        )
        with patch.dict(sys.modules, {"main": SimpleNamespace(app_state=state)}):
            response = await self.client.get("/api/location/snapshot")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"devices": [], "primary_udid": None})
        state.device_manager.discover_devices.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
