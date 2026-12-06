"""Radar pacing fixes from device run 1d626038 (no taps, no extra GPS)."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.mushroom_controller import (ManagedMushroomController, MushroomControllerError, TARGET_DEVICE,
                                      SPARSE_DECIDE_AFTER_ACK_SECONDS)
from tests.test_mushroom_sparse_map import frame as sparse_frame


def map_frame(name, at=1000.0, anchors=()):
    return {"frame_hash": name, "screenshot_hash": name, "screen_state": "map", "captured_at": at,
            "image_bytes": name.encode(), "icon_candidates": [], "map_view_evidence": {"mode": "birdseye"},
            "icon_detection": {"screen_state": "map", "candidates": [], "diagnostics": {"marked_objects": [
                {"marker_bbox": {"x": x, "y": y, "width": .02, "height": .01}} for x, y in anchors]}}}


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class SparseEarlyDecisionTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, frames, *, radar=True, now=1000.0):
        clock = Clock(now)
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=clock)
        c.read_only_scan = radar
        c._phone_frame_reason = lambda *args, **kwargs: None
        queue = list(frames)

        async def capture(**_kwargs):
            c._last_frame = queue.pop(0)
            return c._last_frame
        c._capture = AsyncMock(side_effect=capture)
        return c

    def sparse(self, name, at):
        f = sparse_frame(name)
        f["captured_at"] = at
        return f

    async def test_three_sparse_frames_after_the_old_map_is_gone_decide_early(self):
        ack = 1000.0
        late = ack + SPARSE_DECIDE_AFTER_ACK_SECONDS
        frames = [self.sparse("s1", late - 1), self.sparse("s2", late), self.sparse("s3", late + 1)]
        c = self.controller(frames[1:])
        with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()), \
                self.assertRaisesRegex(MushroomControllerError, "map_frame_not_stable"):
            await c._stable_map_frames(point={}, epoch=1, gps_ack_at=ack, first=frames[0])
        self.assertEqual(c._capture.await_count, 2)
        self.assertEqual(c.diagnostics["map_stability"]["result"], "sparse_early")

    async def test_sparse_frames_soon_after_the_ack_keep_waiting(self):
        # The old (sparse) map can persist ~8-10 s after the ACK.
        ack = 1000.0
        frames = [self.sparse(f"s{i}", ack + 5 + i) for i in range(9)]
        c = self.controller(frames[1:])
        with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()), \
                self.assertRaisesRegex(MushroomControllerError, "map_frame_not_stable"):
            await c._stable_map_frames(point={}, epoch=1, gps_ack_at=ack, first=frames[0])
        # 5..10 s are too early; the run of three ends at 11+ s.
        self.assertGreater(c._capture.await_count, 3)

    async def test_before_gps_sparse_is_decided_without_the_full_loop(self):
        frames = [self.sparse(f"s{i}", 1000.0 + i) for i in range(9)]
        c = self.controller(frames[1:])
        with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()), \
                self.assertRaises(MushroomControllerError):
            await c._stable_map_frames(point={}, epoch=1, gps_ack_at=None, first=frames[0])
        self.assertEqual(c._capture.await_count, 2)

    async def test_verified_mode_keeps_the_full_loop(self):
        frames = [self.sparse(f"s{i}", 1020.0 + i) for i in range(9)]
        c = self.controller(frames[1:], radar=False)
        with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()), \
                self.assertRaises(MushroomControllerError):
            await c._stable_map_frames(point={}, epoch=1, gps_ack_at=1000.0, first=frames[0])
        self.assertEqual(c._capture.await_count, 8)


class ReloadSparseFrameTests(unittest.IsolatedAsyncioTestCase):
    """Recording 13a66105: a road-less frame during the reload is not a map
    to stabilise on; the anchor wait continues (radar only)."""

    def controller(self, frames, now):
        clock = Clock(now)
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=clock)
        c.read_only_scan = True
        c._phone_frame_reason = lambda *args, **kwargs: None
        queue = list(frames)

        async def capture(**_kwargs):
            c._last_frame = queue.pop(0)
            clock.value = c._last_frame["captured_at"]
            return c._last_frame
        c._capture = AsyncMock(side_effect=capture)

        async def no_wait(*_):
            return None
        c._wait_for_empty_map_poll = AsyncMock(side_effect=no_wait)
        return c, clock

    def sparse(self, name, at):
        f = sparse_frame(name)
        f["captured_at"] = at
        return f

    async def test_reload_flash_keeps_waiting_for_anchors(self):
        ack = 1000.0
        two = [(.3, .4), (.6, .7)]
        frames = [self.sparse("s1", ack + 7.8), map_frame("m0", ack + 9.0),
                  map_frame("m1", ack + 10.0, two), map_frame("m2", ack + 11.0, two), map_frame("m3", ack + 12.0, two)]
        c, _ = self.controller(frames[1:], ack + 7.8)
        c._before_move_frame = map_frame("before", ack - 1, [(.1, .1)])
        with patch("core.mushroom_controller._map_distance", return_value=0.0):
            current, evidence = await c._wait_for_empty_map_candidate(
                first=frames[0], point={}, epoch=1, gps_ack_at=ack, stop_requested=lambda: False, radar=True)
        self.assertEqual(evidence["candidate_wait_mode"], "anchors_settled")
        self.assertEqual(current["frame_hash"], "m3")

    async def test_late_sparse_run_is_decided_inside_the_wait(self):
        ack = 1000.0
        frames = [self.sparse(f"s{i}", ack + 8.0 + i) for i in range(6)]
        c, _ = self.controller(frames[1:], ack + 8.0)
        with self.assertRaisesRegex(MushroomControllerError, "map_frame_not_stable"):
            await c._wait_for_empty_map_candidate(
                first=frames[0], point={}, epoch=1, gps_ack_at=ack, stop_requested=lambda: False, radar=True)
        # 8, 9, 10 s are too early; 11, 12 s complete a late run of three.
        self.assertLessEqual(c._capture.await_count, 4)

    async def test_other_non_map_screens_still_pass_through(self):
        ack = 1000.0
        card = sparse_frame("card", rejection="white_detail_panel")
        card["captured_at"] = ack + 9.0
        c, _ = self.controller([card], ack + 8.0)
        _current, evidence = await c._wait_for_empty_map_candidate(
            first=map_frame("m", ack + 8.0), point={}, epoch=1, gps_ack_at=ack, stop_requested=lambda: False,
            radar=True)
        self.assertEqual(evidence["candidate_wait_mode"], "non_map_passthrough")


class MapRefreshedTests(unittest.TestCase):
    def setUp(self):
        self.c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1000.0)
        self.same = patch("core.mushroom_controller._map_distance", return_value=0.0)
        self.same.start()
        self.addCleanup(self.same.stop)

    def test_look_alike_map_after_a_sparse_screen_is_a_reload(self):
        self.assertTrue(self.c._map_refreshed(sparse_frame("before"), map_frame("after", anchors=[(.5, .5)])))

    def test_disjoint_anchors_are_a_reload(self):
        before = map_frame("before", anchors=[(.2, .3), (.7, .6)])
        self.assertTrue(self.c._map_refreshed(before, map_frame("after", anchors=[(.4, .45)])))

    def test_shared_or_missing_anchors_are_not_proof(self):
        before = map_frame("before", anchors=[(.2, .3), (.7, .6)])
        for anchors in ([(.2, .3)], [(.21, .31), (.5, .5)]):
            with self.subTest(anchors=anchors):
                self.assertFalse(self.c._map_refreshed(before, map_frame("after", anchors=anchors)))
        # Two empty look-alike maps prove nothing.
        self.assertFalse(self.c._map_refreshed(map_frame("b"), map_frame("a")))

    def test_anchors_vanishing_or_appearing_as_a_whole_are_a_reload(self):
        # Recording 13a66105: field maps with no image change.
        anchored = map_frame("anchored", anchors=[(.2, .3), (.7, .6)])
        self.assertTrue(self.c._map_refreshed(anchored, map_frame("empty")))
        self.assertTrue(self.c._map_refreshed(map_frame("empty"), anchored))

    def test_sparse_after_screen_is_never_a_verified_reload(self):
        self.assertFalse(self.c._map_refreshed(sparse_frame("before"), sparse_frame("after")))


class PreGpsReuseTests(unittest.IsolatedAsyncioTestCase):
    async def test_sparse_observation_is_the_next_pre_gps_proof(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1003.0)
        c.read_only_scan = True
        sparse = sparse_frame("s")
        sparse.update(captured_at=1000.0, sparse_map=True)
        c._radar_clear_frame = sparse
        c._capture = AsyncMock(side_effect=AssertionError("no capture expected"))
        ready = await c.before_move(point={}, epoch=1)
        self.assertEqual(ready["prepare_reason"], "sparse_map_reused")
        self.assertIsNone(c._before_move_fingerprint)
        self.assertIs(c._before_move_frame, sparse)
        self.assertIsNone(c._radar_clear_frame)  # single use

    async def test_stale_sparse_proof_is_not_reused(self):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1030.0)
        c.read_only_scan = True
        sparse = sparse_frame("s")
        sparse.update(captured_at=1000.0, sparse_map=True)
        c._radar_clear_frame = sparse
        c._capture = AsyncMock(side_effect=MushroomControllerError("screenshot_failed"))
        with self.assertRaises(MushroomControllerError):
            await c.before_move(point={}, epoch=1)
        c._capture.assert_awaited()


class CaptureCheckReuseTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, *, radar, clock):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=clock)
        c.read_only_scan = radar
        c.check = AsyncMock()
        c._device = SimpleNamespace(screen=SimpleNamespace(get_screenshot=AsyncMock(return_value=b"png")))
        return c

    async def run_capture(self, c):
        meta = {"width": 1179, "height": 2556, "screenshot_hash": "h"}
        with patch("core.mushroom_controller.image_metadata", return_value=meta), \
                patch("core.mushroom_controller._blank_screenshot", return_value=False), \
                patch("core.mushroom_controller.inspect_screen", AsyncMock(return_value={})):
            try:
                await c._capture(point={}, epoch=1, gps_ack_at=None, mode="map")
            except Exception:
                pass  # frame assembly is not under test; only the checks are

    async def test_radar_reuses_a_recent_post_check(self):
        clock = Clock(1000.0)
        c = self.controller(radar=True, clock=clock)
        c._last_check_ok_at = 999.5
        await self.run_capture(c)
        self.assertEqual(c.check.await_count, 1)  # post-screenshot check only

    async def test_old_check_or_verified_mode_checks_twice(self):
        for radar, last in ((True, 998.5), (False, 999.9), (True, None)):
            with self.subTest(radar=radar, last=last):
                c = self.controller(radar=radar, clock=Clock(1000.0))
                c._last_check_ok_at = last
                await self.run_capture(c)
                self.assertEqual(c.check.await_count, 2)


if __name__ == "__main__":
    unittest.main()
