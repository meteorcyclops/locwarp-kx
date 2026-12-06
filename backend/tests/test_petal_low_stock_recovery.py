"""Bounded, read-only recovery around an unread low-stock card.

The recovery hint may shorten the next OCR read, but it is not inventory
evidence.  A missing/unknown frame therefore resets policy confirmation and
cannot cause a tap; only two new fresh frames can propose a switch.
"""

import asyncio
import copy
import sys
import unittest
from pathlib import Path


BACKEND = Path(__file__).parents[1]
TESTS = Path(__file__).parent
for path in (BACKEND, TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from core.petal_catalog import default_queue  # noqa: E402
from core.petal_watch import (  # noqa: E402
    COUNT_READ_RECOVERY_REASON,
    FLOWERS,
    PETALS_EXHAUSTED_REASON,
    PetalWatch,
)
from test_petal_watch import (  # noqa: E402
    FakeClock,
    MockPhone,
    StopAfterSleep,
    frame,
    make_watch,
)
from test_petal_queue_loop import CatalogPhone, catalog_frame  # noqa: E402


def low_frame(selected, count, *, observed_at, target_count=88):
    counts = {flower: 20 for flower in FLOWERS}
    counts[selected] = count
    next_flower = FLOWERS[(FLOWERS.index(selected) + 1) % len(FLOWERS)]
    counts[next_flower] = target_count
    return frame(selected=selected, counts=counts, observed_at=observed_at)


def unread_frame(selected, *, observed_at):
    sample = low_frame(selected, 3, observed_at=observed_at)
    sample["menu"]["cards"][selected]["count"] = None
    sample["menu"]["cards"][selected]["confidence"] = 0
    sample["menu"]["header_remaining"] = None
    return sample


def controls_frame(selected, count=80):
    counts = {flower: 80 for flower in FLOWERS}
    counts[selected] = count
    return catalog_frame(selected=selected, counts=counts)


def controls_unread_frame(selected):
    sample = controls_frame(selected, count=3)
    for cards in (sample["menu"]["cards"], sample["catalog"]["cards"]):
        cards[selected]["count"] = None
        cards[selected]["confidence"] = 0
        cards[selected]["count_confirmed"] = False
    sample["menu"]["header_remaining"] = None
    sample["menu"]["header_roi_remaining"] = None
    sample["menu"]["header_roi_confidence"] = 0
    return sample


class LowStockRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_low4_unread_fresh3_fresh3_proposes_yellow_to_red_once(self):
        clock = FakeClock()
        stop = asyncio.Event()
        source, target = FLOWERS[1], FLOWERS[2]
        frames = [
            low_frame(source, 4, observed_at=1000.0),
            unread_frame(source, observed_at=1000.7),
            low_frame(source, 3, observed_at=1001.7),
            low_frame(source, 3, observed_at=1002.4),
            frame(selected=target, counts={flower: 20 for flower in FLOWERS},
                  observed_at=1003.0),
        ]

        def stop_after_verify(number, _sample):
            # The fifth read is the post-ACK target frame.  Let the next loop
            # observe once more so the verification path can consume it before
            # the stop guard wins.
            if number >= 6:
                stop.set()

        phone = MockPhone(frames, clock, on_observe=stop_after_verify)
        watch, events = make_watch(phone, stop, clock)
        await watch.run()

        taps = [action for action in phone.actions if action[0] == "tap_label"]
        self.assertEqual(taps, [("tap_label", source, target)])
        self.assertEqual(watch.switch_count, 1)
        self.assertTrue(any(event.get("reason") == "switch_verified" for event in events))
        self.assertTrue(any(event.get("reason") == COUNT_READ_RECOVERY_REASON
                            and event.get("diagnostics", {}).get("retry_in_seconds") <= 2
                            for event in events))

    async def test_unknown_count_never_touches_or_reuses_confirmation(self):
        clock = FakeClock()
        stop = asyncio.Event()
        source = FLOWERS[1]
        unknown = unread_frame(source, observed_at=1000.7)
        phone = MockPhone(
            [low_frame(source, 4, observed_at=1000.0), unknown, copy.deepcopy(unknown)],
            clock,
        )
        sleep = StopAfterSleep(clock, stop, after=3)
        watch, events = make_watch(phone, stop, clock, sleep=sleep)
        await watch.run()

        self.assertEqual(phone.tap_count, 0)
        self.assertEqual([action[0] for action in phone.actions], ["observe", "observe", "observe"])
        self.assertFalse(any(event.get("reason") == "navigation_disabled_read_only"
                             for event in events))
        self.assertTrue(all(event.get("diagnostics", {}).get("observation_only") is True
                            for event in events if event.get("reason") == COUNT_READ_RECOVERY_REASON))

    async def test_count_read_retry_falls_back_to_eight_not_thirty(self):
        clock = FakeClock()
        stop = asyncio.Event()
        source = FLOWERS[1]
        unknown = unread_frame(source, observed_at=1000.7)
        phone = MockPhone([
            low_frame(source, 4, observed_at=1000.0),
            unknown,
        ], clock)

        def keep_unknown_fresh(_number, sample):
            sample["observed_at"] = clock.time()

        phone.on_observe = keep_unknown_fresh
        sleep = StopAfterSleep(clock, stop, after=50)
        watch, events = make_watch(phone, stop, clock, sleep=sleep)
        await watch.run()

        retries = [event["diagnostics"].get("retry_in_seconds")
                   for event in events if event.get("reason") == COUNT_READ_RECOVERY_REASON]
        self.assertIn(1, retries)
        self.assertIn(8, retries)
        self.assertNotIn(30, retries)
        self.assertLessEqual(max(retries), 8)
        self.assertEqual(phone.tap_count, 0)

    async def test_verified_empty_idle_reports_manual_start_without_switch(self):
        clock = FakeClock()
        stop = asyncio.Event()
        sample = frame(
            selected=FLOWERS[0],
            planting=False,
            counts={flower: 0 for flower in FLOWERS},
            observed_at=1000.0,
        )
        sample["menu"]["evidence"] = "white_panel_and_disabled_play"
        sample["menu"]["planting_state"] = "exhausted"
        del sample["menu"]["cards"][FLOWERS[1]]
        phone = MockPhone([sample], clock)
        watch, events = make_watch(
            phone, stop, clock, sleep=StopAfterSleep(clock, stop, after=1)
        )
        await watch.run()

        self.assertEqual(phone.tap_count, 0)
        self.assertEqual(events[-1]["reason"], PETALS_EXHAUSTED_REASON)
        self.assertTrue(events[-1]["diagnostics"]["needs_manual_check"])
        self.assertLessEqual(events[-1]["diagnostics"]["retry_in_seconds"], 8)
        self.assertFalse(any(action[0] in {"open_menu", "expand_sheet", "reveal_four_colors"}
                             for action in phone.actions))

    async def test_unknown_or_invalid_idle_cannot_claim_exhaustion(self):
        for mutation in ("unknown_count", "invalid_menu"):
            with self.subTest(mutation=mutation):
                clock = FakeClock()
                stop = asyncio.Event()
                sample = frame(
                    selected=FLOWERS[0],
                    planting=False,
                    counts={flower: 0 for flower in FLOWERS},
                    observed_at=1000.0,
                )
                sample["menu"]["evidence"] = "white_panel_and_disabled_play"
                if mutation == "unknown_count":
                    sample["menu"]["cards"][FLOWERS[0]]["count"] = None
                    sample["menu"]["cards"][FLOWERS[0]]["confidence"] = 0
                    sample["menu"]["header_remaining"] = None
                else:
                    sample["menu"]["valid"] = False
                phone = MockPhone([sample], clock)
                watch, events = make_watch(
                    phone, stop, clock, sleep=StopAfterSleep(clock, stop, after=1)
                )
                await watch.run()

                self.assertEqual(phone.tap_count, 0)
                self.assertFalse(any(event.get("reason") == PETALS_EXHAUSTED_REASON
                                     for event in events))

    async def test_stop_during_low_read_wait_does_not_touch(self):
        clock = FakeClock()
        stop = asyncio.Event()
        source = FLOWERS[1]
        phone = MockPhone([
            low_frame(source, 4, observed_at=1000.0),
            unread_frame(source, observed_at=1000.7),
        ], clock)
        sleep = StopAfterSleep(clock, stop, after=2)
        watch, _events = make_watch(phone, stop, clock, sleep=sleep)
        await watch.run()

        self.assertTrue(stop.is_set())
        self.assertEqual(phone.tap_count, 0)
        self.assertEqual(phone.observe_count, 2)

    async def test_unrelated_missing_target_does_not_request_manual_expand(self):
        clock = FakeClock()
        stop = asyncio.Event()
        source, missing_target = FLOWERS[1], FLOWERS[2]
        sample = low_frame(source, 4, observed_at=1000.0)
        del sample["menu"]["cards"][missing_target]
        phone = MockPhone([sample], clock)
        watch, events = make_watch(
            phone, stop, clock, sleep=StopAfterSleep(clock, stop, after=1)
        )
        await watch.run()

        self.assertEqual(phone.tap_count, 0)
        self.assertEqual([action[0] for action in phone.actions], ["observe"])
        self.assertNotIn("expand_sheet", [action[0] for action in phone.actions])
        self.assertNotIn("reveal_four_colors", [action[0] for action in phone.actions])
        self.assertTrue(any(event.get("reason") == "confirming_low_petals"
                            for event in events))

    async def test_controls_queue_three_switches_survives_unread_interleavings(self):
        """The revisioned/catalog path must re-confirm after every unread gap."""

        clock = FakeClock()
        stop = asyncio.Event()
        steps = []
        for index, source in enumerate(FLOWERS[:3]):
            target = FLOWERS[(FLOWERS.index(source) + 1) % len(FLOWERS)]
            first_low = controls_frame(source, 4)
            if index:
                # The policy cooldown is measured from the previous verified
                # switch; advance the deterministic clock before the next
                # source's low-stock round.
                first_low = (31, first_low)
            steps.extend([
                first_low,
                controls_unread_frame(source),
                controls_frame(source, 3),
                controls_frame(source, 3),
                controls_frame(target, 80),
            ])
        # One ordinary high-stock frame proves the loop remains watching after
        # the third verified switch rather than stopping at the ACK boundary.
        steps.append(controls_frame(FLOWERS[3], 80))

        phone = CatalogPhone(clock, steps, stop=stop)
        events = []

        def publish(event):
            events.append(copy.deepcopy(event))
            if (event.get("state") == "watching"
                    and event.get("reason") != "switch_verified"
                    and event.get("switch_count") == 3):
                stop.set()

        watcher = PetalWatch(
            phone,
            Path("unused"),
            publish,
            stop,
            clock=clock.time,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            controls={"queue": default_queue()},
        )
        await watcher.run()

        taps = [action for action in phone.actions if action[0] == "tap_label"]
        self.assertEqual(
            taps,
            [
                ("tap_label", FLOWERS[0], FLOWERS[1]),
                ("tap_label", FLOWERS[1], FLOWERS[2]),
                ("tap_label", FLOWERS[2], FLOWERS[3]),
            ],
        )
        self.assertEqual(watcher.switch_count, 3)
        self.assertFalse(watcher.action_uncertain)
        self.assertTrue(any(event.get("state") == "watching"
                            and event.get("reason") != "switch_verified"
                            and event.get("switch_count") == 3
                            for event in events))
        self.assertFalse(any(event.get("reason") == "navigation_disabled_read_only"
                             for event in events))
        self.assertTrue(any(event.get("reason") == COUNT_READ_RECOVERY_REASON
                            for event in events))


if __name__ == "__main__":
    unittest.main()
