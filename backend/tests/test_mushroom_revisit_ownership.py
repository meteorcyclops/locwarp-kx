"""No hardware: revisit admission and uncertain writes retain exactly one owner."""
import asyncio
from copy import deepcopy
import unittest
from unittest.mock import AsyncMock, patch

from core.device_automation import DeviceAutomationRegistry
from core.mushroom_session import FinderError, MushroomFinderService


class RevisitOwnershipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.record = {'simulated': False, 'evidence_source': 'phone_screenshot',
                       'device_udid': 'source-phone', 'coordinate': {'lat': 25., 'lng': 121.}}
        owner = self
        class Store:
            def get(self, _):
                return deepcopy(owner.record)
        self.registry = DeviceAutomationRegistry()
        self.write = AsyncMock(return_value={'gps_ack_at': 100., 'position_sequence': 1})
        self.service = MushroomFinderService(registry=self.registry, store=Store(),
                                            preflight=AsyncMock(), write_point=self.write)

    async def revisit(self):
        return await self.service.revisit('selected-phone', 'a'*32, confirmed=True,
                                         acknowledge_gps_risk=True)

    async def test_saved_evidence_and_coordinate_are_validated_before_admission(self):
        for change in ({'coordinate': {'lat': float('nan'), 'lng': 1}},
                       {'coordinate': {'lat': True, 'lng': 1}},
                       {'coordinate': {'lat': 91, 'lng': 1}},
                       {'evidence_source': 'offline_upload'}, {'simulated': True}):
            original = deepcopy(self.record)
            self.record.update(change)
            with self.assertRaisesRegex(FinderError, 'observation_not_revisitable'):
                await self.revisit()
            self.record = original
        self.write.assert_not_awaited()
        self.service.preflight.assert_not_awaited()
        self.assertEqual(self.registry.status(), [])

    async def test_failed_preflight_is_definite_rejection_and_no_write(self):
        self.service.preflight.side_effect = FinderError('saved_route_checkpoint_present', 409)
        with self.assertRaisesRegex(FinderError, 'saved_route_checkpoint_present'):
            await self.revisit()
        self.assertEqual(self.service.status()['revisit_operation']['state'], 'rejected')
        self.write.assert_not_awaited()
        self.assertEqual(self.registry.status(), [])

    async def test_preflight_can_be_stopped_without_waiting_for_admission_lock(self):
        entered = asyncio.Event()
        async def preflight(_):
            entered.set()
            await asyncio.Event().wait()
        self.service.preflight = preflight
        request = asyncio.create_task(self.revisit())
        await entered.wait()
        await asyncio.wait_for(self.service.stop(), .5)
        with self.assertRaises(FinderError):
            await request
        self.write.assert_not_awaited()
        self.assertEqual(self.registry.status(), [])

    async def test_cancelled_http_waiter_does_not_cancel_write_or_release_lease(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def write(*_):
            entered.set()
            await release.wait()
            return {'gps_ack_at': 100., 'position_sequence': 1}
        self.write.side_effect = write
        request = asyncio.create_task(self.revisit())
        await entered.wait()
        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.assertEqual(len(self.registry.status()), 1)
        self.assertTrue(self.service.status()['operation_busy'])
        with self.assertRaisesRegex(FinderError, 'mushroom_busy'):
            await self.revisit()
        with patch('core.mushroom_live.REVISIT_STOP_WAIT_SECONDS', .01):
            with self.assertRaisesRegex(FinderError, 'revisit_pending_check_status'):
                await self.service.stop()
        self.assertEqual(len(self.registry.status()), 1)
        self.assertFalse(self.service._revisit_task.cancelled())
        release.set()
        await self.service._revisit_task
        receipt = self.service.status()['revisit_operation']
        self.assertEqual(receipt['state'], 'acknowledged')
        self.assertEqual(receipt['source_device_udid'], 'source-phone')
        self.assertEqual(receipt['device_udid'], 'selected-phone')
        self.assertFalse(receipt['target_reverified'])
        self.assertFalse(receipt['mushroom_exact_coordinates_verified'])
        self.assertEqual(self.registry.status(), [])
        self.write.assert_awaited_once()

    async def test_timeout_is_bounded_and_does_not_release_pending_writer(self):
        release = asyncio.Event()
        async def write(*_):
            await release.wait()
            return {'gps_ack_at': 100., 'position_sequence': 1}
        self.write.side_effect = write
        with patch('core.mushroom_live.REVISIT_WAIT_SECONDS', .01):
            with self.assertRaisesRegex(FinderError, 'revisit_pending_check_status'):
                await self.revisit()
        self.assertEqual(len(self.registry.status()), 1)
        release.set()
        await self.service._revisit_task
        self.assertEqual(self.registry.status(), [])

    async def test_invalid_or_failed_ack_is_never_reported_as_arrival(self):
        for ack in ({}, {'gps_ack_at': float('nan'), 'position_sequence': 1},
                    {'gps_ack_at': 1., 'position_sequence': True}):
            self.setUp()
            self.write.return_value = ack
            with self.assertRaisesRegex(FinderError, 'revisit_delivery_uncertain'):
                await self.revisit()
            self.assertEqual(self.service.status()['revisit_operation']['state'], 'uncertain')
            self.assertEqual(len(self.registry.status()), 1)
        self.setUp()
        self.write.side_effect = RuntimeError('transport')
        with self.assertRaisesRegex(FinderError, 'revisit_delivery_uncertain'):
            await self.revisit()
        self.assertEqual(self.write.await_count, 1)

    async def test_request_id_is_bound_and_replayed_without_another_write(self):
        args = dict(confirmed=True, acknowledge_gps_risk=True,
                    request_id='12345678-1234-1234-1234-123456789012')
        receipt = await self.service.revisit('selected-phone', 'a'*32, **args)
        replay = await self.service.revisit('selected-phone', 'a'*32, **args)
        self.assertEqual(receipt, replay)
        self.write.assert_awaited_once()
        with self.assertRaisesRegex(FinderError, 'revisit_request_conflict'):
            await self.service.revisit('other-phone', 'a'*32, **args)
        with self.assertRaisesRegex(FinderError, 'revisit_request_conflict'):
            await self.service.revisit('selected-phone', 'b'*32, **args)
        self.write.assert_awaited_once()

    async def test_uncertain_request_id_cannot_be_replayed(self):
        args = dict(confirmed=True, acknowledge_gps_risk=True,
                    request_id='12345678-1234-1234-1234-123456789012')
        self.write.side_effect = RuntimeError('transport')
        for _ in range(2):
            with self.assertRaisesRegex(FinderError, 'revisit_delivery_uncertain'):
                await self.service.revisit('selected-phone', 'a'*32, **args)
        self.write.assert_awaited_once()

    async def test_cancellation_at_preflight_handoff_releases_reserved_owner(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def preflight(_):
            entered.set()
            await release.wait()
        self.service.preflight = preflight
        request = asyncio.create_task(self.revisit())
        await entered.wait()
        await self.service._lock.acquire()
        try:
            release.set()
            for _ in range(5):
                await asyncio.sleep(0)
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
        finally:
            self.service._lock.release()
        self.assertEqual(self.registry.status(), [])
        self.assertFalse(self.service.status()['operation_busy'])
        self.write.assert_not_awaited()

    async def test_active_revisit_blocks_search_and_device_mutations(self):
        from core.device_automation import AutomationBusyError
        entered, release = asyncio.Event(), asyncio.Event()
        async def write(*_):
            entered.set()
            await release.wait()
            return {'gps_ack_at': 100., 'position_sequence': 1}
        self.write.side_effect = write
        request = asyncio.create_task(self.revisit())
        await entered.wait()
        with self.assertRaisesRegex(FinderError, 'mushroom_busy'):
            await self.service.start('not-a-plan', 'selected-phone', dry_run=True, confirmed=True)
        with self.assertRaises(AutomationBusyError):
            self.registry.assert_available('selected-phone')
        self.registry.assert_available('another-phone')
        release.set()
        await request
        self.registry.assert_available('selected-phone')

    async def test_uncertain_effect_blocks_fresh_id_start_and_stop_release(self):
        for ack in ({}, {'gps_ack_at': float('nan'), 'position_sequence': 1}, None):
            self.setUp()
            if ack is None:
                self.write.side_effect = RuntimeError('transport')
            else:
                self.write.return_value = ack
            with self.assertRaisesRegex(FinderError, 'revisit_delivery_uncertain'):
                await self.revisit()
            with self.assertRaisesRegex(FinderError, 'mushroom_busy'):
                await self.service.revisit('selected-phone', 'a'*32, confirmed=True,
                    acknowledge_gps_risk=True, request_id='abcdef00-1234-1234-1234-123456789012')
            with self.assertRaisesRegex(FinderError, 'mushroom_busy'):
                await self.service.start('not-a-plan', 'selected-phone', dry_run=True, confirmed=True)
            with self.assertRaisesRegex(FinderError, 'revisit_delivery_uncertain'):
                await self.service.stop()
            self.assertEqual(len(self.registry.status()), 1)
            self.assertTrue(self.service.status()['operation_busy'])
            self.assertEqual(self.service.status()['cleanup_reason'], 'revisit_delivery_uncertain')
            self.write.assert_awaited_once()

    async def test_uuid_case_changes_do_not_dispatch_twice(self):
        request_id = 'abcdef01-abcd-abcd-abcd-abcdef012345'
        args = dict(confirmed=True, acknowledge_gps_risk=True)
        first = await self.service.revisit('selected-phone', 'a'*32,
                                           request_id=request_id.upper(), **args)
        second = await self.service.revisit('selected-phone', 'a'*32,
                                            request_id=request_id, **args)
        self.assertEqual(first, second)
        self.assertEqual(first['request_id'], request_id)
        self.write.assert_awaited_once()
