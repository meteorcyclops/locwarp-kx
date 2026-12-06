"""Candidate evidence must never upgrade a frame gate or discard raw clues."""
from copy import deepcopy
import unittest
from core.mushroom_temporal_evidence import temporal_candidates


def candidate(x=.2, kind='poison'):
    return dict(type=kind, score=.7, bbox=dict(x=x, y=.3, width=.1, height=.06), size_verified=False)


def frame(at, candidates):
    return dict(captured_at=at, screenshot_hash='same-still-image', icon_detection=dict(candidates=candidates),
                context=dict(source='phone', device_udid='test', expected_udid='test', app_verified=True,
                             location_epoch=2, expected_epoch=2, gps_ack_at=1., captured_at=at))


class TemporalEvidenceTests(unittest.TestCase):
    def annotate(self, old, new, *, verified=True, frames=None):
        frames = frames or [frame(2., old), frame(3., new)]
        saved = deepcopy((new, frames))
        result = temporal_candidates(new, frames, observation_verified=verified)
        self.assertEqual((new, frames), saved)
        self.assertEqual(len(result), len(new))
        for annotated, original in zip(result, new):
            self.assertEqual({k:v for k,v in annotated.items() if k != 'temporal_evidence'}, original)
        return [c['temporal_evidence']['consistent'] for c in result]

    def test_matches_reordered_same_type_boxes_and_keeps_size_unknown(self):
        self.assertEqual(self.annotate([candidate(.2), candidate(.6)], [candidate(.6), candidate(.2)]), [True, True])

    def test_no_support_for_changed_type_disappeared_or_moved_candidate(self):
        for old in [[], [candidate(kind='water')], [candidate(.7)]]:
            with self.subTest(old=old): self.assertEqual(self.annotate(old, [candidate()]), [False])

    def test_mutual_unique_match_rejects_one_to_many_and_many_to_one(self):
        self.assertEqual(self.annotate([candidate()], [candidate(), candidate(.21)]), [False, False])
        self.assertEqual(self.annotate([candidate(), candidate(.21)], [candidate()]), [False])

    def test_gate_and_capture_binding_are_required(self):
        self.assertEqual(self.annotate([candidate()], [candidate()], verified=False), [False])
        cases = [('captured_at',2.), ('context.location_epoch',3), ('context.device_udid','other'),
                 ('context.gps_ack_at',1.5), ('context.expected_epoch',3), ('context.app_verified',False)]
        for key,value in cases:
            frames=[frame(2.,[candidate()]),frame(3.,[candidate()])]
            target=frames[1]
            parts=key.split('.')
            if len(parts)==2: target=target[parts[0]]
            target[parts[-1]]=value
            with self.subTest(key=key):self.assertEqual(self.annotate([candidate()],[candidate()],frames=frames),[False])

    def test_missing_or_ambiguous_geometry_keeps_clues_without_support(self):
        invalid=candidate();invalid.pop('bbox')
        self.assertEqual(self.annotate([invalid],[candidate()]),[False])
        self.assertEqual(self.annotate([candidate()],[invalid]),[False])

    def test_reused_flag_cannot_bypass_failed_gate(self):
        item=candidate();item['temporal_evidence']={'consistent':True}
        result=temporal_candidates([item],[frame(2.,[item]),frame(3.,[item])],observation_verified=False)
        self.assertFalse(result[0]['temporal_evidence']['consistent'])

    def test_malformed_detector_payload_keeps_raw_clues_without_support(self):
        for payload in [None, 1, True, "invalid", [candidate()]]:
            frames = [frame(2., [candidate()]), frame(3., [candidate()])]
            frames[0]['icon_detection'] = payload
            with self.subTest(payload=payload):
                self.assertEqual(self.annotate([candidate()], [candidate()], frames=frames), [False])

    def test_boolean_epoch_and_non_string_device_cannot_claim_binding(self):
        for changes in [dict(location_epoch=True, expected_epoch=True),
                        dict(device_udid=1, expected_udid=1)]:
            frames = [frame(2., [candidate()]), frame(3., [candidate()])]
            for item in frames:
                item['context'].update(changes)
            self.assertEqual(self.annotate([candidate()], [candidate()], frames=frames), [False])
