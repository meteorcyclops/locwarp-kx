import unittest

from services.connection_health import ConnectionHealthTracker


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class ConnectionHealthTrackerTests(unittest.TestCase):
    def test_three_disconnects_in_five_minutes_marks_usb_flapping(self):
        clock = FakeClock()
        tracker = ConnectionHealthTracker(clock=clock)

        first = tracker.record_usb_disconnect("ABC", lifetime=40)
        clock.now += 60
        second = tracker.record_usb_disconnect("ABC", lifetime=35)
        clock.now += 60
        third = tracker.record_usb_disconnect("ABC", lifetime=42)

        self.assertEqual(first["state"], "usb_absent")
        self.assertEqual(second["state"], "usb_absent")
        self.assertEqual(third["state"], "usb_flapping")
        self.assertTrue(third["likely_hardware"])
        self.assertEqual(third["usb_disconnects_5m"], 3)

    def test_old_disconnects_age_out_of_window(self):
        clock = FakeClock()
        tracker = ConnectionHealthTracker(clock=clock)
        tracker.record_usb_disconnect("ABC", lifetime=10)
        clock.now += 301

        state = tracker.set_state("ABC", "connected")

        self.assertEqual(state["usb_disconnects_5m"], 0)
        self.assertFalse(tracker.snapshot()["usb_flapping"])

    def test_connected_snapshot_tracks_uptime_and_last_reconnect(self):
        clock = FakeClock()
        wall_clock = FakeClock()
        wall_clock.now = 1_700_000_000
        tracker = ConnectionHealthTracker(clock=clock, wall_clock=wall_clock)

        tracker.set_state("ABC", "connected")
        clock.now += 42
        wall_clock.now += 42
        connected = tracker.snapshot()["devices"][0]
        self.assertEqual(connected["connection_uptime_seconds"], 42)
        self.assertNotIn("last_reconnect_unix", connected)

        tracker.record_usb_disconnect("ABC", lifetime=42)
        clock.now += 3
        wall_clock.now += 3
        reconnected = tracker.set_state("ABC", "connected")
        self.assertEqual(reconnected["connection_uptime_seconds"], 0)
        self.assertEqual(reconnected["last_disconnect_unix"], 1_700_000_042)
        self.assertEqual(reconnected["last_reconnect_unix"], 1_700_000_045)

    def test_reconnected_device_can_be_connected_but_still_unstable(self):
        clock = FakeClock()
        tracker = ConnectionHealthTracker(clock=clock)
        for _ in range(3):
            tracker.record_usb_disconnect("ABC", lifetime=10)
            clock.now += 20

        connected = tracker.set_state("ABC", "connected")
        self.assertEqual(connected["state"], "connected")
        self.assertTrue(connected["is_connected"])
        self.assertTrue(connected["likely_hardware"])
        self.assertTrue(tracker.snapshot()["usb_flapping"])

    def test_location_channel_exposes_stall_and_recovery(self):
        clock = FakeClock()
        wall_clock = FakeClock()
        wall_clock.now = 1_700_000_000
        tracker = ConnectionHealthTracker(clock=clock, wall_clock=wall_clock)
        tracker.set_state("ABC", "connected")
        tracker.set_location_active("ABC", True)
        tracker.record_location_success("ABC")

        wall_clock.now += 6
        recovering = tracker.record_location_recovering(
            "ABC", reason="TimeoutError", phase="provider_reacquire"
        )
        self.assertEqual(recovering["state"], "connected")
        self.assertEqual(recovering["location_channel_state"], "recovering")
        self.assertEqual(recovering["location_stall_seconds"], 6)

        wall_clock.now += 2
        recovered = tracker.record_location_success("ABC", recovered=True)
        self.assertEqual(recovered["location_channel_state"], "healthy")
        self.assertEqual(recovered["last_location_success_age_seconds"], 0)
        self.assertEqual(recovered["last_location_recovery_unix"], 1_700_000_008)

    def test_idle_location_does_not_look_stalled(self):
        tracker = ConnectionHealthTracker()
        tracker.set_state("ABC", "connected")
        idle = tracker.set_location_active("ABC", False)
        self.assertFalse(idle["location_active"])
        self.assertEqual(idle["location_channel_state"], "idle")
        self.assertNotIn("location_stall_seconds", idle)

    def test_failed_route_cleanup_preserves_recovery_warning(self):
        tracker = ConnectionHealthTracker()
        tracker.set_state("ABC", "connected")
        tracker.record_location_recovering("ABC", reason="TimeoutError")

        idle = tracker.set_location_active("ABC", False)

        self.assertFalse(idle["location_active"])
        self.assertEqual(idle["location_channel_state"], "recovering")
        self.assertIn("location_stall_seconds", idle)

    def test_transport_recovery_is_scoped_and_exposes_bounded_progress(self):
        clock = FakeClock()
        wall_clock = FakeClock()
        wall_clock.now = 1_700_000_000
        tracker = ConnectionHealthTracker(clock=clock, wall_clock=wall_clock)
        tracker.set_state("PHONE-A", "connected", connection_type="Network")
        tracker.set_state("PHONE-B", "connected", connection_type="Network")

        recovering = tracker.record_recovery_attempt(
            "PHONE-A",
            transport="wifi",
            phase="tunnel_restart",
            attempt=2,
            max_attempts=3,
            reason="task_exited",
            retry_in_seconds=6.0,
            endpoint="192.168.1.118:57525",
        )

        self.assertEqual(recovering["state"], "connected")
        self.assertEqual(recovering["connection_type"], "Network")
        self.assertEqual(recovering["recovery_transport"], "wifi")
        self.assertEqual(recovering["recovery_attempt"], 2)
        self.assertEqual(recovering["recovery_max_attempts"], 3)
        self.assertEqual(recovering["recovery_retry_in_seconds"], 6.0)
        self.assertFalse(recovering["requires_usb_repair"])
        self.assertEqual(tracker.get_device("PHONE-B")["state"], "connected")
        self.assertNotIn("recovery_phase", tracker.get_device("PHONE-B"))

        terminal = tracker.record_recovery_terminal(
            "PHONE-A",
            transport="wifi",
            reason="reconnect_exhausted",
            attempt=3,
            max_attempts=3,
        )
        self.assertEqual(terminal["state"], "reconnect_backoff")
        self.assertFalse(terminal["is_connected"])
        self.assertEqual(terminal["recovery_phase"], "terminal")
        self.assertEqual(terminal["recovery_attempt"], 3)
        self.assertEqual(terminal["connection_type"], "Network")
        self.assertFalse(terminal["requires_usb_repair"])

    def test_transport_recovery_success_keeps_identity_and_clears_retry_details(self):
        wall_clock = FakeClock()
        wall_clock.now = 1_700_000_100
        tracker = ConnectionHealthTracker(wall_clock=wall_clock)
        tracker.set_state("PHONE-A", "connected", connection_type="Network")
        tracker.record_recovery_attempt(
            "PHONE-A",
            transport="wifi",
            phase="network_discovery",
            attempt=0,
            max_attempts=3,
            reason="saved_endpoint_unreachable",
            retry_in_seconds=12.0,
        )
        wall_clock.now += 4

        recovered = tracker.record_recovery_success("PHONE-A", attempt=2)

        self.assertEqual(recovered["state"], "connected")
        self.assertTrue(recovered["is_connected"])
        self.assertEqual(recovered["connection_type"], "Network")
        self.assertEqual(recovered["recovery_phase"], "recovered")
        self.assertEqual(recovered["recovery_attempt"], 2)
        self.assertEqual(recovered["recovery_max_attempts"], 3)
        self.assertEqual(recovered["recovery_finished_unix"], 1_700_000_104)
        self.assertNotIn("recovery_reason", recovered)
        self.assertNotIn("recovery_retry_in_seconds", recovered)
        self.assertFalse(recovered["requires_usb_repair"])

        wall_clock.now += 5
        next_recovery = tracker.record_recovery_attempt(
            "PHONE-A",
            transport="wifi",
            phase="tunnel_restart",
            attempt=1,
            max_attempts=3,
        )
        self.assertEqual(next_recovery["recovery_started_unix"], 1_700_000_109)

        usb_repaired = tracker.set_state(
            "PHONE-A", "connected", connection_type="USB"
        )
        self.assertNotIn("requires_usb_repair", usb_repaired)


if __name__ == "__main__":
    unittest.main()
