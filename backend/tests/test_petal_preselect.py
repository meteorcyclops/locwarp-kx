"""Idle queue pre-selection: select the first queued flower, never start planting.

Field case 2026-10-10 20:43: the queue held four 扶桑花 colours (rows 14-15),
the phone had 白色花瓣 selected with 3 petals and was not planting, and the
assistant only waited for a manual start on page 1.
"""

import asyncio
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from petal_sim import ScrollingCatalogPhone, SimRun  # noqa: E402

QUEUE = ["白色扶桑花", "黃色扶桑花", "紅色扶桑花", "藍色扶桑花"]


def run_until(sim, queue, *, until, catalog=None, max_seconds=900):
    run = SimRun(sim, queue=queue, catalog=catalog, until=until, max_seconds=max_seconds, max_real_seconds=60)
    asyncio.run(run.run())
    return run


def seen(reason):
    return lambda run: reason in run.seen


class PreselectTests(unittest.TestCase):
    def assert_safe(self, sim):
        self.assertEqual(sim.violations, [])
        self.assertFalse(sim.planting, "the watcher never starts planting")

    def test_idle_low_source_scrolls_to_first_queued_flower_and_selects_it(self):
        sim = ScrollingCatalogPhone(counts={"白色花瓣": 3}, default_count=300, planting=False)
        run = run_until(sim, QUEUE, until=seen("queue_flower_preselected"))
        self.assert_safe(sim)
        self.assertIn("preselecting_queue_flower", run.seen, run.summary())
        self.assertIn("queue_flower_preselected", run.seen, run.summary())
        self.assertEqual(sim.selected, "白色扶桑花")
        self.assertEqual(len(sim.taps), 1)
        self.assertEqual(sim.taps[0]["landed"], "白色扶桑花")
        self.assertGreater(len(sim.scrolls), 0, "the target sits rows away from page 1")

    def test_after_preselection_it_waits_for_the_player_without_more_gestures(self):
        sim = ScrollingCatalogPhone(counts={"白色花瓣": 3}, default_count=300, planting=False)
        state = {}

        def until(run):
            if "queue_flower_preselected" in run.seen and "at" not in state:
                state["at"] = run.elapsed()
                state["scrolls"], state["taps"] = len(sim.scrolls), len(sim.taps)
            return "at" in state and run.elapsed() - state["at"] > 120
        run = run_until(sim, QUEUE, until=until)
        self.assert_safe(sim)
        self.assertIn("waiting_for_manual_planting", run.seen, run.summary())
        self.assertEqual((len(sim.scrolls), len(sim.taps)), (state["scrolls"], state["taps"]))

    def test_usable_queued_source_is_left_alone(self):
        sim = ScrollingCatalogPhone(counts={"白色花瓣": 300}, default_count=300, planting=False)
        run = run_until(sim, ["白色花瓣"] + QUEUE, until=seen("waiting_for_manual_planting"), max_seconds=120)
        self.assert_safe(sim)
        self.assertNotIn("preselecting_queue_flower", run.seen, run.summary())
        self.assertEqual((sim.taps, sim.scrolls), ([], []))

    def test_missing_target_is_tried_once_then_waits_for_the_player(self):
        sim = ScrollingCatalogPhone(counts={"白色花瓣": 3}, default_count=300, planting=False)
        ghost = "白色幽靈花"
        state = {}

        def until(run):
            if "preselect_unavailable" in run.seen and "at" not in state:
                state["at"], state["scrolls"] = run.elapsed(), len(sim.scrolls)
            return "at" in state and run.elapsed() - state["at"] > 120
        run = run_until(sim, [ghost], catalog=sim.catalog_snapshot(extra={ghost: 20}), until=until)
        self.assert_safe(sim)
        self.assertEqual(sim.taps, [])
        self.assertEqual(sim.selected, "白色花瓣")
        self.assertEqual(len(sim.scrolls), state["scrolls"], "no repeated search after the one attempt")
        self.assertIn("waiting_for_manual_planting", run.seen, run.summary())

    def test_wrong_card_is_terminal_without_a_second_tap(self):
        sim = ScrollingCatalogPhone(counts={"白色花瓣": 3}, default_count=300, planting=False)
        sim.wrong_tap(1)
        run = run_until(sim, QUEUE, until=lambda r: r.state.get("last") == "needs_attention")
        self.assertFalse(sim.planting)
        self.assertEqual(len(sim.taps), 1)
        self.assertEqual(run.reasons()[-1], "switch_unconfirmed", run.summary())


if __name__ == "__main__":
    unittest.main()
