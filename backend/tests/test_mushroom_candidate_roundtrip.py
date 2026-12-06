"""The second mushroom uses the returned map, not the first frame or index."""
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from core.mushroom_controller import ManagedMushroomController, TARGET_DEVICE


def candidate(kind, x):
    return {'type': kind, 'score': .9, 'bbox': {'x': x, 'y': .4, 'width': .1, 'height': .06}}


def frame(name, candidates):
    return {'frame_hash': name, 'screen_state': 'map', 'captured_at': 1000,
        'image_bytes': b'fixture', 'icon_candidates': candidates,
        'icon_detection': {'screen_state': 'map', 'candidates': candidates}}


class CandidateRoundtripTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_candidate_reordered_on_return_uses_new_owned_frame(self):
        fire, water = candidate('fire', .2), candidate('water', .6)
        first = frame('first-map', [fire, water])
        returned = frame('returned-map', [water, fire])
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1000)
        c._capture = AsyncMock(return_value=first)
        c._stable_map_frames = AsyncMock(return_value=(first, [first, first]))
        c._phone_frame_reason = lambda *args, **kwargs: None
        details1, details2 = frame('details-1', []), frame('details-2', [])
        c.probe_candidate = AsyncMock(side_effect=[details1, details2])
        c._confirmed_details = AsyncMock(side_effect=[(details1, {'outcome': 'no_target'}),
                                                      (details2, {'outcome': 'found'})])
        c._return_to_map = AsyncMock(side_effect=[returned, returned])
        with patch('core.mushroom_controller.is_calibrated', return_value=True), patch('core.mushroom_controller.candidate_policy', return_value=(.47, 3)):
            report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=999)
        self.assertEqual(report['result']['outcome'], 'found')
        self.assertEqual(c.probe_candidate.await_args_list[0].kwargs, {'frame_hash': 'first-map', 'candidate_index': 0})
        self.assertEqual(c.probe_candidate.await_args_list[1].kwargs, {'frame_hash': 'returned-map', 'candidate_index': 0})

    async def test_no_next_gps_capture_after_uncertain_action(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace())
        c._action_blocked = True
        c._capture = AsyncMock()
        with self.assertRaisesRegex(RuntimeError, 'action_blocked'):
            await c.before_move()
        c._capture.assert_not_called()
