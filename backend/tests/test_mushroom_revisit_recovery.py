"""Durability and reconciliation mocks: no transport or phone operations."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from core.device_automation import DeviceAutomationRegistry
from core.mushroom_revisit_journal import RevisitJournal
from core.mushroom_session import FinderError, MushroomFinderService

RID = 'abcdef01-abcd-abcd-abcd-abcdef012345'
ROW = {'simulated': False, 'evidence_source': 'phone_screenshot', 'coordinate': {'lat': 25., 'lng': 121.}}


class RevisitRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = RevisitJournal(self.temp.name)
        self.addCleanup(self.journal.close)
        self.service = self.make_service()
        self.service.initialize_revisit_journal(self.journal)

    def make_service(self):
        class Store:
            def get(self, _): return deepcopy(ROW)
        return MushroomFinderService(store=Store(), registry=DeviceAutomationRegistry(),
            preflight=AsyncMock(), write_point=AsyncMock(side_effect=RuntimeError('unknown')),
            revisit_ack_reader=lambda _: {'gps_ack_at': 100., 'position_sequence': 1})

    async def revisit(self, service=None):
        return await (service or self.service).revisit('phone', 'a'*32, confirmed=True,
            acknowledge_gps_risk=True, request_id=RID)

    async def unknown(self):
        with self.assertRaisesRegex(FinderError, 'revisit_delivery_uncertain'):
            await self.revisit()

    async def test_reconcile_persists_ack_before_releasing_and_never_writes_again(self):
        await self.unknown()
        result = await self.service.reconcile_revisit('phone', RID)
        self.assertEqual(result['state'], 'acknowledged')
        self.assertEqual(self.journal.records[RID]['state'], 'acknowledged')
        self.assertEqual(self.service.registry.status(), [])
        self.assertEqual(await self.revisit(), result)
        self.service.write_point.assert_awaited_once()

    async def test_bad_evidence_keeps_barrier(self):
        await self.unknown()
        self.service.revisit_ack_reader = lambda _: {}
        with self.assertRaisesRegex(FinderError, 'revisit_ack_evidence_unverified'):
            await self.service.reconcile_revisit('phone', RID)
        self.assertEqual(len(self.service.registry.status()), 1)
        with self.assertRaisesRegex(FinderError, 'revisit_request_conflict'):
            await self.service.reconcile_revisit('different-phone', RID)

    async def test_live_writer_cannot_be_reconciled(self):
        entered, finish = asyncio.Event(), asyncio.Event()
        async def writer(*_):
            entered.set()
            await finish.wait()
            return {'gps_ack_at': 100., 'position_sequence': 1}
        self.service.write_point.side_effect = writer
        request = asyncio.create_task(self.revisit())
        await entered.wait()
        with self.assertRaisesRegex(FinderError, 'revisit_writer_pending'):
            await self.service.reconcile_revisit('phone', RID)
        finish.set()
        await request

    async def test_journal_failure_before_dispatch_never_writes(self):
        with patch.object(self.journal, 'save', side_effect=OSError('disk')):
            with self.assertRaisesRegex(FinderError, 'revisit_journal_unavailable'):
                await self.revisit()
        self.service.write_point.assert_not_awaited()
        self.assertEqual(self.service.registry.status(), [])
        self.assertEqual(self.service.status()['revisit_operation']['reason'], 'revisit_journal_unavailable')

    async def test_recovery_disk_failure_keeps_barrier(self):
        await self.unknown()
        with patch.object(self.journal, 'save', side_effect=OSError('disk')):
            with self.assertRaisesRegex(FinderError, 'revisit_journal_unavailable'):
                await self.service.reconcile_revisit('phone', RID)
        self.assertEqual(len(self.service.registry.status()), 1)
        self.assertEqual(self.service.status()['revisit_operation']['state'], 'uncertain')

    async def test_restart_restores_unknown_and_cannot_reuse_cached_ack_reader(self):
        await self.unknown()
        self.journal.close()
        reopened = RevisitJournal(self.temp.name)
        self.addCleanup(reopened.close)
        restarted = self.make_service()
        restarted.initialize_revisit_journal(reopened)
        self.assertEqual(len(restarted.registry.status()), 1)
        with self.assertRaisesRegex(FinderError, 'revisit_restart_evidence_unavailable'):
            await restarted.reconcile_revisit('phone', RID)
        with self.assertRaisesRegex(FinderError, 'revisit_delivery_uncertain'):
            await self.revisit(restarted)
        with self.assertRaisesRegex(FinderError, 'mushroom_busy'):
            await restarted.start('new', 'phone', confirmed=True, dry_run=True)
        restarted.write_point.assert_not_awaited()

    async def test_restart_ack_receipt_deduplicates(self):
        self.service.write_point.side_effect = None
        self.service.write_point.return_value = {'gps_ack_at': 100., 'position_sequence': 1}
        original = await self.revisit()
        self.journal.close()
        reopened = RevisitJournal(self.temp.name)
        self.addCleanup(reopened.close)
        restarted = self.make_service()
        restarted.initialize_revisit_journal(reopened)
        self.assertEqual(await self.revisit(restarted), original)
        restarted.write_point.assert_not_awaited()

    async def test_failed_restore_does_not_mark_initialization_complete(self):
        await self.unknown()
        restarted = self.make_service()
        restarted.registry.acquire('phone')
        with self.assertRaises(RuntimeError):
            restarted.initialize_revisit_journal(self.journal)
        self.assertIsNone(getattr(restarted, '_revisit_journal', None))
        with self.assertRaises(RuntimeError):
            restarted.initialize_revisit_journal(self.journal)

    async def test_existing_process_lock_blocks_another_owner(self):
        with self.assertRaises(OSError):
            RevisitJournal(self.temp.name)

    async def test_corrupt_terminal_receipt_fails_closed(self):
        self.journal.close()
        Path(self.temp.name, 'revisit-operations.json').write_text(json.dumps({RID: {
            'request_id': RID, 'device_udid': 'phone', 'state': 'acknowledged'}}))
        with self.assertRaises(ValueError):
            RevisitJournal(self.temp.name)

class CachedAckEvidenceTests(unittest.TestCase):
    def setUp(self):
        from api import mushrooms
        from models.schemas import SimulationState
        from types import SimpleNamespace
        self.api = mushrooms
        self.engine = SimpleNamespace(current_position=SimpleNamespace(lat=25., lng=121.),
            _position_sequence=8, _last_position_ack_monotonic=102.,
            _last_position_request_monotonic=101., state=SimulationState.IDLE,
            _active_task=None, location_service=SimpleNamespace(_active=True))
        self.cooldown = SimpleNamespace(enabled=False)
        self.operation = {'request_id': RID, 'device_udid': 'phone', 'coordinate': {'lat': 25., 'lng': 121.}}
        self.evidence = {'engine': self.engine, 'device_udid': 'phone', 'sequence_before': 7,
                         'requested': 100., 'lat': 25., 'lng': 121.,
                         'cooldown_enabled': False, 'cooldown_completed': False, 'cooldown_timer': self.cooldown}
        for mock in (patch.object(mushrooms, '_cached_engine', return_value=self.engine),
                     patch.object(mushrooms, '_state', return_value=SimpleNamespace(cooldown_timer=self.cooldown)),
                     patch.object(mushrooms, '_revisit_dispatch_evidence', {RID: self.evidence}),
                     patch.object(mushrooms.time, 'monotonic', return_value=103.)):
            mock.start()
            self.addCleanup(mock.stop)

    def test_exact_same_process_evidence_can_verify_without_device_call(self):
        self.assertEqual(self.api._revisit_ack(self.operation)['position_sequence'], 8)

    def test_engine_sequence_coordinate_and_timing_must_all_match(self):
        variants = [('engine', object()), ('device_udid', 'other'), ('sequence_before', 8),
                    ('requested', 102.), ('lat', 26.)]
        for key, value in variants:
            with self.subTest(key=key):
                old = self.evidence[key]
                self.evidence[key] = value
                with self.assertRaisesRegex(FinderError, 'revisit_ack_evidence_unverified'):
                    self.api._revisit_ack(self.operation)
                self.evidence[key] = old
        self.engine.current_position.lng = 120.
        with self.assertRaisesRegex(FinderError, 'revisit_ack_evidence_unverified'):
            self.api._revisit_ack(self.operation)

    def test_cooldown_side_effect_failure_cannot_be_bypassed_by_gps_ack(self):
        self.cooldown.enabled = True
        self.evidence['cooldown_enabled'] = True
        with self.assertRaisesRegex(FinderError, 'revisit_ack_evidence_unverified'):
            self.api._revisit_ack(self.operation)
        self.evidence['cooldown_completed'] = True
        self.assertEqual(self.api._revisit_ack(self.operation)['position_sequence'], 8)

    def test_restarted_request_has_no_trusted_dispatch_evidence(self):
        self.api._revisit_dispatch_evidence.clear()
        with self.assertRaisesRegex(FinderError, 'revisit_restart_evidence_unavailable'):
            self.api._revisit_ack(self.operation)
