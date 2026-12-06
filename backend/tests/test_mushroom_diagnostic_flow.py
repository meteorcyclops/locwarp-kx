"""Offline fault injection: no phone, no real GPS and no production store."""
import asyncio
import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE
from core.mushroom_session import MushroomFinderService
from core.mushroom_store import MushroomObservationStore
from tests.test_mushroom_resilient_scan import FakeClock, MemoryStore, RadarObserver, make_service, start_plan


class TraceStore(MemoryStore):
    def __init__(self):
        super().__init__()
        self.events = []

    def log_diagnostic(self, event, *, image_bytes=None):
        self.events.append((deepcopy(event), image_bytes))
        return {'saved': True, 'image_saved': image_bytes is not None, 'error': None}


class DiagnosticFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_deadline_timeout_preserves_last_read_failure_in_trace(self):
        clock, store = FakeClock(), TraceStore()
        service = make_service(clock, RadarObserver(clock), store=store)
        service._dry_run, service._session_id, service._search_mode = False, 'a'*32, 'radar'
        service._scan_deadline = clock.monotonic() + 2
        async def timeout():
            clock.advance(2)
            raise TimeoutError()
        with self.assertRaisesRegex(Exception, '^scan_time_budget_complete$'):
            await service._read_only_retry('radar_observation', timeout, recovery_seconds=45)
        trace = store.events[-1][0]
        self.assertEqual(trace['event'], 'read_failed')
        self.assertEqual(trace['last_recovery_reason'], 'read_operation_timeout')
        self.assertEqual(trace['recovery_stage'], 'radar_observation')
        self.assertEqual(trace['recovery_attempt'], 1)
        self.assertEqual(trace['gps_write_attempts'], 0)

    async def test_checkpoint_failure_keeps_primary_cause_and_no_gps_dispatch(self):
        clock, store = FakeClock(), TraceStore()
        store.save_checkpoint = lambda *_: (_ for _ in ()).throw(OSError('disk full'))
        observer = RadarObserver(clock)
        observer.check = AsyncMock(side_effect=MushroomControllerError('device_connection_changed'))
        service = make_service(clock, observer, store=store)
        await start_plan(service)
        status = service.status()
        self.assertEqual(status['reason'], 'device_connection_changed')
        self.assertEqual(status['checkpoint_error'], 'checkpoint_save_failed')
        self.assertEqual(store.events[-1][0]['event'], 'terminal')
        self.assertEqual(store.events[-1][0]['checkpoint_error'], 'checkpoint_save_failed')
        self.assertEqual(service._test_writes, [])

        service = make_service(clock, RadarObserver(clock), store=store)
        await start_plan(service)
        self.assertEqual(service.status()['reason'], 'checkpoint_save_failed')
        self.assertEqual(service.status()['current_point_phase'], 'awaiting_gps')
        self.assertEqual(service.status()['gps_write_attempts'], 0)
        self.assertEqual(service._test_writes, [])

    async def test_service_real_store_and_failure_image_are_bound_end_to_end(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MushroomObservationStore(directory)
            service = MushroomFinderService(store=store)
            service._session_id, service._dry_run = 'a' * 32, False
            raw = b'exact-captured-bytes'
            digest = hashlib.sha256(raw).hexdigest()
            service._observer = SimpleNamespace(_last_capture_bytes=raw, diagnostics={'capture': {
                'captured_at': 100., 'screenshot_hash': digest, 'source': 'dvt'}})
            service._trace('read_failed', reason='map_frame_not_stable', save_frame=True)
            self.assertIsNone(service._diagnostic_error)
            trace = json.loads((store.root/'diagnostics/events.jsonl').read_text())
            metadata = json.loads((store.root/'diagnostics/latest-failure.json').read_text())
            self.assertEqual(trace['session_id'], service._session_id)
            self.assertEqual(metadata['event'], trace)
            self.assertEqual(metadata['hash'], digest)
            self.assertEqual((store.root/'diagnostics/latest-failure.bin').read_bytes(), raw)

    async def test_radar_read_deadline_does_not_permanently_stop_controller(self):
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace())
        controller._capture = AsyncMock(side_effect=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await controller.inspect_candidates(point={'id':'p'}, epoch=1, gps_ack_at=1., inspect_details=False)
        self.assertFalse(controller._stop_event.is_set())
        self.assertEqual(controller._tap_attempts, 0)

    async def test_hung_read_has_per_attempt_deadline_and_can_recover(self):
        service = MushroomFinderService()
        service._search_mode = 'radar'
        service._scan_deadline = service.monotonic() + 1800
        service._sleep = AsyncMock()
        cancelled, attempts = [], []

        async def operation():
            attempts.append(1)
            if len(attempts) == 1:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.append(True)
            return 'fresh_read'

        with patch('core.mushroom_session.RADAR_READ_ATTEMPT_SECONDS', .02):
            result = await service._read_only_retry('map_check_before_gps', operation, recovery_seconds=45)
        self.assertEqual(result, 'fresh_read')
        self.assertEqual(cancelled, [True])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(service._gps_write_attempts, 0)
        self.assertEqual(service._last_recovery_reason, 'read_operation_timeout')

    async def test_cleanup_failure_does_not_replace_original_controller_failure(self):
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace())
        controller._context = SimpleNamespace(__aexit__=AsyncMock(side_effect=RuntimeError('private data')))
        original = MushroomControllerError('device_connection_changed')
        # Returning from __aexit__ without suppression preserves the original
        # async-with body exception; cleanup-only failures still raise.
        self.assertIsNone(await controller.__aexit__(type(original), original, None))
        self.assertFalse(controller.cleanup_verified)
        self.assertEqual(controller.diagnostics['cleanup_error'], 'controller_cleanup_unverified')
        with self.assertRaisesRegex(MushroomControllerError, 'controller_cleanup_unverified'):
            await controller.__aexit__(None, None, None)

    async def test_trace_links_recovery_gps_observation_and_terminal_without_ocr_or_credentials(self):
        clock, store = FakeClock(), TraceStore()
        observer = RadarObserver(clock, transient_checks=1, advance_per_observation=1800)
        observer._last_capture_bytes = b'captured-pixels'
        observer.diagnostics = {
            'capture': {'source': 'dvt', 'captured_at': clock.time(),
                        'screenshot_hash': hashlib.sha256(observer._last_capture_bytes).hexdigest(),
                        'width': 1179, 'height': 2556, 'token': 'DO_NOT_LOG'},
            'map_stability': {'last_map_gate': {'road_style': 'purple', 'rejection': 'road_network_missing'}},
            'ocr': {'lines': ['DO_NOT_LOG']}, 'transport_payload': 'DO_NOT_LOG',
        }
        service = make_service(clock, observer, store=store)
        await start_plan(service)
        names = [item[0]['event'] for item in store.events]
        for name in ('read_retry', 'read_recovered', 'gps_dispatch', 'gps_ack', 'observation', 'terminal'):
            self.assertIn(name, names)
        sequences = [item[0]['sequence'] for item in store.events]
        self.assertEqual(sequences, sorted(set(sequences)))
        self.assertEqual({item[0]['session_id'] for item in store.events}, {service._session_id})
        retry = next(item for item in store.events if item[0]['event'] == 'read_retry')
        self.assertEqual(retry[1], observer._last_capture_bytes)
        self.assertEqual(retry[0]['map_gate']['rejection'], 'road_network_missing')
        self.assertNotIn('DO_NOT_LOG', json.dumps([event for event, _ in store.events]))
        terminal = store.events[-1][0]
        self.assertEqual(terminal['gps_write_attempts'], 1)
        self.assertEqual(terminal['valid_observations'], 1)
        self.assertIsNotNone(terminal['last_observation_at'])
        self.assertEqual(store.checkpoints[-1]['terminal_diagnostics']['valid_observations'], 1)

    async def test_logging_failure_never_interrupts_scan(self):
        clock, store = FakeClock(), TraceStore()
        store.log_diagnostic = lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError('full disk private path'))
        service = make_service(clock, RadarObserver(clock, advance_per_observation=1800), store=store)
        await start_plan(service)
        self.assertEqual(service.status()['state'], 'completed')
        self.assertEqual(service.status()['diagnostic_error'], 'diagnostic_write_failed')
        self.assertEqual(len(service._test_writes), 1)

    async def test_failed_attempt_is_not_a_valid_observation(self):
        clock = FakeClock()
        class UnknownObserver(RadarObserver):
            async def inspect_candidates(self, **kwargs):
                report = await super().inspect_candidates(**kwargs)
                report['evidence']['radar_observation_verified'] = False
                report['result']['reason'] = 'map_refresh_unverified'
                return report
        service = make_service(clock, UnknownObserver(clock, advance_per_observation=1800))
        await start_plan(service)
        self.assertEqual(service.status()['visited_count'], 1)
        self.assertEqual(service.status()['valid_observation_count'], 0)
        self.assertIsNone(service.status()['last_observation_at'])
