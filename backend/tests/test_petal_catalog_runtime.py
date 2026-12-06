import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

BACKEND = Path(__file__).parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from core import petal_catalog_runtime as runtime_module
from core.petal_catalog_runtime import CatalogRuntime, LocateResult
from core.petal_catalog import CatalogAccumulator
from core.petal_watch import WatchFault


HEADER = [100.0] * 48
REGION = [0.1, 0.2, 0.9, 0.8]


class FakeClock:
    def __init__(self):
        self.wall = 0.0
        self.mono = 0.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono


class FakePhone:
    def __init__(self, frames, *, scroll_acks=None):
        self.frames = list(frames)
        self.scroll_acks = list(scroll_acks or [])
        self.observed_paths = []
        self.scrolls = []

    async def observe_catalog(self, path):
        self.observed_paths.append(path)
        if not self.frames:
            raise AssertionError("unexpected catalog observation")
        frame = self.frames.pop(0)
        if hasattr(self, "clock"):
            self.clock.wall = frame["observed_at"]
        return frame

    async def scroll_catalog(self, frame, *, direction):
        self.scrolls.append(direction)
        if self.scroll_acks:
            return self.scroll_acks.pop(0)
        # The real controller returns its successful delivery timestamp.
        return 1000.0


def make_frame(stamp, names, *, selected=None, counts=None,
               count_confirmed=True, header=None, scroll_safe=True,
               planting=True, header_remaining=100, header_conflict=False,
               confidence=0.98):
    counts = counts or {}
    cards = {}
    for index, name in enumerate(names):
        y = 0.35 + index * 0.2
        cards[name] = {
            "count": counts.get(name, header_remaining if name == selected else 100 + index),
            "confidence": confidence,
            "count_confirmed": count_confirmed,
            "tap": [0.25 + index * 0.1, y],
            "action_safe": .50 <= y <= .89,
            "bbox": [0.2, 0.3, 0.1, 0.1],
        }
    return {
        "observed_at": float(stamp),
        "ocr": {"width": 1179, "height": 2556},
            "menu": {"planting": planting, "header_remaining": header_remaining,
                 "selected": selected, "header_conflict": header_conflict},
        "catalog": {
            "valid": True,
            "cards": cards,
            "selected": selected,
            "header_signature": list(HEADER if header is None else header),
            "scroll_safe": scroll_safe,
            "scroll_region": list(REGION),
        },
    }


WHITE = "白色花瓣"
YELLOW = "黃色花瓣"


class CatalogRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_observe_recovers_transient_foreground_without_any_scroll(self):
        phone = FakePhone([make_frame(1, [WHITE], selected=WHITE)])
        runtime, _, _ = self._runtime(phone, FakeClock())
        observe = phone.observe_catalog
        phone.observe_catalog = AsyncMock(side_effect=[RuntimeError('active_app_mismatch'),
                                                        await observe(Path('test'))])
        with patch.object(runtime_module, 'SCREEN_RECHECK_SECONDS', 0):
            frame = await runtime._observe(0, HEADER, WHITE)
        self.assertEqual(frame['observed_at'], 1)
        self.assertFalse(runtime._screen_rechecking)
        self.assertEqual(phone.scrolls, [])

    async def test_persistent_locked_screen_is_bounded_without_scroll(self):
        phone = FakePhone([])
        phone.observe_catalog = AsyncMock(side_effect=RuntimeError('device_locked_or_unknown'))
        runtime, _, _ = self._runtime(phone, FakeClock())
        with patch.object(runtime_module, 'SCREEN_RECHECK_SECONDS', 0):
            result = await runtime.scan('locked-screen')
        self.assertEqual(result['reason'], 'screen_unverified')
        self.assertEqual(phone.observe_catalog.await_count, runtime_module.SCREEN_RECHECK_ATTEMPTS)
        self.assertEqual(phone.scrolls, [])

    async def test_notification_lasting_more_than_three_checks_recovers_without_touch(self):
        phone = FakePhone([])
        phone.observe_catalog = AsyncMock(side_effect=[RuntimeError('active_app_mismatch')]*7 +
            [make_frame(0, [WHITE], selected=WHITE)])
        runtime, _, _ = self._runtime(phone, FakeClock())
        with patch.object(runtime_module, 'SCREEN_RECHECK_SECONDS', 0):
            frame = await runtime._observe(0, HEADER, WHITE)
        self.assertEqual(phone.observe_catalog.await_count, 8)
        self.assertEqual(frame['observed_at'], 0)
        self.assertEqual(phone.scrolls, [])
        self.assertFalse(runtime._screen_rechecking)

    async def test_screen_recovery_has_elapsed_deadline_not_only_retry_count(self):
        clock = FakeClock()
        phone = FakePhone([])
        async def blocked(_path):
            clock.mono += 5
            raise RuntimeError('active_app_mismatch')
        phone.observe_catalog = AsyncMock(side_effect=blocked)
        runtime, _, _ = self._runtime(phone, clock)
        with patch.object(runtime_module, 'SCREEN_RECHECK_SECONDS', 0):
            with self.assertRaisesRegex(Exception, 'screen_unverified'):
                await runtime._observe(0, HEADER, WHITE)
        self.assertEqual(phone.observe_catalog.await_count, 4)
        self.assertEqual(phone.scrolls, [])

    async def test_scroll_and_nested_read_share_foreground_recovery_deadline(self):
        class NotDispatched(RuntimeError):
            code = 'active_app_mismatch'
            petal_scroll_not_dispatched = True
        clock = FakeClock()
        phone = FakePhone([])
        phone.scroll_catalog = AsyncMock(side_effect=NotDispatched())
        async def blocked(_path):
            clock.mono += 8
            raise RuntimeError('active_app_mismatch')
        phone.observe_catalog = AsyncMock(side_effect=blocked)
        runtime, _, _ = self._runtime(phone, clock)
        with patch.object(runtime_module, 'SCREEN_RECHECK_SECONDS', 0):
            with self.assertRaisesRegex(Exception, 'screen_unverified'):
                await runtime._scroll(make_frame(0, [WHITE], selected=WHITE), 'down', 0, HEADER, WHITE)
        self.assertEqual(phone.scroll_catalog.await_count, 1)
        self.assertEqual(phone.observe_catalog.await_count, 2)

    async def test_scroll_preflight_recovery_uses_new_frame_never_old_geometry(self):
        class NotDispatched(RuntimeError):
            code = 'active_app_mismatch'
            petal_scroll_not_dispatched = True
        first = make_frame(0, [WHITE], selected=WHITE)
        fresh = make_frame(1, [WHITE], selected=WHITE)
        after = make_frame(2, [WHITE], selected=WHITE)
        phone = FakePhone([fresh, after])
        phone.scroll_catalog = AsyncMock(side_effect=[NotDispatched(), 1000.0])
        runtime, _, _ = self._runtime(phone, FakeClock())
        with patch.object(runtime_module, 'SCREEN_RECHECK_SECONDS', 0), patch.object(runtime_module, 'SCROLL_SETTLE_SECONDS', 0):
            result = await runtime._scroll(first, 'down', 0, HEADER, WHITE)
        calls = phone.scroll_catalog.await_args_list
        self.assertEqual([call.args[0]['observed_at'] for call in calls], [0, 1])
        self.assertEqual(result['observed_at'], 2)

    async def test_unknown_scroll_delivery_never_retried(self):
        phone = FakePhone([])
        phone.scroll_catalog = AsyncMock(side_effect=RuntimeError('active_app_mismatch'))
        runtime, _, _ = self._runtime(phone, FakeClock())
        with self.assertRaises(RuntimeError):
            await runtime._scroll(make_frame(0, [WHITE], selected=WHITE), 'down', 0, HEADER, WHITE)
        self.assertEqual(phone.scroll_catalog.await_count, 1)
        self.assertEqual(phone.observed_paths, [])

    async def test_post_scroll_observation_does_not_renew_recovery_deadline(self):
        class NotDispatched(RuntimeError):
            code = 'active_app_mismatch'
            petal_scroll_not_dispatched = True
        clock = FakeClock()
        phone = FakePhone([])
        phone.scroll_catalog = AsyncMock(side_effect=[NotDispatched(),1000.0])
        async def observe(_path):
            if clock.mono == 0:
                clock.mono = 14
                return make_frame(0,[WHITE],selected=WHITE)
            clock.mono = 16
            raise RuntimeError('active_app_mismatch')
        phone.observe_catalog = AsyncMock(side_effect=observe)
        runtime, _, _ = self._runtime(phone,clock)
        with patch.object(runtime_module,'SCREEN_RECHECK_SECONDS',0), patch.object(runtime_module,'SCROLL_SETTLE_SECONDS',0):
            with self.assertRaisesRegex(Exception,'screen_unverified'):
                await runtime._scroll(make_frame(0,[WHITE],selected=WHITE),'down',0,HEADER,WHITE)
        self.assertEqual(phone.scroll_catalog.await_count,2)  # one rejection, one ACK; no replay
        self.assertEqual(phone.observe_catalog.await_count,2)

    async def test_stop_during_screen_retry_prevents_next_read_and_scroll(self):
        phone = FakePhone([])
        phone.observe_catalog = AsyncMock(side_effect=RuntimeError('active_app_mismatch'))
        runtime, _, stop = self._runtime(phone,FakeClock())
        async def stop_while_waiting(_seconds):
            stop.set()
        with patch.object(runtime_module.asyncio,'sleep',side_effect=stop_while_waiting):
            with self.assertRaises(asyncio.CancelledError):
                await runtime._observe(0,HEADER,WHITE)
        self.assertEqual(phone.observe_catalog.await_count,1)
        self.assertEqual(phone.scrolls,[])

    async def _assert_multi_page_complete(self, initial_position=0):
        rows=[[WHITE,YELLOW,'紅色花瓣'],['藍色花瓣','白色洋桔梗','黃色洋桔梗'],
              ['紅色洋桔梗','藍色洋桔梗','白色雞冠花'],['黃色雞冠花','紅色雞冠花','藍色雞冠花']]
        clock=FakeClock()
        class ScrollingPhone(FakePhone):
            def __init__(self):
                super().__init__([]);self.position=initial_position;self.stamp=0
            async def observe_catalog(self,path):
                self.stamp+=1;clock.wall=self.stamp
                selected=WHITE if self.position==0 else None
                f=make_frame(self.stamp,[],selected=selected)
                cards={};slots=[]
                for local,row in enumerate(rows[self.position:self.position+2]):
                    y=.55+.237*local
                    for column,name in enumerate(row):
                        cards[name]=dict(count=100,confidence=1,count_confirmed=True,action_safe=True,
                                         tap=[(.2,.5,.8)[column],y],bbox=[.1,y-.15,.9,y+.02])
                        slots.append(dict(row_y=y,column=column,name=name,state='read'))
                f['catalog'].update(cards=cards,slots=slots,
                    scrollbar=dict(valid=True,at_top=self.position==0,at_bottom=self.position==2))
                return f
            async def scroll_catalog(self,frame,*,direction):
                self.scrolls.append(direction)
                self.position=max(0,min(2,self.position+(1 if direction=='down' else -1)))
                return 1000.0
        phone=ScrollingPhone();runtime,_,_=self._runtime(phone,clock)
        with patch.object(runtime_module,'SCROLL_SETTLE_SECONDS',0):
            result=await runtime.scan('cafe123')
        self.assertEqual(result['state'],'complete',result['reason'])
        self.assertEqual(result['coverage']['recognized_slots'],12)
        self.assertEqual(phone.position,0)
        self.assertEqual(phone.scrolls[-2:],['up','up'])
        entries={entry['id']:entry for entry in result['entries']}
        for rank,row in enumerate(rows):
            for column,name in enumerate(row):
                self.assertEqual(entries[name]['location']['view_rank'],rank)
                self.assertEqual(entries[name]['location']['column'],column)
                self.assertNotIn('tap',entries[name]['location'])

    async def test_multi_page_overlap_index_and_reverse_restore_complete(self):
        await self._assert_multi_page_complete()

    async def test_restart_from_middle_with_source_offscreen_completes(self):
        await self._assert_multi_page_complete(initial_position=2)

    async def test_offscreen_source_does_not_allow_header_change(self):
        phone = FakePhone([make_frame(1, [YELLOW]),
                           make_frame(2, [WHITE], selected=WHITE, header=[240]*48)])
        runtime, _, _ = self._runtime(phone, FakeClock())
        result = await runtime.scan('unknown-source-header')
        self.assertEqual(result['reason'], 'header_mismatch')
        self.assertEqual(phone.scrolls, ['up'])

    async def test_newly_visible_source_is_bound_during_page_retry(self):
        frames = [make_frame(i, [WHITE,YELLOW]) for i in range(1,4)]
        frames += [make_frame(4, [WHITE], selected=WHITE),
                   make_frame(5, [WHITE,YELLOW], selected=YELLOW)]
        phone = FakePhone(frames)
        runtime, _, _ = self._runtime(phone, FakeClock())
        with patch.object(runtime_module, 'SCROLL_SETTLE_SECONDS', 0), \
                patch.object(runtime_module, 'PAGE_RETRY_SECONDS', 0):
            result = await runtime.scan('source-changed-during-retry')
        self.assertEqual(result['state'], 'partial')
        self.assertEqual(result['reason'], 'selected_mismatch')
        self.assertEqual(phone.scrolls, ['up','up'])

    async def test_offscreen_low_stock_does_not_scroll_to_find_source(self):
        phone = FakePhone([make_frame(1, [YELLOW], header_remaining=20)])
        runtime, _, _ = self._runtime(phone, FakeClock())
        result = await runtime.scan('unknown-source-low')
        self.assertEqual(result['state'], 'partial')
        self.assertEqual(result['reason'], 'scan_low_stock')
        self.assertEqual(phone.scrolls, [])

    async def test_unexpected_scan_failure_logs_class_not_private_error_text(self):
        phone=FakePhone([])
        async def broken(_):
            raise ValueError('private-endpoint-and-device-data')
        phone.observe_catalog=broken
        runtime, _, _=self._runtime(phone, FakeClock())
        with self.assertLogs('core.petal_catalog_runtime',level='ERROR') as logs:
            result=await runtime.scan('error-diagnostics')
        self.assertEqual(result['reason'],'scan_failed')
        self.assertIn('ValueError',logs.output[0])
        self.assertNotIn('private-endpoint',logs.output[0])

    async def test_never_visible_selected_source_cannot_claim_complete(self):
        frames = [make_frame(i, [WHITE, YELLOW]) for i in range(1, 11)]
        for frame in frames:
            frame['catalog']['scrollbar'] = dict(valid=True, at_top=True, at_bottom=True)
            frame['catalog']['slots'] = [
                dict(row_y=.6,column=0,name=WHITE,state='read'),
                dict(row_y=.6,column=1,name=YELLOW,state='read'),
                dict(row_y=.6,column=2,name=None,state='empty')]
        runtime, _, _ = self._runtime(FakePhone(frames), FakeClock())
        with patch.object(runtime_module, 'SCROLL_SETTLE_SECONDS', 0):
            result = await runtime.scan('never-visible')
        self.assertEqual(result['state'], 'partial')
        self.assertEqual(result['reason'], 'selected_unknown')

    async def test_public_locate_after_scan_uses_full_action_observer(self):
        phone=FakePhone([make_frame(1,[WHITE,YELLOW],selected=WHITE)])
        async def forbidden(_):raise AssertionError('inventory-only action proof')
        phone.observe_catalog_inventory=forbidden
        runtime,_,_=self._runtime(phone,FakeClock());runtime._inventory_only=True
        result=await runtime.locate(YELLOW,WHITE,HEADER)
        self.assertIsNotNone(result)
        self.assertFalse(runtime._inventory_only)

    async def test_complete_requires_physical_slot_and_boundary_proof(self):
        frames=[make_frame(i,[WHITE,YELLOW],selected=WHITE) for i in range(1,11)]
        for frame in frames:
            frame['catalog']['scrollbar']={'valid':True,'at_top':True,'at_bottom':True}
            frame['catalog']['slots']=[
                {'row_y':.6,'column':0,'name':WHITE,'state':'read'},
                {'row_y':.6,'column':1,'name':YELLOW,'state':'read'},
                {'row_y':.6,'column':2,'name':None,'state':'empty'}]
        runtime,_,_=self._runtime(FakePhone(frames),FakeClock())
        with patch.object(runtime_module,'SCROLL_SETTLE_SECONDS',0):
            result=await runtime.scan('ab123')
        self.assertEqual(result['state'],'complete')
        self.assertTrue(result['coverage']['complete'])
        self.assertEqual(result['coverage']['recognized_slots'],2)
        self.assertEqual(result['coverage']['empty_slots'],1)
        self.assertEqual(result['entries'][0]['location']['row'],0)

    async def test_middle_noop_scroll_ack_is_not_boundary_proof(self):
        frames=[make_frame(i,[WHITE,YELLOW],selected=WHITE) for i in range(1,5)]
        for f in frames:f['catalog']['scrollbar']={'valid':True,'at_top':False,'at_bottom':False}
        runtime,_,_=self._runtime(FakePhone(frames),FakeClock())
        with patch.object(runtime_module,'SCROLL_SETTLE_SECONDS',0):
            result=await runtime.scan('ab123')
        self.assertEqual(result['state'],'partial')
        self.assertEqual(result['reason'],'scroll_not_moving')
        self.assertFalse(result['coverage']['top_confirmed'])

    async def test_top_proof_uses_settled_scrollbar_after_transient_fade(self):
        frames=[make_frame(i,[WHITE,YELLOW],selected=WHITE) for i in range(1,11)]
        for i,frame in enumerate(frames):
            frame['catalog']['scrollbar']=(dict(valid=False,at_top=None,at_bottom=None)
                if i < 3 else dict(valid=True,at_top=True,at_bottom=True))
            frame['catalog']['slots']=[
                dict(row_y=.6,column=0,name=WHITE,state='read'),
                dict(row_y=.6,column=1,name=YELLOW,state='read'),
                dict(row_y=.6,column=2,name=None,state='empty')]
        runtime, _, _=self._runtime(FakePhone(frames),FakeClock())
        with patch.object(runtime_module,'SCROLL_SETTLE_SECONDS',0):
            result=await runtime.scan('settled-top')
        self.assertEqual(result['state'],'complete')
        self.assertTrue(result['coverage']['top_confirmed'])

    async def test_visible_source_identity_survives_bottle_animation_drift(self):
        frame=make_frame(1,[WHITE,YELLOW],selected=WHITE,header=[120]*48)
        runtime,_,_=self._runtime(FakePhone([]),FakeClock())
        runtime.clock=lambda:1
        self.assertIs(runtime._fresh_frame(frame,HEADER,WHITE),frame)
        self.assertEqual(runtime._header_drift,20)

    async def test_index_chooses_direction_but_returns_no_stored_target_geometry(self):
        clock=FakeClock()
        phone=FakePhone([make_frame(1,[YELLOW],selected=None),
                         make_frame(2,[YELLOW, WHITE],selected=None)])
        runtime,_,_=self._runtime(phone,clock)
        runtime.index={'entries':[{'id':WHITE,'location':{'view_rank':0,'label_y':.99}},
                                  {'id':YELLOW,'location':{'view_rank':8}}]}
        result=await runtime.locate(WHITE,YELLOW,HEADER)
        self.assertIsInstance(result, LocateResult)
        self.assertEqual(result.status, "found")
        self.assertEqual(phone.scrolls,['up'])
        # The returned frame is ephemeral action evidence.  The durable
        # runtime index remains logical-only and never receives its geometry.
        self.assertIn('tap', result.frame['catalog']['cards'][WHITE])
        self.assertIn('bbox', result.frame['catalog']['cards'][WHITE])
        self.assertNotIn('tap', runtime.index['entries'][0]['location'])
        self.assertNotIn('bbox', runtime.index['entries'][0]['location'])

    def test_locate_result_also_removes_slot_geometry(self):
        frame=make_frame(1,[WHITE],selected=WHITE)
        frame['catalog']['slots']=[dict(name=WHITE,row_y=.6,column=0,state='read',
            tap=[.2,.6],bbox=[.1,.4,.3,.7],count_roi=[.2,.5,.07,.04],label_bbox=[.1,.6,.3,.7])]
        result=runtime_module._without_catalog_coordinates(frame)
        self.assertEqual(result['catalog']['slots'],[dict(name=WHITE,row_y=.6,column=0,state='read')])
        self.assertIn('tap',frame['catalog']['slots'][0])

    def test_edge_streak_tracks_cumulative_motion_not_adjacent_pairs(self):
        anchor = ((WHITE, .3),)
        duplicate = 0
        for y in (.301, .302, .303, .304, .305, .306):
            anchor, duplicate = runtime_module._edge_progress(anchor, ((WHITE, y),), duplicate)
            self.assertLess(duplicate, 2)
        # OCR jitter around one fixed position can still prove the edge.
        anchor, duplicate = ((WHITE, .5),), 0
        for y in (.5002, .4998):
            anchor, duplicate = runtime_module._edge_progress(anchor, ((WHITE, y),), duplicate)
        self.assertEqual(duplicate, 2)

    async def test_slow_drift_never_completes_scan_or_reverses_locate(self):
        frames = [make_frame(i + 1, [WHITE], selected=WHITE) for i in range(8)]
        for i, frame in enumerate(frames):
            frame["catalog"]["cards"][WHITE]["tap"][1] = .3 + i * .001
        runtime, _, _ = self._runtime(FakePhone(frames), FakeClock())
        with patch.object(runtime_module, "MAX_PAGES", 6), patch.object(runtime_module, "SCROLL_SETTLE_SECONDS", 0):
            result = await runtime.scan("drift")
        self.assertNotEqual(result["state"], "complete")
        self.assertEqual(result["reason"], "scan_limit")
        self.assertEqual(runtime.phone.scrolls, ["up"] * 6)
        frames = [make_frame(i + 1, [WHITE], selected=WHITE) for i in range(8)]
        for i, frame in enumerate(frames):
            frame["catalog"]["cards"][WHITE]["tap"][1] = .3 + i * .001
        runtime, _, _ = self._runtime(FakePhone(frames), FakeClock())
        with patch.object(runtime_module, "MAX_LOCATE_GESTURES", 6), patch.object(runtime_module, "SCROLL_SETTLE_SECONDS", 0):
            result = await runtime.locate(YELLOW, WHITE, HEADER)
        self.assertIsInstance(result, LocateResult)
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(runtime.phone.scrolls, ["down"] * 6)

    async def _page_case(self, frames, published=None, stop=None):
        clock = FakeClock()
        phone = FakePhone(frames)
        runtime, messages, stop = self._runtime(phone, clock, published, stop)
        first = await runtime._observe(0, HEADER, WHITE)
        accumulator = CatalogAccumulator("abc", clock.time())
        return runtime, phone, messages, stop, first, accumulator

    async def test_subpixel_rounding_boundary_is_not_page_movement(self):
        frames = [make_frame(1, [WHITE]), make_frame(2, [WHITE])]
        frames[0]["catalog"]["cards"][WHITE]["tap"][1] = .6249
        frames[1]["catalog"]["cards"][WHITE]["tap"][1] = .6251
        runtime, phone, messages, _, first, accumulator = await self._page_case(frames)
        _, pages = await runtime._capture_page(first, 0, HEADER, WHITE, accumulator, 0, set())
        self.assertEqual(pages, 1)
        self.assertTrue(accumulator.snapshot()["entries"][0]["verified"])
        self.assertEqual(len(phone.observed_paths), 2)
        self.assertEqual(phone.scrolls, [])

    async def test_transient_labels_retry_without_scroll_or_unmatched_evidence(self):
        frames = [make_frame(1, [WHITE, YELLOW]), make_frame(2, [WHITE]), make_frame(3, [WHITE])]
        runtime, phone, messages, _, first, accumulator = await self._page_case(frames)
        with patch.object(runtime_module, "PAGE_RETRY_SECONDS", 0):
            _, pages = await runtime._capture_page(first, 0, HEADER, WHITE, accumulator, 0, set())
        self.assertEqual(pages, 1)
        self.assertEqual([e["id"] for e in accumulator.snapshot()["entries"]], [WHITE])
        self.assertTrue(accumulator.snapshot()["entries"][0]["verified"])
        self.assertEqual(phone.scrolls, [])
        diagnostic = next(m["diagnostics"] for m in messages if m.get("reason") == "catalog_page_retry")
        self.assertTrue(diagnostic["scan_frame_names_changed"])
        self.assertEqual(diagnostic["scan_frame_count_before"], 2)
        self.assertEqual(diagnostic["scan_frame_count_after"], 1)

    async def test_continuous_page_motion_is_bounded_and_never_committed(self):
        frames = [make_frame(i + 1, [WHITE]) for i in range(5)]
        for i, frame in enumerate(frames):
            frame["catalog"]["cards"][WHITE]["tap"][1] = .3 + i * .05
        runtime, phone, _, _, first, accumulator = await self._page_case(frames)
        with patch.object(runtime_module, "PAGE_RETRY_SECONDS", 0):
            with self.assertRaisesRegex(Exception, "page_changed_during_capture"):
                await runtime._capture_page(first, 0, HEADER, WHITE, accumulator, 0, set())
        self.assertEqual(len(phone.observed_paths), 5)
        self.assertEqual(phone.scrolls, [])
        self.assertEqual(accumulator.snapshot()["entries"], [])

    async def test_stop_during_retry_does_not_read_or_scroll_again(self):
        stop = asyncio.Event()
        frames = [make_frame(1, [WHITE]), make_frame(2, [YELLOW]), make_frame(3, [YELLOW])]
        runtime, phone, _, _, first, accumulator = await self._page_case(frames, stop=stop)
        def publish(message):
            if message.get("reason") == "catalog_page_retry":
                stop.set()
        runtime.publish = publish
        with self.assertRaises(asyncio.CancelledError):
            await runtime._capture_page(first, 0, HEADER, WHITE, accumulator, 0, set())
        self.assertEqual(len(phone.observed_paths), 2)
        self.assertEqual(phone.scrolls, [])
        self.assertEqual(accumulator.snapshot()["entries"], [])

    async def test_selection_change_during_retry_still_fails_closed(self):
        frames = [make_frame(1, [WHITE]), make_frame(2, [YELLOW]),
                  make_frame(3, [YELLOW], selected=YELLOW)]
        runtime, phone, _, _, first, accumulator = await self._page_case(frames)
        with patch.object(runtime_module, "PAGE_RETRY_SECONDS", 0):
            with self.assertRaisesRegex(Exception, "selected_mismatch"):
                await runtime._capture_page(first, 0, HEADER, WHITE, accumulator, 0, set())
        self.assertEqual(phone.scrolls, [])
        self.assertEqual(accumulator.snapshot()["entries"], [])

    async def test_same_geometry_does_not_verify_conflicting_counts(self):
        frames = [make_frame(1, [WHITE], counts={WHITE: 12}),
                  make_frame(2, [WHITE], counts={WHITE: 2})]
        runtime, _, _, _, first, accumulator = await self._page_case(frames)
        await runtime._capture_page(first, 0, HEADER, WHITE, accumulator, 0, set())
        self.assertFalse(accumulator.snapshot()["entries"][0]["verified"])

    async def test_full_scan_continues_past_transient_second_page(self):
        blue, red = "藍色花瓣", "紅色花瓣"
        names = [[WHITE]] * 4 + [[YELLOW], [YELLOW, blue], [YELLOW, blue]] + [[red]] * 7 + [[WHITE]]
        frames = [make_frame(i + 1, page, selected=WHITE if i in (0, len(names)-1) else None)
                  for i, page in enumerate(names)]
        runtime, messages, _ = self._runtime(FakePhone(frames), FakeClock())
        with patch.object(runtime_module, "PAGE_RETRY_SECONDS", 0), patch.object(runtime_module, "SCROLL_SETTLE_SECONDS", 0):
            result = await runtime.scan("abc123")
        self.assertEqual(result["state"], "partial")  # no physical slot coverage in legacy fixture
        self.assertEqual(result["page_count"], 3)
        self.assertEqual({e["id"] for e in result["entries"]}, {WHITE, YELLOW, blue, red})
        self.assertTrue(all(e["verified"] for e in result["entries"]))
        self.assertTrue(any(m.get("reason") == "catalog_page_retry" for m in messages))

    def _runtime(self, phone, clock, published=None, stop=None):
        published = [] if published is None else published
        stop = asyncio.Event() if stop is None else stop
        phone.clock = clock
        runtime = CatalogRuntime(phone, "/tmp/catalog.png", published.append,
                                 stop, clock=clock.time,
                                 monotonic=clock.monotonic)
        return runtime, published, stop

    def _full_scan_frames(self):
        # Initial page A is selected.  A and B each receive two independent
        # captures; duplicate geometry after scrolling proves each edge.
        return [
            make_frame(1, [WHITE], selected=WHITE, counts={WHITE: 77}),
            make_frame(2, [WHITE], counts={WHITE: 77}),
            make_frame(3, [WHITE], counts={WHITE: 77}),
            make_frame(4, [WHITE], counts={WHITE: 77}),
            make_frame(5, [YELLOW], counts={YELLOW: 88}),
            make_frame(6, [YELLOW], counts={YELLOW: 88}),
            make_frame(7, [YELLOW], counts={YELLOW: 88}),
            make_frame(8, [YELLOW], counts={YELLOW: 88}),
            make_frame(9, [YELLOW], counts={YELLOW: 88}),
            make_frame(10, [YELLOW], counts={YELLOW: 88}),
            # locate() observes the current bottom page before its reverse
            # gesture, then receives the original selected card on page A.
            make_frame(11, [YELLOW], counts={YELLOW: 88}),
            make_frame(12, [WHITE], selected=WHITE, counts={WHITE: 77}),
        ]

    async def test_scan_is_bounded_and_restores_original_selection(self):
        clock = FakeClock()
        phone = FakePhone(self._full_scan_frames())
        runtime, published, _ = self._runtime(phone, clock)

        result = await runtime.scan("abc123")

        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reason"], "coverage_unresolved")
        self.assertEqual(result["page_count"], 2)
        entries = {item["id"]: item for item in result["entries"]}
        self.assertTrue(entries[WHITE]["verified"])
        self.assertEqual(entries[WHITE]["count"], 77)
        self.assertTrue(entries[YELLOW]["verified"])
        self.assertEqual(entries[YELLOW]["count"], 88)
        self.assertEqual(phone.scrolls, ["up", "up", "down", "down", "down", "up"])
        self.assertEqual(len(phone.observed_paths), 12)
        self.assertEqual(runtime.last_frame["catalog"]["selected"], WHITE)
        self.assertEqual(published[-1]["type"], "catalog")
        self.assertEqual(published[-1]["catalog"]["state"], "partial")
        self.assertIn("catalog_scanning",
                      [item["reason"] for item in published
                       if item.get("type") == "status"])

    async def test_scan_does_not_restore_after_header_mismatch(self):
        clock = FakeClock()
        bad_header = [300.0] * 48
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE),
            make_frame(2, [WHITE], header=bad_header),
        ])
        runtime, _, _ = self._runtime(phone, clock)

        result = await runtime.scan("bad-header")

        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reason"], "header_mismatch")
        # The first scroll was acknowledged by the fake, but no compensating
        # reverse scroll is attempted after an uncertain/invalid read.
        self.assertEqual(phone.scrolls, ["up"])
        self.assertIsNone(runtime._scan_context)

    async def test_active_low_stock_stops_traversal_then_restores_source(self):
        clock = FakeClock()
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE, header_remaining=20),
            make_frame(2, [WHITE], selected=WHITE, header_remaining=20),
        ])
        runtime, published, _ = self._runtime(phone, clock)

        result = await runtime.scan("low-stock")

        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reason"], "scan_low_stock")
        self.assertEqual(phone.scrolls, [])
        self.assertEqual(runtime.last_frame["catalog"]["selected"], WHITE)
        self.assertEqual(published[-1]["catalog"]["reason"], "scan_low_stock")

    def test_low_stock_header_wins_over_unconfirmed_larger_card(self):
        runtime, _, _ = self._runtime(FakePhone([]), FakeClock())
        runtime._expected_planting = True
        frame = make_frame(1, [WHITE], selected=WHITE, header_remaining=29)
        card = frame["catalog"]["cards"][WHITE]
        card.update(count=37, count_confirmed=False, confidence=.99)

        self.assertTrue(runtime._scan_low_stock(frame))

    def test_low_stock_header_wins_over_confirmed_larger_card(self):
        runtime, _, _ = self._runtime(FakePhone([]), FakeClock())
        runtime._expected_planting = True
        frame = make_frame(1, [WHITE], selected=WHITE, header_remaining=29)
        frame["catalog"]["cards"][WHITE].update(
            count=37, count_confirmed=True, confidence=.99)

        self.assertTrue(runtime._scan_low_stock(frame))

    def test_low_stock_confirmed_card_wins_when_header_is_abundant(self):
        runtime, _, _ = self._runtime(FakePhone([]), FakeClock())
        runtime._expected_planting = True
        frame = make_frame(1, [WHITE], selected=WHITE, header_remaining=37)
        frame["catalog"]["cards"][WHITE].update(
            count=29, count_confirmed=True, confidence=.99)

        self.assertTrue(runtime._scan_low_stock(frame))

    def test_low_stock_header_conflict_keeps_any_valid_low_header(self):
        runtime, _, _ = self._runtime(FakePhone([]), FakeClock())
        runtime._expected_planting = True
        frame = make_frame(1, [WHITE], selected=WHITE, header_remaining=37,
                           header_conflict=True)
        frame["menu"].update(header_full_frame_remaining=29,
                              header_roi_remaining=37,
                              header_roi_confidence=.99)
        frame["catalog"]["cards"][WHITE].update(
            count=37, count_confirmed=False, confidence=.99)

        self.assertTrue(runtime._scan_low_stock(frame))

    def test_low_stock_ignores_unconfirmed_card_when_headers_are_abundant(self):
        runtime, _, _ = self._runtime(FakePhone([]), FakeClock())
        runtime._expected_planting = True
        frame = make_frame(1, [WHITE], selected=WHITE, header_remaining=37)
        frame["catalog"]["cards"][WHITE].update(
            count=29, count_confirmed=False, confidence=.99)

        self.assertFalse(runtime._scan_low_stock(frame))

    def test_low_stock_guard_requires_confirmed_planting(self):
        runtime, _, _ = self._runtime(FakePhone([]), FakeClock())
        runtime._expected_planting = False
        frame = make_frame(1, [WHITE], selected=WHITE, header_remaining=29)

        self.assertFalse(runtime._scan_low_stock(frame))

    def test_low_stock_guard_does_not_stop_abundant_inventory(self):
        runtime, _, _ = self._runtime(FakePhone([]), FakeClock())
        runtime._expected_planting = True
        frame = make_frame(1, [WHITE], selected=WHITE, header_remaining=80)
        frame["menu"].update(header_full_frame_remaining=80,
                              header_roi_remaining=80,
                              header_roi_confidence=.99)
        frame["catalog"]["cards"][WHITE].update(
            count=90, count_confirmed=True, confidence=.99)

        self.assertFalse(runtime._scan_low_stock(frame))

    async def test_unsafe_scroll_region_blocks_gesture(self):
        clock = FakeClock()
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE, scroll_safe=False),
        ])
        runtime, _, _ = self._runtime(phone, clock)

        result = await runtime.scan("unsafe")

        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reason"], "scroll_unsafe")
        self.assertEqual(phone.scrolls, [])

    async def test_planting_state_change_aborts_scan(self):
        clock = FakeClock()
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE, planting=True),
            make_frame(2, [WHITE], planting=False),
        ])
        runtime, _, _ = self._runtime(phone, clock)

        result = await runtime.scan("planting-changed")

        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reason"], "planting_state_changed")
        self.assertEqual(phone.scrolls, ["up"])

    async def test_header_conflict_blocks_catalog_traversal(self):
        clock = FakeClock()
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE, header_conflict=True),
        ])
        runtime, _, _ = self._runtime(phone, clock)

        result = await runtime.scan("header-conflict")

        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reason"], "header_conflict")
        self.assertEqual(phone.scrolls, [])

    async def test_unacknowledged_scroll_stops_without_restore(self):
        clock = FakeClock()
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE),
        ], scroll_acks=[False])
        runtime, _, _ = self._runtime(phone, clock)

        result = await runtime.scan("unacknowledged")

        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reason"], "scroll_delivery_unverified")
        self.assertEqual(phone.scrolls, ["up"])

    async def test_scan_limit_is_shared_by_edge_traversal_and_restore(self):
        clock = FakeClock()
        # With a one-gesture test limit the initial upward edge proof cannot
        # be completed, and no unbounded retry is permitted.
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE),
            make_frame(2, [WHITE]),
        ])
        runtime, _, _ = self._runtime(phone, clock)

        with patch.object(runtime_module, "MAX_PAGES", 1):
            result = await runtime.scan("limited")

        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reason"], "selected_flower_offscreen")
        self.assertEqual(phone.scrolls, ["up"])

    async def test_stop_cancellation_is_propagated(self):
        clock = FakeClock()
        entered = asyncio.Event()
        release = asyncio.Event()

        class BlockingPhone(FakePhone):
            async def observe_catalog(self, path):
                entered.set()
                await release.wait()
                return await super().observe_catalog(path)

        phone = BlockingPhone([make_frame(1, [WHITE], selected=WHITE)])
        runtime, _, _ = self._runtime(phone, clock)
        task = asyncio.create_task(runtime.scan("cancelled"))
        await entered.wait()
        task.cancel()

        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_observation_timeout_is_per_io_and_terminal_is_published(self):
        clock = FakeClock()
        never = asyncio.Event()

        class NeverPhone(FakePhone):
            async def observe_catalog(self, path):
                await never.wait()

        phone = NeverPhone([])
        runtime, published, _ = self._runtime(phone, clock)

        with patch.object(runtime_module, "IO_TIMEOUT_SECONDS", 0.01):
            result = await runtime.scan("io-timeout")

        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reason"], "scan_failed")
        self.assertEqual(published[-1]["catalog"]["state"], "partial")

    async def test_locate_requires_verified_target_and_preserves_source(self):
        clock = FakeClock()
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE),
            make_frame(2, [WHITE, YELLOW], selected=WHITE, counts={YELLOW: 88}),
        ])
        runtime, published, _ = self._runtime(phone, clock)

        result = await runtime.locate(YELLOW, WHITE, HEADER)

        self.assertIsInstance(result, LocateResult)
        self.assertEqual(result.status, "found")
        self.assertEqual(result.frame["catalog"]["selected"], WHITE)
        self.assertEqual(result.frame["catalog"]["cards"][YELLOW]["count"], 88)
        target_y = result.frame["catalog"]["cards"][YELLOW]["tap"][1]
        self.assertGreaterEqual(target_y, .50)
        self.assertLessEqual(target_y, .89)
        self.assertEqual(phone.scrolls, ["down"])
        statuses = [item for item in published if item.get("type") == "status"]
        self.assertEqual([item["reason"] for item in statuses],
                         ["locating_next_flower"] * 3)

    async def test_locate_allows_offscreen_source_only_with_header_proof(self):
        clock = FakeClock()
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE),
            make_frame(2, [WHITE, YELLOW], selected=None, counts={YELLOW: 88}),
        ])
        runtime, _, _ = self._runtime(phone, clock)

        result = await runtime.locate(YELLOW, WHITE, HEADER)

        self.assertIsInstance(result, LocateResult)
        self.assertEqual(result.status, "found")
        self.assertIsNone(result.frame["catalog"]["selected"])
        self.assertEqual(result.frame["catalog"]["cards"][YELLOW]["count"], 88)
        self.assertEqual(phone.scrolls, ["down"])

    async def test_locate_reverses_once_to_find_target_above_source(self):
        clock = FakeClock()
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE),
            make_frame(2, [WHITE], selected=WHITE),
            make_frame(3, [WHITE], selected=WHITE),
            make_frame(4, [WHITE, YELLOW], selected=None, counts={YELLOW: 88}),
        ])
        runtime, _, _ = self._runtime(phone, clock)

        result = await runtime.locate(YELLOW, WHITE, HEADER)

        self.assertIsInstance(result, LocateResult)
        self.assertEqual(result.status, "found")
        self.assertEqual(result.frame["catalog"]["cards"][YELLOW]["count"], 88)
        self.assertEqual(phone.scrolls, ["down", "down", "up"])

    async def test_locate_rejects_unconfirmed_target_without_guessing(self):
        clock = FakeClock()
        phone = FakePhone([
            make_frame(1, [WHITE], selected=WHITE),
            make_frame(2, [WHITE, YELLOW], selected=WHITE,
                        counts={YELLOW: 88}, count_confirmed=False),
            make_frame(3, [WHITE, YELLOW], selected=WHITE,
                        counts={YELLOW: 88}, count_confirmed=False),
            *[make_frame(i, [WHITE], selected=WHITE) for i in range(4, 16)],
        ])
        runtime, _, _ = self._runtime(phone, clock)

        result = await runtime.locate(YELLOW, WHITE, HEADER)

        self.assertIsInstance(result, LocateResult)
        self.assertIn(result.status, {"not_found", "budget_exhausted"})
        self.assertIsNone(result.frame)
        self.assertLessEqual(len(phone.scrolls), runtime_module.MAX_LOCATE_GESTURES)
        self.assertTrue(phone.scrolls)

    async def test_locate_rejects_header_mismatch_before_scroll(self):
        clock = FakeClock()
        phone = FakePhone([make_frame(i, [YELLOW], selected=None,
                                      header=[100.0] * 48)
                           for i in range(1, 5)])
        runtime, _, _ = self._runtime(phone, clock)

        with self.assertRaisesRegex(WatchFault, "catalog_header_mismatch"):
            await runtime.locate(YELLOW, WHITE, [500.0] * 48)
        self.assertEqual(phone.scrolls, [])
        self.assertEqual(phone.observed_paths, ["/tmp/catalog.png"] * 4)

    async def test_locate_source_mismatch_is_fail_closed(self):
        clock = FakeClock()
        phone = FakePhone([
            make_frame(1, [WHITE], selected=YELLOW),
        ])
        runtime, _, _ = self._runtime(phone, clock)

        with self.assertRaisesRegex(RuntimeError, "unexpected_selection_change"):
            await runtime.locate(YELLOW, WHITE, HEADER)
        self.assertEqual(phone.scrolls, [])


if __name__ == "__main__":
    unittest.main()
