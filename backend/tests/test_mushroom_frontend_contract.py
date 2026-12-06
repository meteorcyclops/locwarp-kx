"""Real Python service/store -> JSON -> executable TS helper safety contracts.

Only phone adapters are doubles. This never launches Electron or device I/O.
"""
import json
import io
import shutil
import subprocess
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from core.mushroom_controller import ManagedMushroomController
from core.mushroom_icons import detect_element_icons
from core.mushroom_temporal_evidence import temporal_candidates
from tests.mushroom_independent_distractors import distractor_cases
from core.mushroom_session import FinderError
from core.mushroom_store import MushroomObservationStore
from tests.test_mushroom_resilient_scan import FakeClock, RadarObserver, make_service, start_plan


@unittest.skipUnless(shutil.which('node'), 'Node is required for the cross-language contract')
class FrontendContractTests(unittest.IsolatedAsyncioTestCase):
    async def scenario(self, kind):
        clock = FakeClock()
        box = dict(x=.2, y=.3, width=.1, height=.1)
        clue = dict(type='fire', score=.7, bbox=box)
        result = dict(outcome='unknown', reason='radar_candidates_observed', items=[], density_count=None,
                      pending_candidates=[dict(clue, text='火蘑菇', ocr_confidence=.95)])
        if kind in {'conflicting', 'negative', 'descriptive'}:
            result['pending_candidates'][0]['text'] = {'conflicting': '大型火蘑菇 大型水蘑菇',
                'negative': '沒有火蘑菇', 'descriptive': '火蘑菇候選未確認'}[kind]
        if kind == 'unknown':
            result.update(reason='text_not_observed', pending_candidates=[])
        elif kind == 'multiple':
            result['pending_candidates'] = [clue, dict(clue, bbox=dict(box, x=.6))]
            result['candidate_failure'] = dict(type='fire', score=.7, text='大型火蘑菇', ocr_confidence=.95)
        elif kind == 'archive':
            result.update(outcome='no_target', reason='no_reference_candidates_in_verified_map', pending_candidates=[],
                          detector_rejected_candidates=[dict(bbox=box, rejection_reason='localized_object_unclassified', tap_allowed=False)])

        distractor_detection, distractor_bytes = None, None
        if kind == 'distractor':
            image = next(image for name, image in distractor_cases() if name == 'house/0.61/0.55')
            # Authored geometry, no reference pixels; matches fixed RC4 and RC5 descriptors.
            buffer = io.BytesIO()
            image.save(buffer, format='PNG')
            distractor_bytes = buffer.getvalue()
            distractor_detection = detect_element_icons(distractor_bytes, model='reference')
            self.assertTrue(distractor_detection['candidates'], 'regression precondition: static building matches descriptor')

        class Observer(RadarObserver):
            async def check(self):
                await super().check()
                if kind == 'failed' and self.check_count == 2:
                    raise FinderError('device_identity_unverified', 409)
            async def inspect_candidates(self, **kwargs):
                report = await super().inspect_candidates(**kwargs)
                report['image_bytes'] = None
                if kind == 'distractor':
                    at = report['evidence']['captured_at']
                    frames = [dict(captured_at=stamp, icon_detection=distractor_detection,
                        context=dict(source='phone', device_udid='target_device', expected_udid='target_device',
                            app_verified=True, location_epoch=kwargs['epoch'], expected_epoch=kwargs['epoch'],
                            gps_ack_at=kwargs['gps_ack_at'], captured_at=stamp)) for stamp in (at-1, at)]
                    supported = dict(distractor_detection, candidates=temporal_candidates(
                        distractor_detection['candidates'], frames, observation_verified=True))
                    report['result'] = dict(outcome='unknown', reason='radar_candidates_observed', items=[], density_count=None)
                    ManagedMushroomController._attach_radar_candidates(report['result'], report['evidence'], supported)
                    report['image_bytes'] = distractor_bytes
                return report

        with tempfile.TemporaryDirectory() as directory:
            store = MushroomObservationStore(Path(directory) / 'observations')
            service = make_service(clock, Observer(clock, result=result,
                advance_per_observation=0 if kind == 'failed' else 30), store=store)
            snapshots = {}
            original_emit = service._emit
            def emit(state, reason):
                original_emit(state, reason)
                if state in {'observing', 'needs_attention'}:
                    snapshots['attention' if state == 'needs_attention' else state] = deepcopy(service.status())
            service._emit = emit
            await start_plan(service, duration=30, max_unknown_streak=2)
            snapshots.update(final=service.status(), now=clock.time() * 1000)
            self.assertIn('observing', snapshots)
            self.assertTrue(snapshots['observing']['results'][0]['record_id'])
            reloaded = MushroomObservationStore(Path(directory) / 'observations').list_records()
            self.assertEqual(reloaded[0]['evidence_source'], 'phone_screenshot')
            snapshots['persisted'] = reloaded
            self.assertEqual(reloaded[0]['record_id'], snapshots['observing']['results'][0]['record_id'])
            return snapshots

    async def test_serialized_states_and_missing_evidence_remain_safe_in_frontend(self):
        cases = {kind: await self.scenario(kind) for kind in ('fresh', 'failed', 'unknown', 'multiple', 'archive', 'conflicting', 'negative', 'descriptive', 'distractor')}
        runner = Path(__file__).parent / 'fixtures' / 'mushroom_frontend_contract.cjs'
        run = subprocess.run([shutil.which('node'), str(runner)], input=json.dumps(cases), text=True,
                             capture_output=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('contract passed', run.stdout)
