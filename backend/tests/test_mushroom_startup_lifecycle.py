"""No hardware: blocked startup and uncertain cleanup must remain fenced."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from core.device_automation import DeviceAutomationRegistry
from core.mushroom_session import MushroomFinderService, FinderError

class StartupLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def service(self, preflight):
        s = MushroomFinderService(registry=DeviceAutomationRegistry(), preflight=preflight,
            observer_factory=AsyncMock(), write_point=AsyncMock())
        p = await s.preview([{'name': 'fixture', 'lat': 25., 'lng': 121.}])
        return s, p

    def start(self, s, p):
        return asyncio.create_task(s.start(p['plan_id'], 'fixture', dry_run=False,
            confirmed=True, acknowledge_gps_risk=True))

    async def test_stop_can_interrupt_pending_preflight(self):
        entered = asyncio.Event()
        async def preflight(_):
            entered.set()
            await asyncio.Event().wait()
        s, p = await self.service(preflight)
        starting = self.start(s, p)
        try:
            await entered.wait()
            stopped = await asyncio.wait_for(s.stop(), .25)
            self.assertEqual(stopped['state'], 'stopped')
            self.assertEqual(s.registry.status(), [])
            with self.assertRaisesRegex(FinderError, 'scan_preflight_cancelled'):
                await starting
            s.write_point.assert_not_awaited()
            s.observer_factory.assert_not_called()
        finally:
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)

    async def test_false_cleanup_result_cannot_release_lease(self):
        s, _ = await self.service(AsyncMock())
        s._udid = 'fixture'
        s._lease = s.registry.acquire('fixture')
        s._observer = SimpleNamespace(cleanup_verified=False, __aexit__=AsyncMock())
        with self.assertRaisesRegex(FinderError, 'observer_cleanup_unverified'):
            await s.stop()
        self.assertEqual(len(s.registry.status()), 1)
        s._observer.cleanup_verified = True
        await s.stop()
        self.assertEqual(s.registry.status(), [])

    async def test_duplicate_start_rejected_while_preflight_pending(self):
        entered = asyncio.Event()
        async def preflight(_):
            entered.set()
            await asyncio.Event().wait()
        s, p = await self.service(preflight)
        starting = self.start(s, p)
        try:
            await entered.wait()
            self.assertTrue(s.status()['running'])
            with self.assertRaisesRegex(FinderError, 'mushroom_busy'):
                await asyncio.wait_for(self.start(s, p), .25)
            with self.assertRaisesRegex(FinderError, 'session_changed'):
                await s.stop('stale-session')
            await s.stop(s.status()['session_id'])
            await asyncio.gather(starting, return_exceptions=True)
            s.write_point.assert_not_awaited()
        finally:
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)

    async def test_timeout_is_bounded_and_reports_reason(self):
        async def preflight(_):
            await asyncio.Event().wait()
        s, p = await self.service(preflight)
        with patch('core.mushroom_startup.PREFLIGHT_TIMEOUT_SECONDS', .01):
            with self.assertRaisesRegex(FinderError, 'scan_preflight_timeout'):
                await asyncio.wait_for(self.start(s, p), .25)
        self.assertEqual(s.status()['reason'], 'scan_preflight_timeout')
        self.assertEqual(s.status()['state'], 'needs_attention')
        self.assertEqual(s.registry.status(), [])
        s.write_point.assert_not_awaited()

    async def test_uncooperative_preflight_retains_lease_until_quiescent(self):
        cancelled, release = asyncio.Event(), asyncio.Event()
        async def preflight(_):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
        s, p = await self.service(preflight)
        with patch('core.mushroom_startup.PREFLIGHT_TIMEOUT_SECONDS', .01), patch(
                'core.mushroom_startup.PREFLIGHT_CANCEL_WAIT_SECONDS', .01):
            with self.assertRaisesRegex(FinderError, 'scan_preflight_timeout'):
                await asyncio.wait_for(self.start(s, p), .25)
            self.assertTrue(cancelled.is_set())
            self.assertEqual(s.status()['cleanup_reason'], 'scan_cleanup_unverified')
            self.assertEqual(len(s.registry.status()), 1)
            with self.assertRaisesRegex(FinderError, 'mushroom_busy'):
                await self.start(s, p)
            with self.assertRaisesRegex(FinderError, 'scan_cleanup_unverified'):
                await s.stop()
            self.assertEqual(len(s.registry.status()), 1)
            release.set()
            await s._preflight_task
            await asyncio.sleep(0)
            self.assertEqual(s.registry.status(), [])
            self.assertIsNone(s._preflight_task)
            s.write_point.assert_not_awaited()
            s.observer_factory.assert_not_called()

    async def test_cancelled_start_request_aborts_preflight(self):
        entered = asyncio.Event()
        async def preflight(_):
            entered.set()
            await asyncio.Event().wait()
        s, p = await self.service(preflight)
        starting = self.start(s, p)
        await entered.wait()
        starting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await starting
        self.assertEqual(s.registry.status(), [])
        self.assertEqual(s.status()['reason'], 'scan_preflight_cancelled')
        s.observer_factory.assert_not_called()

    async def test_prepare_and_inspection_can_stop_during_startup(self):
        for mode in ('prepare', 'inspection'):
            with self.subTest(mode=mode):
                entered = asyncio.Event()
                async def preflight(_):
                    entered.set()
                    await asyncio.Event().wait()
                s, _ = await self.service(preflight)
                s.controller_factory = AsyncMock()
                read = AsyncMock()
                operation = s.prepare('fixture', confirmed=True) if mode == 'prepare' else s.inspect_phone(
                    'fixture', confirmed=True, read_position=read)
                starting = asyncio.create_task(operation)
                await entered.wait()
                await asyncio.wait_for(s.stop(), .25)
                with self.assertRaisesRegex(FinderError, 'scan_preflight_cancelled'):
                    await starting
                self.assertEqual(s.registry.status(), [])
                s.controller_factory.assert_not_called()
                read.assert_not_awaited()
