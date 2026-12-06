"""Review recall is separate from typed/large target accuracy and all actions."""
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageDraw
from core.mushroom_marker_objects import marked_object_clues
from core.mushroom_temporal_evidence import temporal_review_clues
from core.mushroom_icons import detect_element_icons, _iou
from core.mushroom_marker_objects import METHOD as MARKER_METHOD
from core.mushroom_controller import ManagedMushroomController, TARGET_DEVICE
from core.mushroom_map_view import map_view_evidence
from tests.test_mushroom_radar import _frame
from tests.test_mushroom_resilient_scan import FakeClock, RadarObserver, make_service, start_plan


def clue(x=.2):
    return dict(bbox=dict(x=x, y=.3, width=.1, height=.06),
                method=MARKER_METHOD, review_only=True,
                tap_allowed=False, size_verified=False, edge_clipped=False)


def review_frame(at, clues):
    result = _frame(at)
    result['icon_detection']['diagnostics'] = {'marked_objects': deepcopy(clues)}
    return result


def synthetic(*, marker=True, rim=True, object_kind='cap', centre=(.3, .3)):
    image = Image.new('RGB', (360, 780), (64, 112, 100))
    draw = ImageDraw.Draw(image)
    x, y = round(360 * centre[0]), round(780 * centre[1])
    if marker:
        if rim:
            draw.ellipse((x-8, y-8, x+8, y+8), fill='white')
        draw.ellipse((x-7, y-7, x+7, y+7), fill=(255, 88, 92))
    if object_kind == 'cap':
        draw.ellipse((x-20, y+14, x+20, y+29), fill=(238, 187, 80))
        draw.rectangle((x-11, y+24, x+12, y+38), fill=(225, 201, 123))
        draw.ellipse((x-25, y+25, x-11, y+38), fill=(210, 178, 70))
    elif object_kind == 'seedling':
        draw.line((x, y+18, x, y+42), fill=(90, 195, 70), width=3)
        draw.ellipse((x-18, y+14, x+18, y+26), fill=(95, 190, 60))
    elif object_kind == 'road':
        draw.line((x-40, y+20, x+40, y+36), fill=(190, 118, 191), width=4)
    elif object_kind == 'flower':
        draw.ellipse((x-15, y+14, x+15, y+30), fill=(230, 30, 60))
        draw.line((x, y+30, x, y+50), fill=(70, 180, 65), width=2)
    return image


class MarkerObjectTests(unittest.TestCase):
    def test_marked_object_returns_geometry_only_and_preserves_pixels(self):
        image = synthetic()
        before = image.tobytes()
        clues = marked_object_clues(image)
        self.assertEqual(len(clues), 1)
        self.assertEqual(image.tobytes(), before)
        self.assertNotIn('type', clues[0])
        self.assertNotIn('score', clues[0])
        self.assertNotIn('tap', clues[0])
        self.assertFalse(clues[0]['tap_allowed'])
        self.assertFalse(clues[0]['size_verified'])

    def test_empty_markers_seedlings_roads_and_unmarked_objects_cannot_seed_review(self):
        cases = [dict(marker=False), dict(rim=False), dict(object_kind=None),
                 dict(object_kind='seedling'), dict(object_kind='road'),
                 dict(marker=False, object_kind='flower'), dict(centre=(.49,.51)),
                 dict(centre=(.9,.11)), dict(centre=(.5,.9))]
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(marked_object_clues(synthetic(**case)), [])

    def test_visible_edge_object_remains_review_only_with_truncation(self):
        clues = marked_object_clues(synthetic(centre=(.97,.7)))
        self.assertEqual(len(clues), 1)
        self.assertTrue(clues[0]['edge_clipped'])
        self.assertLessEqual(clues[0]['bbox']['x']+clues[0]['bbox']['width'], 1)


class ReviewTemporalTests(unittest.TestCase):
    def test_reordered_mutual_objects_are_supported_without_semantic_upgrade(self):
        frames = [review_frame(100., [clue(.2),clue(.6)]), review_frame(101., [clue(.6),clue(.2)])]
        saved = deepcopy(frames)
        kept = temporal_review_clues(frames, observation_verified=True)
        self.assertEqual(len(kept), 2)
        self.assertEqual(frames, saved)
        for item in kept:
            self.assertFalse(item['tap_allowed'])
            self.assertFalse(item['size_verified'])
            self.assertNotIn('type', item)

    def test_no_clue_from_failed_gate_unbound_old_or_ambiguous_capture(self):
        for changes in [dict(captured_at=100.), dict(context=dict(location_epoch=2)),
                        dict(context=dict(device_udid='other')), dict(context=dict(gps_ack_at=95.)),
                        dict(context=dict(expected_epoch=True)), dict(context=dict(app_verified=False)),
                        dict(context=dict(captured_at=102.))]:
            frames = [review_frame(100., [clue()]), review_frame(101., [clue()])]
            for key, value in changes.items():
                if isinstance(value, dict): frames[1][key].update(value)
                else: frames[1][key] = value
            with self.subTest(changes=changes):
                self.assertEqual(temporal_review_clues(frames, observation_verified=True), [])
        frames = [review_frame(100., [clue()]), review_frame(101., [clue()])]
        self.assertEqual(temporal_review_clues(frames, observation_verified=False), [])
        for old, new in [([], [clue()]), ([clue()], [clue(.7)]),
                         ([clue()], [clue(), clue(.21)]), ([clue(),clue(.21)], [clue()])]:
            self.assertEqual(temporal_review_clues([review_frame(100.,old),review_frame(101.,new)],
                                                 observation_verified=True), [])

    def test_malformed_review_metadata_fails_closed_and_type_scores_are_not_copied(self):
        for change in [dict(tap_allowed=True), dict(size_verified=True), dict(review_only=False),
                       dict(method='unknown'), dict(bbox=dict(x=True,y=.3,width=.1,height=.1)),
                       dict(bbox=dict(x=.95,y=.3,width=.1,height=.1))]:
            bad = dict(clue(), **change)
            self.assertEqual(temporal_review_clues([review_frame(100.,[bad]), review_frame(101.,[bad])],
                                                 observation_verified=True), [])
        enriched = dict(clue(), type='fire', score=.99, tap={'x':.2,'y':.3})
        kept = temporal_review_clues([review_frame(100.,[enriched]),review_frame(101.,[enriched])],
                                    observation_verified=True)
        self.assertEqual(len(kept), 1)
        self.assertFalse(any(k in kept[0] for k in ('type','score','tap')))


class ReviewControllerTests(unittest.IsolatedAsyncioTestCase):
    async def run_controller(self, frames, *, gate=True):
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda:110.)
        controller._phone_frame_reason = lambda *args, **kwargs: None
        controller._capture = AsyncMock(return_value=frames[0])
        controller._stable_map_frames = AsyncMock(return_value=(frames[1],frames))
        controller.probe_candidate = AsyncMock(side_effect=AssertionError('must not tap a review clue'))
        with patch('core.mushroom_clear_map.radar_map_evidence', return_value={'valid':gate,'reason':'blocked'}):
            report = await controller.inspect_candidates(point={'id':'p'},epoch=1,gps_ack_at=90.,inspect_details=False)
        controller.probe_candidate.assert_not_awaited()
        self.assertEqual(controller._tap_attempts, 0)
        return report

    async def test_stable_review_box_is_unknown_not_empty_or_target(self):
        report = await self.run_controller([review_frame(100.,[clue()]), review_frame(101.,[clue()])])
        self.assertEqual(report['result']['outcome'],'unknown')
        self.assertEqual(report['result']['reason'],'radar_objects_for_review')
        self.assertEqual(report['result']['items'],[])
        self.assertEqual(report['result'].get('icon_candidates',[]),[])
        self.assertEqual(len(report['evidence']['review_clues']),1)

    async def test_covered_or_changed_object_cannot_publish_review(self):
        frames = [review_frame(100.,[clue()]), review_frame(101.,[clue()])]
        blocked = await self.run_controller(frames,gate=False)
        self.assertEqual(blocked['evidence'].get('review_clues',[]),[])
        unmatched = await self.run_controller([review_frame(100.,[]),review_frame(101.,[clue()])])
        self.assertEqual(unmatched['evidence'].get('review_clues',[]),[])

    async def test_thirty_minute_review_only_scan_never_hits_unknown_stop_or_replays_gps(self):
        clock = FakeClock()
        class Observer(RadarObserver):
            async def inspect_candidates(self, **kwargs):
                report = await super().inspect_candidates(**kwargs)
                report['evidence']['review_clues'] = [clue()]
                return report
        observer = Observer(clock, result={'outcome':'unknown','reason':'radar_objects_for_review',
                                          'items':[],'density_count':None}, advance_per_observation=18.)
        service = make_service(clock,observer)
        await start_plan(service,cities=3,duration=1800,max_unknown_streak=1)
        status = service.status()
        self.assertEqual(status['state'],'completed')
        self.assertGreaterEqual(status['elapsed_seconds'],1800)
        self.assertGreater(len(service._test_writes),3)
        self.assertEqual(len(service._test_writes),len({(p['lat'],p['lng']) for _,p in service._test_writes}))
        self.assertEqual(status['found_count'],0)
        self.assertEqual(status['candidate_count'],0)
        self.assertEqual(status['review_observation_count'],status['visited_count'])
        self.assertTrue(all(c['inspect_details'] is False for c in observer.inspect_calls))

    async def test_old_controller_recovered_status_does_not_hide_later_terminal_read_failure(self):
        clock=FakeClock()
        observer=RadarObserver(clock)
        service=make_service(clock,observer)
        service._observer=observer
        observer.diagnostics={'read_recovery_state':'recovered'}
        service._state='needs_attention'
        service._read_recovery_state='failed'
        service._reason='dark_map_card_detected'
        self.assertEqual(service.status()['read_recovery_state'],'failed')


FIXTURES = os.environ.get('LOCWARP_RADAR_FIXTURE_DIR')


@unittest.skipUnless(FIXTURES, 'authorized private radar screenshots not supplied')
class ReviewedPhotoObjectTests(unittest.TestCase):
    def test_six_visually_reviewed_object_regions_not_element_size_accuracy(self):
        # Manually reviewed approximate sprite regions, NOT target labels.
        # These same development images are not a held-out accuracy dataset.
        cases = [
            ('sample-01.png','eaa480ae9b6ebc9d447f90425469ba80c65f3833052afed6721c5d1d37d24641',
             [(.574,.170,.139,.039),(.501,.461,.134,.045),(.186,.755,.132,.047)]),
            ('sample-02.png','bd491d82b2d3ce45f4b9da126e4f520cdb1924013aae77ea80e477e4c2bbda50',
             [(.694,.111,.095,.040),(.230,.875,.139,.041),(.918,.824,.082,.050)]),
        ]
        for name, digest, boxes in cases:
            raw=(Path(FIXTURES)/'images'/name).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(),digest)
            detection=detect_element_icons(raw)
            self.assertEqual(detection['candidates'],[])  # Do not revive the background grid.
            clues=detection['diagnostics']['marked_objects']
            self.assertEqual(len(clues),len(boxes))
            manifest=json.loads((Path(FIXTURES)/'manifest.json').read_text())
            sample=next(s for s in manifest['samples'] if s['image']==f'images/{name}')
            for previous in sample['candidates']:
                if previous['expected_label']=='clear_background_false_positive' or name=='sample-02.png':
                    self.assertTrue(all(_iou(c['bbox'],previous['bbox_normalized_xywh'])<.2 for c in clues))
            for box in boxes:
                matches=[c for c in clues if _iou(c['bbox'],dict(zip(('x','y','width','height'),box)))>=.5]
                self.assertEqual(len(matches),1,(name,box,clues))
            for c in clues:
                self.assertFalse(c['tap_allowed'])
                self.assertFalse(c['size_verified'])
                self.assertNotIn('type',c)
            if name=='sample-02.png':
                self.assertEqual(sum(c['edge_clipped'] for c in clues),1)


@unittest.skipUnless(FIXTURES, 'authorized private radar screenshots not supplied')
class PhotoControllerReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_pixels_through_unmocked_map_binding_and_review_gates(self):
        for name in ('sample-01.png','sample-02.png'):
            raw=(Path(FIXTURES)/'images'/name).read_bytes()
            detection=detect_element_icons(raw)
            with Image.open(io.BytesIO(raw)) as opened:
                view=map_view_evidence(opened.convert('RGB'))
            frames=[]
            for at in (100.,101.):
                f=review_frame(at,[])
                f.update(image_bytes=raw,icon_detection=deepcopy(detection),
                         map_view_evidence=view,frame_hash=hashlib.sha256(raw).hexdigest())
                f['context']['gps_ack_at']=80.
                frames.append(f)
            controller=ManagedMushroomController(TARGET_DEVICE,SimpleNamespace(),clock=lambda:102.)
            controller._capture=AsyncMock(return_value=frames[0])
            controller._stable_map_frames=AsyncMock(return_value=(frames[1],frames))
            controller.probe_candidate=AsyncMock(side_effect=AssertionError('never gesture'))
            report=await controller.inspect_candidates(point={'id':'p'},epoch=1,gps_ack_at=80.,inspect_details=False)
            self.assertEqual(report['result']['reason'],'radar_objects_for_review')
            self.assertTrue(report['evidence']['radar_observation_verified'])
            self.assertEqual(len(report['evidence']['review_clues']),3)
            self.assertEqual(controller._tap_attempts,0)
            self.assertEqual(report['image_bytes'],raw)
            controller.probe_candidate.assert_not_awaited()
