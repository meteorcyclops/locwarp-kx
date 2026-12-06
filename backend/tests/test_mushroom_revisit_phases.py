"""Crash phase evidence and cooldown boundaries; no device I/O."""
import tempfile
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.device_automation import DeviceAutomationRegistry
from core.mushroom_revisit_journal import RevisitJournal
from core.mushroom_session import FinderError, MushroomFinderService

RID = 'abcdef01-abcd-abcd-abcd-abcdef012345'


def receipt(**changes):
    return dict(request_id=RID, record_id='a'*32, device_udid='phone',
                coordinate={'lat': 25., 'lng': 121.}, state='preparing',
                protocol_version=2, reason='revisit_preparing', **changes)


class RevisitPhaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = RevisitJournal(self.temp.name)
        self.addCleanup(self.journal.close)
        self.writer = AsyncMock(return_value={'gps_ack_at': 10., 'position_sequence': 1})

    def service(self):
        row = {'simulated': False, 'evidence_source': 'phone_screenshot',
               'coordinate': {'lat': 25., 'lng': 121.}}
        return MushroomFinderService(registry=DeviceAutomationRegistry(),
            store=SimpleNamespace(get=lambda _: deepcopy(row)), preflight=AsyncMock(), write_point=self.writer)

    async def test_writer_observes_committed_dispatch_phase(self):
        phases = []
        save = self.journal.save
        def persist(row):
            phases.append(row['state'])
            save(row)
        async def write(*_):
            self.assertEqual(self.journal.records[RID]['state'], 'dispatching')
            self.assertEqual(phases, ['preparing', 'dispatching'])
            return {'gps_ack_at': 10., 'position_sequence': 1}
        service = self.service()
        service.initialize_revisit_journal(self.journal)
        self.writer.side_effect = write
        with patch.object(self.journal, 'save', side_effect=persist):
            await service.revisit('phone', 'a'*32, request_id=RID, confirmed=True, acknowledge_gps_risk=True)
        self.assertEqual(phases, ['preparing', 'dispatching', 'acknowledged'])

    async def test_v2_prepared_crash_is_durably_rejected_without_gps(self):
        self.journal.save(receipt())
        service = self.service()
        service.initialize_revisit_journal(self.journal)
        result = await service.reconcile_revisit('phone', RID)
        self.assertEqual(result['state'], 'rejected')
        self.assertEqual(result['reason'], 'revisit_interrupted_before_dispatch')
        self.assertEqual(self.journal.records[RID]['state'], 'rejected')
        self.assertEqual(service.registry.status(), [])
        self.writer.assert_not_awaited()

    async def test_legacy_preparing_still_blocks_after_restart(self):
        row = receipt()
        del row['protocol_version']
        self.journal.save(row)
        service = self.service()
        service.initialize_revisit_journal(self.journal)
        self.assertEqual(len(service.registry.status()), 1)
        with self.assertRaisesRegex(FinderError, 'revisit_restart_evidence_unavailable'):
            await service.reconcile_revisit('phone', RID)
        self.writer.assert_not_awaited()

    async def test_prepared_rejection_must_commit_before_boot_succeeds(self):
        self.journal.save(receipt())
        service = self.service()
        with patch.object(self.journal, 'save', side_effect=OSError('disk')):
            with self.assertRaises(OSError):
                service.initialize_revisit_journal(self.journal)
        self.assertIsNone(getattr(service, '_revisit_journal', None))
        self.writer.assert_not_awaited()

    async def test_failed_rejection_commit_retries_disk_before_new_gps(self):
        service = self.service()
        service.initialize_revisit_journal(self.journal)
        save = self.journal.save
        def reject_dispatch(row):
            if row['state'] == 'preparing':
                return save(row)
            raise OSError('disk')
        with patch.object(self.journal, 'save', side_effect=reject_dispatch):
            with self.assertRaisesRegex(FinderError, 'revisit_journal_unavailable'):
                await service.revisit('phone', 'a'*32, request_id=RID, confirmed=True, acknowledge_gps_risk=True)
        self.writer.assert_not_awaited()
        with patch.object(self.journal, 'save', side_effect=OSError('still disk')):
            with self.assertRaisesRegex(FinderError, 'revisit_journal_unavailable'):
                await service.revisit('phone', 'a'*32, request_id='bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
                                      confirmed=True, acknowledge_gps_risk=True)
        self.writer.assert_not_awaited()
        rejected = await service.reconcile_revisit('phone', RID)
        self.assertEqual(rejected['state'], 'rejected')
        self.assertEqual(self.journal.records[RID]['state'], 'rejected')
        self.writer.assert_not_awaited()

    async def test_multiple_v2_prepared_intents_do_not_cause_false_unknown_boot_failure(self):
        self.journal.save(receipt())
        another = receipt()
        another['request_id'] = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
        self.journal.save(another)
        service = self.service()
        service.initialize_revisit_journal(self.journal)
        self.assertTrue(all(row['state'] == 'rejected' for row in self.journal.records.values()))
        self.assertEqual(service.registry.status(), [])
        self.writer.assert_not_awaited()


class CooldownEvidenceBoundaryTests(unittest.TestCase):
    def setUp(self):
        from api import mushrooms
        from models.schemas import SimulationState
        self.api = mushrooms
        self.timer = SimpleNamespace(enabled=True)
        self.engine = SimpleNamespace(current_position=SimpleNamespace(lat=25., lng=121.),
            _position_sequence=8, _last_position_ack_monotonic=102.,
            _last_position_request_monotonic=101., state=SimulationState.IDLE,
            _active_task=None, location_service=SimpleNamespace(_active=True))
        self.operation = {'request_id': RID, 'device_udid': 'phone', 'coordinate': {'lat': 25., 'lng': 121.}}
        self.evidence = {'engine': self.engine, 'device_udid': 'phone', 'sequence_before': 7,
            'requested': 100., 'lat': 25., 'lng': 121., 'cooldown_enabled': True,
            'cooldown_completed': False, 'cooldown_timer': self.timer,
            'cooldown_policy': mushrooms._cooldown_policy_signature(), 'cooldown_seconds': 120.}
        for context in (patch.object(mushrooms, '_cached_engine', return_value=self.engine),
                        patch.object(mushrooms, '_state', return_value=SimpleNamespace(cooldown_timer=self.timer)),
                        patch.object(mushrooms, '_revisit_dispatch_evidence', {RID: self.evidence})):
            context.start()
            self.addCleanup(context.stop)

    def test_full_interval_is_measured_from_ack_not_dispatch(self):
        with patch.object(self.api.time, 'monotonic', return_value=221.999):
            with self.assertRaisesRegex(FinderError, 'revisit_cooldown_wait_required'):
                self.api._revisit_ack(self.operation)
        with patch.object(self.api.time, 'monotonic', return_value=222.):
            self.assertEqual(self.api._revisit_ack(self.operation)['position_sequence'], 8)
        self.assertTrue(self.timer.enabled)

    def test_missing_duration_replaced_timer_and_changed_policy_cannot_unlock(self):
        with patch.object(self.api.time, 'monotonic', return_value=10000.):
            for key, value in [('cooldown_seconds', None), ('cooldown_seconds', float('nan')),
                               ('cooldown_timer', object()), ('cooldown_policy', ())]:
                old = self.evidence[key]
                self.evidence[key] = value
                with self.subTest(key=key), self.assertRaisesRegex(FinderError, 'revisit_ack_evidence_unverified'):
                    self.api._revisit_ack(self.operation)
                self.evidence[key] = old

    def test_invalid_original_coordinate_never_becomes_zero_cooldown(self):
        timer = SimpleNamespace(enabled=True, calculate_cooldown=lambda _: 120)
        point = {'lat': 25., 'lng': 121.}
        for old in (None, SimpleNamespace(lat=float('nan'), lng=121.), SimpleNamespace(lat=91., lng=121.)):
            self.assertIsNone(self.api._revisit_cooldown_seconds(timer, old, point))

    def test_enabled_setting_change_cannot_use_elapsed_recovery(self):
        self.timer.enabled = False
        with patch.object(self.api.time, 'monotonic', return_value=10000.):
            with self.assertRaisesRegex(FinderError, 'revisit_ack_evidence_unverified'):
                self.api._revisit_ack(self.operation)
