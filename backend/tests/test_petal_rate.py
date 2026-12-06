"""Measured planting rate (petals per minute) and its per-speed comparison.

The player asked whether 18 m/s is the most efficient planting speed
(2026-10-24).  The rate comes from the current flower's falling count.
"""

import json
import tempfile
import unittest
from pathlib import Path

from core.petal_rate import PlantingRate
from core.petal_service import DEVICE_UDID, PetalService, close_petal_file_logging
from test_petal_service import _FakeProcess


def feed(rate, *, start=0.0, seconds=360, every=2, flower="紅色花瓣", count=400, per_minute=10.0,
         speed=18.0, overrides=None):
    """Samples every ``every`` seconds; ``overrides`` maps second -> forced count."""
    for second in range(0, seconds + 1, every):
        remaining = count - int(second * per_minute / 60)
        if overrides and second in overrides:
            remaining = overrides[second]
        rate.observe(start + second, flower, remaining, speed)
    return count - int(seconds * per_minute / 60)


class PlantingRateTests(unittest.TestCase):
    def test_steady_planting_gives_the_rate_and_its_speed(self):
        rate = PlantingRate()
        feed(rate)
        snapshot = rate.snapshot()
        self.assertAlmostEqual(snapshot["per_minute"], 10.0, delta=0.3)
        self.assertEqual(snapshot["speed_mps"], 18)
        self.assertEqual([b["speed_mps"] for b in snapshot["by_speed"]], [18])
        self.assertAlmostEqual(snapshot["by_speed"][0]["minutes"], 6.0, delta=0.2)

    def test_the_live_rate_waits_for_two_minutes(self):
        rate = PlantingRate()
        feed(rate, seconds=90)
        self.assertIsNone(rate.snapshot()["per_minute"])

    def test_single_misreads_neither_move_the_rate_nor_restart_it(self):
        segments = []
        rate = PlantingRate(on_segment=segments.append)
        feed(rate, overrides={100: 900, 200: 3, 360: 999})
        snapshot = rate.snapshot()
        self.assertAlmostEqual(snapshot["per_minute"], 10.0, delta=0.4)
        # A restart at second 100 would leave under 4.5 minutes in the segment.
        self.assertGreater(snapshot["by_speed"][0]["minutes"], 5.5)
        self.assertEqual(segments, [])

    def test_a_refill_restarts_measuring_and_keeps_the_part_before_it(self):
        segments = []
        rate = PlantingRate(on_segment=segments.append)
        left = feed(rate, seconds=180)
        feed(rate, start=182, seconds=60, count=left + 200)
        self.assertEqual(len(segments), 1)
        self.assertAlmostEqual(segments[0]["per_minute"], 10.0, delta=0.5)
        self.assertIsNone(rate.snapshot()["per_minute"], "only a minute since the refill")

    def test_speeds_are_compared_separately(self):
        segments = []
        rate = PlantingRate(on_segment=segments.append)
        left = feed(rate, seconds=360, speed=18.0, per_minute=10.0)
        feed(rate, start=362, seconds=360, count=left, speed=12.2, per_minute=6.0)
        by_speed = {b["speed_mps"]: b for b in rate.snapshot()["by_speed"]}
        self.assertEqual(sorted(by_speed), [12, 18])
        self.assertAlmostEqual(by_speed[18]["per_minute"], 10.0, delta=0.4)
        self.assertAlmostEqual(by_speed[12]["per_minute"], 6.0, delta=0.4)
        self.assertEqual([s["speed_mps"] for s in segments], [18], "the 18 m/s segment closed at the change")

    def test_a_switch_or_a_gap_starts_over(self):
        rate = PlantingRate()
        left = feed(rate, seconds=300)
        rate.observe(302, "藍色花瓣", 392, 18.0)
        self.assertIsNone(rate.snapshot()["per_minute"])
        rate = PlantingRate()
        left = feed(rate, seconds=300)
        feed(rate, start=420, seconds=60, count=left)
        self.assertIsNone(rate.snapshot()["per_minute"], "a 2-minute gap is not counted as planting")

    def test_without_a_route_speed_only_the_live_rate_is_kept(self):
        segments = []
        rate = PlantingRate(on_segment=segments.append)
        feed(rate, speed=None)
        rate.pause()
        snapshot = rate.snapshot()
        self.assertEqual((snapshot["by_speed"], segments), ([], []))


class PlantingRateServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = {"now": 1_793_700_000.0}
        self.process = _FakeProcess(stop_exits=True)

        async def spawn(command, **kwargs):
            return self.process

        self.service = PetalService(
            spawn=spawn, availability_checker=lambda: (True, None),
            ocr_resolver=lambda: Path("/app/Resources/locwarp-petal-ocr"),
            worker_resolver=lambda: Path("/app/scripts/petal_watch_worker.py"),
            clock=lambda: self.clock["now"], graceful_stop_timeout=0.02, terminate_timeout=0.02,
            kill_timeout=0.02, log_dir=self.tmp.name)
        self.service.speed_reader = lambda: 18.0

    async def asyncTearDown(self):
        await self.service.shutdown()
        close_petal_file_logging()
        self.tmp.cleanup()

    async def test_watching_counts_become_a_rate_and_a_logged_segment(self):
        await self.service.start(DEVICE_UDID, True)
        session = self.service.snapshot()["session_id"]
        start = self.clock["now"]
        for second in range(0, 361, 2):
            self.clock["now"] = start + second
            self.service._handle_worker_line(session, self.process, json.dumps({
                "state": "watching", "reason": "planting", "current_flower": "紅色花瓣",
                "remaining": 400 - second // 6, "observed_at": self.clock["now"]}).encode())
        rate = (await self.service.status())["planting_rate"]
        self.assertAlmostEqual(rate["per_minute"], 10.0, delta=0.3)
        self.assertEqual(rate["speed_mps"], 18)
        self.assertEqual([b["speed_mps"] for b in rate["by_speed"]], [18])
        self.service._handle_worker_line(session, self.process, json.dumps({
            "state": "off", "reason": "stopped_actions_only"}).encode())
        lines = [json.loads(line) for line in (Path(self.tmp.name) / "petals.log").read_text().splitlines()]
        segment = next(line for line in lines if line["reason"] == "planting_rate_segment")
        self.assertEqual(segment["planting_rate"]["speed_mps"], 18)
        self.assertAlmostEqual(segment["planting_rate"]["per_minute"], 10.0, delta=0.3)
        self.assertNotIn("紅色花瓣", json.dumps(segment["planting_rate"], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
