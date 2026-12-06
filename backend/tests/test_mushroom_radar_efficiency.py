"""Radar efficiency from recording 1886ea50: reuse the clear observation, skip legacy windows."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.mushroom_controller import ManagedMushroomController, TARGET_DEVICE, PRE_GPS_REUSE_SECONDS


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


def clear_frame(captured_at):
    return {"frame_hash": "a" * 64, "screen_state": "map", "captured_at": captured_at, "image_bytes": b"x",
            "map_fingerprint": "f" * 64, "map_view_evidence": {"mode": "birdseye"}}


class PreGpsReuseTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, now, *, radar=True):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=Clock(now))
        c.read_only_scan = radar
        c._capture = AsyncMock(side_effect=AssertionError("captured"))
        return c

    async def test_fresh_clear_observation_is_the_pre_gps_proof_once(self):
        c = self.controller(1000)
        c._radar_clear_frame = clear_frame(1000 - PRE_GPS_REUSE_SECONDS + 1)
        ready = await c.before_move(point={}, epoch=2)
        self.assertEqual(ready["prepare_reason"], "observation_frames_reused")
        self.assertTrue(ready["radar_map_ready"])
        self.assertEqual(c._before_move_fingerprint, "f" * 64)
        c._capture.assert_not_awaited()
        self.assertIsNone(c._radar_clear_frame)          # single use
        with self.assertRaisesRegex(AssertionError, "captured"):
            await c.before_move(point={}, epoch=3)

    async def test_stale_or_verified_mode_captures_again(self):
        for radar, age in ((True, PRE_GPS_REUSE_SECONDS + 1), (False, 1)):
            with self.subTest(radar=radar, age=age):
                c = self.controller(1000, radar=radar)
                c._radar_clear_frame = clear_frame(1000 - age)
                with self.assertRaisesRegex(AssertionError, "captured"):
                    await c.before_move(point={}, epoch=2)


class LegacyWindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_inspect_screen_passes_the_legacy_switch(self):
        from core import mushroom_observer
        seen = []

        def detect(data, *, legacy=True):
            seen.append(legacy)
            return {"screen_state": "map", "candidates": []}
        with patch("core.mushroom_icons.detect_element_icons", detect), \
                patch.object(mushroom_observer, "image_metadata", lambda data: {"width": 1, "height": 1}):
            await mushroom_observer.inspect_screen(b"x", mode="map", legacy=False)
            await mushroom_observer.inspect_screen(b"x", mode="map")
        self.assertEqual(seen, [False, True])

    def test_marker_only_detection_keeps_the_same_candidates(self):
        from tests.test_mushroom_marker_model import REFERENCES
        from core.mushroom_icons import detect_element_icons
        paths = [p for p in REFERENCES.values() if p.exists()]
        if not paths:
            self.skipTest("reference screenshots unavailable")
        for path in paths:
            data = path.read_bytes()
            full, fast = detect_element_icons(data), detect_element_icons(data, legacy=False)
            self.assertEqual(fast["candidates"], full["candidates"])
            self.assertTrue(fast["diagnostics"]["legacy_archive"]["skipped"])


if __name__ == "__main__":
    unittest.main()
