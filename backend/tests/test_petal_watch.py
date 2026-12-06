"""Mock-only safety and lifecycle tests for the four-petal watcher.

These tests intentionally use a phone double with no GPS, planting-control or
application-control implementation.  A call to any such method is an error;
the watcher owns only observation and one explicitly verified label tap.
"""

import asyncio
import copy
import math
import sys
import unittest
from pathlib import Path


BACKEND = Path(__file__).parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from core.petal_policy import PetalPolicy, PetalReading, PetalRule
from core.petal_watch import (FLOWERS, MENU_RECHECK_WINDOW, TARGET_DEVICE,
                              PASSIVE_SLOW_RETRY_SECONDS, PetalWatch, WatchFault)


SIZE = {"width": 1179, "height": 2556}
PHONE_SIZE = {"width": 393, "height": 852}


class FakeClock:
    """A wall/monotonic clock advanced by the injected async sleep."""

    def __init__(self, value=1000.0):
        self.value = float(value)
        self.monotonic_value = float(value)

    def time(self):
        return self.value

    def monotonic(self):
        return self.monotonic_value

    def advance(self, seconds):
        self.value += seconds
        self.monotonic_value += seconds

    async def sleep(self, seconds):
        self.advance(seconds)


class StopAfterSleep:
    def __init__(self, clock, stop, *, after=1):
        self.clock = clock
        self.stop = stop
        self.after = after
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)
        self.clock.advance(seconds)
        if len(self.calls) >= self.after:
            self.stop.set()


class StopOnVerificationSleep:
    """Advance time and stop only at the post-dispatch verification delay."""

    def __init__(self, clock, stop):
        self.clock = clock
        self.stop = stop
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)
        self.clock.advance(seconds)
        if math.isclose(seconds, 0.6):
            self.stop.set()


class MockPhone:
    """Phone surface intentionally limited to observation/navigation/tap."""

    def __init__(self, frames, clock, *, on_observe=None, on_tap=None):
        self.frames = [copy.deepcopy(frame) for frame in frames]
        self.clock = clock
        self.on_observe = on_observe
        self.on_tap = on_tap
        self.actions = []
        self.observe_count = 0
        self.tap_count = 0
        self.last_frame = self.frames[-1] if self.frames else None

    async def observe(self, path):
        self.observe_count += 1
        self.actions.append(("observe", Path(path)))
        if self.frames:
            self.last_frame = self.frames.pop(0)
        if self.on_observe is not None:
            self.on_observe(self.observe_count, self.last_frame)
        return copy.deepcopy(self.last_frame)

    async def tap_label(self, frame, *, target, source):
        self.tap_count += 1
        self.actions.append(("tap_label", source, target))
        if self.on_tap is not None:
            return await self.on_tap(frame, target=target, source=source)
        return self.clock.time() + 0.01

    async def open_menu(self, frame):
        self.actions.append(("open_menu",))
        return self.clock.time() + 0.01

    async def expand_sheet(self, frame):
        self.actions.append(("expand_sheet",))
        return self.clock.time() + 0.01

    async def reveal_four_colors(self, frame):
        self.actions.append(("reveal_four_colors",))
        return self.clock.time() + 0.01

    def __getattr__(self, name):
        # Catch both the current and likely future names for forbidden actions.
        lowered = name.casefold()
        forbidden = ("gps", "plant", "launch", "terminate", "teleport", "location")
        if any(token in lowered for token in forbidden):
            async def forbidden_call(*args, **kwargs):
                raise AssertionError(f"forbidden phone method called: {name}")

            return forbidden_call
        raise AttributeError(name)


def card(count, *, confidence=1.0, tap=(0.20, 0.70)):
    return {"count": count, "confidence": confidence, "tap": list(tap)}


def frame(*, observed_at=1000.0, selected="白色花瓣", planting=True,
          valid=True, counts=None, confidences=None, taps=None,
          header_remaining=None, sheet_y=0.70, extra_cards=None):
    counts = dict(counts or {flower: 8 for flower in FLOWERS})
    confidences = dict(confidences or {})
    taps = dict(taps or {})
    cards = {
        flower: card(counts[flower], confidence=confidences.get(flower, 1.0),
                     tap=taps.get(flower, ((.20, .50, .80, .20)[FLOWERS.index(flower)], 0.70)))
        for flower in FLOWERS
    }
    if extra_cards:
        cards.update(copy.deepcopy(extra_cards))
    if header_remaining is None:
        header_remaining = counts.get(selected)
    return {
        "observed_at": observed_at,
        "ocr": {"width": SIZE["width"], "height": SIZE["height"], "lines": []},
        "menu": {
            "valid": valid,
            "selected": selected,
            "planting": planting,
            "sheet_y": sheet_y,
            "evidence": "red_panel_and_stop_square" if planting is True
                        else "white_panel_and_play_triangle" if planting is False
                        else "unknown",
            "header_remaining": header_remaining,
            "cards": cards,
        },
    }


def reading(device=TARGET_DEVICE, flower="白色花瓣", remaining=5, when=1000.0,
            *, planting=True, confidence=1.0, screen_valid=True):
    return PetalReading(device, when, flower, remaining, planting,
                        confidence, screen_valid)


def four_policy():
    return PetalPolicy(TARGET_DEVICE, [PetalRule(flower) for flower in FLOWERS],
                       threshold=5, max_age=5)


def make_watch(phone, stop, clock, *, sleep=None, publish=None):
    events = [] if publish is None else publish
    if publish is None:
        def publish(payload):
            events.append(payload)
    watch = PetalWatch(phone, Path("screen.png"), publish, stop,
                       clock=clock.time, monotonic=clock.monotonic,
                       sleep=sleep or clock.sleep)
    return watch, events


class PetalPolicyFourFlowerTests(unittest.TestCase):
    def test_fixed_four_threshold_and_cyclic_skip(self):
        policy = four_policy()
        self.assertEqual(tuple(rule.flower for rule in policy.rules), FLOWERS)
        self.assertEqual(policy.threshold, 5)

        inventory = [
            reading(TARGET_DEVICE, "黃色花瓣", 5),   # threshold is not enough stock
            reading(TARGET_DEVICE, "紅色花瓣", 6),
            reading(TARGET_DEVICE, "藍色花瓣", 20),
        ]
        self.assertIsNone(policy.observe(reading(flower="白色花瓣", remaining=5),
                                         inventory, 1000.0))
        proposal = policy.observe(reading(flower="白色花瓣", remaining=5, when=1001),
            [reading(TARGET_DEVICE, "黃色花瓣", 5, when=1001),
                                   reading(TARGET_DEVICE, "紅色花瓣", 6, when=1001),
                                   reading(TARGET_DEVICE, "藍色花瓣", 20, when=1001)],
                                  1001.0)
        self.assertIsNotNone(proposal)
        self.assertEqual((proposal.source, proposal.target), ("白色花瓣", "紅色花瓣"))

        # Starting at red must wrap to white; blue at 5 is skipped rather than
        # restarting from white on every switch.
        policy = four_policy()
        self.assertIsNone(policy.observe(reading(flower="紅色花瓣", remaining=5),
                                         [reading(flower="藍色花瓣", remaining=5),
                                          reading(flower="白色花瓣", remaining=6),
                                          reading(flower="黃色花瓣", remaining=20)], 1000.0))
        proposal = policy.observe(
            reading(flower="紅色花瓣", remaining=5, when=1001),
            [reading(flower="藍色花瓣", remaining=5, when=1001),
             reading(flower="白色花瓣", remaining=6, when=1001),
             reading(flower="黃色花瓣", remaining=20, when=1001)], 1001.0)
        self.assertEqual(proposal.target, "白色花瓣")

    def test_stale_duplicate_missing_ambiguous_rare_and_wrong_device_never_propose(self):
        policy = four_policy()
        target = reading(TARGET_DEVICE, "黃色花瓣", 20)
        current = reading(TARGET_DEVICE, "白色花瓣", 5)

        self.assertIsNone(policy.observe(current, [target], 1006.0))
        self.assertEqual(policy.reason, "screen_unverified")

        policy = four_policy()
        self.assertIsNone(policy.observe(current, [target], 1000.0))
        self.assertIsNone(policy.observe(current, [target], 1000.0))
        self.assertEqual(policy.reason, "duplicate_or_old_frame")

        policy = four_policy()
        self.assertIsNone(policy.observe(current, [], 1000.0))
        self.assertEqual(policy.reason, "no_allowed_stock")

        policy = four_policy()
        ambiguous = [target, reading(TARGET_DEVICE, "黃色花瓣", 21)]
        self.assertIsNone(policy.observe(current, ambiguous, 1000.0))
        self.assertEqual(policy.reason, "ambiguous_inventory")

        policy = four_policy()
        rare = reading(TARGET_DEVICE, "櫻花瓣", 999)
        self.assertIsNone(policy.observe(current, [rare], 1000.0))
        self.assertEqual(policy.reason, "no_allowed_stock")

        policy = four_policy()
        wrong_device = reading("other-device", "白色花瓣", 5)
        self.assertIsNone(policy.observe(wrong_device, [target], 1000.0))
        self.assertEqual(policy.reason, "screen_unverified")


class PetalWatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_watcher_switches_only_fixed_four_and_skips_target_at_threshold(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {"白色花瓣": 5, "黃色花瓣": 5, "紅色花瓣": 6, "藍色花瓣": 20}
        frames = [
            frame(observed_at=1000.0, counts=counts),
            frame(observed_at=1000.7, counts=counts),
            frame(observed_at=1001.30, selected="紅色花瓣", counts=counts,
                  header_remaining=6),
        ]

        def on_observe(number, _frame):
            # The verified switch is the third observation.  Stop on the next
            # loop without making that stop part of the switch verification.
            if number >= 4:
                stop.set()

        phone = MockPhone(frames, clock, on_observe=on_observe)
        watch, events = make_watch(phone, stop, clock)
        await watch.run()

        self.assertEqual(phone.tap_count, 1)
        self.assertEqual(phone.actions[2], ("tap_label", "白色花瓣", "紅色花瓣"))
        self.assertEqual(watch.switch_count, 1)
        self.assertFalse(watch.action_uncertain)
        self.assertEqual(tuple(watch.policy.rules[i].flower for i in range(4)), FLOWERS)
        self.assertTrue(any(event.get("reason") == "switch_verified" for event in events))

    async def test_no_gps_or_planting_control_methods_are_ever_called(self):
        clock = FakeClock()
        stop = asyncio.Event()
        phone = MockPhone([frame(planting=False)], clock)
        sleep = StopAfterSleep(clock, stop, after=1)
        watch, events = make_watch(phone, stop, clock, sleep=sleep)
        await watch.run()

        self.assertEqual(phone.tap_count, 0)
        self.assertEqual([action[0] for action in phone.actions], ["observe"])
        self.assertEqual(events[-1]["reason"], "waiting_for_manual_planting")
        self.assertFalse(watch.action_uncertain)

    async def test_stop_between_observation_and_dispatch_prevents_tap(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts["白色花瓣"] = 5
        frames = [frame(observed_at=1000.0, counts=counts),
                  frame(observed_at=1000.7, counts=counts)]
        phone = MockPhone(frames, clock)
        watch, _ = make_watch(phone, stop, clock)
        original_observe = watch.policy.observe

        def stop_after_policy(*args, **kwargs):
            proposal = original_observe(*args, **kwargs)
            if proposal is not None:
                stop.set()
            return proposal

        watch.policy.observe = stop_after_policy
        await watch.run()

        self.assertEqual(phone.tap_count, 0)
        self.assertFalse(watch.action_uncertain)
        self.assertTrue(stop.is_set())

    async def test_stop_during_dispatch_leaves_action_uncertain_without_verify(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts["白色花瓣"] = 5
        frames = [frame(observed_at=1000.0, counts=counts),
                  frame(observed_at=1000.7, counts=counts)]

        async def dispatch_and_stop(_frame, *, target, source):
            stop.set()
            await asyncio.sleep(0)
            return clock.time() + 0.01

        phone = MockPhone(frames, clock, on_tap=dispatch_and_stop)
        watch, _ = make_watch(phone, stop, clock)
        await watch.run()

        self.assertEqual(phone.tap_count, 1)
        self.assertEqual(phone.observe_count, 2)
        self.assertTrue(watch.action_uncertain)

    async def test_stop_during_verification_does_not_observe_again(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts["白色花瓣"] = 5
        frames = [frame(observed_at=1000.0, counts=counts),
                  frame(observed_at=1000.7, counts=counts)]
        phone = MockPhone(frames, clock)
        sleep = StopOnVerificationSleep(clock, stop)
        watch, _ = make_watch(phone, stop, clock, sleep=sleep)
        await watch.run()

        self.assertEqual(phone.tap_count, 1)
        self.assertEqual(phone.observe_count, 2)
        self.assertTrue(watch.action_uncertain)
        self.assertIn(0.6, sleep.calls)

    async def test_unknown_ack_is_a_single_attempt_and_never_replayed(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 8 for flower in FLOWERS}
        counts["白色花瓣"] = 5
        frames = [frame(observed_at=1000.0, counts=counts),
                  frame(observed_at=1000.7, counts=counts)]

        async def unknown_ack(_frame, *, target, source):
            # Do not stop before the watcher handles the unknown delivery;
            # an implementation that blindly retries will reach this callback
            # a second time and fail the call-count assertion below.
            if phone.tap_count > 1:
                stop.set()
            raise TimeoutError("delivery status unknown")

        phone = MockPhone(frames, clock, on_tap=unknown_ack)
        watch, _ = make_watch(phone, stop, clock)
        try:
            await watch.run()
        except WatchFault as exc:
            self.assertIn("delivery_unverified", str(exc))

        self.assertEqual(phone.tap_count, 1)
        self.assertTrue(watch.action_uncertain)
        self.assertFalse(watch.policy.enabled)

    async def test_locked_and_foreground_mismatch_keep_passive_watch_without_taps(self):
        for reason in ("device_locked_or_unknown", "active_app_mismatch"):
            with self.subTest(reason=reason):
                clock = FakeClock()
                stop = asyncio.Event()

                class FailingPhone(MockPhone):
                    async def observe(self, path):
                        self.observe_count += 1
                        self.actions.append(("observe", Path(path)))
                        raise RuntimeError(reason)

                phone = FailingPhone([], clock)
                watch, events = make_watch(phone, stop, clock,
                    sleep=StopAfterSleep(clock, stop, after=40))
                await watch.run()

                self.assertLessEqual(phone.observe_count, 65)
                self.assertGreaterEqual(len(events), 20)
                self.assertTrue(all(event["state"] == "waiting" for event in events))
                self.assertEqual(phone.tap_count, 0)
                self.assertTrue(events[-1]['diagnostics']['observation_only'])
                self.assertTrue(events[-1]['diagnostics']['needs_manual_check'])
                self.assertEqual(events[-1]['diagnostics']['retry_in_seconds'],
                                 PASSIVE_SLOW_RETRY_SECONDS)

    async def test_blind_navigation_is_not_repeated_after_same_unverified_screen(self):
        clock = FakeClock()
        stop = asyncio.Event()
        bad = frame(observed_at=1000.0, valid=False, selected=None,
                    planting=True, sheet_y=.59)
        phone = MockPhone([bad, bad], clock)
        sleep = StopAfterSleep(clock, stop, after=2)
        watch, _ = make_watch(phone, stop, clock, sleep=sleep)
        await watch.run()

        actions = [action[0] for action in phone.actions]
        self.assertEqual(actions.count("expand_sheet"), 0)
        self.assertEqual(phone.tap_count, 0)

    async def test_all_four_exhausted_waits_for_stock_without_tap(self):
        clock = FakeClock()
        stop = asyncio.Event()
        counts = {flower: 5 for flower in FLOWERS}
        def fresh(number, sample):
            sample['observed_at'] = clock.time()
        phone = MockPhone([frame(counts=counts)], clock, on_observe=fresh)
        watch, events = make_watch(phone, stop, clock,
            sleep=StopAfterSleep(clock, stop, after=35))
        await watch.run()

        self.assertEqual(phone.tap_count, 0)
        self.assertEqual(events[-1]["state"], "waiting")
        self.assertEqual(events[-1]["reason"], "no_allowed_stock")
        self.assertEqual(events[-1]['diagnostics']['retry_in_seconds'],
                         PASSIVE_SLOW_RETRY_SECONDS)
        self.assertTrue(watch.policy.enabled)

    async def test_optional_hidden_blue_and_unknown_red_do_not_stop_white_observation(self):
        clock, stop = FakeClock(), asyncio.Event()
        sample = frame(counts={FLOWERS[0]: 65, FLOWERS[1]: 88, FLOWERS[2]: None, FLOWERS[3]: 77},
                       taps={FLOWERS[0]: (.2, .46), FLOWERS[3]: (.2, .95)})
        phone = MockPhone([sample], clock)
        watch, events = make_watch(phone, stop, clock, sleep=StopAfterSleep(clock, stop))
        await watch.run()
        self.assertEqual(events[-1]["state"], "watching")
        self.assertEqual(events[-1]["diagnostics"]["issues"], [])
        self.assertEqual(watch.skipped_flowers, {FLOWERS[2], FLOWERS[3]})
        self.assertEqual(phone.tap_count, 0)
        self.assertEqual([a[0] for a in phone.actions], ["observe"])

    async def test_waits_beyond_30_seconds_then_recovers_without_click(self):
        clock, stop = FakeClock(), asyncio.Event()
        def fresh(number, sample):
            sample["observed_at"] = clock.time()
            sample["menu"]["header_remaining"] = 99 if clock.monotonic() < 1045 else 8
            if number > 23:
                stop.set()
        phone = MockPhone([frame()], clock, on_observe=fresh)
        watch, events = make_watch(phone, stop, clock)
        await watch.run()
        self.assertTrue(any(e["state"] == "waiting" and e["diagnostics"].get("wait_elapsed_seconds",0) >= 30 for e in events))
        self.assertTrue(any(e["state"] == "watching" for e in events))
        self.assertEqual(phone.tap_count, 0)
        self.assertLessEqual(sum(a[0] == "reveal_four_colors" for a in phone.actions), 1)

    async def test_unsafe_yellow_is_skipped_before_proposing_blue(self):
        clock, stop = FakeClock(), asyncio.Event()
        counts = {FLOWERS[0]:5, FLOWERS[1]:80, FLOWERS[2]:None, FLOWERS[3]:77}
        taps = {FLOWERS[1]:(.50,.95), FLOWERS[3]:(.20,.80)}
        frames = [frame(counts=counts,taps=taps),
                  frame(counts=counts,taps=taps,observed_at=1000.7),
                  frame(counts=counts,taps=taps,selected=FLOWERS[3],observed_at=1001.30)]
        def stop_after_verify(number, sample):
            if number >= 4:
                stop.set()
        phone=MockPhone(frames,clock,on_observe=stop_after_verify)
        watch,events=make_watch(phone,stop,clock)
        await watch.run()
        self.assertEqual([a for a in phone.actions if a[0]=='tap_label'], [('tap_label',FLOWERS[0],FLOWERS[3])])
        self.assertEqual(watch.switch_count,1)
        verified=next(e for e in events if e['reason']=='switch_verified')
        self.assertEqual(verified['diagnostics']['target'],FLOWERS[3])
        self.assertEqual(verified['diagnostics']['action_stage'],'verified')

    async def test_persistent_mismatch_backs_off_but_keeps_read_only_watch(self):
        clock, stop = FakeClock(), asyncio.Event()
        def fresh(number, sample):
            sample["observed_at"] = clock.time()
        phone = MockPhone([frame(header_remaining=99)], clock, on_observe=fresh)
        watch, events = make_watch(phone, stop, clock,
            sleep=StopAfterSleep(clock, stop, after=45))
        await watch.run()
        self.assertGreaterEqual(clock.monotonic(), 1180)
        self.assertEqual(events[-1]["diagnostics"]["retry_in_seconds"],
                         PASSIVE_SLOW_RETRY_SECONDS)
        self.assertTrue(events[-1]['diagnostics']['observation_only'])
        self.assertTrue(events[-1]['diagnostics']['needs_manual_check'])
        self.assertIn("source_header_mismatch", [x["code"] for x in events[-1]["diagnostics"]["issues"]])
        self.assertEqual(phone.tap_count, 0)

    async def test_idle_manual_start_wait_does_not_expire(self):
        clock, stop = FakeClock(), asyncio.Event()
        def fresh(number, sample):
            sample["observed_at"] = clock.time()
        phone = MockPhone([frame(planting=False)], clock, on_observe=fresh)
        watch, events = make_watch(phone, stop, clock, sleep=StopAfterSleep(clock, stop, after=60))
        await watch.run()
        self.assertGreater(clock.monotonic(), 1300)
        self.assertEqual(events[-1]["reason"], "waiting_for_manual_planting")
        self.assertEqual(phone.tap_count, 0)

    async def test_missing_geometry_cannot_crash_navigation(self):
        clock, stop = FakeClock(), asyncio.Event()
        bad=frame(counts={f:5 for f in FLOWERS})
        bad['menu']['cards'][FLOWERS[1]]['tap']=None
        phone=MockPhone([bad],clock)
        watch,events=make_watch(phone,stop,clock,sleep=StopAfterSleep(clock,stop,after=2))
        await watch.run()
        self.assertEqual(phone.tap_count,0)
        self.assertIn(FLOWERS[1],watch.skipped_flowers)

    async def test_unverified_layout_never_dispatches_legacy_navigation(self):
        clock,stop=FakeClock(),asyncio.Event()
        class UnknownNavigation(MockPhone):
            async def expand_sheet(self,frame):
                self.actions.append(('expand_sheet',))
                return None
        phone=UnknownNavigation([frame(valid=False,selected=None,sheet_y=.59)],clock)
        watch,events=make_watch(phone,stop,clock,sleep=StopAfterSleep(clock,stop))
        await watch.run()
        self.assertEqual(sum(a[0]=='expand_sheet' for a in phone.actions),0)
        self.assertEqual(events[-1]['reason'],'navigation_disabled_read_only')
        self.assertEqual(phone.tap_count,0)

    async def test_closed_menu_prompts_at_once_and_resumes_within_seconds(self):
        clock, stop = FakeClock(), asyncio.Event()
        restored_at = 1007.0
        closed = frame(valid=False, selected=None, planting=None, sheet_y=None)["menu"]
        opened = frame()["menu"]
        def screen(number, sample):
            sample["observed_at"] = clock.time()
            sample["menu"] = copy.deepcopy(closed if clock.monotonic() < restored_at else opened)
        events = []
        def publish(payload):
            events.append(payload)
            if payload["state"] == "watching":
                stop.set()
        phone = MockPhone([frame()], clock, on_observe=screen)
        watch, _ = make_watch(phone, stop, clock, publish=publish)
        await watch.run()

        first = next(e for e in events if e["reason"] == "navigation_disabled_read_only")
        self.assertEqual(first["diagnostics"]["action"], "open_menu")
        self.assertTrue(first["diagnostics"]["needs_manual_check"])
        self.assertEqual(first["diagnostics"]["retry_in_seconds"], 2)
        self.assertEqual(events[-1]["state"], "watching")
        self.assertLessEqual(events[-1]["diagnostics"]["updated_at"] - restored_at, 2)
        self.assertEqual(phone.tap_count, 0)
        self.assertFalse({"open_menu", "expand_sheet"} & {a[0] for a in phone.actions})

    async def test_closed_menu_slows_only_after_recheck_window(self):
        clock, stop = FakeClock(), asyncio.Event()
        def fresh(number, sample):
            sample["observed_at"] = clock.time()
        collapsed = frame(valid=False, selected=None, planting=True, sheet_y=.59)
        sleep = StopAfterSleep(clock, stop, after=32)
        phone = MockPhone([collapsed], clock, on_observe=fresh)
        watch, events = make_watch(phone, stop, clock, sleep=sleep)
        await watch.run()

        fast = [s for s in sleep.calls if s == 2]
        self.assertEqual(len(fast), 15)
        self.assertTrue(all(s <= 8 for s in sleep.calls[:27]))
        self.assertGreaterEqual(clock.monotonic() - 1000, MENU_RECHECK_WINDOW)
        self.assertEqual(sleep.calls[-1], PASSIVE_SLOW_RETRY_SECONDS)
        waits = [e for e in events if e["reason"] == "navigation_disabled_read_only"]
        self.assertTrue(all(e["diagnostics"]["needs_manual_check"] for e in waits))
        self.assertEqual(waits[-1]["diagnostics"]["action"], "expand_sheet")
        self.assertEqual(phone.tap_count, 0)
        self.assertFalse({"open_menu", "expand_sheet"} & {a[0] for a in phone.actions})

    def test_diagnostics_distinguish_stale_confidence_size_and_optional_missing(self):
        clock, stop = FakeClock(), asyncio.Event()
        phone = MockPhone([], clock)
        watch, _ = make_watch(phone, stop, clock)
        sample = frame(observed_at=980, confidences={FLOWERS[0]: .5})
        sample["ocr"]["width"] = 100
        del sample["menu"]["cards"][FLOWERS[3]]
        self.assertFalse(watch.complete(sample))
        codes = {x["code"] for x in watch.diagnostics["issues"]}
        self.assertEqual(codes, {"frame_stale", "confidence_low", "screen_size_mismatch"})
        self.assertIn({"code":"card_missing", "flower":FLOWERS[3]}, watch.diagnostics["skipped"])


if __name__ == "__main__":
    unittest.main()
