"""Hardware-free regression tests for the mushroom automation lease.

These tests exercise the real registry, SimulationEngine and PetalService
guard boundaries with fake services/process factories.  No device discovery,
WDA, GPS write, child process, or network operation is permitted.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

import api.location as location_api
from core.device_automation import AutomationBusyError, automation_registry
from core.petal_service import DEVICE_UDID, PetalBusyError, PetalService
from core.simulation_engine import SimulationEngine


PRIMARY_UDID = "guard-primary"
SECONDARY_UDID = "guard-secondary"


class _FakeLocationService:
    def __init__(self, udid: str):
        self.udid = udid
        self.set_calls: list[tuple[float, float]] = []
        self.clear_calls = 0

    async def set(self, lat: float, lng: float):
        self.set_calls.append((lat, lng))

    async def clear(self, strict: bool = False):
        del strict
        self.clear_calls += 1


class _FakeCheckpointStore:
    def __init__(self):
        self.saved: list[dict] = []
        self.deleted = 0

    def save(self, checkpoint: dict) -> bool:
        self.saved.append(checkpoint)
        return True

    def get(self, udid: str):
        del udid
        return None

    def delete(self, udid: str, *, session_id: str | None = None):
        del udid, session_id
        self.deleted += 1
        return True


def _engine(udid: str):
    service = _FakeLocationService(udid)
    engine = SimulationEngine(
        service,
        udid=udid,
        checkpoint_store=_FakeCheckpointStore(),
    )
    return engine, service


class SimulationEngineLeaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._leases: list[tuple[str, str]] = []

    def tearDown(self):
        for udid, token in self._leases:
            automation_registry.release(udid, token)

    def lease(self, udid: str = PRIMARY_UDID) -> str:
        token = automation_registry.acquire(udid)
        self._leases.append((udid, token))
        return token

    async def test_teleport_is_blocked_before_location_service_io(self):
        engine, location = _engine(PRIMARY_UDID)
        self.lease()
        with self.assertRaises(AutomationBusyError):
            await engine.teleport(25.03, 121.56)
        self.assertEqual(location.set_calls, [])

    async def test_restore_is_blocked_before_location_service_io(self):
        engine, location = _engine(PRIMARY_UDID)
        self.lease()
        with self.assertRaises(AutomationBusyError):
            await engine.restore()
        self.assertEqual(location.clear_calls, 0)

    async def test_gold_ditto_is_blocked_before_location_service_io(self):
        engine, location = _engine(PRIMARY_UDID)
        self.lease()
        with self.assertRaises(AutomationBusyError):
            await engine.goldditto_cycle(25.03, 121.56, hold_ms=0)
        self.assertEqual(location.set_calls, [])
        self.assertEqual(location.clear_calls, 0)

    async def test_route_session_begin_is_blocked_before_checkpoint_io(self):
        engine, _location = _engine(PRIMARY_UDID)
        self.lease()
        with self.assertRaises(AutomationBusyError):
            engine._begin_route_session()
        self.assertEqual(engine._checkpoint_store.saved, [])

    async def test_private_set_position_is_blocked_before_location_service_io(self):
        engine, location = _engine(PRIMARY_UDID)
        self.lease()
        with self.assertRaises(AutomationBusyError):
            await engine._set_position(25.03, 121.56)
        self.assertEqual(location.set_calls, [])

    async def test_private_write_context_allows_only_the_lease_owner_udid(self):
        own, own_location = _engine(PRIMARY_UDID)
        other, other_location = _engine(SECONDARY_UDID)
        token = self.lease()
        # The private context must remain owner-bound even when the other
        # device has no lease.  This fences a scanner callback from a group
        # fan-out to an unselected phone.
        with automation_registry.write_context(PRIMARY_UDID, token):
            await own._set_position(25.03, 121.56)
            with self.assertRaises(AutomationBusyError):
                await other._set_position(24.99, 121.30)
        self.assertEqual(own_location.set_calls, [(25.03, 121.56)])
        self.assertEqual(other_location.set_calls, [])

    async def test_private_write_context_rejects_a_token_for_another_udid(self):
        engine, location = _engine(PRIMARY_UDID)
        token = self.lease(PRIMARY_UDID)
        other_token = self.lease(SECONDARY_UDID)
        with automation_registry.write_context(SECONDARY_UDID, other_token):
            with self.assertRaises(AutomationBusyError):
                await engine._set_position(25.03, 121.56)
        self.assertEqual(location.set_calls, [])
        del token

    async def test_releasing_the_lease_allows_the_real_engine_write(self):
        engine, location = _engine(PRIMARY_UDID)
        token = self.lease()
        self.assertTrue(automation_registry.release(PRIMARY_UDID, token))
        self._leases.remove((PRIMARY_UDID, token))
        await engine.teleport(25.03, 121.56)
        self.assertEqual(location.set_calls, [(25.03, 121.56)])

    async def test_other_udid_remains_available_while_primary_is_reserved(self):
        primary, primary_location = _engine(PRIMARY_UDID)
        secondary, secondary_location = _engine(SECONDARY_UDID)
        self.lease(PRIMARY_UDID)
        with self.assertRaises(AutomationBusyError):
            await primary.teleport(25.03, 121.56)
        await secondary.teleport(24.99, 121.30)
        self.assertEqual(primary_location.set_calls, [])
        self.assertEqual(secondary_location.set_calls, [(24.99, 121.30)])

    async def test_stale_token_cannot_reenter_write_context_after_reacquire(self):
        engine, location = _engine(PRIMARY_UDID)
        old_token = self.lease(PRIMARY_UDID)
        self.assertTrue(automation_registry.release(PRIMARY_UDID, old_token))
        self._leases.remove((PRIMARY_UDID, old_token))
        new_token = self.lease(PRIMARY_UDID)
        with self.assertRaises(AutomationBusyError):
            with automation_registry.write_context(PRIMARY_UDID, old_token):
                await engine._set_position(25.03, 121.56)
        self.assertEqual(location.set_calls, [])
        self.assertNotEqual(old_token, new_token)

    async def test_stale_token_does_not_pass_registry_assertion(self):
        token = self.lease(PRIMARY_UDID)
        self.assertTrue(automation_registry.release(PRIMARY_UDID, token))
        self._leases.remove((PRIMARY_UDID, token))
        with self.assertRaises(AutomationBusyError):
            # No current lease means the old token cannot create a private
            # write owner context, even if the caller retains the string.
            with automation_registry.write_context(PRIMARY_UDID, token):
                pass

    async def test_releasing_lease_invalidates_an_existing_private_context(self):
        engine, location = _engine(PRIMARY_UDID)
        token = self.lease(PRIMARY_UDID)
        with automation_registry.write_context(PRIMARY_UDID, token):
            await engine._set_position(25.03, 121.56)
            self.assertTrue(automation_registry.release(PRIMARY_UDID, token))
            self._leases.remove((PRIMARY_UDID, token))
            with self.assertRaises(AutomationBusyError):
                await engine._set_position(25.04, 121.57)
        self.assertEqual(location.set_calls, [(25.03, 121.56)])


class PetalServiceLeaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._leases: list[tuple[str, str]] = []
        self._tmp = tempfile.TemporaryDirectory(prefix="locwarp-mushroom-guards-")
        self.addCleanup(self._tmp.cleanup)

    def tearDown(self):
        for udid, token in self._leases:
            automation_registry.release(udid, token)

    def lease(self) -> str:
        token = automation_registry.acquire(DEVICE_UDID)
        self._leases.append((DEVICE_UDID, token))
        return token

    def service(self, spawn):
        root = Path(self._tmp.name)
        return PetalService(
            spawn=spawn,
            availability_checker=lambda: (True, None),
            ocr_resolver=lambda: root / "fake-ocr",
            worker_resolver=lambda: root / "fake-worker.py",
            log_dir=root / "logs",
            preferences_path=root / "preferences.json",
        )

    async def test_petal_start_rejects_lease_before_resolver_or_spawn(self):
        spawn_calls = []
        resolver_calls = []

        async def spawn(*args, **kwargs):
            del args, kwargs
            spawn_calls.append(True)

        root = Path(self._tmp.name)
        service = PetalService(
            spawn=spawn,
            availability_checker=lambda: (True, None),
            ocr_resolver=lambda: resolver_calls.append(True) or root / "fake-ocr",
            worker_resolver=lambda: root / "fake-worker.py",
            log_dir=root / "logs",
            preferences_path=root / "preferences.json",
        )
        self.lease()
        with self.assertRaises(PetalBusyError) as caught:
            await service.start(DEVICE_UDID, True)
        self.assertEqual(caught.exception.code, "device_automation_busy")
        self.assertEqual(spawn_calls, [])
        self.assertEqual(resolver_calls, [])

    async def test_petal_catalog_scan_rejects_lease_before_any_spawn(self):
        spawn_calls = []

        async def spawn(*args, **kwargs):
            del args, kwargs
            spawn_calls.append(True)

        service = self.service(spawn)
        self.lease()
        with self.assertRaises(PetalBusyError) as caught:
            await service.scan_catalog(DEVICE_UDID, True)
        self.assertEqual(caught.exception.code, "device_automation_busy")
        self.assertEqual(spawn_calls, [])
        self.assertEqual(service.snapshot()["catalog"]["state"], "idle")


class LocationApiLeaseGuardTests(unittest.TestCase):
    def setUp(self):
        self._leases: list[tuple[str, str]] = []

    def tearDown(self):
        for udid, token in self._leases:
            automation_registry.release(udid, token)

    def test_explicit_udid_is_rejected_with_http_409(self):
        token = automation_registry.acquire(PRIMARY_UDID)
        self._leases.append((PRIMARY_UDID, token))
        state = SimpleNamespace(_primary_udid=PRIMARY_UDID)
        with patch.dict(sys.modules, {"main": SimpleNamespace(app_state=state)}):
            with self.assertRaises(HTTPException) as caught:
                location_api._assert_automation_available(PRIMARY_UDID)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail["code"], "device_automation_busy")

    def test_implicit_primary_udid_is_rejected_with_http_409(self):
        token = automation_registry.acquire(PRIMARY_UDID)
        self._leases.append((PRIMARY_UDID, token))
        state = SimpleNamespace(_primary_udid=PRIMARY_UDID)
        with patch.dict(sys.modules, {"main": SimpleNamespace(app_state=state)}):
            with self.assertRaises(HTTPException) as caught:
                location_api._assert_automation_available(None)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail["code"], "device_automation_busy")

    def test_unreserved_udid_passes_location_api_guard(self):
        state = SimpleNamespace(_primary_udid=PRIMARY_UDID)
        with patch.dict(sys.modules, {"main": SimpleNamespace(app_state=state)}):
            location_api._assert_automation_available(PRIMARY_UDID)


if __name__ == "__main__":
    unittest.main()
