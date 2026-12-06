"""Real follower/engine/coordinator ACK flow, with no physical device writes."""
import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import main
from core.group_sync import GroupSyncCoordinator
from core.simulation_engine import SimulationEngine
from models.schemas import Coordinate, SimulationState
from services.route_checkpoint import RouteCheckpointStore


class FollowerAckIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.service = SimpleNamespace(set=AsyncMock(), clear=AsyncMock())
        self.follower = SimulationEngine(
            self.service, udid="B",
            checkpoint_store=RouteCheckpointStore(Path(self.temp.name) / "checkpoint.json"),
        )
        self.leader = SimpleNamespace(
            state=SimulationState.LOOPING,
            current_position=Coordinate(lat=25.0, lng=121.0),
            _position_sequence=20,
        )
        self.state = SimpleNamespace(
            simulation_engines={"A": self.leader, "B": self.follower},
            _primary_udid="A",
        )
        self.coordinator = GroupSyncCoordinator(self.state)
        self.state.group_sync = self.coordinator
        self.coordinator.freeze_membership(["A", "B"], route_kind="start_loop")

        def record(sequence, lat, lng, requested_at, acknowledged_at):
            if self.state.simulation_engines.get("B") is not self.follower:
                return {"accepted": False, "stale": True}
            return self.coordinator.record_position_ack(
                "B", sequence, lat, lng, requested_at, acknowledged_at,
            )

        self.follower.position_ack_callback = record
        patched = patch.object(main, "app_state", self.state)
        patched.start()
        self.addCleanup(patched.stop)

    async def test_real_first_ack_is_accepted_without_double_record_rejection(self):
        ready = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(main._follow_primary_positions("B", "A", ready_future=ready))
        try:
            result = await asyncio.wait_for(asyncio.shield(ready), 1)
            self.assertTrue(result["accepted"])
            self.assertFalse(task.done(), "the follower must keep streaming after first ACK")
            self.service.set.assert_awaited_once_with(25.0, 121.0)
            self.assertEqual(self.coordinator._acks["b"].sequence, 1)
            self.assertEqual(self.coordinator._acks["b"].group_sequence, 20)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_old_inflight_follower_cannot_ack_for_replacement_engine(self):
        async def replace_during_write(_lat, _lng):
            self.state.simulation_engines["B"] = object()

        self.service.set.side_effect = replace_during_write
        ready = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(main._follow_primary_positions("B", "A", ready_future=ready))
        try:
            await asyncio.wait_for(task, 1)
            self.assertNotIn("b", self.coordinator._acks)
            self.assertFalse(ready.done() and not ready.cancelled() and ready.result().get("accepted"))
        finally:
            task.cancel()
            ready.cancel()
            await asyncio.gather(task, return_exceptions=True)
