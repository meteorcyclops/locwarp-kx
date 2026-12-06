"""A stopped catalog scan returns to the planted flower and keeps its first cause.

Field case 2026-10-10 18:12/18:15: two planting scans stopped around page 5,
the single return gesture could not reach the source two rows up, and the
only reported reason was selected_flower_offscreen. The watcher then stopped
switching. These scenarios run the real PetalWatch/CatalogRuntime/PetalDevice
gates on the stateful simulator.
"""

import asyncio
import copy
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from petal_sim import ScrollingCatalogPhone, SimRun  # noqa: E402
from core.petal_catalog_runtime import FRAME_REREAD_LIMIT  # noqa: E402


def scan(sim, *, max_seconds=1500):
    def until(harness):
        return any(payload.get("type") == "catalog"
                   and payload.get("catalog", {}).get("state") in ("complete", "partial")
                   for _, payload in harness.events)
    run = SimRun(sim, until=until, max_seconds=max_seconds, max_real_seconds=60)
    run.controls["scan_id"] = "restore-test"
    asyncio.run(run.run())
    return run


def final_catalog(run):
    return next(payload["catalog"] for _, payload in reversed(run.events)
                if payload.get("type") == "catalog"
                and payload["catalog"].get("state") in ("complete", "partial"))


def stop_record(run):
    return next((payload.get("diagnostics", {}) for _, payload in run.events
                 if payload.get("reason") == "catalog_scan_stopped"), None)


def break_catalog_after(sim, row, *, frames=None):
    """Make inventory frames invalid (non-safety catalog_invalid) once the list passed ``row``.

    ``frames`` consecutive bad frames (default: more than the no-gesture
    re-read limit, so the scan really stops); None after that limit = forever.
    """
    original = sim.device.observe_catalog_inventory
    state = {"fired": 0}
    limit = FRAME_REREAD_LIMIT + 1 if frames is None else frames

    async def observe(path):
        frame = await original(path)
        if sim.offset >= sim.row_y(row, 0) - sim.row_y(0, 0) and (limit < 0 or state["fired"] < limit):
            state["fired"] += 1
            frame = copy.deepcopy(frame)
            frame["catalog"]["valid"] = False
        return frame

    sim.device.observe_catalog_inventory = observe
    return state


class ScanRestoreTests(unittest.TestCase):
    def test_low_header_read_after_source_left_scrolls_back_without_tapping(self):
        # At ~0.1 petal/s a full scan uses ~35 petals and a scan only starts
        # above 75, so a mid-scan 30-petal stop needs a low header read. One
        # unflagged ROI read of 6 after the source scrolled away stops the scan.
        sim = ScrollingCatalogPhone(planting=True, default_count=361)
        original = sim.device.observe_catalog_inventory
        state = {"fired": 0}

        async def observe(path):
            frame = await original(path)
            if sim.offset >= sim.row_y(5, 0) - sim.row_y(0, 0) and not state["fired"]:
                state["fired"] = 1
                frame = copy.deepcopy(frame)
                frame["menu"].update(header_roi_remaining=6, header_roi_confidence=1.0)
            return frame

        sim.device.observe_catalog_inventory = observe
        run = scan(sim)
        catalog = final_catalog(run)
        record = stop_record(run)
        self.assertEqual(sim.violations, [])
        self.assertEqual(sim.taps, [])
        self.assertEqual((catalog["state"], catalog["reason"]), ("partial", "scan_low_stock"), run.summary())
        self.assertTrue(sim.visible(sim.selected), "the planted flower is back on screen")
        self.assertEqual(record["scan_stop_reason"], "scan_low_stock")
        self.assertEqual(record["scan_stop_phase"], "traversing")
        self.assertGreaterEqual(record["scan_stop_page"], 4)
        self.assertEqual((record["scan_low_stock_source"], record["scan_low_stock_value"]), ("header_roi", 6))
        self.assertEqual(record["scan_restore_result"], "restored")
        self.assertGreaterEqual(record["scan_restore_gestures"], 2, "more than the old single return gesture")

    def test_non_safety_problem_after_source_left_restores_and_keeps_first_cause(self):
        sim = ScrollingCatalogPhone(planting=True, default_count=300)
        injected = break_catalog_after(sim, 5)
        run = scan(sim)
        catalog = final_catalog(run)
        record = stop_record(run)
        self.assertEqual(injected["fired"], FRAME_REREAD_LIMIT + 1)
        self.assertEqual(sim.violations, [])
        self.assertEqual(sim.taps, [])
        self.assertEqual(catalog["reason"], "catalog_invalid", run.summary())
        self.assertTrue(sim.visible(sim.selected))
        self.assertEqual(record["scan_stop_reason"], "catalog_invalid")
        self.assertEqual(record["scan_stop_phase"], "traversing")
        self.assertEqual(record["scan_restore_result"], "restored")
        self.assertGreaterEqual(record["scan_restore_gestures"], 2)
        self.assertNotIn("scan_low_stock_source", record)

    def test_failed_restore_still_reports_the_first_cause(self):
        sim = ScrollingCatalogPhone(planting=True, default_count=300)
        break_catalog_after(sim, 5, frames=-1)
        run = scan(sim)
        catalog = final_catalog(run)
        record = stop_record(run)
        self.assertEqual(sim.violations, [])
        self.assertEqual(sim.taps, [])
        self.assertEqual(catalog["reason"], "selected_flower_offscreen")
        self.assertEqual(record["scan_stop_reason"], "catalog_invalid")
        self.assertEqual(record["scan_restore_result"], "failed")

    def test_safety_stop_never_adds_a_return_gesture(self):
        sim = ScrollingCatalogPhone(planting=True, default_count=300)
        original = sim.device.observe_catalog_inventory

        async def observe(path):
            if sim.offset >= sim.row_y(5, 0) - sim.row_y(0, 0) and sim._signature_drift is None:
                sim.drift_signature(50, 40)
            return await original(path)

        sim.device.observe_catalog_inventory = observe
        run = scan(sim)
        record = stop_record(run)
        self.assertEqual(sim.violations, [])
        self.assertEqual(sim.taps, [])
        self.assertEqual(record["scan_stop_reason"], "header_mismatch")
        self.assertEqual(record["scan_restore_result"], "skipped_safety")
        self.assertEqual(record["scan_restore_gestures"], 0)


if __name__ == "__main__":
    unittest.main()


class ScanStopProtocolTests(unittest.TestCase):
    def test_service_keeps_the_stop_record_and_drops_unknown_values(self):
        from core.petal_service import _safe_reason, _sanitize_diagnostics

        record = _sanitize_diagnostics({
            "scan_stop_reason": "scan_low_stock", "scan_stop_phase": "traversing",
            "scan_stop_page": 5, "scan_low_stock_source": "header_roi", "scan_low_stock_value": 6,
            "scan_restore_result": "restored", "scan_restore_gestures": 4,
        })
        self.assertEqual(record, {
            "scan_stop_reason": "scan_low_stock", "scan_stop_phase": "traversing",
            "scan_stop_page": 5, "scan_low_stock_source": "header_roi", "scan_low_stock_value": 6,
            "scan_restore_result": "restored", "scan_restore_gestures": 4,
        })
        self.assertEqual(_safe_reason("catalog_scan_stopped", "waiting"), "catalog_scan_stopped")
        rejected = _sanitize_diagnostics({"scan_stop_reason": "raw OCR text", "scan_stop_phase": "/tmp/x",
                                          "scan_low_stock_source": "anything", "scan_restore_result": "maybe"})
        self.assertFalse(rejected)


class ScanRereadTests(unittest.TestCase):
    def test_one_unreadable_planting_frame_near_the_bottom_does_not_end_the_scan(self):
        # 2026-10-10 20:40: planting_unknown on one frame at page 28 ended an
        # idle scan one or two pages before the bottom.
        sim = ScrollingCatalogPhone(planting=False, default_count=120)
        original = sim.device.observe_catalog_inventory
        state = {"fired": 0}

        async def observe(path):
            frame = await original(path)
            if sim.offset >= sim.row_y(24, 0) - sim.row_y(0, 0) and not state["fired"]:
                state["fired"] = 1
                frame = copy.deepcopy(frame)
                frame["menu"]["planting"] = None
            return frame

        sim.device.observe_catalog_inventory = observe
        run = scan(sim)
        catalog = final_catalog(run)
        self.assertEqual(state["fired"], 1)
        self.assertEqual(sim.violations, [])
        self.assertEqual(sim.taps, [])
        self.assertEqual((catalog["state"], catalog["reason"]), ("complete", "scan_complete"), run.summary())
        self.assertIsNone(stop_record(run))

    def test_persistently_unreadable_frames_still_stop_and_restore(self):
        sim = ScrollingCatalogPhone(planting=False, default_count=120)
        original = sim.device.observe_catalog_inventory

        async def observe(path):
            frame = await original(path)
            if sim.offset >= sim.row_y(10, 0) - sim.row_y(0, 0) and not getattr(sim, "_restoring", False):
                frame = copy.deepcopy(frame)
                frame["menu"]["planting"] = None
            return frame

        sim.device.observe_catalog_inventory = observe
        run = scan(sim)
        record = stop_record(run)
        self.assertEqual(sim.violations, [])
        self.assertEqual(sim.taps, [])
        self.assertEqual(record["scan_stop_reason"], "planting_unknown")
