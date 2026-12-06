"""Low-confidence cards remain unknown, but verified dismissal can continue a scan."""
import io
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image
from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE
from core.mushroom_observer import _refine_callout_title_from_path
from tests.test_mushroom_callout import MushroomCalloutTests


def card_frame(confidence=.5, captured=100.):
    MushroomCalloutTests.setUpClass()
    frame = MushroomCalloutTests().frame()
    frame['ocr'].update(width=1179, height=2556)
    frame['ocr']['lines'][3].update(text='一般 華麗蘑菇', confidence=confidence)
    frame.update(frame_hash='a' * 64, screenshot_hash='a' * 64, captured_at=captured,
        analysis_finished_at=captured + .1, capture_mode='details', screen_state='unknown',
        details_evidence={'valid': False}, map_callout={}, map_view_evidence={'mode': 'birdseye'},
        candidate={'index': 0, 'type': 'fire', 'score': .8,
            'bbox': {'x': .15, 'y': .45, 'width': .18, 'height': .06},
            'tap': {'x': .24, 'y': .481}},
        context={'source': 'phone', 'device_udid': TARGET_DEVICE, 'expected_udid': TARGET_DEVICE,
            'app_verified': True, 'location_epoch': 1, 'expected_epoch': 1,
            'gps_ack_at': 90., 'captured_at': captured})
    return frame


class SoftCalloutTests(unittest.IsolatedAsyncioTestCase):
    def controller(self):
        self.now = 100.2
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: self.now)
        c._entered = True
        c._device = SimpleNamespace(check=AsyncMock(), tap_normalized=AsyncMock())
        return c

    def second(self, c, frame):
        async def capture(**kwargs):
            self.now = frame['captured_at'] + .2
            return frame
        c._capture = AsyncMock(side_effect=capture)

    async def test_half_confidence_is_pending_not_found_or_negative(self):
        c = self.controller()
        first, second = card_frame(), card_frame(captured=101.)
        self.second(c, second)
        frame, result = await c._confirmed_map_callout(first)
        self.assertEqual(result['outcome'], 'unknown')
        self.assertEqual(result['pending_candidates'][0]['ocr_confidence'], .5)
        self.assertTrue(frame['map_callout']['dismissal_verified'])
        self.assertFalse(frame['candidate_details_type_verified'])
        self.assertEqual(frame['title_agreement']['purpose'], 'map_card_label')
        c._device.tap_normalized.assert_not_awaited()

    async def test_only_two_high_confidence_labels_certify_selected_non_target(self):
        for title in ('一般 華麗蘑菇', '一般 毒蘑菇'):
            with self.subTest(title=title):
                c = self.controller()
                first, second = card_frame(.95), card_frame(.96, 101.)
                for observed in (first, second):
                    observed['ocr']['lines'][3]['text'] = title
                self.second(c, second)
                confirmed, result = await c._confirmed_map_callout(first)
                self.assertEqual(result['outcome'], 'no_target')
                self.assertEqual(result['items'][0]['label'], title)
                self.assertFalse(result['items'][0]['target'])
                self.assertEqual(result['items'][0]['confidence'], .95)
                self.assertFalse(result['map_detail_binding_verified'])
                self.assertTrue(confirmed['map_callout']['dismissal_verified'])
                self.assertFalse(confirmed['details_evidence']['valid'])
                self.assertFalse(c._action_blocked)
                c._device.tap_normalized.assert_not_awaited()

    async def test_exact_large_map_card_uses_label_proof_not_fake_details(self):
        for kind in ('火', '水晶', '水', '毒', '電'):
            c = self.controller()
            first, second = card_frame(.99), card_frame(.99, 101.)
            for frame in (first, second):
                frame['ocr']['lines'][3]['text'] = '大 ' + kind + '蘑菇'
            self.second(c, second)
            confirmed, result = await c._confirmed_map_callout(first)
            self.assertEqual(result['outcome'], 'found')
            self.assertTrue(result['items'][0]['target'])
            self.assertTrue(result['map_callout_binding_verified'])
            self.assertFalse(result['map_detail_binding_verified'])
            self.assertFalse(confirmed['details_evidence']['valid'])
            c._device.tap_normalized.assert_not_awaited()

    async def test_card_on_unknown_or_walking_view_never_confirms(self):
        for mode in ('unknown', 'walking'):
            c = self.controller()
            first = card_frame(.99)
            first['map_view_evidence']['mode'] = mode
            self.second(c, card_frame(.99, 101.))
            with self.assertRaisesRegex(MushroomControllerError, 'callout_confirmation_unverified'):
                await c._confirmed_map_callout(first)
            c._capture.assert_not_awaited()

    async def test_stale_or_unbound_card_never_authorizes_dismissal(self):
        for case in ('stale', 'wrong_epoch', 'same_time'):
            with self.subTest(case=case):
                c = self.controller()
                first, second = card_frame(), card_frame(captured=101.)
                if case == 'stale':
                    self.now = 107.
                elif case == 'wrong_epoch':
                    second['context']['location_epoch'] = 2
                else:
                    second = card_frame(captured=100.)
                self.second(c, second)
                with self.assertRaises(MushroomControllerError):
                    await c._confirmed_map_callout(first)
                self.assertTrue(c._action_blocked)
                c._device.tap_normalized.assert_not_awaited()

    async def test_text_disagreement_on_same_card_stays_pending_but_can_dismiss(self):
        c = self.controller()
        first, second = card_frame(.99), card_frame(.99, 101.)
        first['ocr']['lines'][3]['text'] = '一般 毒蘑菇'
        second['ocr']['lines'][3]['text'] = '大 毒蘑菇'
        self.second(c, second)
        confirmed, result = await c._confirmed_map_callout(first)
        self.assertEqual(result['outcome'], 'unknown')
        self.assertEqual(result['reason'], 'callout_title_disagreement')
        self.assertFalse(confirmed['title_agreement']['verified'])
        self.assertTrue(confirmed['map_callout']['dismissal_verified'])
        self.assertIn('一般 毒蘑菇', result['pending_candidates'][0]['text'])
        self.assertFalse(c._action_blocked)
        c._device.tap_normalized.assert_not_awaited()

    async def test_changed_geometry_still_cannot_authorize_dismissal(self):
        c = self.controller()
        self.second(c, card_frame(.99, 101.))
        with patch('core.mushroom_callout.callout_dismissal_evidence', side_effect=[
                {'dismissal_eligible': True, 'title': '一般 毒蘑菇', 'box': {'x': .1, 'y': .2, 'width': .2, 'height': .1}},
                {'dismissal_eligible': True, 'title': '大 毒蘑菇', 'box': {'x': .2, 'y': .2, 'width': .2, 'height': .1}}]):
            with self.assertRaisesRegex(MushroomControllerError, 'callout_confirmation_unverified'):
                await c._confirmed_map_callout(card_frame(.99))
        self.assertTrue(c._action_blocked)

    async def test_point_three_label_can_dismiss_but_never_certifies_large_target(self):
        for title in ('一般 火蘑菇', '大 火蘑菇', '一般 毒蘑菇', '大 毒蘑菇'):
            with self.subTest(title=title):
                c = self.controller()
                first, second = card_frame(.5), card_frame(.30, 101.)
                for observed in (first, second):
                    observed['ocr']['lines'][3]['text'] = title
                self.second(c, second)
                confirmed, result = await c._confirmed_map_callout(first)
                self.assertEqual(result['outcome'], 'unknown')
                self.assertEqual(result['pending_candidates'][0]['ocr_confidence'], .30)
                self.assertTrue(confirmed['map_callout']['dismissal_verified'])
                self.assertIsNone(confirmed['map_callout']['tap'])
                self.assertFalse(confirmed['map_callout']['valid'])
                self.assertFalse(c._action_blocked)
                c._device.tap_normalized.assert_not_awaited()

    async def test_below_point_three_or_forbidden_label_cannot_dismiss(self):
        for title, confidence in (('大 火蘑菇', .29), ('參加 火蘑菇', 1.)):
            c = self.controller()
            first = card_frame(confidence)
            first['ocr']['lines'][3]['text'] = title
            with self.assertRaises(MushroomControllerError):
                await c._confirmed_map_callout(first)
            self.assertTrue(c._action_blocked)
            c._device.tap_normalized.assert_not_awaited()

    async def test_dismiss_is_one_tap_and_requires_card_background_gone(self):
        for remains in (False, True):
            c = self.controller()
            self.second(c, card_frame(captured=101.))
            frame, _ = await c._confirmed_map_callout(card_frame())
            after = deepcopy(frame)
            if not remains:
                stream = io.BytesIO()
                Image.new('RGB', (1179, 2556), (70, 170, 60)).save(stream, 'PNG')
                after['image_bytes'] = stream.getvalue()
            c._stable_map_after = AsyncMock(return_value=(after, [after, after]))
            if remains:
                with self.assertRaisesRegex(MushroomControllerError, 'callout_dismissal_unverified'):
                    await c._dismiss_map_callout(frame)
                self.assertTrue(c._action_blocked)
            else:
                result = await c._dismiss_map_callout(frame)
                self.assertTrue(result['callout_dismissal_verified'])
            c._device.tap_normalized.assert_awaited_once_with(.24, .481)

    async def test_unverified_dismissal_is_not_a_new_raw_tap_api(self):
        c = self.controller()
        with self.assertRaisesRegex(MushroomControllerError, 'callout_dismissal_unverified'):
            await c._dismiss_map_callout(card_frame())
        c._device.tap_normalized.assert_not_awaited()

    async def test_dismissal_cannot_switch_to_walking_map(self):
        c = self.controller()
        self.second(c, card_frame(captured=101.))
        frame, _ = await c._confirmed_map_callout(card_frame())
        after = deepcopy(frame)
        after['map_view_evidence']['mode'] = 'walking'
        stream = io.BytesIO()
        Image.new('RGB', (1179, 2556), (70, 170, 60)).save(stream, 'PNG')
        after['image_bytes'] = stream.getvalue()
        c._stable_map_after = AsyncMock(return_value=(after, [after, after]))
        with self.assertRaisesRegex(MushroomControllerError, 'callout_dismissal_unverified'):
            await c._dismiss_map_callout(frame)
        self.assertTrue(c._action_blocked)
        c._device.tap_normalized.assert_awaited_once()

    async def test_unknown_pending_survives_safe_roundtrip(self):
        c = self.controller()
        first = card_frame()
        stable = deepcopy(first)
        candidate = stable['candidate']
        stable.update(screen_state='map', icon_candidates=[candidate],
            icon_detection={'candidates': [candidate]})
        c._capture = AsyncMock(return_value=stable)
        c._stable_map_frames = AsyncMock(return_value=(stable, [stable, stable]))
        c.probe_candidate = AsyncMock(return_value=first)
        c._confirmed_details = AsyncMock(return_value=(first, {'outcome': 'unknown',
            'reason': 'callout_label_low_confidence', 'pending_candidates': [
                {'candidate': candidate, 'label': '一般 華麗蘑菇', 'ocr_confidence': .5}]}))
        c._return_to_map = AsyncMock(return_value=stable)
        with patch('core.mushroom_controller.is_calibrated', return_value=True), \
                patch('core.mushroom_controller.candidate_policy', return_value=(.47, 3)):
            report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=90.)
        self.assertEqual(report['result']['reason'], 'candidate_details_unverified')
        self.assertEqual(report['result']['pending_candidates'][0]['ocr_confidence'], .5)
        self.assertTrue(report['evidence']['navigation_roundtrip_verified'])
        self.assertFalse(c._action_blocked)

    async def test_closed_health_codes_are_preserved_but_unknown_errors_not_leaked(self):
        # active_app_mismatch is intentionally non-terminal and has dedicated
        # read-only recovery tests. Other health faults remain fail-closed.
        for cause, expected in (('device_locked_or_unknown', 'device_locked_or_unknown'),
                ('secret connection payload', 'controller_check_failed')):
            c = self.controller()
            c._device.check.side_effect = RuntimeError(cause)
            with self.assertRaisesRegex(MushroomControllerError, '^' + expected + '$'):
                await c.check()
            self.assertEqual(c.diagnostics['controller_wait_reason'], expected)

    async def test_target_not_published_when_card_dismissal_fails(self):
        c = self.controller()
        first = card_frame(.99)
        first['ocr']['lines'][3]['text'] = '大 電蘑菇'
        stable = deepcopy(first)
        candidate = stable['candidate']
        stable.update(screen_state='map', icon_candidates=[candidate],
            icon_detection={'candidates': [candidate]})
        c._capture = AsyncMock(return_value=stable)
        c._stable_map_frames = AsyncMock(return_value=(stable, [stable, stable]))
        c.probe_candidate = AsyncMock(return_value=first)
        c._confirmed_details = AsyncMock(return_value=(first, {'outcome': 'found',
            'items': [{'type': 'electric', 'size': 'large', 'target': True}]}))
        c._return_to_map = AsyncMock(side_effect=MushroomControllerError('callout_dismissal_unverified'))
        with patch('core.mushroom_controller.is_calibrated', return_value=True), \
                patch('core.mushroom_controller.candidate_policy', return_value=(.47, 3)):
            report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=90.)
        self.assertEqual(report['result']['outcome'], 'unknown')
        self.assertEqual(report['result']['reason'], 'callout_dismissal_unverified')
        self.assertIsNot(report['evidence'].get('navigation_roundtrip_verified'), True)
        self.assertTrue(c._action_blocked)


class CalloutRoiTests(unittest.IsolatedAsyncioTestCase):
    async def test_navigation_roi_keeps_real_confidence_and_requires_agreement(self):
        for bad in (None, 'different', 'low', 'dimensions'):
            frame = card_frame(.3)
            original = deepcopy(frame['ocr'])
            line = deepcopy(original['lines'][3])
            line['confidence'] = .5
            response = {'width': 1179, 'height': 2556, 'lines': [line]}
            second = deepcopy(response)
            if bad == 'different':
                second['lines'][0]['text'] = '大 火蘑菇'
            elif bad == 'low':
                second['lines'][0]['confidence'] = .44
            elif bad == 'dimensions':
                second['width'] = 100
            with patch('core.mushroom_observer._run_ocr_helper',
                    new=AsyncMock(side_effect=[response, second])):
                result, diag = await _refine_callout_title_from_path(original,
                    data=frame['image_bytes'], path=Path('unused.png'),
                    metadata={'width': 1179, 'height': 2556, 'screenshot_hash': 'a' * 64}, helper='unused')
            if bad:
                self.assertEqual(result, original)
                self.assertEqual(diag['status'], 'unverified')
            else:
                self.assertEqual(result['lines'][3]['confidence'], .5)
                self.assertEqual(diag['agreement_count'], 2)
                self.assertEqual(diag['original']['confidence'], .3)


if __name__ == '__main__':
    unittest.main()
