"""No-device regression for stalled radar reads and action replay safety."""
import unittest
from copy import deepcopy

from core.mushroom_controller import MushroomControllerError
from tests.test_mushroom_resilient_scan import FakeClock, RadarObserver, make_service, start_plan


class BoundedReadRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_permanent_read_failure_stops_before_scan_budget_with_cause(self):
        for stage, code in (("before", "map_frame_not_stable"),
                            ("after", "screenshot_blank"),
                            ("check", "device_locked_or_unknown")):
            with self.subTest(stage=stage):
                clock = FakeClock()
                observer = RadarObserver(clock)
                calls = []

                async def fail(**kwargs):
                    calls.append(deepcopy(kwargs))
                    raise MushroomControllerError(code)

                if stage == "before":
                    observer.before_move = fail
                elif stage == "after":
                    observer.inspect_candidates = fail
                else:
                    observer.check = fail
                service = make_service(clock, observer)
                await start_plan(service, duration=1800)
                status = service.status()
                # A loading map is a bounded read; a blank or locked phone
                # waits for the user (3 min) before stopping with its cause.
                # Before the move and on a blank/locked phone the scan waits
                # for the user (3 min) before stopping with its cause.
                self.assertLessEqual(clock.monotonic(), 185)
                self.assertEqual(status["state"], "needs_attention")
                self.assertEqual(status["failure_reason"], code)
                self.assertEqual(status["last_recovery_reason"], code)
                self.assertEqual(status["read_recovery_state"], "failed")
                self.assertFalse(status["read_recovery_until_scan_end"])
                self.assertEqual(status["visited_count"], 0)
                self.assertEqual(len(service._test_writes), 1 if stage == "after" else 0)
                self.assertGreater(len(calls), 1)
                if stage == "before":
                    self.assertTrue(all(call["allow_navigation"] is False for call in calls))
                if stage == "after":
                    self.assertTrue(all(call["inspect_details"] is False for call in calls))
                    self.assertEqual(len({call["point"]["id"] for call in calls}), 1)
                    self.assertEqual(status["current_point_phase"], "gps_sent_waiting_frame")

    async def test_hung_radar_read_uses_local_wall_time_budget(self):
        import asyncio
        from core.mushroom_session import FinderError, MushroomFinderService

        service = MushroomFinderService()
        service._search_mode = "radar"
        service._scan_deadline = service.monotonic() + 1800
        cancelled = []

        async def hang():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)

        with self.assertRaisesRegex(FinderError, "^read_operation_timeout$"):
            await asyncio.wait_for(service._read_only_retry(
                "radar_observation", hang, recovery_seconds=.02), timeout=.5)
        self.assertEqual(cancelled, [True])
        self.assertEqual(service._read_recovery_state, "failed")
        self.assertEqual(service._last_recovery_reason, "read_operation_timeout")
        self.assertEqual(service._read_recovery_stage, "radar_observation")
        self.assertEqual(service._read_recovery_attempt, 1)
        self.assertEqual(service._gps_write_attempts, 0)
