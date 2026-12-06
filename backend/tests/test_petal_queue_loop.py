"""Complete mock loops through the real revisioned watcher path."""
import asyncio
import copy
import unittest
from pathlib import Path
from unittest.mock import patch
from core.petal_catalog import default_queue
from core.petal_catalog_runtime import LocateResult
from core.petal_watch import PetalWatch, FLOWERS
from test_petal_watch import FakeClock, frame
from test_petal_loop import StepPhone, StopAfterSleeps


def catalog_frame(selected=FLOWERS[0], counts=None, *, headerless=False, extra=None):
    sample = frame(selected=selected,counts=counts,extra_cards=extra)
    menu=sample["menu"]
    for card in menu["cards"].values():
        card["count_confirmed"]=True
        card["action_safe"]=True
        card["identity_confidence"]=1
        x,y=card["tap"]
        card["bbox"]=[x-.12,y-.17,x+.12,y+.035]
    if selected in menu["cards"]:
        menu["header_remaining"]=menu["cards"][selected]["count"]
    menu["selection_evidence"]="unique_card_highlight"
    menu["header_roi_remaining"]=menu["header_remaining"]
    menu["header_roi_confidence"]=1
    if headerless:
        menu["header_remaining"]=None
        menu["header_roi_remaining"]=None
    sample["catalog"]={"valid":True,"cards":copy.deepcopy(menu["cards"]),"selected":selected,
                       "header_signature":[100]*48,"scroll_safe":True,"scroll_region":[.032,.55,.048,.84]}
    return sample


class CatalogPhone(StepPhone):
    async def observe_catalog(self,path):
        return await self.observe(path)
    async def tap_catalog_label(self,frame,*,target,source):
        return await self.tap_label(frame,target=target,source=source)


class QueueLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_controls_path_verifies_two_switches_and_keeps_watching(self):
        clock,stop=FakeClock(),asyncio.Event()
        c={f:80 for f in FLOWERS}; c[FLOWERS[0]]=4
        d={f:80 for f in FLOWERS}; d[FLOWERS[1]]=4
        steps=[catalog_frame(counts=c),catalog_frame(counts=c),catalog_frame(FLOWERS[1]),
               (31,catalog_frame(FLOWERS[1],d)),catalog_frame(FLOWERS[1],d),catalog_frame(FLOWERS[2])]
        phone=CatalogPhone(clock,steps,stop=stop)
        events=[]
        def publish(event):
            events.append(event)
            if event.get("switch_count")==2: stop.set()
        watcher=PetalWatch(phone,Path("unused"),publish,stop,clock=clock.time,
            monotonic=clock.monotonic,sleep=StopAfterSleeps(clock,stop,30),controls={"queue":default_queue()})
        await watcher.run()
        self.assertEqual(watcher.switch_count,2)
        self.assertEqual(phone.tap_count,2)
        self.assertFalse(watcher.action_uncertain)
        self.assertTrue(any(e.get("type")=="queue_applied" for e in events))

    async def test_special_opt_in_fresh_target_uses_dynamic_controller(self):
        clock,stop=FakeClock(),asyncio.Event()
        rare="白色洋桔梗"
        c={f:80 for f in FLOWERS}; c[FLOWERS[0]]=4
        extra={rare:dict(count=40,confidence=1,tap=[.5,.83])}
        source=catalog_frame(counts=c,extra=extra)
        verified=catalog_frame(rare,counts=c,extra=extra)
        phone=CatalogPhone(clock,[source,source,verified],stop=stop)
        q=default_queue();q["entries"]=[dict(flower_id=FLOWERS[0],reserve=0),dict(flower_id=rare,reserve=0)]
        events=[]
        def publish(e):
            events.append(e)
            if e.get("switch_count")==1:stop.set()
        watcher=PetalWatch(phone,Path("unused"),publish,stop,clock=clock.time,
            monotonic=clock.monotonic,sleep=StopAfterSleeps(clock,stop,20),controls={"queue":q})
        await watcher.run()
        self.assertEqual(phone.tap_count,1)
        self.assertEqual(watcher.switch_count,1)
        self.assertEqual([a for a in phone.actions if a[0]=="tap_label"][0][2],rare)

    async def test_repeat_false_does_not_wrap_to_earlier_flower(self):
        clock,stop=FakeClock(),asyncio.Event()
        c={f:80 for f in FLOWERS};c[FLOWERS[3]]=4
        phone=CatalogPhone(clock,[catalog_frame(FLOWERS[3],c)],stop=stop)
        q=default_queue();q["repeat"]=False
        watcher=PetalWatch(phone,Path("unused"),lambda _:None,stop,clock=clock.time,
            monotonic=clock.monotonic,sleep=StopAfterSleeps(clock,stop,3),controls={"queue":q})
        await watcher.run()
        self.assertEqual(phone.tap_count,0)
        self.assertEqual([r.flower for r in watcher.policy.rules],[FLOWERS[3]])

    async def test_selection_change_is_not_silently_accepted_as_new_source(self):
        clock,stop=FakeClock(),asyncio.Event()
        phone=CatalogPhone(clock,[catalog_frame(),catalog_frame(FLOWERS[2])],stop=stop)
        events=[]
        watcher=PetalWatch(phone,Path("unused"),events.append,stop,clock=clock.time,
            monotonic=clock.monotonic,sleep=StopAfterSleeps(clock,stop,4),controls={"queue":default_queue()})
        await watcher.run()
        self.assertEqual(phone.tap_count,0)
        self.assertTrue(watcher.selection_fault)
        self.assertTrue(any(e.get("reason")=="unexpected_selection_change" for e in events))

    async def test_revision_change_during_post_lookup_read_discards_old_target(self):
        clock,stop=FakeClock(),asyncio.Event()
        q=default_queue();controls={"queue":q}
        counts={f:80 for f in FLOWERS};counts[FLOWERS[0]]=4
        sample=catalog_frame(counts=counts)
        del sample["catalog"]["cards"][FLOWERS[1]]
        phone=CatalogPhone(clock,[catalog_frame(counts=counts)],stop=stop)
        watcher=PetalWatch(phone,Path("unused"),lambda _:None,stop,clock=clock.time,
            monotonic=clock.monotonic,sleep=clock.sleep,controls=controls)
        watcher.apply_queue(FLOWERS[0])
        async def observed():
            controls["queue"]={**q,"revision":1,"entries":[]}
            return catalog_frame(counts=counts)
        class Locator:
            def __init__(self,*a,**kw):pass
            async def locate(self,*a,**kw):
                return LocateResult("found",sample,{},0,0,None)
        with patch("core.petal_catalog_runtime.CatalogRuntime",Locator),patch.object(watcher,"observe",observed):
            self.assertIsNone(await watcher.prepare_catalog_target(sample))
        self.assertEqual(phone.tap_count,0)
