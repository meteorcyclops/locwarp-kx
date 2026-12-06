"""Pause at point boundaries retains the same device owner without GPS replay."""
import asyncio
import unittest

from core.mushroom_session import FinderError
from tests.test_mushroom_resilient_scan import FakeClock, RadarObserver, make_service, start_plan


class PauseResumeTests(unittest.IsolatedAsyncioTestCase):
    async def begin(self):
        clock = FakeClock()
        entered, finish_first, paused = asyncio.Event(), asyncio.Event(), asyncio.Event()
        class Observer(RadarObserver):
            async def inspect_candidates(self, **kwargs):
                if not self.inspect_calls:
                    entered.set()
                    await finish_first.wait()
                else:
                    clock.advance(1800)
                return await super().inspect_candidates(**kwargs)
        observer = Observer(clock)
        service = make_service(clock, observer)
        emit = service._emit
        def traced_emit(state, reason):
            emit(state, reason)
            if state == 'paused':
                paused.set()
        service._emit = traced_emit
        run = asyncio.create_task(start_plan(service))
        await asyncio.wait_for(entered.wait(), 1)
        self.addAsyncCleanup(self.finish, service, run)
        return service, observer, run, finish_first, paused

    async def finish(self, service, run):
        if not run.done():
            await service.stop()
        await asyncio.wait_for(run, 1)

    async def reach_pause(self, service, finish_first, paused):
        before = service._lease
        state = await service.pause(service._session_id)
        self.assertEqual(state['state'], 'pausing')
        self.assertEqual(len(service._test_writes), 1)
        self.assertEqual(state['visited_count'], 0)
        finish_first.set()
        await asyncio.wait_for(paused.wait(), 1)
        self.assertEqual(service.status()['visited_count'], 1)
        self.assertEqual(service._lease, before)
        self.assertEqual(len(service._test_writes), 1)
        return before

    async def test_pause_finishes_current_point_then_resume_keeps_owner_and_unique_gps(self):
        service, observer, run, finish_first, paused = await self.begin()
        owner = await self.reach_pause(service, finish_first, paused)
        # Scheduling other API calls while paused must not dispatch next GPS.
        for _ in range(3):
            await asyncio.sleep(0)
            self.assertEqual(len(service._test_writes), 1)
        await service.resume(service._session_id)
        self.assertEqual(service._lease, owner)
        await asyncio.wait_for(run, 1)
        self.assertEqual(service.status()['state'], 'completed')
        self.assertEqual(len(service._test_writes), 2)
        self.assertEqual(len({point['id'] for _, point in service._test_writes}), 2)
        self.assertTrue(all(call['inspect_details'] is False for call in observer.inspect_calls))
        self.assertIsNone(service._lease)

    async def test_stop_while_paused_releases_without_next_gps(self):
        service, _, run, finish_first, paused = await self.begin()
        await self.reach_pause(service, finish_first, paused)
        await service.stop(service._session_id)
        await asyncio.wait_for(run, 1)
        self.assertEqual(service.status()['state'], 'stopped')
        self.assertEqual(len(service._test_writes), 1)
        self.assertIsNone(service._lease)
        self.assertEqual(service.registry.status(), [])
        with self.assertRaisesRegex(FinderError, '^scan_not_paused$'):
            await service.resume(service._session_id)

    async def test_repeated_pause_is_idempotent_and_stale_session_cannot_resume(self):
        service, _, run, finish_first, paused = await self.begin()
        await self.reach_pause(service, finish_first, paused)
        with self.assertRaisesRegex(FinderError, '^session_changed$'):
            await service.resume('stale-session')
        state = await service.pause(service._session_id)
        self.assertEqual(state['state'], 'paused')
        self.assertFalse(service._resume.is_set())
        await service.resume(service._session_id)
        await asyncio.wait_for(run, 1)
        with self.assertRaisesRegex(FinderError, '^scan_not_paused$'):
            await service.resume(service._session_id)

    async def test_faulted_live_owner_cannot_be_relabelled_pausing(self):
        service, _, _, _, _ = await self.begin()
        service._cleanup_reason = 'scan_cleanup_unverified'
        service._emit('needs_attention', 'read_operation_unresponsive')
        with self.assertRaisesRegex(FinderError, '^scan_not_running$'):
            await service.pause(service._session_id)
        self.assertEqual(service.status()['state'], 'needs_attention')
        self.assertEqual(service.status()['reason'], 'read_operation_unresponsive')
        self.assertFalse(service._pause.is_set())
