"""Admission and HTTP cancellation races; no device or transport operations."""
import asyncio
import unittest
from unittest.mock import AsyncMock

from core.device_automation import DeviceAutomationRegistry
from core.mushroom_session import FinderError, MushroomFinderService


class StartupRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_queued_dry_start_cannot_share_owner_with_another_request(self):
        for contender in ('dry', 'live', 'preview'):
            with self.subTest(contender=contender):
                service = MushroomFinderService(registry=DeviceAutomationRegistry(),
                    preflight=AsyncMock(), observer_factory=AsyncMock(), write_point=AsyncMock())
                plan = await service.preview([{'name': 'fixture', 'lat': 25., 'lng': 121.}])
                finish, owner_entered = asyncio.Event(), asyncio.Event()
                owners = []

                async def run(*_):
                    owners.append(asyncio.current_task())
                    owner_entered.set()
                    await finish.wait()

                service._run = run
                await service._lock.acquire()
                first = asyncio.create_task(service.start(plan['plan_id'], 'fixture',
                    dry_run=True, confirmed=True))
                if contender == 'preview':
                    operation = service.preview([{'name': 'different', 'lat': 26., 'lng': 122.}])
                else:
                    operation = service.start(plan['plan_id'], 'fixture',
                        dry_run=contender == 'dry', confirmed=True, acknowledge_gps_risk=True)
                second = asyncio.create_task(operation)
                try:
                    # Both requests are queued on the same admission lock.
                    await asyncio.sleep(0)
                    service._lock.release()
                    await asyncio.wait_for(first, .5)
                    with self.assertRaisesRegex(FinderError, '^mushroom_busy$'):
                        await asyncio.wait_for(second, .5)
                    await asyncio.wait_for(owner_entered.wait(), .5)
                    self.assertEqual(len(owners), 1)
                    self.assertIs(service._task, owners[0])
                    self.assertTrue(service._dry_run)
                    self.assertIsNone(service._udid)
                    self.assertIsNone(service._lease)
                    self.assertEqual(service._plan['plan_id'], plan['plan_id'])
                    service.preflight.assert_not_awaited()
                    service.write_point.assert_not_awaited()
                finally:
                    if service._lock.locked():
                        service._lock.release()
                    finish.set()
                    await asyncio.gather(first, second, *owners, return_exceptions=True)

    async def test_cancel_after_preflight_before_owner_claim_releases_reservation(self):
        for mode in ('start', 'prepare', 'inspect'):
            with self.subTest(mode=mode):
                entered, release, handoff = asyncio.Event(), asyncio.Event(), asyncio.Event()

                async def preflight(_):
                    entered.set()
                    await release.wait()

                service = MushroomFinderService(registry=DeviceAutomationRegistry(),
                    preflight=preflight, observer_factory=AsyncMock(),
                    controller_factory=AsyncMock(), write_point=AsyncMock())
                service._run = AsyncMock()
                service._run_preparation = AsyncMock()
                service._run_inspection = AsyncMock()
                wait_startup = service._await_startup

                async def observed_startup(task):
                    result = await wait_startup(task)
                    handoff.set()
                    return result

                service._await_startup = observed_startup
                if mode == 'start':
                    plan = await service.preview([{'name': 'fixture', 'lat': 25., 'lng': 121.}])
                    operation = service.start(plan['plan_id'], 'fixture', dry_run=False,
                        confirmed=True, acknowledge_gps_risk=True, search_mode='radar')
                elif mode == 'prepare':
                    operation = service.prepare('fixture', confirmed=True)
                else:
                    operation = service.inspect_phone('fixture', confirmed=True,
                        read_position=AsyncMock(return_value=({}, {})))
                request = asyncio.create_task(operation)
                try:
                    await asyncio.wait_for(entered.wait(), .5)
                    await service._lock.acquire()
                    release.set()
                    await asyncio.wait_for(handoff.wait(), .5)
                    request.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(request, .5)
                    self.assertIsNone(service._preflight_task)
                    self.assertIsNone(service._lease)
                    self.assertEqual(service.registry.status(), [])
                    self.assertEqual(service.status()['reason'], 'scan_preflight_cancelled')
                    self.assertFalse(service.status()['running'])
                    for name in ('_run', '_run_preparation', '_run_inspection'):
                        getattr(service, name).assert_not_called()
                    service.observer_factory.assert_not_called()
                    service.controller_factory.assert_not_called()
                    service.write_point.assert_not_awaited()
                finally:
                    if service._lock.locked():
                        service._lock.release()
                    release.set()
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
