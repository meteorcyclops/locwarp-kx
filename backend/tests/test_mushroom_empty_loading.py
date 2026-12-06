import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.mushroom_controller import ManagedMushroomController, TARGET_DEVICE


def frame(candidates=(), captured_at=1000, *, frame_hash='fixture', mode='birdseye', state='map'):
    return {'frame_hash': frame_hash, 'screen_state': state, 'captured_at': captured_at,
        'image_bytes': frame_hash.encode(), 'map_view_evidence': {'mode': mode},
        'icon_candidates': list(candidates), 'icon_detection': {'candidates': list(candidates)}}


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class EmptyLoadingTests(unittest.IsolatedAsyncioTestCase):
    async def inspect(self, frames, ack=990, now=1000, *, wait=None, max_polls=None,
                      stop_requested=None, stable_results=None, poll=2.0):
        clock = Clock(now)
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=clock)
        c._capture = AsyncMock(side_effect=frames)
        final = frames[-1]
        if stable_results is None:
            c._stable_map_frames = AsyncMock(return_value=(final, [final, final]))
        else:
            c._stable_map_frames = AsyncMock(side_effect=stable_results)
        c._phone_frame_reason = lambda *args, **kwargs: None
        if wait is None:
            async def advance(seconds, stop_requested):
                clock.value += seconds
            wait = AsyncMock(side_effect=advance)
        c._wait_for_empty_map_poll = wait
        stop_requested = stop_requested or (lambda: False)
        from unittest.mock import patch
        # These cases pin the historical 2 s poll rhythm; dense polling has
        # its own anchor tests below.
        with patch('core.mushroom_controller.EMPTY_MAP_POLL_SECONDS', poll), \
                patch('core.mushroom_controller.EMPTY_MAP_MAX_POLLS', 8 if max_polls is None else max_polls):
            result = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=ack,
                                                stop_requested=stop_requested)
        return c, wait, result, clock

    async def test_candidate_at_plus_11_exits_before_plus_15_then_stabilizes(self):
        c, wait, report, clock = await self.inspect([
            frame(captured_at=999),
            frame([{'type': 'fire'}], captured_at=1001, frame_hash='mushroom'),
        ], ack=990, now=999)
        self.assertEqual(c._capture.await_count, 2)
        self.assertEqual(wait.await_count, 1)
        self.assertEqual(clock.value, 1001)
        self.assertEqual(c._stable_map_frames.call_count, 1)
        self.assertEqual(c._stable_map_frames.call_args.kwargs['first']['icon_candidates'], [{'type': 'fire'}])
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'early_candidate')
        self.assertEqual(report['evidence']['early_candidate_at'], 1001)
        self.assertEqual(report['evidence']['empty_wait_seconds'], 11)

    async def test_existing_candidate_does_not_pay_empty_grace(self):
        c, wait, report, _ = await self.inspect([frame([{'type': 'fire'}])], ack=990)
        self.assertEqual(wait.await_count, 0)
        self.assertEqual(c._capture.await_count, 1)
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'initial_candidates')

    async def test_late_empty_map_never_repeats_grace(self):
        c, wait, report, _ = await self.inspect([frame()], ack=980)
        self.assertEqual(wait.await_count, 0)
        self.assertEqual(c._capture.await_count, 1)
        self.assertEqual(report['result']['outcome'], 'no_target')
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'late_empty_no_wait')

    async def test_empty_map_reaches_original_deadline(self):
        c, wait, report, clock = await self.inspect([
            frame(captured_at=999),
            frame(captured_at=1001, frame_hash='road-1'),
            frame(captured_at=1003, frame_hash='road-2'),
            frame(captured_at=1005, frame_hash='road-3'),
        ], ack=990, now=999)
        self.assertEqual(c._capture.await_count, 4)
        self.assertEqual(clock.value, 1005)
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'deadline_empty')
        self.assertEqual(report['evidence']['empty_wait_seconds'], 15)
        self.assertEqual(report['evidence']['empty_wait_polls'], 3)

    async def test_settled_anchors_end_the_wait_early(self):
        def anchored(name, at, markers):
            f = frame(captured_at=at, frame_hash=name)
            f['icon_detection']['diagnostics'] = {'marked_objects': [
                {'marker_bbox': {'x': x, 'y': y, 'width': .03, 'height': .014}} for x, y in markers]}
            return f
        two = [(.3, .4), (.6, .7)]
        c, wait, report, clock = await self.inspect([
            anchored('first', 995.5, two), anchored('poll-1', 997.5, two), anchored('poll-2', 999.5, two),
        ], ack=990, now=995.5)
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'anchors_settled')
        # 2 s apart: the anchor set held for EMPTY_MAP_ANCHOR_STABLE_SECONDS.
        self.assertEqual(c._capture.await_count, 2)
        self.assertLess(report['evidence']['empty_wait_seconds'], 15)

    async def test_dense_polls_wait_while_mushrooms_still_appear(self):
        def anchored(name, at, markers):
            f = frame(captured_at=at, frame_hash=name)
            f['icon_detection']['diagnostics'] = {'marked_objects': [
                {'marker_bbox': {'x': x, 'y': y, 'width': .03, 'height': .014}} for x, y in markers]}
            return f
        one, two = [(.3, .4)], [(.3, .4), (.6, .7)]
        times = [997.0 + 1.4 * i for i in range(8)]
        # One anchor for 1.4 s, then a second appears: settle only after the
        # two-anchor set has held for 2.5 s.
        frames = [anchored(f'p{i}', t, one if i < 2 else two) for i, t in enumerate(times)]
        c, wait, report, clock = await self.inspect(frames, ack=990, now=997.0, poll=1.4)
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'anchors_settled')
        self.assertGreaterEqual(report['evidence']['empty_wait_seconds'], times[2] + 2.5 - 990)

    async def test_changing_or_missing_anchors_keep_the_full_wait(self):
        def anchored(name, at, markers):
            f = frame(captured_at=at, frame_hash=name)
            f['icon_detection']['diagnostics'] = {'marked_objects': [
                {'marker_bbox': {'x': x, 'y': y, 'width': .03, 'height': .014}} for x, y in markers]}
            return f
        c, wait, report, clock = await self.inspect([
            anchored('first', 995.5, [(.3, .4)]), anchored('p1', 997.5, [(.3, .4), (.6, .7)]),
            anchored('p2', 999.5, []), anchored('p3', 1001.5, []), anchored('p4', 1003.5, []),
            anchored('p5', 1005.5, []),
        ], ack=990, now=995.5)
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'deadline_empty')

    async def test_candidate_at_deadline_is_not_marked_early(self):
        c, _, report, clock = await self.inspect([
            frame(captured_at=999),
            frame(captured_at=1001, frame_hash='road-1'),
            frame(captured_at=1003, frame_hash='road-2'),
            frame([{'type': 'fire'}], captured_at=1005, frame_hash='mushroom'),
        ], ack=990, now=999)
        self.assertEqual(c._capture.await_count, 4)
        self.assertEqual(clock.value, 1005)
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'candidate_at_deadline')
        self.assertIsNone(report['evidence']['early_candidate_at'])
        self.assertEqual(report['evidence']['empty_wait_seconds'], 15)

    async def test_changed_road_without_candidate_still_waits(self):
        c, _, report, _ = await self.inspect([
            frame(captured_at=999),
            frame(captured_at=1001, frame_hash='road-1'),
            frame(captured_at=1003, frame_hash='road-2'),
            frame(captured_at=1005, frame_hash='road-3'),
        ], ack=990, now=999)
        self.assertEqual(c._capture.await_count, 4)
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'deadline_empty')

    async def test_cancel_during_empty_wait_does_not_capture_again(self):
        cancelled = {'value': False}

        async def cancel(seconds, stop_requested):
            cancelled['value'] = True

        c, _, report, _ = await self.inspect([frame(), frame()], wait=cancel,
                                              stop_requested=lambda: cancelled['value'])
        self.assertEqual(c._capture.await_count, 1)
        self.assertEqual(c._stable_map_frames.call_count, 0)
        self.assertEqual(report['result']['outcome'], 'unknown')
        self.assertEqual(report['result']['reason'], 'stopped_before_capture')

    async def test_poll_bound_empty_is_unknown_not_no_target(self):
        frames = [frame(frame_hash='initial'), frame(frame_hash='poll-1'), frame(frame_hash='poll-2')]

        async def frozen(seconds, stop_requested):
            return None

        c, _, report, _ = await self.inspect(frames, ack=990, now=1000,
                                              max_polls=2, wait=frozen)
        self.assertEqual(c._capture.await_count, 3)
        self.assertEqual(report['result']['outcome'], 'unknown')
        self.assertEqual(report['result']['reason'], 'map_load_wait_unverified')
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'poll_bound_empty')
        self.assertFalse(report['evidence']['empty_wait_verified'])
        self.assertEqual(report['evidence']['empty_wait_unverified_reason'], 'poll_bound')

    async def test_frozen_clock_hits_fixed_poll_bound(self):
        frames = [frame(frame_hash='initial'), frame(frame_hash='poll-1'), frame(frame_hash='poll-2')]
        async def frozen(seconds, stop_requested):
            return None

        c, _, report, clock = await self.inspect(frames, ack=990, now=1000, max_polls=2, wait=frozen)
        self.assertEqual(c._capture.await_count, 3)
        self.assertEqual(clock.value, 1000)
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'poll_bound_empty')
        self.assertEqual(report['evidence']['empty_wait_polls'], 2)

    async def test_early_candidate_disappearing_in_stable_frame_waits_to_deadline(self):
        empty_stable = frame(captured_at=1001, frame_hash='stable-empty')
        retry_empty = frame(captured_at=1005, frame_hash='retry-empty')
        c, wait, report, clock = await self.inspect([
            frame(captured_at=999),
            frame([{'type': 'fire'}], captured_at=1001, frame_hash='mushroom'),
            retry_empty,
        ], ack=990, now=999,
            stable_results=[
                (empty_stable, [empty_stable, empty_stable]),
                (retry_empty, [retry_empty, retry_empty]),
            ])
        self.assertEqual(c._capture.await_count, 3)
        self.assertEqual(c._stable_map_frames.call_count, 2)
        self.assertEqual(wait.await_count, 2)
        self.assertEqual(clock.value, 1005)
        self.assertEqual(report['result']['outcome'], 'no_target')
        self.assertTrue(report['evidence']['candidate_retry_after_empty'])
        self.assertEqual(report['evidence']['candidate_retry_at'], 1005)

    async def test_unknown_layout_cannot_trigger_view_or_loading_actions(self):
        first = frame()
        first['map_view_evidence'] = {'mode': 'unknown'}
        c, wait, _, _ = await self.inspect([first], 990)
        self.assertEqual(wait.await_count, 0)
        self.assertEqual(c._capture.await_count, 1)


class SettlePollStabilityTests(unittest.IsolatedAsyncioTestCase):
    """The settle polls are the stability proof; no extra capture after them."""

    def controller(self, clock):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=clock)
        c._map_fingerprint = staticmethod(lambda f: f.get('fp'))
        c._phone_frame_reason = lambda *args, **kwargs: None
        c._capture_record = staticmethod(lambda f: {'frame_hash': f['frame_hash']})
        c._capture = AsyncMock(side_effect=AssertionError('no new capture expected'))
        return c

    def pair(self, fp_prior='a', fp_current='a', t0=1000.0, t1=1001.0):
        prior = frame(captured_at=t0, frame_hash='prior')
        current = frame(captured_at=t1, frame_hash='current')
        prior['fp'], current['fp'] = fp_prior, fp_current
        return prior, current

    async def test_matching_pair_is_reused(self):
        c = self.controller(Clock(1001.5))
        prior, current = self.pair()
        from unittest.mock import patch
        with patch('core.mushroom_controller._map_distance', lambda x, y: 0.0 if x['fp'] == y['fp'] else 1.0):
            result, frames = await c._stable_map_frames(point={}, epoch=1, gps_ack_at=990, first=current,
                                                        prior=prior)
        self.assertIs(result, current)
        self.assertEqual([f['frame_hash'] for f in frames], ['prior', 'current'])
        self.assertEqual(c.diagnostics['map_stability']['source'], 'settle_polls')
        c._capture.assert_not_awaited()

    async def test_changed_or_out_of_order_pair_falls_back_to_capture(self):
        for prior, current in (self.pair(fp_current='b'), self.pair(t0=1001.0, t1=1000.0)):
            c = self.controller(Clock(1001.5))
            again = frame(captured_at=1001.6, frame_hash='again')
            again['fp'] = current['fp']
            c._capture = AsyncMock(return_value=again)
            from unittest.mock import patch
            with patch('core.mushroom_controller.asyncio.sleep', AsyncMock()), \
                    patch('core.mushroom_controller._map_distance',
                          lambda x, y: 0.0 if x['fp'] == y['fp'] else 1.0):
                result, frames = await c._stable_map_frames(point={}, epoch=1, gps_ack_at=990,
                                                            first=current, prior=prior)
            self.assertIs(result, again)
            c._capture.assert_awaited()

    async def test_binding_failure_on_prior_still_raises(self):
        from core.mushroom_controller import MushroomControllerError
        c = self.controller(Clock(1001.5))
        c._phone_frame_reason = lambda f, **kw: 'frame_epoch_mismatch' if f['frame_hash'] == 'prior' else None
        prior, current = self.pair()
        with self.assertRaises(MushroomControllerError):
            await c._stable_map_frames(point={}, epoch=1, gps_ack_at=990, first=current, prior=prior)

    async def test_settled_wait_hands_its_last_poll_to_stability(self):
        def anchored(name, at):
            f = frame(captured_at=at, frame_hash=name)
            f['icon_detection']['diagnostics'] = {'marked_objects': [
                {'marker_bbox': {'x': .3, 'y': .4, 'width': .03, 'height': .014}}]}
            return f
        clock = Clock(995.5)
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=clock)
        frames = [anchored('first', 995.5), anchored('p1', 997.5), anchored('p2', 999.5)]
        c._capture = AsyncMock(side_effect=frames)
        c._stable_map_frames = AsyncMock(return_value=(frames[-1], frames[-2:]))
        c._phone_frame_reason = lambda *args, **kwargs: None

        async def advance(seconds, stop_requested):
            clock.value += 2.0
        c._wait_for_empty_map_poll = AsyncMock(side_effect=advance)
        report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=990, stop_requested=lambda: False)
        self.assertEqual(report['evidence']['candidate_wait_mode'], 'anchors_settled')
        self.assertNotIn('_stable_prior', report['evidence'])
        # Settled at p1 (stable for 2 s): its predecessor is the proof pair.
        self.assertEqual(c._stable_map_frames.call_args.kwargs['prior']['frame_hash'], 'first')
