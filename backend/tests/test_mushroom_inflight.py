"""Mock-only regression for operations that entered before a scanner lease."""
import asyncio
import unittest
from types import SimpleNamespace
from core.device_automation import DeviceAutomationRegistry, AutomationBusyError, automation_registry
from core.simulation_engine import SimulationEngine


class MutationRegistryTests(unittest.TestCase):
    def test_nested_writers_block_acquire_until_outer_exit(self):
        registry = DeviceAutomationRegistry()
        with registry.mutation_context('fixture'):
            with registry.mutation_context('fixture'):
                with self.assertRaises(AutomationBusyError): registry.acquire('fixture')
            with self.assertRaises(AutomationBusyError): registry.acquire('fixture')
        token = registry.acquire('fixture'); registry.release('fixture', token)

    def test_scanner_can_make_only_its_owned_write(self):
        registry = DeviceAutomationRegistry(); token = registry.acquire('fixture')
        with self.assertRaises(AutomationBusyError):
            with registry.mutation_context('fixture'): pass
        with registry.write_context('fixture', token):
            with registry.mutation_context('fixture'):
                with self.assertRaises(AutomationBusyError):
                    with registry.mutation_context('other'): pass
        registry.release('fixture', token)


class InflightEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_gold_ditto_inflight_blocks_new_scanner(self):
        entered = asyncio.Event(); finish = asyncio.Event()
        async def set_position(*_): entered.set(); await finish.wait()
        async def clear(*_, **__): pass
        checkpoint = SimpleNamespace(get=lambda _: None, delete=lambda *a, **k: True)
        engine = SimulationEngine(SimpleNamespace(set=set_position, clear=clear),
                                  udid='inflight-gold-fixture', checkpoint_store=checkpoint)
        task = asyncio.create_task(engine.goldditto_cycle(25.0, 121.0, hold_ms=0))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with self.assertRaises(AutomationBusyError):
                automation_registry.acquire(engine.udid)
            finish.set(); await asyncio.wait_for(task, 1)
            token = automation_registry.acquire(engine.udid)
            automation_registry.release(engine.udid, token)
        finally:
            if not task.done(): task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_cancelled_writer_releases_inflight_fence(self):
        entered = asyncio.Event()
        async def write(*_): entered.set(); await asyncio.Event().wait()
        engine = SimulationEngine(SimpleNamespace(set=write), udid='inflight-cancel-fixture')
        task = asyncio.create_task(engine._set_position(25.0, 121.0))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with self.assertRaises(AutomationBusyError): automation_registry.acquire(engine.udid)
            task.cancel(); await asyncio.gather(task, return_exceptions=True)
            token = automation_registry.acquire(engine.udid); automation_registry.release(engine.udid, token)
        finally:
            if not task.done(): task.cancel()
            await asyncio.gather(task, return_exceptions=True)
