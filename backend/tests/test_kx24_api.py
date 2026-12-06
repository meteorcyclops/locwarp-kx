"""API policy contracts using in-memory engines; no device or route writes."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from core.group_sync import GroupSyncCoordinator
from models.schemas import SimulationState


class ResilientPolicyAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state = SimpleNamespace(simulation_engines={}, _primary_udid=None, save_settings=Mock())
        self.state.group_sync = GroupSyncCoordinator(self.state, mode="continue")

    async def asyncTearDown(self):
        await self.state.group_sync.shutdown()

    async def test_policy_roundtrip_is_cached_and_persists_only_explicit_idle_change(self):
        from api.location import group_status, group_policy, GroupPolicyRequest
        with patch("main.app_state", self.state):
            before = await group_status()
            self.assertEqual(before["policy"], "continue")
            self.state.save_settings.assert_not_called()
            await group_policy(GroupPolicyRequest(mode="strict"))
            self.assertEqual((await group_status())["policy"], "strict")
            self.state.save_settings.assert_called_once()

    async def test_invalid_policy_never_changes_current_mode(self):
        from api.location import group_policy, GroupPolicyRequest
        with patch("main.app_state", self.state):
            with self.assertRaises(HTTPException) as error:
                await group_policy(GroupPolicyRequest(mode="anything"))
        self.assertEqual(error.exception.status_code, 400)
        self.assertEqual(self.state.group_sync.policy, "continue")
        self.state.save_settings.assert_not_called()

    async def test_running_route_rejects_policy_change(self):
        from api.location import group_policy, GroupPolicyRequest
        self.state.simulation_engines = {
            "A": SimpleNamespace(state=SimulationState.LOOPING),
            "B": SimpleNamespace(state=SimulationState.IDLE),
        }
        self.state._primary_udid = "A"
        self.state.group_sync.freeze_membership(["A", "B"], route_kind="start_loop")
        with patch("main.app_state", self.state):
            with self.assertRaises(HTTPException) as error:
                await group_policy(GroupPolicyRequest(mode="strict"))
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.state.group_sync.policy, "continue")
        self.state.save_settings.assert_not_called()

    async def test_snapshot_includes_read_only_group_state_without_lazy_engine_creation(self):
        from api.location import get_simulation_snapshot
        self.state.get_engine = Mock(side_effect=AssertionError("must not lazily create engine"))
        with patch("main.app_state", self.state):
            result = await get_simulation_snapshot()
        self.assertEqual(result["devices"], [])
        self.assertEqual(result["group_sync"]["policy"], "continue")
        self.state.get_engine.assert_not_called()
        self.state.save_settings.assert_not_called()
