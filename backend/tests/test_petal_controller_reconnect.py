"""A dead controller channel is rebuilt instead of waiting forever.

Field cases 2026-10-20 22:24 (83 min) and 2026-10-22 21:03 (67 min):
capture failed while red had 315 petals, capture_waiting never recovered,
red ran out and no switch to blue happened until the player stopped it.
"""

import asyncio
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parents[1] / "scripts"
for path in (TESTS, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from petal_sim import ScrollingCatalogPhone, SimRun, default_catalog  # noqa: E402
from core.petal_watch import CAPTURE_RECONNECT_SECONDS, ControllerLost  # noqa: E402
import petal_device_control as controller  # noqa: E402
import petal_watch_worker as worker  # noqa: E402


class WatcherCaptureLossTests(unittest.TestCase):
    def test_long_capture_loss_with_nothing_in_flight_asks_for_a_reconnect(self):
        sim = ScrollingCatalogPhone(["紅色花瓣", "藍色花瓣", "白色花瓣", "黃色花瓣"],
                                    counts={"紅色花瓣": 315, "藍色花瓣": 392}, selected="紅色花瓣")
        lost_at = sim.clock.time() + 30
        sim.lose_capture(lost_at, 3600)
        run = SimRun(sim, queue=["紅色花瓣", "藍色花瓣"], max_seconds=900)
        asyncio.run(run.run())
        self.assertIsInstance(run.error, ControllerLost, run.summary())
        raised_after = run.elapsed() - 30
        self.assertGreaterEqual(raised_after, CAPTURE_RECONNECT_SECONDS)
        self.assertLess(raised_after, CAPTURE_RECONNECT_SECONDS + 40)
        self.assertIn("capture_waiting", run.seen)
        self.assertEqual(sim.violations, [])
        self.assertEqual((sim.taps, sim.scrolls), ([], []))


class WorkerReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def run_worker(self, failures):
        connects, cleanups, emitted = [], [], []

        @asynccontextmanager
        async def connect(*args, **kwargs):
            connects.append(True)
            try:
                yield SimpleNamespace()
            finally:
                cleanups.append(True)

        async def commands(stop, controls=None):
            await stop.wait()

        class Watch:
            action_uncertain = False

            def __init__(self, phone, path, publish, stop, **kwargs):
                self.stop = stop

            async def run(self):
                if len(connects) <= failures:
                    raise ControllerLost("capture_lost")
                self.stop.set()

        loop = asyncio.get_running_loop()
        with patch.object(controller, "connect", connect), patch.object(worker, "commands", commands), \
                patch.object(worker, "PetalWatch", Watch), patch.object(worker, "emit", emitted.append), \
                patch.object(worker, "RECONNECT_PAUSE_SECONDS", 0), patch.object(loop, "add_signal_handler"):
            await worker.run(SimpleNamespace(ocr=Path("unused")))
        return connects, cleanups, emitted

    async def test_lost_controller_is_rebuilt_after_owned_cleanup(self):
        connects, cleanups, emitted = await self.run_worker(failures=2)
        self.assertEqual(len(connects), 3)
        self.assertEqual(len(cleanups), 3, "each old controller is cleaned up before the next connect")
        attempts = [e.get("diagnostics", {}).get("controller_reconnect_attempt") for e in emitted
                    if e.get("reason") == "controller_reconnecting" and e.get("diagnostics")]
        self.assertEqual(attempts, [1, 2])
        self.assertNotEqual(emitted[-1]["state"], "needs_attention")

    async def test_reconnects_are_bounded_and_end_visibly(self):
        connects, cleanups, emitted = await self.run_worker(failures=99)
        self.assertEqual(len(connects), 1 + worker.RECONNECT_LIMIT)
        self.assertEqual(len(cleanups), len(connects))
        self.assertEqual((emitted[-1]["state"], emitted[-1]["reason"]), ("needs_attention", "controller_lost"))

    def test_service_accepts_the_new_reasons_and_attempt_count(self):
        from core.petal_service import _safe_reason, _sanitize_diagnostics
        self.assertEqual(_safe_reason("controller_reconnecting", "waiting"), "controller_reconnecting")
        self.assertEqual(_safe_reason("controller_lost", "needs_attention"), "controller_lost")
        self.assertEqual(_sanitize_diagnostics({"controller_reconnect_attempt": 2}),
                         {"controller_reconnect_attempt": 2})


class ReconnectConnectRetryTests(unittest.IsolatedAsyncioTestCase):
    """Field cases 2026-10-26 18:36 / 20:22: one failed reconnect connect ended the watcher."""

    async def run_worker(self, outcomes, *, lost=1):
        connects, emitted = [], []
        outcomes = list(outcomes)
        sessions = []

        @asynccontextmanager
        async def connect(*args, **kwargs):
            connects.append(True)
            outcome = outcomes.pop(0) if outcomes else None
            if outcome is not None:
                raise outcome
            yield SimpleNamespace()

        async def commands(stop, controls=None):
            await stop.wait()

        class Watch:
            action_uncertain = False

            def __init__(self, phone, path, publish, stop, **kwargs):
                self.stop = stop

            async def run(self):
                sessions.append(True)
                if len(sessions) <= lost:
                    raise ControllerLost("capture_lost")
                self.stop.set()

        loop = asyncio.get_running_loop()
        with patch.object(controller, "connect", connect), patch.object(worker, "commands", commands), \
                patch.object(worker, "PetalWatch", Watch), patch.object(worker, "emit", emitted.append), \
                patch.object(worker, "RECONNECT_PAUSE_SECONDS", 0), \
                patch.object(worker, "RECONNECT_CONNECT_PAUSES", (0, 0, 0)), patch.object(loop, "add_signal_handler"):
            await worker.run(SimpleNamespace(ocr=Path("unused")))
        attempts = [e["diagnostics"]["controller_reconnect_attempt"] for e in emitted
                    if e.get("reason") == "controller_reconnecting"
                    and "controller_reconnect_attempt" in e.get("diagnostics", {})]
        return connects, emitted, attempts

    @staticmethod
    def fault(stage="runner_wait", last_error="connection_refused", message="x"):
        from petal_controller_transport import ControllerFault

        error = TimeoutError(message)
        error.last_error = last_error
        return ControllerFault(stage, error, 26.0)

    async def test_a_failed_reconnect_connect_is_retried_until_the_phone_answers(self):
        connects, emitted, attempts = await self.run_worker(
            [None, self.fault(), self.fault(stage="native_tunnel", last_error=None), None])
        self.assertEqual(len(connects), 4)
        self.assertEqual(attempts, [1, 2, 3])
        self.assertNotIn("needs_attention", [e["state"] for e in emitted])

    async def test_expired_signing_during_a_reconnect_is_not_retried(self):
        connects, emitted, _ = await self.run_worker([None, self.fault(last_error="runner_signature_invalid")])
        self.assertEqual(len(connects), 2)
        final = emitted[-1]
        self.assertEqual(final["state"], "needs_attention")
        self.assertEqual(final["diagnostics"]["controller_last_error"], "runner_signature_invalid")
        self.assertEqual(final["diagnostics"]["controller_reconnect_attempt"], 1)

    async def test_an_unknown_session_on_the_phone_is_never_retried(self):
        connects, emitted, _ = await self.run_worker(
            [None, self.fault(message="existing_session_do_not_replace", last_error=None)])
        self.assertEqual(len(connects), 2)
        self.assertEqual((emitted[-1]["state"], emitted[-1]["reason"]),
                         ("needs_attention", "existing_session_do_not_replace"))

    async def test_reconnect_connect_retries_are_bounded(self):
        with patch.object(worker, "RECONNECT_CONNECT_MAX_ATTEMPTS", 4):
            connects, emitted, attempts = await self.run_worker([None] + [self.fault()] * 20)
        self.assertEqual(len(connects), 1 + 4)
        self.assertEqual(attempts, [1, 2, 3, 4])
        self.assertEqual(emitted[-1]["state"], "needs_attention")
        self.assertEqual(emitted[-1]["diagnostics"]["controller_reconnect_attempt"], 4)

    async def test_a_failed_first_connect_still_ends_at_once(self):
        connects, emitted, attempts = await self.run_worker([self.fault()], lost=0)
        self.assertEqual(len(connects), 1, "the player just pressed start and sees the cause")
        self.assertEqual(attempts, [])
        self.assertEqual(emitted[-1]["state"], "needs_attention")

    def test_retry_policy_is_closed(self):
        self.assertTrue(worker.retryable_connect_fault(self.fault()))
        self.assertFalse(worker.retryable_connect_fault(self.fault(last_error="runner_signature_invalid")))
        self.assertFalse(worker.retryable_connect_fault(self.fault(stage="cleanup")))
        self.assertFalse(worker.retryable_connect_fault(self.fault(message="cleanup_unverified", last_error=None)))


class LocateHeaderDriftLoopTests(unittest.TestCase):
    def test_bottle_drift_during_locate_with_source_visible_still_switches(self):
        names = default_catalog()
        target = names[42]   # row 14, like 白色扶桑花
        sim = ScrollingCatalogPhone(counts={"藍色花瓣": 30, target: 400}, selected="藍色花瓣")
        original = sim.device.observe_catalog
        state = {"armed": False}

        async def observe(path):
            if sim.scrolls and not state["armed"]:
                state["armed"] = True
                sim.drift_signature(6, 40)
            return await original(path)

        sim.device.observe_catalog = observe
        run = SimRun(sim, queue=["藍色花瓣", target], until=lambda r: r.verified(), max_seconds=900)
        asyncio.run(run.run())
        self.assertTrue(state["armed"])
        self.assertEqual(run.verified(), [target], run.summary())
        self.assertEqual(sim.violations, [])
        self.assertNotIn("unexpected_selection_change", run.reasons())


if __name__ == "__main__":
    unittest.main()
