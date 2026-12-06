"""Headerless low-stock safety regressions for the watcher and action gates.

These tests use the existing mock-only watcher fixtures.  They do not connect
to a phone: a missing header is actionable only when the selected card has an
independent highlight and a confirmed count, while one-shot/manual paths stay
strict.
"""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


BACKEND = Path(__file__).parents[1]
TESTS = Path(__file__).parent
SCRIPTS = Path(__file__).parents[2] / "scripts"
for path in (BACKEND, TESTS, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from core.petal_watch import FLOWERS  # noqa: E402
from petal_targets import checked_switch_target  # noqa: E402
import petal_device_control as device_control  # noqa: E402
from test_petal_watch import (  # noqa: E402
    FakeClock,
    MockPhone,
    StopAfterSleep,
    frame,
    make_watch,
)


def headerless_frame(*, selected="白色花瓣", counts=None, observed_at=1000.0,
                     planting=True, **kwargs):
    """Build a frame with explicit, independent selected-card evidence."""
    sample = frame(selected=selected, counts=counts, observed_at=observed_at,
                   planting=planting, **kwargs)
    menu = sample["menu"]
    # test_petal_watch.frame fills a missing header for ordinary tests; clear
    # it here deliberately so this fixture cannot accidentally become strict.
    menu["header_remaining"] = None
    menu["selection_evidence"] = "unique_card_highlight"
    menu["cards"][selected]["count_confirmed"] = True
    return sample


def headerless_target_frame(*, source_count=5, target_count=88,
                            selected="白色花瓣", observed_at=1000.0,
                            planting=True):
    counts = {flower: 20 for flower in FLOWERS}
    counts["白色花瓣"] = source_count
    counts["黃色花瓣"] = target_count
    return headerless_frame(selected=selected, counts=counts,
                            observed_at=observed_at, planting=planting)


class HeaderlessLowStockWatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_headerless_low_stock_needs_two_fresh_frames_then_fresh_target(self):
        """5/4/3 are observable, but only two fresh confirmations may tap."""
        for source_count in (5, 4, 3):
            with self.subTest(source_count=source_count):
                clock = FakeClock()
                stop = asyncio.Event()
                counts = {flower: 20 for flower in FLOWERS}
                counts["白色花瓣"] = source_count
                counts["黃色花瓣"] = 88
                frames = [
                    headerless_frame(counts=counts, observed_at=1000.0),
                    headerless_frame(counts=counts, observed_at=1000.7),
                    headerless_frame(selected="黃色花瓣", counts=counts,
                                     observed_at=1001.2),
                ]

                def stop_after_posttap(number, _sample):
                    # Stop on the next loop, after the post-tap frame was
                    # verified; cancellation during observe must win instead.
                    if number >= 4:
                        stop.set()

                phone = MockPhone(frames, clock, on_observe=stop_after_posttap)
                watch, _events = make_watch(phone, stop, clock)
                await watch.run()

                self.assertEqual(phone.tap_count, 1)
                self.assertEqual(watch.switch_count, 1)
                self.assertFalse(watch.action_uncertain)

    async def test_headerless_missing_evidence_or_bad_source_never_taps(self):
        cases = {
            "missing_evidence": lambda sample: sample["menu"].pop("selection_evidence"),
            "low_confidence": lambda sample: sample["menu"]["cards"]["白色花瓣"].update(confidence=.89),
            "header_mismatch": lambda sample: sample["menu"].update(header_remaining=4),
            "header_conflict": lambda sample: sample["menu"].update(
                header_remaining=5, header_conflict=True),
        }
        for name, corrupt in cases.items():
            with self.subTest(case=name):
                clock = FakeClock()
                stop = asyncio.Event()
                sample = headerless_target_frame()
                corrupt(sample)
                phone = MockPhone([sample], clock)
                watch, _events = make_watch(
                    phone, stop, clock,
                    sleep=StopAfterSleep(clock, stop, after=1),
                )
                await watch.run()
                self.assertEqual(phone.tap_count, 0)


class HeaderlessActionGateTests(unittest.TestCase):
    def test_checked_switch_target_is_strict_by_default_and_explicitly_opt_in(self):
        payload = headerless_target_frame()
        with self.assertRaisesRegex(ValueError, "source_header_mismatch"):
            checked_switch_target(
                payload,
                target="黃色花瓣",
                source="白色花瓣",
                now=1000.5,
                size={"width": 393, "height": 852},
            )

        point = checked_switch_target(
            payload,
            target="黃色花瓣",
            source="白色花瓣",
            now=1000.5,
            size={"width": 393, "height": 852},
            allow_missing_header=True,
        )
        self.assertEqual(point, {"x": .50 * 393, "y": .70 * 852})

    async def _manual_tap(self, payload, *, allow=False):
        phone = device_control.PetalDevice(
            None, "session", None, None,
            SimpleNamespace(done=lambda: False),
        )
        phone.check = AsyncMock()
        if allow:
            phone.allow_headerless_switch = True
        with patch.object(device_control.time, "time", return_value=1000.5), \
                patch.object(device_control, "request", new_callable=AsyncMock) as request:
            result = await phone.tap_label(
                payload, target="黃色花瓣", source="白色花瓣")
        return result, request

    def test_manual_device_path_defaults_to_strict_header(self):
        payload = headerless_target_frame()

        async def check():
            with self.assertRaisesRegex(ValueError, "source_header_mismatch"):
                await self._manual_tap(payload)

        asyncio.run(check())

    def test_manual_device_path_accepts_headerless_only_when_explicitly_enabled(self):
        payload = headerless_target_frame()

        async def check():
            result, request = await self._manual_tap(payload, allow=True)
            self.assertEqual(result, 1000.5)
            request.assert_awaited_once()

        asyncio.run(check())

    def test_idle_zero_cannot_start_planting(self):
        counts = {flower: 0 for flower in FLOWERS}
        payload = frame(selected="白色花瓣", planting=False, counts=counts,
                        observed_at=1000.0, sheet_y=.235)
        payload["menu"]["header_remaining"] = 0
        phone = device_control.PetalDevice(
            None, "session", None, None,
            SimpleNamespace(done=lambda: False),
        )
        phone.check = AsyncMock()

        async def check():
            with patch.object(device_control.time, "time", return_value=1000.5), \
                    patch.object(device_control, "request", new_callable=AsyncMock) as request:
                with self.assertRaisesRegex(ValueError, "insufficient_or_unverified_stock"):
                    await phone.set_planting(
                        payload,
                        running=True,
                        consuming_test_authorized=True,
                    )
                request.assert_not_awaited()

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
