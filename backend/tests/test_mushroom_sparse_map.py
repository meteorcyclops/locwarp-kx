"""Empty rural maps (no roads) are visited and recorded, never a scan stop."""
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE
from tests.test_mushroom_resilient_scan import FakeClock, MemoryStore, RadarObserver, make_service, start_plan


def frame(name, rejection="road_network_missing", view="birdseye"):
    return {"frame_hash": name, "screenshot_hash": name, "screen_state": "unknown", "captured_at": 1000,
            "image_bytes": name.encode(), "icon_candidates": [],
            "map_view_evidence": {"mode": view},
            "icon_detection": {"screen_state": "unknown", "candidates": [],
                               "diagnostics": {"map_frame": {"rejection": rejection, "map_view": view}}}}


class SparseControllerTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, frames):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1000)
        frames = list(frames)

        async def capture(**_kwargs):
            c._last_frame = frames.pop(0)
            return c._last_frame
        c._capture = capture
        c._stable_map_frames = AsyncMock(side_effect=MushroomControllerError("map_frame_not_stable"))
        c._phone_frame_reason = lambda *args, **kwargs: None
        c.probe_candidate = AsyncMock()
        return c

    async def test_empty_map_before_gps_is_ready_without_roads(self):
        c = self.controller([frame("a"), frame("b")])
        with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()):
            ready = await c.before_move(point={}, epoch=1)
        self.assertTrue(ready["sparse_map"])
        self.assertEqual(ready["prepare_reason"], "sparse_map_ui_verified")
        self.assertIsNone(c._before_move_fingerprint)

    async def test_empty_map_before_gps_uses_the_real_binding_check(self):
        # Radar run 55d37fd2: the pre-GPS check has no ACK yet; the unmocked
        # binding check must not reject the sparse map for that.
        for radar in (True, False):
            with self.subTest(radar=radar):
                c = self.controller([frame("a"), frame("b")])
                del c._phone_frame_reason
                c.read_only_scan = radar
                with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()):
                    ready = await c.before_move(point={}, epoch=1)
                self.assertTrue(ready["sparse_map"])

    async def test_empty_map_after_gps_still_needs_frame_binding(self):
        c = self.controller([frame("a"), frame("b")])
        del c._phone_frame_reason          # frames carry no phone context
        with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()):
            self.assertIsNone(await c._sparse_map_frame(point={}, epoch=1, gps_ack_at=999.0))

    async def test_texture_less_map_is_sparse_too(self):
        c = self.controller([frame("a", "map_texture_missing"), frame("b", "map_texture_missing")])
        with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()):
            self.assertTrue((await c.before_move(point={}, epoch=1))["sparse_map"])

    async def test_other_unknown_screens_still_stop_before_gps(self):
        for rejection, view in (("compass_missing", "birdseye"), ("white_detail_panel", "birdseye"),
                                ("road_network_missing", "walking")):
            with self.subTest(rejection=rejection, view=view):
                c = self.controller([frame("a", rejection, view), frame("b", rejection, view)])
                with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()), \
                        self.assertRaisesRegex(MushroomControllerError, "map_frame_not_stable"):
                    await c.before_move(point={}, epoch=1)

    async def test_flicker_to_a_card_is_not_sparse(self):
        c = self.controller([frame("a"), frame("b", "white_detail_panel")])
        with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()), \
                self.assertRaisesRegex(MushroomControllerError, "map_frame_not_stable"):
            await c.before_move(point={}, epoch=1)

    async def test_empty_map_after_gps_is_an_unknown_without_any_tap(self):
        for label_mode in (False, True):
            with self.subTest(label_mode=label_mode):
                c = self.controller([frame("a"), frame("b")])
                c.label_collection = label_mode
                with patch("core.mushroom_controller.asyncio.sleep", AsyncMock()):
                    report = await c.inspect_candidates(point={}, epoch=1, gps_ack_at=999)
                self.assertEqual(report["result"]["reason"], "sparse_map_no_roads")
                self.assertTrue(report["evidence"]["sparse_map"])
                self.assertFalse(report["evidence"]["radar_observation_verified"])
                c.probe_candidate.assert_not_awaited()


class SparseObserver(RadarObserver):
    async def inspect_candidates(self, **kwargs):
        report = await super().inspect_candidates(**kwargs)
        report["result"] = {"outcome": "unknown", "reason": "sparse_map_no_roads", "items": [],
                            "density_count": None}
        report["evidence"].update(sparse_map=True, radar_observation_verified=False)
        return report


class SparseSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_run_of_empty_maps_does_not_end_the_scan(self):
        for mode in ("radar", "label"):
            with self.subTest(mode=mode):
                clock = FakeClock()
                observer = SparseObserver(clock, advance_per_observation=60)
                service = make_service(clock, observer, store=MemoryStore())
                service.has_calibration = lambda _udid: True
                await start_plan(service, cities=3, search_mode=mode, max_unknown_streak=1, duration=400)
                status = service.status()
                self.assertGreaterEqual(status["visited_count"], 5)
                self.assertNotEqual(status["reason"], "too_many_unknown_frames")
                self.assertEqual(len(service._test_writes), status["visited_count"])


if __name__ == "__main__":
    unittest.main()
