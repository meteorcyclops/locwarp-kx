"""GPS writes are summarised instead of logged one line (with coordinates) each.

Field logs 2026-10-27..11-03: ~95% of backend.log lines were
"DVT set phase=initial to (lat, lng)", so the file rotated every ~2 hours
during a route and earlier incidents were lost.
"""

import asyncio
import unittest
from unittest.mock import patch

from services.location_service import DvtLocationService, _WriteSummary

LOGGER = "services.location_service"


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class WriteSummaryTests(unittest.TestCase):
    def run_writes(self, gaps):
        clock = FakeClock()
        summary = _WriteSummary("DVT set", clock=clock)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            summary.record()
            for gap in gaps:
                clock.now += gap
                summary.record()
            summary.flush()
        return [record.getMessage() for record in logs.records]

    def test_a_route_minute_is_one_summary_line(self):
        lines = self.run_writes([1.0] * 150)
        self.assertEqual(lines[0], "DVT set: writes started")
        self.assertEqual(len(lines), 4, lines)
        self.assertEqual(lines[1], "DVT set: 61 writes ok in 60s, longest gap 1.0s")

    def test_a_pause_gets_its_own_line_and_the_longest_gap_is_kept(self):
        lines = self.run_writes([1.0, 3.5, 1.0, 40.0, 1.0])
        self.assertEqual(lines, [
            "DVT set: writes started",
            "DVT set: 4 writes ok in 6s, longest gap 3.5s",
            "DVT set: writes resumed after 40s",
            "DVT set: 2 writes ok in 1s, longest gap 1.0s",
        ])

    def test_flush_without_writes_is_silent(self):
        summary = _WriteSummary("DVT set", clock=FakeClock())
        with self.assertNoLogs(LOGGER, level="INFO"):
            summary.flush()


class WorkingLocationSimulation:
    def __init__(self, _provider):
        pass

    async def connect(self):
        return None

    async def set(self, _lat, _lng):
        return None

    async def clear(self):
        return None


class FakeProvider:
    async def __aexit__(self, *_args):
        return None


class DvtSetLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_successful_writes_never_log_coordinates(self):
        service = DvtLocationService(FakeProvider())
        with patch("services.location_service.LocationSimulation", WorkingLocationSimulation), \
                self.assertLogs(LOGGER, level="INFO") as logs:
            for step in range(5):
                await service.set(25.033964 + step / 1e5, 121.564468)
            await service.clear()
        text = "\n".join(record.getMessage() for record in logs.records)
        self.assertNotIn("25.03", text)
        self.assertNotIn("121.56", text)
        self.assertIn("DVT set: writes started", text)
        self.assertIn("DVT set: 5 writes ok", text)


if __name__ == "__main__":
    unittest.main()
