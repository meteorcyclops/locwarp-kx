"""Real controller record -> durable revisit -> read-only receipt recovery."""
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

import test_mushroom_verified_record_chain as verified_chain
from core.device_automation import DeviceAutomationRegistry
from core.mushroom_revisit_journal import RevisitJournal
from core.mushroom_session import FinderError, MushroomFinderService


class RecordRevisitChainAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_verified_record_owner_and_point_survive_revisit_and_receipt_recovery(self):
        original, store, _, _ = await verified_chain.VerifiedRecordChainTests.run_chain(self, poison=True)
        saved = store.list_records()[0]
        registry = DeviceAutomationRegistry()
        sent = []
        async def writer(udid, point):
            registry.assert_available(udid)  # Only the private owner context permits this.
            sent.append((udid, dict(point)))
            raise RuntimeError('response lost after mocked dispatch')
        write = AsyncMock(side_effect=writer)
        read_ack = Mock(return_value={'gps_ack_at': original.clock(), 'position_sequence': 8})
        service = MushroomFinderService(store=store, registry=registry, preflight=AsyncMock(),
                                        write_point=write, revisit_ack_reader=read_ack)
        with tempfile.TemporaryDirectory() as directory:
            journal = RevisitJournal(directory)
            self.addCleanup(journal.close)
            service.initialize_revisit_journal(journal)
            request_id = 'abcdef01-abcd-abcd-abcd-abcdef012345'
            args = dict(confirmed=True, acknowledge_gps_risk=True, request_id=request_id)
            with self.assertRaisesRegex(FinderError, 'revisit_delivery_uncertain'):
                await service.revisit('explicitly-selected-phone', saved['record_id'], **args)
            self.assertEqual(sent[0][0], 'explicitly-selected-phone')
            self.assertEqual({key: sent[0][1][key] for key in ('lat', 'lng')}, saved['coordinate'])
            receipt = await service.reconcile_revisit('explicitly-selected-phone', request_id)
            self.assertEqual(receipt['source_device_udid'], saved['device_udid'])
            self.assertEqual(receipt['record_id'], saved['record_id'])
            self.assertEqual(receipt['coordinate'], saved['coordinate'])
            self.assertFalse(receipt['target_reverified'])
            self.assertFalse(receipt['mushroom_exact_coordinates_verified'])
            self.assertEqual(journal.records[request_id], receipt)
            self.assertEqual(await service.revisit('explicitly-selected-phone', saved['record_id'], **args), receipt)
            write.assert_awaited_once()
            read_ack.assert_called_once()
            self.assertFalse(registry.status())
            journal.close()  # Windows cannot delete the still-open lock file.
