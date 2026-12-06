"""A cancelled but still live passive read must never lose its owner fence."""
import asyncio
import unittest
from unittest.mock import patch
from core.device_automation import DeviceAutomationRegistry
from core.mushroom_session import FinderError, MushroomFinderService

class UnresponsiveReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_deadline_reports_fault_but_retains_owner_until_read_really_finishes(self):
        release, cancelled, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []
        async def read():
            calls.append(True)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            finally:
                finished.set()
            return 'late-success'
        s = MushroomFinderService(registry=DeviceAutomationRegistry())
        s._search_mode = 'radar'
        s._udid = 'fixture'
        s._lease = s.registry.acquire(s._udid)
        s._scan_deadline = s.monotonic() + 1800
        with patch('core.mushroom_read_wait.READ_CANCEL_GRACE_SECONDS', .01), patch(
                'core.mushroom_session.SCAN_STOP_WAIT_SECONDS', .01):
            s._task = asyncio.create_task(s._read_only_retry('radar_observation', read, recovery_seconds=.01))
            try:
                await asyncio.wait_for(cancelled.wait(), .25)
                await asyncio.sleep(.03)
                self.assertEqual(s.status()['reason'], 'read_operation_unresponsive')
                self.assertEqual(s.status()['state'], 'needs_attention')
                # The scan task now finishes at the read deadline; only the
                # detached child remains fenced as owned I/O.
                self.assertTrue(s._task.done())
                self.assertEqual(s.status()['pending_read_count'], 1)
                self.assertTrue(s.status()['cleanup_pending'])
                self.assertTrue(s.status()['lease_retained'])
                self.assertIsInstance(s._task.exception(), FinderError)
                self.assertEqual(str(s._task.exception()), 'read_operation_unresponsive')
                with self.assertRaisesRegex(FinderError, 'mushroom_busy'):
                    await s.start('not-ready', 'fixture', dry_run=True, confirmed=True)
                for _ in range(2):
                    with self.assertRaisesRegex(FinderError, 'scan_cleanup_unverified'):
                        await asyncio.wait_for(s.stop(), .25)
                self.assertEqual(len(s.registry.status()), 1)
                self.assertEqual(calls, [True])
            finally:
                release.set()
                await asyncio.wait_for(finished.wait(), .25)
            await s.stop()
            self.assertEqual(s.registry.status(), [])
            self.assertEqual(calls, [True])
            self.assertEqual(s._gps_write_attempts, 0)

    async def test_real_scan_context_stays_open_until_unresponsive_child_finishes(self):
        release, reported, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        exits, reads = [], []

        class Observer:
            cleanup_verified = True
            diagnostics = {}

            async def __aenter__(self):
                self.cleanup_verified = False
                return self

            async def __aexit__(self, *_):
                exits.append(True)
                self.cleanup_verified = True

        observer = Observer()
        service = MushroomFinderService(registry=DeviceAutomationRegistry(),
            controller_factory=lambda *_: observer)
        plan = await service.preview([{'name': 'fixture', 'lat': 25., 'lng': 121.}])
        service._dry_run, service._udid = False, 'fixture'
        service._lease = service.registry.acquire(service._udid)
        service._search_mode, service._session_id = 'radar', 'fixture'
        emit = service._emit

        def report(state, reason):
            emit(state, reason)
            if reason == 'read_operation_unresponsive':
                reported.set()

        service._emit = report

        async def read():
            reads.append(True)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
            finally:
                finished.set()
            return 'late-success-must-not-be-used'

        async def points(*_):
            await service._read_only_retry('radar_observation', read, recovery_seconds=.01)
            self.fail('late read success cannot resume scanning')

        service._run_points = points
        with patch('core.mushroom_read_wait.READ_CANCEL_GRACE_SECONDS', .01), patch(
                'core.mushroom_session.SCAN_STOP_WAIT_SECONDS', .01):
            service._task = asyncio.create_task(service._run(plan, 2, 3))
            try:
                await asyncio.wait_for(reported.wait(), .5)
                await asyncio.wait_for(service._task, .5)
                for _ in range(2):
                    with self.assertRaisesRegex(FinderError, '^scan_cleanup_unverified$'):
                        await asyncio.wait_for(service.stop(), .5)
                self.assertEqual(exits, [])
                self.assertFalse(observer.cleanup_verified)
                self.assertIsNotNone(service._lease)
                self.assertTrue(service._task.done())
                self.assertEqual(service.status()['pending_read_count'], 1)
                self.assertTrue(service.status()['cleanup_pending'])
                self.assertEqual(reads, [True])
                self.assertEqual(service._gps_write_attempts, 0)
            finally:
                release.set()
                await asyncio.wait_for(finished.wait(), .5)
                for _ in range(4):
                    await asyncio.sleep(0)
                    if service._cleanup_task is not None:
                        break
                if service._cleanup_task is not None:
                    await asyncio.wait_for(service._cleanup_task, .5)
            self.assertEqual(exits, [True])
            self.assertTrue(observer.cleanup_verified)
            self.assertIsNone(service._lease)
            self.assertEqual(service.registry.status(), [])
            self.assertEqual(service.status()['reason'], 'read_operation_unresponsive')
            self.assertEqual(service.status()['state'], 'needs_attention')
            self.assertEqual(service._results, [])
