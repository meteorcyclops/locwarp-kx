"""Stop keeps device ownership until the single cleanup owner finishes."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.device_automation import DeviceAutomationRegistry
from core.mushroom_session import FinderError, MushroomFinderService


class CleanupLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def service(self, cleanup):
        service = MushroomFinderService(registry=DeviceAutomationRegistry())
        service._udid = 'offline-test'
        service._lease = service.registry.acquire(service._udid)
        service._observer = SimpleNamespace(cleanup_verified=False, __aexit__=cleanup)
        return service

    async def test_false_cleanup_flag_retains_lease_and_explicit_retry_can_release(self):
        calls = []
        async def cleanup(*_):
            calls.append(True)
            if len(calls) == 2:
                service._observer.cleanup_verified = True
        service = self.service(cleanup)
        with self.assertRaisesRegex(FinderError, '^observer_cleanup_unverified$'):
            await service.stop()
        self.assertIsNotNone(service._lease)
        self.assertEqual(service._cleanup_reason, 'observer_cleanup_unverified')
        await service.stop()
        self.assertEqual(len(calls), 2)
        self.assertIsNone(service._lease)
        self.assertIsNone(service._cleanup_reason)

    async def test_pending_cleanup_is_bounded_shared_and_late_finish_requires_stop(self):
        release = asyncio.Event()
        calls = []
        async def cleanup(*_):
            calls.append(True)
            # A premature flag cannot prove the task has finished.
            service._observer.cleanup_verified = True
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass
        service = self.service(cleanup)
        with patch('core.mushroom_session.OBSERVER_CLEANUP_WAIT_SECONDS', .01):
            for _ in range(2):
                with self.assertRaisesRegex(FinderError, '^observer_cleanup_unverified$'):
                    await asyncio.wait_for(service.stop(), .3)
                self.assertIsNotNone(service._lease)
        self.assertEqual(len(calls), 1)
        release.set()
        await asyncio.wait_for(service._cleanup_task, .3)
        self.assertIsNotNone(service._lease)
        await service.stop()
        self.assertIsNone(service._lease)
        self.assertEqual(service.registry.status(), [])

    async def test_http_cancellation_does_not_cancel_cleanup_or_release(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def cleanup(*_):
            calls.append(True)
            entered.set()
            await release.wait()
            service._observer.cleanup_verified = True
        service = self.service(cleanup)
        request = asyncio.create_task(service.stop())
        await entered.wait()
        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.assertFalse(service._cleanup_task.done())
        self.assertEqual(service._cleanup_task.cancelling(), 0)
        self.assertIsNotNone(service._lease)
        release.set()
        await service._cleanup_task
        await service.stop()
        self.assertEqual(len(calls), 1)
        self.assertIsNone(service._lease)

    async def test_cleanup_exception_is_sanitized_and_cannot_release_on_next_stop(self):
        calls = []
        async def cleanup(*_):
            calls.append(True)
            service._observer.cleanup_verified = True
            if len(calls) == 1:
                raise RuntimeError('private transport detail')
        service = self.service(cleanup)
        with self.assertRaisesRegex(FinderError, '^observer_cleanup_unverified$'):
            await service.stop()
        self.assertIsNotNone(service._lease)
        await service.stop()
        self.assertEqual(len(calls), 2)
        self.assertIsNone(service._lease)

    async def test_repeated_stop_does_not_cancel_active_task_cleanup_twice(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def unused(*_):
            self.fail('active task owns cleanup')
        service = self.service(unused)
        service._observer.cleanup_verified = True
        async def scan():
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                calls.append(True)
                await release.wait()
        service._task = asyncio.create_task(scan())
        await entered.wait()
        with patch('core.mushroom_session.SCAN_STOP_WAIT_SECONDS', .01):
            for _ in range(2):
                with self.assertRaisesRegex(FinderError, '^scan_cleanup_unverified$'):
                    await service.stop()
        self.assertEqual(service._task.cancelling(), 1)
        self.assertEqual(calls, [True])
        self.assertIsNotNone(service._lease)
        release.set()
        await service._task
        await service.stop()
        self.assertIsNone(service._lease)
