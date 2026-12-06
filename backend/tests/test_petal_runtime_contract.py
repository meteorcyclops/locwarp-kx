"""Focused offline checks for the petal catalog runtime contract."""

import asyncio
import dataclasses
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BACKEND = TESTS.parent
for path in (str(TESTS), str(BACKEND)):
    if path not in sys.path:
        sys.path.insert(0, path)

from petal_sim import ScrollingCatalogPhone, default_catalog  # noqa: E402
from core.petal_catalog_runtime import (  # noqa: E402
    LOCATE_BASE_SECONDS,
    LOCATE_MAX_SECONDS,
    LOCATE_SECONDS_PER_ROW,
    LocateResult,
    CatalogRuntime,
)
from core.petal_watch import WatchFault  # noqa: E402


class PetalRuntimeContractTests(unittest.IsolatedAsyncioTestCase):
    async def _locate(self, sim, target, *, reserve=0, budget_rows=None,
                      target_reserve=None):
        messages = []
        stop = asyncio.Event()
        with sim.patched():
            first = await sim.observe_catalog("contract")
            runtime = CatalogRuntime(
                sim.device, Path("contract"), messages.append, stop,
                clock=sim.clock.time, monotonic=sim.clock.monotonic,
                catalog=sim.catalog_snapshot(),
            )
            result = await runtime.locate(
                target, sim.selected, first["catalog"]["header_signature"],
                reserve=reserve, budget_rows=budget_rows,
                target_reserve=target_reserve,
            )
        return result, messages

    async def test_result_is_frozen_and_dynamic_budget_is_capped(self):
        result = LocateResult("not_found", None, {}, 0, 0.0, "down")
        self.assertTrue(dataclasses.is_dataclass(result))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result.status = "found"
        self.assertEqual(
            min(LOCATE_MAX_SECONDS, LOCATE_BASE_SECONDS + LOCATE_SECONDS_PER_ROW * 25),
            130,
        )
        self.assertEqual(LOCATE_MAX_SECONDS, 240)

    async def test_visible_untappable_card_moves_toward_safe_band(self):
        names = default_catalog()
        source, target = names[4], names[7]
        sim = ScrollingCatalogPhone(
            counts={source: 30, target: 150}, selected=source, offset=.10,
        )
        result, _ = await self._locate(sim, target, budget_rows=3)
        self.assertEqual(result.status, "found")
        self.assertEqual(sim.scrolls[0]["direction"], "down")
        self.assertTrue(result.frame["catalog"]["cards"][target]["action_safe"])

    async def test_source_and_target_reserves_stop_before_any_tap(self):
        names = default_catalog()
        source, target = names[0], names[10]
        sim = ScrollingCatalogPhone(counts={source: 6, target: 150}, selected=source)
        result, _ = await self._locate(sim, target, reserve=0, budget_rows=3)
        self.assertEqual(result.status, "source_low")
        self.assertEqual(sim.scrolls, [])
        self.assertEqual(sim.taps, [])

        sim = ScrollingCatalogPhone(counts={source: 100, target: 14}, selected=source)
        result, _ = await self._locate(sim, target, reserve=0, budget_rows=3)
        self.assertEqual(result.status, "target_low")
        self.assertEqual(sim.taps, [])

    async def test_uncertain_scroll_is_terminal_and_never_replayed(self):
        names = default_catalog()
        target = names[30]
        sim = ScrollingCatalogPhone(counts={names[0]: 31, target: 150})
        sim.fail_scroll(2)
        messages = []
        stop = asyncio.Event()
        with sim.patched():
            first = await sim.observe_catalog("contract")
            runtime = CatalogRuntime(
                sim.device, Path("contract"), messages.append, stop,
                clock=sim.clock.time, monotonic=sim.clock.monotonic,
                catalog=sim.catalog_snapshot(),
            )
            with self.assertRaisesRegex(WatchFault, "scroll_delivery_unverified"):
                await runtime.locate(target, names[0], first["catalog"]["header_signature"],
                                     budget_rows=20)
        self.assertEqual(len(sim.scrolls), 2)
        self.assertEqual(sim.taps, [])

    async def test_transient_offscreen_header_conflict_rereads_without_gesture(self):
        names = default_catalog()
        source, target = names[0], names[24]
        sim = ScrollingCatalogPhone(counts={source: 120, target: 150}, selected=source)
        sim.fail_header(2, offscreen_only=True)
        result, messages = await self._locate(sim, target, budget_rows=20)
        self.assertEqual(result.status, "found")
        self.assertTrue(any(item[0] == "header_conflict" for item in sim.faults_used))
        self.assertTrue(result.observed[source]["count_confirmed"])
        self.assertTrue(any(message.get("type") == "inventory" for message in messages))

    async def test_visible_header_drift_is_remembered_not_a_selection_change(self):
        # 2026-10-23 22:49: four drifting header frames with the source
        # highlight visible ended a locate as unexpected_selection_change.
        names = default_catalog()
        source, target = names[0], names[24]
        sim = ScrollingCatalogPhone(counts={source: 120, target: 150}, selected=source)
        stop = asyncio.Event()
        with sim.patched():
            first = await sim.observe_catalog("contract")
            sim.drift_signature(10, 40)
            runtime = CatalogRuntime(
                sim.device, Path("contract"), lambda _message: None, stop,
                clock=sim.clock.time, monotonic=sim.clock.monotonic,
                catalog=sim.catalog_snapshot(),
            )
            result = await runtime.locate(target, source,
                                          first["catalog"]["header_signature"],
                                          budget_rows=20)
        self.assertEqual(result.status, "found")
        self.assertTrue(result.identity_signatures)
        self.assertEqual(sim.taps, [])
        self.assertEqual(sim.violations, [])

    async def test_offscreen_header_matching_no_confirmed_signature_stays_terminal(self):
        names = default_catalog()
        source, target = names[0], names[24]
        sim = ScrollingCatalogPhone(counts={source: 120, target: 150}, selected=source)
        stop = asyncio.Event()
        original = sim.device.observe_catalog

        async def observe(path):
            if not sim.visible(source) and sim._signature_drift is None:
                sim.drift_signature(50, 40)
            return await original(path)

        sim.device.observe_catalog = observe
        with sim.patched():
            first = await sim.observe_catalog("contract")
            runtime = CatalogRuntime(
                sim.device, Path("contract"), lambda _message: None, stop,
                clock=sim.clock.time, monotonic=sim.clock.monotonic,
                catalog=sim.catalog_snapshot(),
            )
            with self.assertRaisesRegex(WatchFault, "catalog_header_mismatch"):
                await runtime.locate(target, source,
                                     first["catalog"]["header_signature"],
                                     budget_rows=20)
        self.assertEqual(sim.taps, [])

    async def test_scan_reserve_mapping_protects_selected_source_only(self):
        names = default_catalog()
        source, unrelated = names[0], names[12]
        sim = ScrollingCatalogPhone(counts={source: 90, unrelated: 150}, selected=source)
        stop = asyncio.Event()
        messages = []
        with sim.patched():
            runtime = CatalogRuntime(
                sim.device, Path("contract"), messages.append, stop,
                clock=sim.clock.time, monotonic=sim.clock.monotonic,
            )
            result = await runtime.scan(
                "contract", reserve=0, reserves={source: 20, unrelated: 100},
            )
        self.assertEqual(result["reason"], "scan_low_stock")
        self.assertEqual(sim.scrolls, [])


if __name__ == "__main__":
    unittest.main()
