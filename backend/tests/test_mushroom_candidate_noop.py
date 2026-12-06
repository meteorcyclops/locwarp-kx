"""An acknowledged map tap may do nothing; recover by reads, never by replay."""
import io
import hashlib
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageDraw
from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE
from tests.test_mushroom_soft_callout import card_frame


def clear_frame(captured):
    frame = card_frame(captured=captured)
    stream = io.BytesIO()
    canvas = Image.new('RGB', (1179, 2556), (70, 170, 60))
    ImageDraw.Draw(canvas).line((100, 200, 600, 2200), fill=(210, 220, 180), width=12)
    canvas.save(stream, 'PNG')
    frame.update(image_bytes=stream.getvalue(), screen_state='map', capture_mode='map')
    frame['frame_hash'] = frame['screenshot_hash'] = hashlib.sha256(frame['image_bytes']).hexdigest()
    frame.pop('map_callout', None)
    frame['ocr']['lines'] = []
    frame['icon_detection'] = {'screen_state': 'map', 'candidates': [frame['candidate']]}
    frame['icon_candidates'] = [frame['candidate']]
    frame['stability_checked_at'] = captured + .2
    return frame


class CandidateNoopTests(unittest.IsolatedAsyncioTestCase):
    def controller(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 102.4)
        c._entered = True
        c._device = SimpleNamespace(check=AsyncMock(), tap_normalized=AsyncMock())
        return c

    async def test_clear_unchanged_maps_recover_as_unknown_without_more_taps(self):
        c = self.controller()
        before, first, after = (clear_frame(t) for t in (100., 101., 102.))
        c._stable_map_after = AsyncMock(return_value=(after, [first, after]))
        c._last_frame = after
        with patch('core.mushroom_controller.run_image_ocr', new=AsyncMock(return_value={
                'screenshot_hash': after['frame_hash'], 'ocr': after['ocr']})):
            recovered = await c._recover_candidate_map_noop(before, before['candidate'], tap_completed_at=100.5)
        self.assertTrue(recovered['candidate_map_noop']['verified'])
        self.assertFalse(recovered['candidate_map_noop']['tap_replayed'])
        frame, result = await c._confirmed_details(recovered)
        self.assertEqual(result['outcome'], 'unknown')
        self.assertEqual(result['reason'], 'candidate_tap_no_callout')
        with patch('core.mushroom_controller.is_calibrated', return_value=True):
            returned = await c._return_to_map(frame)
        self.assertEqual(returned['frame_hash'], after['frame_hash'])
        self.assertFalse(c._action_blocked)
        c._device.tap_normalized.assert_not_awaited()

    async def test_unsafe_or_changed_maps_do_not_clear_action_barrier(self):
        for fault in ('walking', 'card', 'changed_map', 'wrong_epoch', 'before_tap', 'wrong_hash', 'forbidden_text'):
            with self.subTest(fault=fault):
                c = self.controller()
                before, first, after = (clear_frame(t) for t in (100., 101., 102.))
                if fault == 'walking':
                    after['map_view_evidence']['mode'] = 'walking'
                elif fault == 'card':
                    after['image_bytes'] = card_frame()['image_bytes']
                elif fault == 'changed_map':
                    stream = io.BytesIO()
                    Image.new('RGB', (1179, 2556), (120, 190, 120)).save(stream, 'PNG')
                    after['image_bytes'] = stream.getvalue()
                elif fault == 'wrong_epoch':
                    after['context']['location_epoch'] = 2
                elif fault == 'before_tap':
                    first['captured_at'] = 100.1
                    first['context']['captured_at'] = 100.1
                ocr = deepcopy(after['ocr'])
                if fault == 'forbidden_text':
                    ocr['lines'] = [{'text': '參加', 'confidence': 1., 'x': .3, 'y': .5, 'width': .2, 'height': .03}]
                c._stable_map_after = AsyncMock(return_value=(after, [first, after]))
                with patch('core.mushroom_controller.run_image_ocr', new=AsyncMock(return_value={
                        'screenshot_hash': 'wrong' if fault == 'wrong_hash' else after['frame_hash'], 'ocr': ocr})):
                    with self.assertRaises(MushroomControllerError):
                        await c._recover_candidate_map_noop(before, before['candidate'], tap_completed_at=100.5)
                self.assertTrue(c._action_blocked)
                c._device.tap_normalized.assert_not_awaited()

    async def test_uncertain_post_is_never_recovered_or_replayed(self):
        c = self.controller()
        before = clear_frame(102.)
        c._post_tap = AsyncMock(side_effect=MushroomControllerError('tap_delivery_uncertain'))
        c._recover_candidate_map_noop = AsyncMock()
        with patch('core.mushroom_controller.run_image_ocr', new=AsyncMock(return_value={'ocr': before['ocr']})):
            with self.assertRaisesRegex(MushroomControllerError, 'tap_delivery_uncertain'):
                await c._open_candidate(before, before['candidate'])
        c._post_tap.assert_awaited_once()
        c._recover_candidate_map_noop.assert_not_awaited()
        self.assertTrue(c._action_blocked)

    async def test_readable_map_card_is_dismissed_and_scan_can_continue(self):
        """A normal name card must not terminate the whole city scan."""
        c = self.controller()
        before = clear_frame(100.)
        candidate = before['candidate']
        first = card_frame(.99, 101.)
        second = card_frame(.99, 101.5)
        returned = clear_frame(102.)
        for observed in (first, second):
            observed.update(
                screen_state='map', capture_mode='map',
                map_view_evidence={'mode': 'birdseye'},
                candidate=deepcopy(candidate),
            )
            observed['context'].update(
                location_epoch=1, expected_epoch=1, gps_ack_at=90.,
            )
        c._capture = AsyncMock(return_value=second)
        c._stable_map_after = AsyncMock(side_effect=[
            (first, [first, first]),
            (returned, [returned, returned]),
        ])
        # The fixture images intentionally differ (clear map versus dark
        # callout), while the live map geometry itself remains bound.  Keep
        # the geometry gate under test focused on the card recovery branch.
        with patch('core.mushroom_controller._map_distance', return_value=0.0), \
                patch('core.mushroom_controller.run_image_ocr', new=AsyncMock(side_effect=[
                    {'screenshot_hash': first['frame_hash'], 'ocr': first['ocr']},
                    {'screenshot_hash': first['frame_hash'], 'ocr': first['ocr']},
                ])):
            recovered = await c._recover_candidate_map_noop(
                before, candidate, tap_completed_at=100.5,
            )
        self.assertTrue(recovered['candidate_map_callout_recovery']['verified'])
        self.assertTrue(recovered['callout_dismissal_verified'])
        self.assertFalse(recovered['candidate_map_callout_recovery']['tap_replayed'])
        self.assertFalse(c._action_blocked)
        c._device.tap_normalized.assert_awaited_once()
        c._last_frame = returned
        with patch('core.mushroom_controller.is_calibrated', return_value=True):
            returned_again = await c._return_to_map(recovered)
        self.assertEqual(returned_again['frame_hash'], returned['frame_hash'])
        self.assertFalse(c._action_blocked)


if __name__ == '__main__':
    unittest.main()
