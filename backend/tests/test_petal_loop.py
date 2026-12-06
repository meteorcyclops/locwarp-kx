"""Mock-only end-to-end loop contracts for the ordinary-petal watcher.

This file intentionally owns no device/API fixture.  The phone double below
only exposes observe, menu navigation, and one label-tap method; all time is
advanced by :class:`FakeClock`.  The cases are written around the safety
contract of ``PetalWatch``: an acknowledged tap gets a read-only verification
window, an unknown/failed delivery is terminal, and no later path is allowed
to replay a label tap.
"""

from __future__ import annotations

import asyncio
import copy
import sys
import unittest
from collections import deque
from pathlib import Path


TESTS = Path(__file__).parent
BACKEND = TESTS.parent
for path in (str(TESTS), str(BACKEND)):
    if path not in sys.path:
        sys.path.insert(0, path)

from test_petal_watch import FLOWERS, FakeClock, frame  # noqa: E402
from core.petal_watch import COUNT_READ_RECOVERY_REASON, PetalWatch, WatchFault  # noqa: E402


class StepPhone:
    """A deterministic observation stream with no device-control surface."""

    def __init__(self, clock: FakeClock, steps=(), *, fallback=None, stop=None,
                 ack="ok", tap_errors=(), navigation_errors=None,
                 actions_enabled=True, refresh_observed=True,
                 post_tap_observe_delay=0.0):
        self.clock = clock
        self.steps = deque(steps)
        self.fallback = copy.deepcopy(fallback)
        self.stop = stop
        self.ack = ack
        self.tap_errors = deque(tap_errors)
        self.navigation_errors = dict(navigation_errors or {})
        self.actions_enabled = actions_enabled
        self.refresh_observed = refresh_observed
        self.post_tap_observe_delay = post_tap_observe_delay
        self.post_tap = False
        self.actions: list[tuple] = []
        self.observe_count = 0
        self.tap_count = 0
        self.stop_requested = (stop.is_set if stop is not None else lambda: False)

    def _fresh(self, sample):
        result = copy.deepcopy(sample)
        if result is None:
            return result
        if self.refresh_observed:
            result["observed_at"] = self.clock.time()
        selected = result.get("menu", {}).get("selected")
        cards = result.get("menu", {}).get("cards", {})
        if selected in cards:
            result["menu"]["header_remaining"] = cards[selected].get("count")
        return result

    async def observe(self, path):
        self.observe_count += 1
        self.actions.append(("observe", Path(path)))
        if self.post_tap and self.post_tap_observe_delay:
            await self.clock.sleep(self.post_tap_observe_delay)
        step = self.steps.popleft() if self.steps else self.fallback
        if (isinstance(step, tuple) and len(step) == 2
                and type(step[0]) in (int, float)):
            self.clock.advance(step[0])
            step = step[1]
        if isinstance(step, BaseException):
            raise step
        if step is None:
            raise RuntimeError("capture_or_connection_failed")
        return self._fresh(step)

    async def tap_label(self, frame, *, target, source):
        del frame
        self.tap_count += 1
        self.actions.append(("tap_label", source, target))
        self.post_tap = True
        if self.tap_errors:
            raise self.tap_errors.popleft()
        if self.ack == "unknown":
            return None
        if self.ack == "fail":
            raise TimeoutError("delivery status unknown")
        return self.clock.time() + 0.01

    async def open_menu(self, frame):
        del frame
        self.actions.append(("open_menu",))
        if "open_menu" in self.navigation_errors:
            raise self.navigation_errors["open_menu"]
        return self.clock.time() + 0.01

    async def expand_sheet(self, frame):
        del frame
        self.actions.append(("expand_sheet",))
        if "expand_sheet" in self.navigation_errors:
            raise self.navigation_errors["expand_sheet"]
        return self.clock.time() + 0.01

    async def reveal_four_colors(self, frame):
        del frame
        self.actions.append(("reveal_four_colors",))
        if "reveal_four_colors" in self.navigation_errors:
            raise self.navigation_errors["reveal_four_colors"]
        return self.clock.time() + 0.01

    def __getattr__(self, name):
        lowered = name.casefold()
        forbidden = ("gps", "plant", "launch", "terminate", "teleport", "location")
        if any(token in lowered for token in forbidden):
            async def forbidden_call(*args, **kwargs):
                del args, kwargs
                raise AssertionError(f"forbidden phone method called: {name}")

            return forbidden_call
        raise AttributeError(name)


class StopAfterSleeps:
    def __init__(self, clock: FakeClock, stop: asyncio.Event, count: int = 1):
        self.clock = clock
        self.stop = stop
        self.count = count
        self.calls: list[float] = []

    async def __call__(self, seconds):
        self.calls.append(seconds)
        self.clock.advance(seconds)
        if len(self.calls) >= self.count:
            self.stop.set()


class StopAfterVerifyWindow:
    """Advance injected time and stop after the post-ACK grace path is active."""

    def __init__(self, clock: FakeClock, stop: asyncio.Event, *, after=65.0):
        self.clock = clock
        self.stop = stop
        self.after = after
        self.calls: list[float] = []

    async def __call__(self, seconds):
        self.calls.append(seconds)
        self.clock.advance(seconds)
        if self.clock.monotonic() >= self.after:
            self.stop.set()


class StopOnFirstVerifySleep:
    def __init__(self, clock: FakeClock, stop: asyncio.Event):
        self.clock = clock
        self.stop = stop
        self.calls: list[float] = []

    async def __call__(self, seconds):
        self.calls.append(seconds)
        self.clock.advance(seconds)
        if not self.stop.is_set() and seconds <= 0.6:
            self.stop.set()


def selected_frame(selected, *, counts=None, planting=True, valid=True):
    counts = dict(counts or {flower: 8 for flower in FLOWERS})
    return frame(selected=selected, counts=counts, planting=planting, valid=valid)


def events_for(events, reason):
    return [event for event in events if event.get("reason") == reason]


def make_loop_watch(clock, stop, phone, *, sleep=None, stop_flower=FLOWERS[0]):
    events = []

    def publish(payload):
        events.append(copy.deepcopy(payload))
        # The complete four-switch loop is intentionally finite.  Stopping
        # after the verified white frame avoids relying on a timeout or an
        # implementation-specific fallback frame.
        if payload.get("reason") == "switch_verified" and payload.get("current_flower") == stop_flower:
            stop.set()

    watch = PetalWatch(
        phone,
        Path("screen.png"),
        publish,
        stop,
        clock=clock.time,
        monotonic=clock.monotonic,
        sleep=sleep or clock.sleep,
    )
    return watch, events


class PetalLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_multiple_rounds_follow_white_yellow_red_blue_then_wrap(self):
        """Fresh readings and a 30-second clock gap permit every next target."""

        clock = FakeClock()
        stop = asyncio.Event()
        low = {flower: 8 for flower in FLOWERS}
        low[FLOWERS[0]] = 4
        yellow_low = dict(low)
        yellow_low[FLOWERS[0]] = 8
        yellow_low[FLOWERS[1]] = 4
        red_low = dict(yellow_low)
        red_low[FLOWERS[1]] = 8
        red_low[FLOWERS[2]] = 4
        blue_low = dict(red_low)
        blue_low[FLOWERS[2]] = 8
        blue_low[FLOWERS[3]] = 4

        # The watcher sleeps .7 between the two proposal samples and .6 for
        # the first verification read.  The explicit 31-second gaps are the
        # injected fresh-clock cooldown between completed switches.
        steps = [
            selected_frame(FLOWERS[0], counts=low),
            selected_frame(FLOWERS[0], counts=low),
            selected_frame(FLOWERS[1], counts={flower: 8 for flower in FLOWERS}),
            (31, selected_frame(FLOWERS[1], counts=yellow_low)),
            selected_frame(FLOWERS[1], counts=yellow_low),
            selected_frame(FLOWERS[2], counts={flower: 8 for flower in FLOWERS}),
            (31, selected_frame(FLOWERS[2], counts=red_low)),
            selected_frame(FLOWERS[2], counts=red_low),
            selected_frame(FLOWERS[3], counts={flower: 8 for flower in FLOWERS}),
            (31, selected_frame(FLOWERS[3], counts=blue_low)),
            selected_frame(FLOWERS[3], counts=blue_low),
            selected_frame(FLOWERS[0], counts={flower: 8 for flower in FLOWERS}),
        ]

        phone = StepPhone(clock, steps, stop=stop)
        watch, events = make_loop_watch(clock, stop, phone)
        await watch.run()

        taps = [action for action in phone.actions if action[0] == "tap_label"]
        self.assertEqual(
            taps,
            [
                ("tap_label", FLOWERS[0], FLOWERS[1]),
                ("tap_label", FLOWERS[1], FLOWERS[2]),
                ("tap_label", FLOWERS[2], FLOWERS[3]),
                ("tap_label", FLOWERS[3], FLOWERS[0]),
            ],
        )
        self.assertEqual(watch.switch_count, 4)
        self.assertFalse(watch.action_uncertain)
        self.assertEqual(watch.recovery_attempt, 0)
        self.assertEqual(len(events_for(events, "switch_verified")), 4)

    async def test_missing_yellow_card_recovers_without_new_tap(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts[FLOWERS[0]] = 4
        counts[FLOWERS[2]] = 0
        counts[FLOWERS[3]] = 0
        missing = selected_frame(FLOWERS[0], counts=counts)
        del missing["menu"]["cards"][FLOWERS[1]]
        good = selected_frame(FLOWERS[0], counts=counts)
        target = selected_frame(FLOWERS[1], counts={flower: 8 for flower in FLOWERS})

        # Repeated missing-card frames remain read-only on the bounded
        # count-read cadence; yellow may return without any reveal gesture.
        steps = [missing] + [copy.deepcopy(missing) for _ in range(7)] + [good, good, target]
        phone = StepPhone(clock, steps, stop=stop)
        watch, events = make_loop_watch(clock, stop, phone, stop_flower=FLOWERS[1])
        await watch.run()

        self.assertGreater(clock.monotonic(), 1000.0)
        self.assertEqual(phone.tap_count, 1)
        self.assertEqual(
            [action for action in phone.actions if action[0] == "tap_label"],
            [("tap_label", FLOWERS[0], FLOWERS[1])],
        )
        self.assertFalse(any(action[0] == "reveal_four_colors" for action in phone.actions))
        self.assertTrue(events_for(events, COUNT_READ_RECOVERY_REASON))
        self.assertTrue(events_for(events, "switch_verified"))

    async def test_zero_or_unknown_red_is_skipped_for_blue(self):
        for red_count in (0, None):
            with self.subTest(red_count=red_count):
                clock = FakeClock()
                stop = asyncio.Event()
                counts = {flower: 8 for flower in FLOWERS}
                counts[FLOWERS[1]] = 4
                counts[FLOWERS[2]] = red_count
                source = selected_frame(FLOWERS[1], counts=counts)
                target = selected_frame(FLOWERS[3], counts={flower: 8 for flower in FLOWERS})
                phone = StepPhone(clock, [source, source, target], stop=stop)
                watch, events = make_loop_watch(clock, stop, phone, stop_flower=FLOWERS[3])
                await watch.run()

                self.assertEqual(phone.tap_count, 1)
                self.assertEqual(
                    [action for action in phone.actions if action[0] == "tap_label"],
                    [("tap_label", FLOWERS[1], FLOWERS[3])],
                )
                self.assertTrue(events_for(events, "switch_verified"))

    async def test_transient_capture_error_after_ack_is_read_only_and_recovers(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts[FLOWERS[0]] = 4
        source = selected_frame(FLOWERS[0], counts=counts)
        target = selected_frame(FLOWERS[1], counts={flower: 8 for flower in FLOWERS})
        phone = StepPhone(clock, [source, source, RuntimeError("capture_or_connection_failed"), target], stop=stop)
        watch, events = make_loop_watch(clock, stop, phone, stop_flower=FLOWERS[1])
        await watch.run()

        self.assertEqual(phone.tap_count, 1)
        self.assertEqual(len([a for a in phone.actions if a[0] == "tap_label"]), 1)
        self.assertTrue(events_for(events, "switch_verified"))
        self.assertFalse(any(action[0] == "tap_label" for action in phone.actions[phone.actions.index(("tap_label", FLOWERS[0], FLOWERS[1])) + 1:]))

    async def test_acknowledged_unresolved_past_sixty_seconds_stays_read_only(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts[FLOWERS[0]] = 4
        source = selected_frame(FLOWERS[0], counts=counts)
        unresolved = selected_frame(FLOWERS[0], counts=counts)
        sleep = StopAfterVerifyWindow(clock, stop, after=65.0 + 1000.0)
        phone = StepPhone(clock, [source, source], fallback=unresolved, stop=stop)
        watch, events = make_loop_watch(clock, stop, phone, sleep=sleep)
        await watch.run()

        self.assertEqual(phone.tap_count, 1)
        waiting = events_for(events, "post_tap_waiting_for_screen")
        self.assertTrue(waiting)
        diagnostic = waiting[-1].get("diagnostics", {})
        self.assertEqual(diagnostic.get("action_stage"), "unconfirmed")
        self.assertIs(diagnostic.get("needs_manual_check"), True)
        self.assertFalse(events_for(events, "post_tap_capture_unavailable"))

    async def test_ack_failure_is_terminal_and_distinct_from_post_tap_unconfirmed(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts[FLOWERS[0]] = 4
        source = selected_frame(FLOWERS[0], counts=counts)
        phone = StepPhone(clock, [source, source], fallback=source, stop=stop, ack="fail")
        watch, events = make_loop_watch(clock, stop, phone)

        with self.assertRaisesRegex(WatchFault, "switch_delivery_unverified"):
            await watch.run()
        self.assertEqual(phone.tap_count, 1)
        self.assertTrue(events_for(events, "switch_delivery_unverified"))
        self.assertFalse(events_for(events, "post_tap_state_unverified"))

    async def test_stop_during_verification_never_dispatches_another_tap(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts[FLOWERS[0]] = 4
        source = selected_frame(FLOWERS[0], counts=counts)
        phone = StepPhone(clock, [source, source], fallback=source, stop=stop)
        sleep = StopOnFirstVerifySleep(clock, stop)
        watch, events = make_loop_watch(clock, stop, phone, sleep=sleep)
        await watch.run()

        self.assertEqual(phone.tap_count, 1)
        self.assertEqual(len([a for a in phone.actions if a[0] == "tap_label"]), 1)
        self.assertFalse(events_for(events, "switch_verified"))

    async def test_manual_rare_idle_and_stale_frames_never_trigger_a_tap(self):
        cases = (
            ("manual", dict(planting=False)),
            ("rare", dict(selected="櫻花瓣")),
            ("idle", dict(counts={flower: 80 for flower in FLOWERS})),
            ("stale", dict()),
        )
        for name, changes in cases:
            with self.subTest(name=name):
                clock = FakeClock()
                stop = asyncio.Event()
                sample = selected_frame(
                    changes.pop("selected", FLOWERS[0]),
                    counts=changes.pop("counts", None),
                    planting=changes.pop("planting", True),
                )
                if name == "stale":
                    sample["observed_at"] = clock.time() - 100
                phone = StepPhone(
                    clock,
                    [sample],
                    fallback=sample,
                    stop=stop,
                    refresh_observed=name != "stale",
                )
                sleep = StopAfterSleeps(clock, stop, count=1)
                watch, _events = make_loop_watch(clock, stop, phone, sleep=sleep)
                await watch.run()
                self.assertEqual(phone.tap_count, 0)

    async def test_screen_gate_before_dispatch_rearms_only_after_two_fresh_frames(self):
        """A positively rejected tap is cleared, never immediately replayed."""

        for gate in ("device_locked_or_unknown", "active_app_mismatch"):
            with self.subTest(gate=gate):
                clock = FakeClock()
                stop = asyncio.Event()
                counts = {flower: 8 for flower in FLOWERS}
                counts[FLOWERS[0]] = 4
                source = selected_frame(FLOWERS[0], counts=counts)
                target = selected_frame(FLOWERS[1])
                phone = StepPhone(
                    clock,
                    [source, source, source, source, target],
                    stop=stop,
                    tap_errors=[RuntimeError(gate)],
                    actions_enabled=True,
                )
                watch, events = make_loop_watch(
                    clock, stop, phone, stop_flower=FLOWERS[1]
                )

                await watch.run()

                taps = [action for action in phone.actions if action[0] == "tap_label"]
                self.assertEqual(len(taps), 2)
                first_tap = phone.actions.index(taps[0])
                second_tap = phone.actions.index(taps[1], first_tap + 1)
                fresh_reads = [
                    action for action in phone.actions[first_tap + 1:second_tap]
                    if action[0] == "observe"
                ]
                self.assertGreaterEqual(len(fresh_reads), 2)
                self.assertEqual(watch.policy.pending, None)
                self.assertFalse(watch.action_uncertain)
                self.assertFalse(events_for(events, "switch_delivery_unverified"))
                self.assertEqual(len(events_for(events, "switch_verified")), 1)

    async def test_gate_error_with_actions_disabled_is_terminal_for_switch_and_navigation(self):
        """The same screen error is uncertain once dispatch cannot be ruled out."""

        for gate in ("device_locked_or_unknown", "active_app_mismatch"):
            with self.subTest(operation="switch", gate=gate):
                clock = FakeClock()
                stop = asyncio.Event()
                counts = {flower: 8 for flower in FLOWERS}
                counts[FLOWERS[0]] = 4
                source = selected_frame(FLOWERS[0], counts=counts)
                phone = StepPhone(
                    clock,
                    [source, source],
                    fallback=source,
                    stop=stop,
                    tap_errors=[RuntimeError(gate)],
                    actions_enabled=False,
                )
                watch, events = make_loop_watch(clock, stop, phone)

                with self.assertRaisesRegex(WatchFault, "switch_delivery_unverified"):
                    await watch.run()

                self.assertEqual(phone.tap_count, 1)
                self.assertTrue(events_for(events, "switch_delivery_unverified"))
                self.assertFalse(events_for(events, "switch_verified"))

            with self.subTest(operation="navigation", gate=gate):
                clock = FakeClock()
                stop = asyncio.Event()
                counts = {flower: 0 for flower in FLOWERS}
                counts[FLOWERS[0]] = 4
                blocked = selected_frame(FLOWERS[0], counts=counts)
                del blocked["menu"]["cards"][FLOWERS[1]]
                phone = StepPhone(
                    clock,
                    [blocked],
                    fallback=blocked,
                    stop=stop,
                    navigation_errors={"reveal_four_colors": RuntimeError(gate)},
                    actions_enabled=False,
                )
                watch, events = make_loop_watch(clock, stop, phone, sleep=StopAfterSleeps(clock,stop))
                await watch.run()

                self.assertEqual(phone.tap_count, 0)
                self.assertEqual(
                    [action[0] for action in phone.actions],
                    ["observe"],
                )
                self.assertFalse(events_for(events, "navigation_disabled_read_only"))
                self.assertTrue(events_for(events, COUNT_READ_RECOVERY_REASON))
                self.assertLessEqual(
                    events_for(events, COUNT_READ_RECOVERY_REASON)[-1]
                    .get("diagnostics", {}).get("retry_in_seconds", 99),
                    8,
                )

    async def test_post_tap_passive_backoff_keeps_events_within_thirty_seconds(self):
        """Slow read work must not hide the 30-second passive heartbeat."""

        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts[FLOWERS[0]] = 4
        source = selected_frame(FLOWERS[0], counts=counts)
        unresolved = selected_frame(FLOWERS[0], counts=counts)
        sleep = StopAfterVerifyWindow(clock, stop, after=1000.0 + 230.0)
        phone = StepPhone(
            clock,
            [source, source],
            fallback=unresolved,
            stop=stop,
            post_tap_observe_delay=10.0,
        )
        watch, events = make_loop_watch(clock, stop, phone, sleep=sleep)

        with self.assertRaisesRegex(WatchFault, "switch_unconfirmed"):
            await watch.run()

        self.assertEqual(phone.tap_count, 1)
        verification_events = [
            event for event in events
            if event.get("diagnostics", {}).get("observation_only") is True
            and event.get("reason") in ("verifying_switch", "post_tap_waiting_for_screen")
        ]
        timestamps = [event["diagnostics"]["updated_at"] for event in verification_events]
        self.assertGreater(len(timestamps), 3)
        self.assertLessEqual(max(b - a for a, b in zip(timestamps, timestamps[1:])), 30.01)
        self.assertFalse(watch.policy.enabled)
        self.assertTrue(watch.action_uncertain)
        self.assertGreaterEqual(clock.monotonic(), 1180.0)
        self.assertLess(clock.monotonic(), 1200.0)
        self.assertFalse(events_for(events, "post_tap_capture_unavailable"))

    async def test_continuous_post_tap_capture_failure_becomes_terminal_without_retap(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts[FLOWERS[0]] = 4
        source = selected_frame(FLOWERS[0], counts=counts)
        phone = StepPhone(
            clock,
            [source, source],
            fallback=RuntimeError("capture_or_connection_failed"),
            stop=stop,
        )
        watch, events = make_loop_watch(clock, stop, phone)

        with self.assertRaisesRegex(WatchFault, "post_tap_capture_unavailable"):
            await watch.run()

        self.assertEqual(phone.tap_count, 1)
        self.assertTrue(events_for(events, "post_tap_capture_unavailable"))
        self.assertFalse(events_for(events, "switch_delivery_unverified"))


if __name__ == "__main__":
    unittest.main()
