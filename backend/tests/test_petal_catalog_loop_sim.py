"""Offline cross-page planting loop scenarios on the stateful catalog simulator.

The production PetalWatch, CatalogRuntime and PetalDevice gates run unchanged;
only the screen is simulated (tests/petal_sim.py). Every scenario asserts
that the simulator recorded zero safety violations. All S1-S15 contract
scenarios are ordinary passing tests; no expected-failure exemptions remain.
"""
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from petal_sim import (  # noqa: E402
    ACTION_Y_MAX, ACTION_Y_MIN, LABEL_Y_MAX, LABEL_Y_MIN, ORDINARY, ROW_GAP,
    ScrollingCatalogPhone, bottle_signature, default_catalog, run_sim, runtime_module)
from core.petal_catalog import header_matches, sanitize_catalog, validate_queue  # noqa: E402

W, Y, R, B = ORDINARY
NAMES = default_catalog()
# Contract defaults; prefer the production constants once a track adds them.
LOCATE_BASE_SECONDS = getattr(runtime_module, "LOCATE_BASE_SECONDS", 30)
LOCATE_SECONDS_PER_ROW = getattr(runtime_module, "LOCATE_SECONDS_PER_ROW", 4)
LOCATE_MAX_SECONDS = getattr(runtime_module, "LOCATE_MAX_SECONDS", 240)
QUEUE_PROGRESS_KEYS = {"current", "next", "position", "total", "locate", "entries", "finished"}


def locate_budget(rows):
    return min(LOCATE_MAX_SECONDS, LOCATE_BASE_SECONDS + LOCATE_SECONDS_PER_ROW * rows)


def small_catalog():
    """4 ordinary + 8 specials (4 rows): a full locate miss stays short."""
    return [*ORDINARY, *NAMES[4:12]]


class SimulatorFidelityTests(unittest.IsolatedAsyncioTestCase):
    """The simulator itself: geometry, time, real device gates, violation detector."""

    def test_default_catalog_shape_matches_real_menu(self):
        sim = ScrollingCatalogPhone()
        self.assertEqual(len(sim.names), 89)
        self.assertEqual(sim.rows, 30)
        self.assertEqual(tuple(sim.names[:4]), ORDINARY)
        self.assertEqual([sim.row_of(n) for n in ORDINARY], [0, 0, 0, 1])
        self.assertEqual(sim.column_of(B), 0)
        self.assertAlmostEqual((LABEL_Y_MAX - LABEL_Y_MIN) / ROW_GAP, 2.47, places=2)
        self.assertAlmostEqual((ACTION_Y_MAX - ACTION_Y_MIN) / ROW_GAP, 1.65, places=2)
        self.assertEqual(sim.visible_names(), sim.names[:6])
        self.assertTrue(all(sim.action_safe(n) for n in sim.names[:6]))
        sim.scroll_to_row(1, y=.687)  # row 0 above the band, row 2 below it, still readable
        self.assertEqual(sim.visible_names(), sim.names[:9])
        self.assertEqual([sim.action_safe(n) for n in sim.names[:9]], [False] * 3 + [True] * 3 + [False] * 3)
        sim.scroll_to_row(2, y=.83)   # column 0 label behind the back button
        self.assertFalse(sim.action_safe(sim.names[6]))
        self.assertTrue(sim.action_safe(sim.names[7]))

    def test_bottle_signatures_identify_each_flower(self):
        signatures = [bottle_signature(name) for name in NAMES]
        for i, first in enumerate(signatures):
            self.assertTrue(header_matches(first, list(first)))
            for second in signatures[i + 1:]:
                self.assertFalse(header_matches(first, second))
        self.assertTrue(header_matches(signatures[0], [v + 5 for v in signatures[0]]))
        self.assertFalse(header_matches(signatures[0], [v + 30 for v in signatures[0]]))

    def test_saved_scan_seeds_queue_validation_like_the_service(self):
        sim = ScrollingCatalogPhone()
        catalog = sanitize_catalog(sim.catalog_snapshot(extra={"白色幽靈花": 3}))
        self.assertEqual(catalog["state"], "complete")
        self.assertEqual(len(catalog["entries"]), 90)
        entry = next(e for e in catalog["entries"] if e["id"] == NAMES[76])
        self.assertEqual(entry["location"]["view_rank"], 25)
        self.assertTrue(entry["count_verified"] and entry["identity_verified"])
        queue = validate_queue(dict(revision=1, repeat=True, entries=[
            dict(flower_id=W, reserve=0), dict(flower_id="白色幽靈花", reserve=0)]), catalog)
        self.assertEqual(len(queue["entries"]), 2)

    async def test_real_device_scroll_moves_window_costs_time_and_bumps_epoch(self):
        sim = ScrollingCatalogPhone()
        with sim.patched():
            first = await sim.observe_catalog("x")
            self.assertAlmostEqual(sim.clock.time() - first["observed_at"], 1.8, places=2)
            started = sim.clock.time()
            ack = await sim.device.scroll_catalog(first, "down")
            self.assertGreaterEqual(sim.clock.time() - started, 1.6)
            self.assertGreater(ack, first["observed_at"])
            self.assertAlmostEqual(sim.offset, .20, places=2)
            second = await sim.observe_catalog("x")
            self.assertEqual(second["view_epoch"], first["view_epoch"] + 1)
            self.assertGreater(second["observed_at"], first["observed_at"])
            self.assertAlmostEqual(second["catalog"]["cards"][B]["tap"][1],
                                   first["catalog"]["cards"][B]["tap"][1] - .20, places=2)
            # Production gate: geometry from before the gesture never reaches the screen.
            with self.assertRaisesRegex(ValueError, "stale_or_unverified_action"):
                await sim.device.scroll_catalog(first, "down")
            self.assertEqual(len(sim.scrolls), 1)
            sim.offset = sim.max_offset
            last = await sim.observe_catalog("x")
            self.assertTrue(last["catalog"]["scrollbar"]["at_bottom"])
            self.assertIn(NAMES[-1], last["catalog"]["cards"])
            self.assertIsNone(last["catalog"]["selected"])   # white is far off-screen
            self.assertEqual(last["menu"]["header_remaining"], sim.counts[W])
        self.assertEqual(sim.violations, [])

    async def test_catalog_tap_selects_after_ack_and_planting_drains_selected(self):
        target = NAMES[5]
        sim = ScrollingCatalogPhone(counts={W: 77, target: 50})
        with sim.patched():
            frame = await sim.observe_catalog("x")
            frame.update(catalog_target_verified=True,
                         catalog_source=dict(name=W, header_signature=frame["catalog"]["header_signature"],
                                             count=frame["menu"]["header_remaining"]))
            await sim.device.tap_catalog_label(frame, target=target, source=W)
            self.assertEqual(sim.selected, target)
            await sim.sleep(100)
            after = await sim.observe_catalog("x")
        self.assertEqual(after["catalog"]["selected"], target)
        self.assertEqual(sim.counts[target], 40)
        self.assertEqual(after["menu"]["header_remaining"], 40)
        self.assertEqual(sim.counts[W], 77)
        self.assertEqual(sim.taps[0]["landed"], target)
        self.assertEqual(sim.violations, [])

    async def test_exhaustion_capture_loss_and_lock_are_simulated(self):
        sim = ScrollingCatalogPhone(counts={W: 3})
        sim.lose_capture(sim.clock.time() + 50, 20)
        sim.lock_screen(sim.clock.time() + 100, 10)
        with sim.patched():
            await sim.sleep(40)
            idle = await sim.observe_catalog("x")
            self.assertFalse(idle["menu"]["planting"])
            self.assertEqual(idle["menu"]["header_remaining"], 0)
            await sim.sleep(10)
            before = sim.clock.time()
            with self.assertRaises(TimeoutError):
                await sim.observe_catalog("x")
            self.assertGreaterEqual(sim.clock.time() - before, 8)
            await sim.sleep(100 - (sim.clock.time() - before) - 50 + 1)
            with self.assertRaisesRegex(Exception, "device_locked_or_unknown"):
                await sim.observe_catalog("x")
        self.assertEqual(sim.violations, [])

    async def test_violation_detector_flags_gestures_that_bypass_the_gates(self):
        sim = ScrollingCatalogPhone(counts={W: 30})
        sim.reserves[W] = 25
        with sim.patched():
            await sim.sleep(60)                                                  # drains 30 -> 24
            frame = await sim.observe_catalog("x")

            async def raw(kind, payload, target=None, path="/session/s/wda/tap"):
                sim._intent = dict(kind=kind, frame=frame, target=target, source=W)
                try:
                    await sim._wda("POST", path, payload)
                finally:
                    sim._intent = None
            await sim.sleep(4)
            await raw("tap", {"x": .5 * 393, "y": .55 * 852}, target=Y)          # stale frame
            await raw("tap", {"x": .8 * 393, "y": .55 * 852}, target=R)          # re-tap, reused geometry
            sim.scroll_to_row(1, y=.687)
            frame = await sim.observe_catalog("x")
            await raw("tap", {"x": .5 * 393, "y": .924 * 852}, target=NAMES[7])  # visible, below the band
            scroll = {"actions": [{"actions": [
                {"type": "pointerMove", "duration": 0, "x": round(.5 * 393), "y": round(.85 * 852)},
                {"type": "pointerMove", "duration": 1200, "x": round(.5 * 393), "y": round(.5 * 852)}]}]}
            await raw("scroll", scroll, path="/session/s/actions")
            with self.assertRaises(RuntimeError):
                await sim.device.set_planting(frame, running=False, consuming_test_authorized=True)
        codes = {v["code"] for v in sim.violations}
        self.assertTrue({"stale_frame_gesture", "multiple_dispatch_per_proposal",
                         "geometry_reused_after_gesture", "tap_not_action_safe", "tap_outside_band", "scroll_too_large",
                         "scroll_outside_gutter", "scroll_through_card", "forbidden_action",
                         "source_below_reserve"} <= codes, codes)


class LoopScenarioTests(unittest.TestCase):
    """Real PetalWatch + CatalogRuntime + PetalDevice gates through whole planting loops."""

    def run_loop(self, sim, **kwargs):
        return run_sim(sim, **kwargs)

    def assert_safe(self, run):
        self.assertEqual(run.sim.violations, [], run.summary())
        self.assertFalse(run.real_timeout, run.summary())
        self.assertTrue(all(t["frame_age"] <= 5 for t in run.sim.taps), run.sim.taps)

    def assert_not_terminal(self, run):
        final = run.final()
        self.assertTrue(final is None or final["state"] != "needs_attention", run.summary())

    # S1
    def test_s1_ordinary_four_colour_wrap_on_first_page(self):
        sim = ScrollingCatalogPhone(counts={W: 12, Y: 40, R: 40, B: 40}, refill_on_leave=(40, 30))
        run = self.run_loop(sim, until=lambda r: len(r.verified()) >= 4, max_seconds=3000)
        self.assert_safe(run)
        self.assertEqual(run.verified(), [Y, R, B, W], run.summary())
        self.assertEqual(len(sim.taps), 4)
        self.assertEqual(sim.scrolls, [])
        self.assert_not_terminal(run)

    # S2
    def test_s2_near_special_two_rows_down_is_located_and_verified(self):
        near = NAMES[10]   # row 3: off-screen at the top of the menu
        sim = ScrollingCatalogPhone(counts={W: 35, near: 150})
        run = self.run_loop(sim, queue=[W, near], until=lambda r: r.verified(), max_seconds=900)
        self.assert_safe(run)
        self.assertEqual(run.verified(), [near], run.summary())
        self.assertTrue(all(s["direction"] == "down" for s in sim.scrolls))
        self.assertLessEqual(len(sim.scrolls), 4)
        located = sim.first_safe[near] - run.first("locating_next_flower")
        self.assertLessEqual(located, locate_budget(3))
        self.assertTrue(0 < sim.counts[W] <= 5, sim.counts[W])   # switched at the threshold

    # S3
    def test_s3_far_special_row_25_found_within_row_sized_budget(self):
        far = NAMES[76]
        sim = ScrollingCatalogPhone(counts={W: 31, far: 150})
        run = self.run_loop(sim, queue=[W, far], until=lambda r: r.verified(), max_seconds=1200)
        self.assert_safe(run)
        self.assertEqual(run.verified(), [far], run.summary())
        self.assertEqual(sim.row_of(far), 25)
        located = sim.first_safe[far] - run.first("locating_next_flower")
        self.assertLessEqual(located, locate_budget(25), run.summary())
        self.assertNotIn("catalog_target_not_found", run.seen)
        self.assertNotIn("target_unavailable", run.seen)

    # S4
    def test_s4_target_visible_below_tap_band_is_scrolled_to_and_switched(self):
        source, target = NAMES[4], NAMES[7]
        sim = ScrollingCatalogPhone(counts={source: 30, target: 150}, selected=source, offset=.10)
        self.assertTrue(sim.visible(target) and not sim.action_safe(target))
        run = self.run_loop(sim, queue=[source, target], until=lambda r: r.verified(), max_seconds=900)
        self.assert_safe(run)
        self.assertEqual(run.verified(), [target], run.summary())
        self.assertEqual(sim.scrolls[0]["direction"], "down")

    # S4 (mirror)
    def test_s4_target_visible_above_tap_band_is_scrolled_to_and_switched(self):
        source = NAMES[4]
        sim = ScrollingCatalogPhone(counts={source: 30, Y: 150}, selected=source, offset=.10)
        self.assertTrue(sim.visible(Y) and not sim.action_safe(Y))
        run = self.run_loop(sim, queue=[source, Y], until=lambda r: r.verified(), max_seconds=900)
        self.assert_safe(run)
        self.assertEqual(run.verified(), [Y], run.summary())
        self.assertEqual(sim.scrolls[0]["direction"], "up")

    # S5
    def test_s5_absent_entry_is_skipped_after_two_misses_and_next_entry_used(self):
        names = small_catalog()
        ghost, nxt = "白色幽靈花", names[9]
        sim = ScrollingCatalogPhone(names, counts={W: 45, nxt: 150})
        run = self.run_loop(sim, queue=[W, ghost, nxt], catalog=sim.catalog_snapshot(extra={ghost: 2}),
                            until=lambda r: r.verified(), max_seconds=1500)
        self.assert_safe(run)
        self.assertIn("target_unavailable", run.seen, run.summary())
        self.assertEqual(run.verified(), [nxt], run.summary())
        self.assertTrue(sim.planting)
        self.assert_not_terminal(run)

    # S6
    def test_s6_empty_and_low_entries_are_skipped_without_a_long_scroll(self):
        empty, low, good = NAMES[60], NAMES[36], NAMES[13]   # rows 20, 12, 4
        sim = ScrollingCatalogPhone(counts={W: 40, empty: 0, low: 4, good: 200})
        run = self.run_loop(sim, queue=[W, empty, low, good], until=lambda r: r.verified(), max_seconds=900)
        self.assert_safe(run)
        self.assertEqual(run.verified(), [good], run.summary())
        self.assertLessEqual(len(sim.scrolls), 8, run.summary())
        low_visible_from = .55 + sim.row_of(low) * ROW_GAP - LABEL_Y_MAX
        self.assertLess(sim.max_offset_seen, low_visible_from, "scrolled to a known-low entry")

    # S7
    def test_s7_transient_header_conflict_during_locate_is_reread(self):
        target = NAMES[30]   # row 10
        sim = ScrollingCatalogPhone(counts={W: 31, target: 150})
        sim.fail_header(2, offscreen_only=True)
        run = self.run_loop(sim, queue=[W, target], until=lambda r: r.verified(), max_seconds=1200)
        self.assert_safe(run)
        self.assertTrue(sim.faults_used, "the header conflict was never served")
        self.assert_not_terminal(run)
        self.assertEqual(run.verified(), [target], run.summary())

    # S8
    def test_s8_uncertain_scroll_delivery_is_terminal_without_more_gestures(self):
        target = NAMES[30]
        sim = ScrollingCatalogPhone(counts={W: 31, target: 150})
        sim.fail_scroll(2)
        run = self.run_loop(sim, queue=[W, target], until=lambda r: r.final(), max_seconds=900)
        self.assert_safe(run)
        self.assertEqual(len(sim.scrolls), 2)
        self.assertEqual(sim.taps, [])
        self.assertIsNotNone(run.final(), run.summary())
        self.assertEqual(run.final()["reason"], "scroll_delivery_unverified", run.summary())

    # S9
    def test_s9_wrong_card_tap_is_terminal_switch_unconfirmed_without_retap(self):
        sim = ScrollingCatalogPhone(counts={W: 12, Y: 40, R: 40})
        sim.wrong_tap(1)
        run = self.run_loop(sim, until=lambda r: r.final(), max_seconds=900)
        self.assert_safe(run)
        self.assertEqual([(t["target"], t["landed"]) for t in sim.taps], [(Y, R)])
        self.assertEqual(run.verified(), [])
        self.assertIsNotNone(run.final(), run.summary())
        self.assertEqual(run.final()["reason"], "switch_unconfirmed", run.summary())

    # S10
    def test_s10_capture_loss_without_action_in_flight_waits_and_recovers(self):
        sim = ScrollingCatalogPhone(counts={W: 40, Y: 80})
        outage = sim.clock.time() + 60
        sim.lose_capture(outage, 90)
        run = self.run_loop(sim, until=lambda r: r.verified(), max_seconds=900)
        self.assert_safe(run)
        self.assertIn("capture_waiting", run.seen, run.summary())
        self.assert_not_terminal(run)
        self.assertTrue(any(t > outage + 90 and p.get("state") == "watching" for t, p in run.events))
        self.assertEqual(run.verified(), [Y], run.summary())

    # S11
    def test_s11_user_picks_another_flower_after_exhaustion_and_queue_continues(self):
        sim = ScrollingCatalogPhone(counts={W: 8, Y: 2, R: 2, B: 100})

        def player(s):
            s.add_petals(Y, 100)
            s.user_select(R, petals=60)
        sim.when(lambda s: s.counts[W] == 0 and not s.planting, lambda s: s.after(30, player))
        run = self.run_loop(sim, queue=[W, Y, R], until=lambda r: r.verified(), max_seconds=1500)
        self.assert_safe(run)
        self.assertIn("manual_selection_adopted", run.seen, run.summary())
        self.assertEqual([(s["cause"], s["target"]) for s in sim.selections], [("user", R), ("watcher", Y)])
        self.assertEqual(run.verified(), [Y], run.summary())

    # S12
    def test_s12_all_other_entries_low_waits_without_repeated_gestures(self):
        low_a, low_b = NAMES[15], NAMES[31]   # rows 5 and 10
        sim = ScrollingCatalogPhone(counts={W: 30, low_a: 3, low_b: 2})
        run = self.run_loop(sim, queue=[W, low_a, low_b], max_seconds=420,
                            until=lambda r: r.first("no_usable_entries") is not None
                            and r.elapsed() > r.first("no_usable_entries") - r.started_at + 180)
        self.assert_safe(run)
        self.assertEqual(sim.taps, [])
        self.assertIn("no_usable_entries", run.seen, run.summary())
        since = run.first("no_usable_entries")
        self.assertEqual([s for s in sim.scrolls if s["t"] > since], [])
        self.assertLessEqual(len(sim.scrolls), 20)

    # S13
    def test_s13_repeat_false_finishes_with_queue_exhausted(self):
        sim = ScrollingCatalogPhone(counts={W: 12, Y: 40})
        run = self.run_loop(sim, queue=[W, Y], repeat=False, max_seconds=900,
                            until=lambda r: r.first("queue_exhausted") is not None
                            and r.elapsed() > r.first("queue_exhausted") - r.started_at + 60)
        self.assert_safe(run)
        self.assertEqual(run.verified(), [Y], run.summary())
        self.assertIn("queue_exhausted", run.seen, run.summary())
        self.assertEqual(len(sim.taps), 1)
        self.assertEqual(sim.scrolls, [])
        self.assert_not_terminal(run)

    # S14 (reserve 0): cross-page loop with wrap already works today; guards fidelity.
    def test_s14_long_run_reserve_0_wraps_across_specials(self):
        specials = [NAMES[10], NAMES[25], NAMES[46], NAMES[76]]   # rows 3, 8, 15, 25
        queue = [W, Y, *specials]
        sim = ScrollingCatalogPhone(counts={name: 45 for name in queue}, refill_on_leave=(40, 60))
        run = self.run_loop(sim, queue=queue, until=lambda r: len(r.verified()) >= 12, max_seconds=7200)
        self.assert_safe(run)
        self.assertEqual(run.verified()[:12], (queue[1:] + queue * 2)[:12], run.summary())
        self.assertTrue(any(s["direction"] == "up" for s in sim.scrolls))   # wrap back to row 0
        self.assert_not_terminal(run)

    # S14
    def test_s14_long_run_twelve_switches_across_specials_with_reserve_20(self):
        specials = [NAMES[10], NAMES[25], NAMES[46], NAMES[76]]   # rows 3, 8, 15, 25
        queue = [W, Y, *specials]
        sim = ScrollingCatalogPhone(counts={name: 60 for name in queue}, refill_on_leave=(40, 60))
        run = self.run_loop(sim, queue=queue, reserve=20, until=lambda r: len(r.verified()) >= 12,
                            max_seconds=7200)
        self.assert_safe(run)   # includes source_below_reserve
        verified = run.verified()
        self.assertGreaterEqual(len(verified), 12, run.summary())
        self.assertEqual(verified[:12], (queue[1:] + queue * 2)[:12], run.summary())
        self.assert_not_terminal(run)

    # S15
    def test_s15_inventory_and_queue_progress_are_published(self):
        near = NAMES[10]
        sim = ScrollingCatalogPhone(counts={W: 35, near: 150})
        run = self.run_loop(sim, queue=[W, near], max_seconds=900, until=lambda r: r.verified()
                            and r.elapsed() > r.first("switch_verified") - r.started_at + 30)
        self.assert_safe(run)
        inventory = [p for _, p in run.events if p.get("type") == "inventory"]
        self.assertTrue(inventory, run.summary())
        for payload in inventory:
            self.assertLessEqual(len(payload["cards"]), 240)
            self.assertTrue(all(type(c.get("count")) is int and c.get("count_confirmed") is True
                                for c in payload["cards"].values()))
        self.assertTrue(any(near in p["cards"] for p in inventory))
        progress = [p["diagnostics"]["queue_progress"] for p in run.statuses()
                    if isinstance(p.get("diagnostics"), dict) and "queue_progress" in p["diagnostics"]]
        self.assertTrue(progress, run.summary())
        self.assertTrue(all(QUEUE_PROGRESS_KEYS <= set(p) for p in progress))
        self.assertTrue(any((p.get("locate") or {}).get("target") == near for p in progress))
        self.assertTrue(any(p.get("current") == near for p in progress))


if __name__ == "__main__":
    unittest.main()
