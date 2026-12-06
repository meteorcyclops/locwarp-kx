"""Offline regression checks at the live worker/watcher protocol boundary."""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from core.petal_catalog import default_queue
from core.petal_policy import SwitchProposal
from core.petal_watch import COUNT_TTL_SECONDS, FLOWERS, PetalWatch, WatchFault
from petal_watch_worker import worker_event
from test_petal_watch import FakeClock, MockPhone, frame


class InventoryProtocolTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(100000)
        self.events = []
        self.watch = PetalWatch(MockPhone([], self.clock), Path('unused'), self.events.append,
                               asyncio.Event(), clock=self.clock.time,
                               monotonic=self.clock.monotonic, sleep=self.clock.sleep,
                               controls={'queue': default_queue()})

    def test_stale_future_unconfirmed_stock_cannot_seed_skip_decisions(self):
        entries = []
        for name, stamp, verified in zip(FLOWERS, (99990, 100001, 1, 99990), (True, True, True, False)):
            entries.append(dict(id=name, count=0, observed_at=stamp, count_verified=verified, current=True))
        self.watch._seed_stock({'entries': entries})
        self.assertEqual(set(self.watch.known_stock), {FLOWERS[0]})
        self.clock.advance(COUNT_TTL_SECONDS + 1)
        self.assertFalse(self.watch._stock_fresh(self.watch.known_stock[FLOWERS[0]]))

    def test_inventory_preserves_per_card_age_and_never_carries_geometry(self):
        self.watch._merge_stock({FLOWERS[0]: dict(count=40, count_confirmed=True,
                                                observed_at=99990, tap=[.2, .7], bbox=[1, 2, 3, 4])})
        self.watch._emit_inventory()
        event = self.events[-1]
        self.assertEqual(event['type'], 'inventory')
        self.assertEqual(event['cards'][FLOWERS[0]], dict(count=40, count_confirmed=True, observed_at=99990))
        self.watch._merge_stock({FLOWERS[0]: dict(count=0, count_confirmed=True, observed_at=99900)})
        self.assertEqual(self.watch.known_stock[FLOWERS[0]]['count'], 40)
        state = {'last': 'watching'}
        self.assertIs(worker_event(event, state), event)
        self.assertEqual(state, {'last': 'watching'})

    def test_worker_terminal_mapping_is_shared_with_simulator(self):
        state = {'last': 'watching'}
        result = worker_event({'type': 'status', 'state': 'needs_attention',
                               'reason': 'scroll_delivery_unverified'}, state)
        self.assertEqual(result['type'], 'final')
        self.assertEqual(state['last'], 'needs_attention')


class VerificationDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_ack_without_switch_proof_times_out_and_never_retaps(self):
        clock = FakeClock()
        def fresh(_, sample):
            sample['observed_at'] = clock.time()
        phone = MockPhone([frame()], clock, on_observe=fresh)
        watch = PetalWatch(phone, Path('unused'), lambda _: None, asyncio.Event(),
                           clock=clock.time, monotonic=clock.monotonic, sleep=clock.sleep)
        proposal = SwitchProposal(FLOWERS[0], FLOWERS[1], 'low_petals')
        watch.policy.pending = proposal
        with self.assertRaisesRegex(WatchFault, 'switch_unconfirmed'):
            await watch.switch(proposal, frame())
        self.assertEqual(phone.tap_count, 1)
        self.assertFalse(watch.policy.enabled)
        self.assertTrue(watch.action_uncertain)
        self.assertLess(clock.time(), 1200)


class ServiceInventoryIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """Exercise serialized production messages and actual isolated persistence."""

    def setUp(self):
        import tempfile
        from core.petal_catalog import empty_catalog
        from core.petal_service import PetalService
        from core.petal_service import close_petal_file_logging
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(close_petal_file_logging)
        self.clock = FakeClock(100000)
        self.path = Path(self.temp.name) / 'preferences.json'
        self.service = PetalService(clock=self.clock.time, monotonic=self.clock.monotonic,
            availability_checker=lambda: (False, 'unavailable'),
            preferences_path=self.path, log_dir=self.temp.name)
        self.service._catalog = empty_catalog()
        self.service._catalog['entries'] = [dict(id=FLOWERS[0], name=FLOWERS[0],
            count=100, confidence=1, identity_verified=True, count_verified=True,
            current=True, observed_at=99990)]
        self.process = object()
        self.service._process = self.process
        self.service._session_id = 'test-session'

    def send(self, payload, session='test-session'):
        import json
        return self.service._handle_worker_line(session, self.process,
            json.dumps(payload).encode())

    def inventory(self, count, stamp=None):
        return dict(type='inventory', observed_at=self.clock.time(), cards={FLOWERS[0]:
            dict(count=count, count_confirmed=True,
                 observed_at=self.clock.time() if stamp is None else stamp)})

    def saved_count(self):
        import json
        return json.loads(self.path.read_text())['catalog']['entries'][0]['count']

    async def test_inventory_throttle_final_flush_and_old_session_rejection(self):
        self.send(self.inventory(80))
        self.assertEqual(self.saved_count(), 80)
        self.clock.advance(1)
        self.send(self.inventory(79))
        self.assertEqual(self.saved_count(), 80)
        self.assertEqual(self.service._catalog['entries'][0]['count'], 79)
        self.send(self.inventory(0, 99995))  # envelope is fresh, card is older
        self.send(self.inventory(0), session='previous-session')
        self.assertEqual(self.service._catalog['entries'][0]['count'], 79)
        self.clock.advance(59)
        self.send(self.inventory(78))
        self.assertEqual(self.saved_count(), 78)
        self.clock.advance(1)
        self.send(self.inventory(77))
        self.assertEqual(self.saved_count(), 78)
        self.send(dict(type='final', state='off', reason='stopped', enabled=False))
        self.assertEqual(self.saved_count(), 77)

    async def test_stop_without_worker_flushes_pending_inventory(self):
        self.send(self.inventory(80))
        self.clock.advance(1)
        self.send(self.inventory(79))
        self.service._process = None
        await self.service.stop()
        self.assertEqual(self.saved_count(), 79)

    async def test_queue_progress_crosses_service_whitelist_without_raw_fields(self):
        progress = dict(current=FLOWERS[0], next=FLOWERS[1], position=1, total=1,
            locate=dict(target=FLOWERS[1], elapsed=35, budget=120, raw_ocr='discard'),
            entries=[dict(flower_id=FLOWERS[0], state='current', last_count=8,
                          observed_at=99999, tap=[.2,.7])], finished=False,
            screenshot='discard')
        self.send(dict(type='status', state='waiting', reason='source_low', enabled=True,
                       observed_at=self.clock.time(), diagnostics=dict(queue_progress=progress)))
        status = await self.service.status()
        self.assertEqual(status['reason'], 'source_low')
        safe = status['diagnostics']['queue_progress']
        self.assertEqual(safe['locate'], dict(target=FLOWERS[1], elapsed=35, budget=120))
        self.assertEqual(safe['entries'][0]['last_count'], 8)
        self.assertNotIn('tap', safe['entries'][0])
        self.assertNotIn('screenshot', safe)


class ScanTerminalIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_uncertain_scan_is_terminal_even_in_scan_only_mode(self):
        from unittest.mock import patch, AsyncMock
        for scan_only in (False, True):
            with self.subTest(scan_only=scan_only):
                clock = FakeClock()
                phone = MockPhone([], clock)
                watch = PetalWatch(phone, Path('unused'), lambda _: None, asyncio.Event(),
                    clock=clock.time, monotonic=clock.monotonic, sleep=clock.sleep,
                    controls=dict(queue=default_queue(), scan_id='test-scan', scan_only=scan_only))
                result = dict(entries=[], reason='scroll_delivery_unverified', state='partial')
                with patch('core.petal_catalog_runtime.CatalogRuntime.scan',
                           new=AsyncMock(return_value=result)):
                    with self.assertRaisesRegex(WatchFault, 'scroll_delivery_unverified'):
                        await watch.handle_controls()
                self.assertTrue(watch.action_uncertain)
                self.assertFalse(watch.policy.enabled)
                self.assertEqual(phone.tap_count, 0)


class InvalidProgressTests(unittest.TestCase):
    def test_missing_or_inconsistent_progress_is_unknown(self):
        from core.petal_service import _sanitize_queue_progress
        self.assertIsNone(_sanitize_queue_progress({}))
        base = dict(current=None, next=None, position=None, total=1,
                    locate=None, entries=[], finished=False)
        self.assertIsNone(_sanitize_queue_progress(base))
        base['entries'] = [dict(flower_id=FLOWERS[0], state='invented')]
        self.assertIsNone(_sanitize_queue_progress(base))
        base['entries'][0]['state'] = 'unknown'
        self.assertIsNotNone(_sanitize_queue_progress(base))


class LocateBudgetIntegrationTests(unittest.TestCase):
    def test_unknown_distance_matches_watcher_maximum_budget(self):
        from core.petal_catalog_runtime import CatalogRuntime, LOCATE_MAX_SECONDS
        runtime = CatalogRuntime(None, Path('unused'), lambda _: None, asyncio.Event())
        source, target = FLOWERS[:2]
        for entries in ([], [dict(id=source, location=dict(view_rank=0))],
                        [dict(id=target, location=dict(view_rank=1))]):
            runtime.index = dict(entries=entries)
            self.assertEqual(runtime._locate_budget(target, source, None), LOCATE_MAX_SECONDS)
        runtime.index = dict(entries=[dict(id=source, location=dict(view_rank=2)),
                                      dict(id=target, location=dict(view_rank=5))])
        self.assertEqual(runtime._locate_budget(target, source, None), 42)
        self.assertEqual(runtime._locate_budget(target, source, 0), 30)


class LocateFreshProofTests(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_reread_rechecks_minimum_stock_and_explicit_action_safety(self):
        import copy
        from unittest.mock import AsyncMock, patch
        from core.petal_catalog_runtime import LocateResult
        from test_petal_queue_loop import catalog_frame
        rare = '白色洋桔梗'
        for stock, safe in ((8, True), (20, None), (20, False)):
            with self.subTest(stock=stock, safe=safe):
                clock = FakeClock()
                q = default_queue()
                q['entries'] = [dict(flower_id=FLOWERS[0], reserve=0), dict(flower_id=rare, reserve=2)]
                watch = PetalWatch(MockPhone([], clock), Path('unused'), lambda _: None,
                    asyncio.Event(), clock=clock.time, monotonic=clock.monotonic,
                    sleep=clock.sleep, controls={'queue': q})
                watch.apply_queue(FLOWERS[0])
                first = catalog_frame(counts={name: 20 for name in FLOWERS},
                    extra={rare: dict(count=20, confidence=1, tap=[.5,.95])})
                first['catalog']['cards'][rare]['action_safe'] = False
                fresh = copy.deepcopy(first)
                fresh['catalog']['cards'][rare].update(count=stock, tap=[.5,.7], action_safe=safe)
                watch.observe = AsyncMock(return_value=fresh)
                result = LocateResult('found', first, {}, 1, 1, 'down')
                with patch('core.petal_catalog_runtime.CatalogRuntime.locate',
                           new=AsyncMock(return_value=result)):
                    self.assertIsNone(await watch.prepare_catalog_target(first))
                self.assertNotIn('catalog_target_verified', fresh)
                if stock == 8:
                    self.assertEqual(watch.queue_wait_reason, 'target_unavailable')

    async def test_runtime_inventory_keeps_old_card_timestamp(self):
        from core.petal_catalog_runtime import CatalogRuntime
        clock = FakeClock(200)
        messages = []
        runtime = CatalogRuntime(None, Path('unused'), messages.append, asyncio.Event(),
                                 clock=clock.time, monotonic=clock.monotonic)
        runtime._locate_observed = {FLOWERS[0]: dict(count=80, count_confirmed=True, observed_at=100)}
        fresh = dict(observed_at=200, catalog=dict(cards={FLOWERS[1]:
            dict(count=70, count_confirmed=True, confidence=1)}))
        await runtime._emit_inventory(fresh, clock.monotonic())
        self.assertEqual(messages[-1]['cards'][FLOWERS[0]]['observed_at'], 100)
        self.assertEqual(messages[-1]['cards'][FLOWERS[1]]['observed_at'], 200)
