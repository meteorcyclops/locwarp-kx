"""Every failure code has exactly one radar action, and the floors hold."""
import re
import unittest
from pathlib import Path

from core import mushroom_session
from core.mushroom_stop_policy import POLICY, RETRY, SKIP, STOP, WAIT, action
from tests.test_mushroom_resilient_scan import FakeClock, RadarObserver, make_service, start_plan

SCAN_MODULES = ("mushroom_controller.py", "mushroom_session.py", "mushroom_clear_map.py",
                "mushroom_observer.py", "mushroom_navigation.py", "mushroom_probe.py")
LITERAL = re.compile(r'(?:MushroomControllerError|FinderError|ObservationError|NavigationError|_failure|_unknown)'
                     r'\(\s*"([a-z_]+)"')


class PolicyTableTests(unittest.TestCase):
    def test_every_raised_code_is_classified(self):
        core = Path(mushroom_session.__file__).parent
        codes = set()
        for name in SCAN_MODULES:
            codes |= set(LITERAL.findall((core / name).read_text(encoding="utf-8")))
        missing = sorted(codes - set(POLICY))
        self.assertEqual(missing, [], "classify these in core/mushroom_stop_policy.py")

    def test_safety_floors_are_never_skipped(self):
        for code in mushroom_session.NEVER_SKIP_POINT_CODES:
            self.assertIn(action(code), {STOP, WAIT}, code)
        for code in ("gps_delivery_uncertain", "gps_ack_unverified", "device_identity_unverified",
                     "action_blocked", "tap_delivery_uncertain", "candidate_map_recovery_unverified",
                     "cooldown_active", "frame_binding_unverified"):
            self.assertEqual(action(code), STOP, code)

    def test_transient_reads_are_retried_and_unknown_codes_are_skipped(self):
        for code in mushroom_session.READ_ONLY_RETRY_CODES:
            self.assertIn(action(code), {RETRY, WAIT}, code)
        self.assertEqual(action("some_new_reason"), SKIP)
        self.assertEqual(action(None), SKIP)


class CoveredScreen(RadarObserver):
    """After the move a popup covers the map for ``covered`` reads."""

    def __init__(self, clock, covered):
        super().__init__(clock, advance_per_observation=20)
        self.covered = covered

    async def inspect_candidates(self, **kwargs):
        report = await super().inspect_candidates(**kwargs)
        if self.covered:
            self.covered -= 1
            report["result"] = {"outcome": "unknown", "reason": "dark_map_card_detected", "items": [],
                                "density_count": None}
            report["evidence"]["radar_observation_verified"] = False
        return report


class WaitForUserTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_popup_the_user_closes_does_not_end_the_scan(self):
        clock = FakeClock()
        observer = CoveredScreen(clock, covered=3)
        service = make_service(clock, observer)
        await start_plan(service, cities=2, duration=400)
        status = service.status()
        self.assertNotEqual(status.get("failure_reason"), "dark_map_card_detected")
        self.assertGreaterEqual(status["visited_count"], 2)
        # Waiting never re-sends GPS: one write per visited point.
        self.assertEqual(len(service._test_writes), status["visited_count"])

    async def test_a_popup_left_open_stops_with_its_reason(self):
        clock = FakeClock()
        service = make_service(clock, CoveredScreen(clock, covered=10_000))
        await start_plan(service, cities=2, duration=1_800)
        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "dark_map_card_detected")
        self.assertEqual(len(service._test_writes), 1)


if __name__ == "__main__":
    unittest.main()


class ExpiredRunner(RadarObserver):
    async def __aenter__(self):
        from core.mushroom_controller import MushroomControllerError
        self.diagnostics.update(controller_stage="runner_wait", controller_error="runner_exited",
                                controller_last_error="runner_signature_invalid")
        raise MushroomControllerError("runner_exited")


class RunnerSignatureTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_runner_signing_is_named(self):
        clock = FakeClock()
        service = make_service(clock, ExpiredRunner(clock))
        await start_plan(service, cities=1, duration=120)
        status = service.status()
        self.assertEqual(status["failure_reason"], "runner_signature_invalid")
        self.assertEqual(service._test_writes, [])
