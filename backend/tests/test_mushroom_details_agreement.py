import unittest
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE


def result(size='large', kind='fire', label='大 火蘑菇'):
    return {'outcome': 'found' if size == 'large' else 'no_target',
            'items': [{'size': size, 'type': kind, 'label': label, 'target': size == 'large'}]}


def frame(stamp):
    return {'frame_hash': str(stamp), 'captured_at': stamp, 'ocr': {},
        'details_evidence': {'valid': True}, 'context': {'location_epoch': 1, 'gps_ack_at': 999},
        'image_bytes': b'fixture', 'candidate': {'type': 'fire'}}


class DetailsAgreementTests(unittest.IsolatedAsyncioTestCase):
    async def confirm(self, first_result, second_result, *, second_stamp=1001):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1002)
        c._capture = AsyncMock(return_value=frame(second_stamp))
        c._phone_frame_reason = lambda *args, **kwargs: None
        with patch('core.mushroom_controller.classify_four_elements', side_effect=[first_result, second_result]):
            return await c._confirmed_details(frame(1000))

    async def test_same_title_in_two_fresh_frames_is_confirmed(self):
        second, classified = await self.confirm(result(), result(label='大火蘑菇'))
        self.assertEqual(classified['outcome'], 'found')
        self.assertEqual(second['title_agreement']['agreement_count'], 2)

    async def test_normal_fire_is_not_a_target(self):
        _, classified = await self.confirm(result('normal', label='一般火蘑菇'), result('normal', label='一般火蘑菇'))
        self.assertEqual(classified['outcome'], 'no_target')

    async def test_different_size_or_type_is_unknown(self):
        for alternative in [result('normal'), result(kind='water'), result(label='巨大火蘑菇')]:
            _, classified = await self.confirm(result(), alternative)
            self.assertEqual(classified['outcome'], 'unknown')

    async def test_low_confidence_on_either_frame_is_unknown(self):
        for first, second in [(result(), {'outcome': 'unknown'}), ({'outcome': 'unknown'}, result())]:
            _, classified = await self.confirm(first, second)
            self.assertEqual(classified['outcome'], 'unknown')

    async def test_reused_capture_timestamp_is_unknown(self):
        _, classified = await self.confirm(result(), result(), second_stamp=1000)
        self.assertEqual(classified['outcome'], 'unknown')

    async def test_positive_wrong_element_details_is_not_bound_to_clicked_icon(self):
        second, classified = await self.confirm(result(kind='water', label='大水蘑菇'), result(kind='water', label='大水蘑菇'))
        self.assertEqual(classified['outcome'], 'unknown')
        self.assertEqual(classified['reason'], 'candidate_details_type_mismatch')
        self.assertFalse(second['candidate_details_type_verified'])

    async def test_pre_ack_first_frame_cannot_establish_agreement(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1002)
        c._capture = AsyncMock(return_value=frame(1001))
        c._phone_frame_reason = lambda f, **kwargs: 'phone_frame_before_gps_ack' if f['captured_at'] < 999 else None
        with patch('core.mushroom_controller.classify_four_elements', side_effect=[result(), result()]):
            second, classified = await c._confirmed_details(frame(998))
        self.assertEqual(classified['outcome'], 'unknown')
        self.assertFalse(second['title_agreement']['verified'])

    async def test_invalid_second_details_blocks_actions(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1002)
        second = frame(1001)
        second['details_evidence'] = {'valid': False}
        c._capture = AsyncMock(return_value=second)
        with self.assertRaisesRegex(MushroomControllerError, 'details_frame_unverified'):
            await c._confirmed_details(frame(1000))
        self.assertTrue(c._action_blocked)
        self.assertEqual(c._capture.await_count, 3)

    async def test_transient_second_frame_is_read_again_without_any_tap(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1003)
        missed = frame(1001)
        missed['details_evidence'] = {'valid': False}
        c._capture = AsyncMock(side_effect=[missed, frame(1002)])
        c._post_tap = AsyncMock()
        c._phone_frame_reason = lambda *args, **kwargs: None
        with patch('core.mushroom_controller.classify_four_elements', side_effect=[result(), result()]):
            second, classified = await c._confirmed_details(frame(1000))
        self.assertEqual(classified['outcome'], 'found')
        self.assertEqual(second['title_agreement']['captured_at'], [1000, 1002])
        self.assertEqual(c._capture.await_count, 2)
        c._post_tap.assert_not_awaited()

    async def test_stop_ends_read_retry_with_action_barrier(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1002)
        missed = frame(1001)
        missed['details_evidence'] = {'valid': False}
        c._capture = AsyncMock(return_value=missed)
        c._stop_event.set()
        c._post_tap = AsyncMock()
        with self.assertRaisesRegex(MushroomControllerError, 'action_blocked'):
            await c._confirmed_details(frame(1000))
        self.assertEqual(c._capture.await_count, 0)
        self.assertTrue(c._action_blocked)
        c._post_tap.assert_not_awaited()

    async def test_capture_exception_or_cancel_keeps_details_barrier(self):
        for error in [MushroomControllerError('screenshot_failed'), asyncio.CancelledError()]:
            c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1002)
            c._capture = AsyncMock(side_effect=error)
            c._post_tap = AsyncMock()
            with self.assertRaises(type(error)):
                await c._confirmed_details(frame(1000))
            self.assertTrue(c._action_blocked)
            c._post_tap.assert_not_awaited()

    async def test_bad_second_phone_binding_cannot_authorize_return_even_if_title_unknown(self):
        for reason in ['phone_frame_stale', 'frame_binding_unverified', 'phone_frame_before_gps_ack']:
            c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1002)
            c._capture = AsyncMock(return_value=frame(1001))
            c._phone_frame_reason = lambda f, **kwargs: reason if f['captured_at'] == 1001 else None
            c._post_tap = AsyncMock()
            with self.assertRaisesRegex(MushroomControllerError, reason):
                await c._confirmed_details(frame(1000))
            self.assertTrue(c._action_blocked)
            c._post_tap.assert_not_awaited()

    async def test_stop_during_retry_sleep_does_not_capture_again(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1002)
        missed = frame(1001)
        missed['details_evidence'] = {'valid': False}
        c._capture = AsyncMock(return_value=missed)
        c._post_tap = AsyncMock()
        async def stop_sleep(_):
            c.request_stop()
        with patch('core.mushroom_controller.asyncio.sleep', stop_sleep):
            with self.assertRaisesRegex(MushroomControllerError, 'action_blocked'):
                await c._confirmed_details(frame(1000))
        self.assertEqual(c._capture.await_count, 1)
        self.assertTrue(c._action_blocked)
        c._post_tap.assert_not_awaited()

    async def test_first_is_checked_before_second_ocr_without_extending_image_age(self):
        clock = [1001.]
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: clock[0])
        async def capture(**kwargs):
            clock[0] = 1006.
            return frame(1005.)
        c._capture = capture
        checks = []
        def reason(f, **kwargs):
            checks.append((f['captured_at'], clock[0]))
            return 'phone_frame_stale' if clock[0] - f['captured_at'] > 5 else None
        c._phone_frame_reason = reason
        with patch('core.mushroom_controller.classify_four_elements', side_effect=[result(), result()]) as classifier:
            second, classified = await c._confirmed_details(frame(1000.))
        self.assertEqual(classified['outcome'], 'found')
        self.assertEqual(checks, [(1000., 1001.), (1005., 1006.)])
        self.assertEqual([call.kwargs['now'] for call in classifier.call_args_list], [1001., 1006.])
        self.assertEqual(second['title_agreement']['captured_at'], [1000., 1005.])

    async def test_bound_card_can_correct_visual_element_guess(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1002)
        first = frame(1000)
        first['candidate'] = {'type': 'crystal', 'tap': {'x': .3, 'y': .4}}
        first['callout_evidence'] = {'valid': True, 'reason': 'callout_verified', 'frame_hash': 'c'*64,
            'title': '大 水蘑菇', 'selected_point': {'x': .3, 'y': .4}, 'label_confidence': .5,
            'tap': {'x': .4, 'y': .3}, 'box': {'x': .2, 'y': .25, 'width': .3, 'height': .1}}
        c._capture = AsyncMock(return_value=frame(1001))
        c._phone_frame_reason = lambda *args, **kwargs: None
        for card_title, expected in [('大 水蘑菇', 'found'), ('一般 水蘑菇', 'unknown'), ('大火蘑菇', 'unknown')]:
            first['callout_evidence']['title'] = card_title
            with patch('core.mushroom_controller.classify_four_elements', side_effect=[result(kind='water', label='大水蘑菇')]*2):
                second, classified = await c._confirmed_details(first)
            self.assertEqual(classified['outcome'], expected)
            self.assertFalse(second['icon_type_agreement'])
        first['callout_evidence']['title'] = '大水蘑菇'
        first['callout_evidence']['selected_point'] = {'x': .8, 'y': .4}
        with patch('core.mushroom_controller.classify_four_elements', side_effect=[result(kind='water', label='大水蘑菇')]*2):
            _, classified = await c._confirmed_details(first)
        self.assertEqual(classified['outcome'], 'unknown')
        first['callout_evidence']['selected_point'] = first['candidate']['tap']
        first['callout_evidence']['title'] = '大水蘑菇'
        with patch('core.mushroom_controller.classify_four_elements', side_effect=[result('normal',kind='water',label='一般水蘑菇')]*2):
            _, classified = await c._confirmed_details(first)
        self.assertEqual(classified['outcome'], 'unknown')
