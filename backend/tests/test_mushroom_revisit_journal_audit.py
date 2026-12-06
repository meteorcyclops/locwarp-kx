"""Independent persistence fault injection; all device calls are mocks."""
import tempfile
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core.device_automation import AutomationBusyError, DeviceAutomationRegistry
from core.mushroom_revisit_journal import RevisitJournal
from core.mushroom_session import FinderError, MushroomFinderService


class RevisitJournalAuditTests(unittest.IsolatedAsyncioTestCase):
    request_id = 'abcdef01-abcd-abcd-abcd-abcdef012345'

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.journal = RevisitJournal(self.directory.name)
        self.addCleanup(self.journal.close)
        self.writer = AsyncMock(return_value={'gps_ack_at': 100., 'position_sequence': 1})
        self.service = self.make_service(self.journal)

    def make_service(self, journal):
        record = {'simulated': False, 'evidence_source': 'phone_screenshot',
                  'coordinate': {'lat': 25., 'lng': 121.}, 'device_udid': 'source-phone'}
        service = MushroomFinderService(registry=DeviceAutomationRegistry(),
            store=SimpleNamespace(get=lambda _: record), preflight=AsyncMock(),
            write_point=self.writer,
            revisit_ack_reader=Mock(return_value={'gps_ack_at': 100., 'position_sequence': 1}))
        service.initialize_revisit_journal(journal)
        return service

    async def revisit(self):
        return await self.service.revisit('selected-phone', 'a' * 32,
            confirmed=True, acknowledge_gps_risk=True, request_id=self.request_id)

    async def test_intent_replace_failure_never_dispatches_gps(self):
        with patch('core.mushroom_revisit_journal.os.replace', side_effect=OSError('disk fault')):
            with self.assertRaisesRegex(FinderError, 'revisit_journal_unavailable'):
                await self.revisit()
        self.writer.assert_not_awaited()
        self.assertFalse(self.journal.path.exists())
        self.assertFalse(self.service.registry.status())

    async def test_ack_persistence_failure_restores_other_writer_fence(self):
        original = self.journal.save
        def persist_only_intent(receipt):
            if receipt['state'] not in {'preparing', 'dispatching'}:
                raise OSError('disk unavailable after dispatch')
            original(receipt)
        with patch.object(self.journal, 'save', side_effect=persist_only_intent):
            with self.assertRaisesRegex(FinderError, 'revisit_delivery_uncertain'):
                await self.revisit()
        self.writer.assert_awaited_once()
        self.journal.close()
        restored = RevisitJournal(self.directory.name)
        self.addCleanup(restored.close)
        service = self.make_service(restored)
        with self.assertRaises(AutomationBusyError):
            with service.registry.mutation_context('selected-phone'):
                self.fail('another writer entered restored device fence')
        with self.assertRaises(AutomationBusyError):
            service.registry.acquire('selected-phone')
        with self.assertRaisesRegex(FinderError, 'revisit_restart_evidence_unavailable'):
            await service.reconcile_revisit('selected-phone', self.request_id)
        service.revisit_ack_reader.assert_not_called()
        self.writer.assert_awaited_once()

    async def test_recovery_commit_failure_cannot_release_owner(self):
        self.writer.side_effect = RuntimeError('ack lost')
        with self.assertRaisesRegex(FinderError, 'revisit_delivery_uncertain'):
            await self.revisit()
        lease = self.service._lease
        with patch.object(self.journal, 'save', side_effect=OSError('disk fault')):
            with self.assertRaisesRegex(FinderError, 'revisit_journal_unavailable'):
                await self.service.reconcile_revisit('selected-phone', self.request_id)
        self.assertEqual(self.service._lease, lease)
        self.assertTrue(self.service.status()['operation_busy'])
        self.assertEqual(self.service.status()['revisit_operation']['state'], 'uncertain')
        with self.assertRaises(AutomationBusyError):
            self.service.registry.assert_available('selected-phone')
        self.writer.assert_awaited_once()

    async def interrupted_dispatch_commit(self, *, replace_completed):
        original_replace = os.replace
        replacements = 0
        def disk_failure(source, destination):
            nonlocal replacements
            replacements += 1
            if replacements == 1:
                return original_replace(source, destination)
            if replacements == 2 and replace_completed:
                original_replace(source, destination)
            raise OSError('dispatch commit interrupted')
        with patch('core.mushroom_revisit_journal.os.replace', side_effect=disk_failure):
            with self.assertRaisesRegex(FinderError, 'revisit_journal_unavailable'):
                await self.revisit()
        self.writer.assert_not_awaited()
        self.assertEqual(self.service.status()['revisit_operation']['state'], 'rejected')
        self.journal.close()
        restored = RevisitJournal(self.directory.name)
        self.addCleanup(restored.close)
        return self.make_service(restored), restored

    async def test_failed_dispatch_replace_keeps_prepared_intent_provably_inert(self):
        service, journal = await self.interrupted_dispatch_commit(replace_completed=False)
        self.assertEqual(journal.records[self.request_id]['state'], 'rejected')
        self.assertFalse(service.registry.status())
        self.assertFalse(service.status()['operation_busy'])
        self.writer.assert_not_awaited()

    async def test_post_replace_commit_failure_stays_uncertain_on_restart(self):
        service, journal = await self.interrupted_dispatch_commit(replace_completed=True)
        self.assertEqual(journal.records[self.request_id]['state'], 'dispatching')
        self.assertEqual(service.status()['revisit_operation']['state'], 'uncertain')
        with self.assertRaises(AutomationBusyError):
            service.registry.assert_available('selected-phone')
        with self.assertRaisesRegex(FinderError, 'revisit_restart_evidence_unavailable'):
            await service.reconcile_revisit('selected-phone', self.request_id)
        self.writer.assert_not_awaited()
