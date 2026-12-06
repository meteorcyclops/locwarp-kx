import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.group_sync import GroupSyncCoordinator
from models.schemas import Coordinate, SimulationState


class _Engine:
    def __init__(self, state, *, lat=25.0, lng=121.0, snapshot=None):
        self.state = state
        self.current_position = Coordinate(lat=lat, lng=lng)
        self.snapshot = snapshot
        self.pause_calls = 0
        self.resume_calls = 0
        self.teleports = []
        self.resume_snapshots = []

    async def pause(self):
        self.pause_calls += 1
        if self.state != SimulationState.PAUSED:
            self.state = SimulationState.PAUSED

    async def resume(self):
        self.resume_calls += 1
        self.state = SimulationState.NAVIGATING

    async def teleport(self, lat, lng):
        self.teleports.append((lat, lng))
        self.current_position = Coordinate(lat=lat, lng=lng)
        self.state = SimulationState.IDLE

    async def resume_from_snapshot(self, snapshot):
        self.resume_snapshots.append(snapshot)
        self.state = SimulationState.NAVIGATING

    def capture_resumable_snapshot(self, *, allow_disconnected=False):
        if self.snapshot is not None:
            return dict(self.snapshot)
        if self.state in {
            SimulationState.NAVIGATING,
            SimulationState.LOOPING,
            SimulationState.MULTI_STOP,
            SimulationState.RANDOM_WALK,
        } or (allow_disconnected and self.state == SimulationState.DISCONNECTED):
            return {
                "kind": "start_loop",
                "args": {"waypoints": [], "mode": "walking"},
                "current_pos": (
                    self.current_position.lat,
                    self.current_position.lng,
                ),
                "segment_index": 2,
                "lap_count": 1,
            }
        return None


class GroupSyncCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.broadcast = AsyncMock()
        self.followers = []
        self.primary = _Engine(SimulationState.NAVIGATING, lat=25.1, lng=121.5)
        self.follower = _Engine(SimulationState.IDLE, lat=25.1, lng=121.5)
        self.app_state = SimpleNamespace(
            simulation_engines={"A": self.primary, "B": self.follower},
            _primary_udid="A",
        )
        self.coordinator = GroupSyncCoordinator(self.app_state)
        self.coordinator.set_follower_starter(
            lambda follower, leader: self.followers.append((follower, leader))
        )

    async def test_follower_loss_pauses_primary_then_resumes_after_rejoin(self):
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            handled = await self.coordinator.member_lost("B")

        self.assertTrue(handled)
        self.assertEqual(self.primary.state, SimulationState.PAUSED)
        self.assertEqual(self.primary.pause_calls, 1)
        paused_payload = self.broadcast.await_args.args[1]
        self.assertEqual(paused_payload["status"], "paused")
        self.assertEqual(paused_payload["ready_count"], 1)
        self.assertEqual(paused_payload["expected_count"], 2)

        replacement = _Engine(SimulationState.IDLE, lat=25.0, lng=121.0)
        self.app_state.simulation_engines["B"] = replacement
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.engine_created("B")
            await self.coordinator.member_reconnected("B")

        self.assertEqual(replacement.teleports, [(25.1, 121.5)])
        self.assertEqual(self.primary.resume_calls, 1)
        self.assertEqual(self.followers, [("B", "A")])
        self.assertFalse(self.coordinator.is_recovering)
        self.assertEqual(self.coordinator.last_payload["status"], "resumed")

    async def test_initial_teleport_idle_does_not_clear_pending_group_start(self):
        self.primary.state = SimulationState.IDLE
        self.follower.state = SimulationState.IDLE
        self.coordinator.freeze_membership(["A", "B"], route_kind="start_loop")

        # TeleportHandler emits IDLE for each member before its route handler
        # reaches LOOPING.  Those startup events must not discard the frozen
        # membership snapshot.
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.handle_engine_event(
                "A", "state_change", {"state": SimulationState.IDLE.value}
            )
            await self.coordinator.handle_engine_event(
                "B", "state_change", {"state": SimulationState.IDLE.value}
            )

        status = self.coordinator.status_payload()
        self.assertTrue(status["membership_frozen"])
        self.assertEqual(status["expected_count"], 2)

        # Once a real dynamic route state is observed, the startup guard is
        # lifted but the frozen set remains authoritative for the route.
        self.primary.state = SimulationState.LOOPING
        self.follower.state = SimulationState.LOOPING
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.handle_engine_event(
                "A", "state_change", {"state": SimulationState.LOOPING.value}
            )
            await self.coordinator.handle_engine_event(
                "B", "state_change", {"state": SimulationState.LOOPING.value}
            )

        self.assertTrue(self.coordinator.status_payload()["membership_frozen"])

        # Normal intentional stop/completion releases the completed group.
        self.primary.state = SimulationState.IDLE
        self.follower.state = SimulationState.IDLE
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.handle_engine_event(
                "A", "state_change", {"state": SimulationState.IDLE.value}
            )
            await self.coordinator.handle_engine_event(
                "B", "state_change", {"state": SimulationState.IDLE.value}
            )

        self.assertFalse(self.coordinator.status_payload()["membership_frozen"])

    async def test_failed_route_start_releases_idle_group_freeze(self):
        self.primary.state = SimulationState.IDLE
        self.follower.state = SimulationState.IDLE
        self.coordinator.freeze_membership(["A", "B"], route_kind="navigate")

        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.handle_engine_event(
                "A", "state_change", {"state": SimulationState.IDLE.value}
            )
            await self.coordinator.handle_engine_event(
                "B", "state_change", {"state": SimulationState.IDLE.value}
            )
            # SimulationEngine emits route_failed when a handler fails before
            # reaching NAVIGATING/LOOPING, allowing the pending freeze to be
            # released instead of becoming a permanent route hold.
            await self.coordinator.handle_engine_event(
                "A",
                "state_change",
                {"state": SimulationState.IDLE.value, "route_failed": True},
            )

        status = self.coordinator.status_payload()
        self.assertFalse(status["membership_frozen"])
        self.assertFalse(self.coordinator.holds_route)

    async def test_pending_start_rejects_membership_change_and_unrelated_events(self):
        self.primary.state = self.follower.state = SimulationState.IDLE
        self.coordinator.freeze_membership(["A", "B"], route_kind="navigate")
        self.assertTrue(self.coordinator._group_route_is_active())
        self.assertEqual(self.coordinator.set_member_enabled("B", False)["reason"], "group_active")
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.handle_engine_event("C", "state_change", {"state": "looping"})
        self.assertTrue(self.coordinator._route_start_pending)

    async def test_failed_start_with_peer_in_preparation_clears_on_late_idle(self):
        self.primary.state = self.follower.state = SimulationState.IDLE
        self.coordinator.freeze_membership(["A", "B"], route_kind="navigate")
        self.follower.state = SimulationState.TELEPORTING
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.handle_engine_event(
                "A", "state_change", {"state": "idle", "route_failed": True}
            )
            self.assertTrue(self.coordinator.status_payload()["membership_frozen"])
            self.follower.state = SimulationState.IDLE
            await self.coordinator.handle_engine_event("B", "state_change", {"state": "idle"})
        self.assertFalse(self.coordinator.status_payload()["membership_frozen"])

    async def test_dynamic_leader_freeze_releases_when_route_stops(self):
        # Auto-sync may discover a second device after the primary route is
        # already moving.  That freeze must not wait for a future dynamic
        # event that has already happened, or an ordinary stop would retain
        # the membership snapshot forever.
        self.primary.state = SimulationState.LOOPING
        self.follower.state = SimulationState.IDLE
        self.coordinator.freeze_membership(["A", "B"], route_kind="auto_sync")
        self.assertFalse(self.coordinator._route_start_pending)
        self.assertTrue(self.coordinator.status_payload()["membership_frozen"])

        self.primary.state = SimulationState.IDLE
        self.follower.state = SimulationState.IDLE
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.handle_engine_event(
                "A", "state_change", {"state": SimulationState.IDLE.value}
            )

        self.assertFalse(self.coordinator.status_payload()["membership_frozen"])
        self.assertFalse(self.coordinator.holds_route)

    async def test_explicit_stop_clears_idle_pending_group_start(self):
        self.primary.state = SimulationState.IDLE
        self.follower.state = SimulationState.IDLE
        self.coordinator.freeze_membership(["A", "B"], route_kind="navigate")
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.handle_engine_event(
                "A", "state_change", {"state": SimulationState.IDLE.value}
            )
            await self.coordinator.handle_engine_event(
                "B", "state_change", {"state": SimulationState.IDLE.value}
            )

        # An already-IDLE engine emits no state change from generic stop();
        # the user-facing stop path supplies this explicit marker instead.
        self.assertTrue(self.coordinator.status_payload()["membership_frozen"])
        self.assertTrue(self.coordinator.cancel_pending_route_start("A"))
        self.assertFalse(self.coordinator.status_payload()["membership_frozen"])
        self.assertFalse(self.coordinator.holds_route)

    async def test_primary_loss_uses_snapshot_handoff_and_keeps_survivor_paused_until_rejoin(self):
        snapshot = {
            "kind": "start_loop",
            "args": {"waypoints": [Coordinate(lat=25.0, lng=121.0)], "mode": "walking"},
            "current_pos": (25.2, 121.6),
            "segment_index": 4,
            "lap_count": 3,
        }
        self.primary.state = SimulationState.DISCONNECTED
        self.primary.snapshot = snapshot

        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("A")

        self.assertTrue(self.coordinator.is_recovering)
        # B was a follower/idle engine.  It must not be promoted before A is
        # back; no route task has been started yet.
        self.assertEqual(self.follower.resume_snapshots, [])

        self.app_state.simulation_engines.pop("A")
        self.app_state._primary_udid = "B"
        replacement = _Engine(SimulationState.IDLE, lat=25.2, lng=121.6)
        self.app_state.simulation_engines["A"] = replacement
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.engine_created("A")
            await self.coordinator.member_reconnected("A")
            await asyncio.sleep(0)

        self.assertEqual(replacement.teleports, [(25.1, 121.5)])
        self.assertEqual(self.follower.resume_snapshots, [snapshot])
        self.assertEqual(self.app_state._primary_udid, "B")
        self.assertEqual(self.followers, [("A", "B")])
        self.assertFalse(self.coordinator.is_recovering)

    async def test_primary_loss_with_stale_primary_pointer_uses_survivor(self):
        """A rebuilt old primary must not steal leadership from its survivor."""
        snapshot = {
            "kind": "start_loop",
            "args": {"waypoints": [], "mode": "walking"},
            "current_pos": (25.2, 121.6),
            "segment_index": 2,
            "lap_count": 1,
        }
        # B is already a moving follower when A disappears, so strict loss
        # handling pauses it. Leave _primary_udid pointing at A to exercise
        # the stale process-level pointer that can occur before watchdog
        # cleanup finishes.
        self.primary.state = SimulationState.DISCONNECTED
        self.primary.snapshot = snapshot
        self.follower.state = SimulationState.NAVIGATING
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("A")

        self.assertEqual(self.follower.state, SimulationState.PAUSED)
        replacement = _Engine(SimulationState.IDLE, lat=25.2, lng=121.6)
        self.app_state.simulation_engines["A"] = replacement
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.engine_created("A")
            await self.coordinator.member_reconnected("A")

        # B remains the leader even though A has reconnected. The follower
        # starter therefore receives the current primary and can produce its
        # first ACK instead of immediately exiting on a stale-primary guard.
        self.assertEqual(self.app_state._primary_udid, "B")
        self.assertEqual(self.follower.resume_calls, 1)
        self.assertEqual(self.followers, [("A", "B")])
        self.assertFalse(self.coordinator.is_recovering)

    async def test_rebuilt_engine_clears_old_ack_before_local_sequence_restarts(self):
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
        # Simulate a late ACK from the old engine after recovery bookkeeping
        # has opened, then install the replacement engine.
        old_ack = self.coordinator.record_position_ack(
            "B", 7, 25.1, 121.5, 10.0, 10.01,
        )
        self.assertTrue(old_ack["accepted"])
        self.app_state.simulation_engines["B"] = _Engine(
            SimulationState.IDLE, lat=25.1, lng=121.5
        )
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.engine_created("B")

        self.assertNotIn("b", self.coordinator._acks)
        fresh_ack = self.coordinator.record_position_ack(
            "B", 1, 25.1, 121.5, 11.0, 11.01,
        )
        self.assertTrue(fresh_ack["accepted"])

    async def test_terminal_rebuilt_engine_resets_ack_identity_before_retry(self):
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            group_id = self.coordinator.last_payload["group_id"]
        # A late old-engine callback is present when the bounded recovery is
        # exhausted. The replacement notification must still clear it even
        # though the terminal recovery deliberately rejects reconciliation.
        self.coordinator.record_position_ack(
            "B", 9, 25.1, 121.5, 10.0, 10.01,
        )
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator._mark_exhausted(group_id, reason="test_terminal")
        replacement = _Engine(SimulationState.IDLE, lat=25.1, lng=121.5)
        self.app_state.simulation_engines["B"] = replacement
        with patch("api.websocket.broadcast", self.broadcast):
            self.assertFalse(await self.coordinator.engine_created("B"))
        self.assertNotIn("b", self.coordinator._acks)

        # Repeating the lifecycle notification for the same engine must not
        # clear a fresh ACK that an explicit retry can legitimately use.
        self.coordinator.record_position_ack(
            "B", 1, 25.1, 121.5, 11.0, 11.01,
        )
        with patch("api.websocket.broadcast", self.broadcast):
            self.assertFalse(await self.coordinator.engine_created("B"))
        self.assertIn("b", self.coordinator._acks)


    async def test_reconciliation_does_not_await_route_lifetime_follower_task(self):
        follower_started = asyncio.Event()
        follower_release = asyncio.Event()
        follower_tasks = []

        async def follow_forever():
            follower_started.set()
            await follower_release.wait()

        def start_follower(_follower, _leader):
            task = asyncio.create_task(follow_forever())
            follower_tasks.append(task)
            return task

        self.coordinator.set_follower_starter(start_follower)
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
        self.app_state.simulation_engines["B"] = _Engine(
            SimulationState.IDLE, lat=25.0, lng=121.0
        )

        try:
            with patch("api.websocket.broadcast", self.broadcast):
                await asyncio.wait_for(
                    self.coordinator.member_reconnected("B"), timeout=0.5
                )
            await asyncio.wait_for(follower_started.wait(), timeout=0.5)
            self.assertEqual(self.coordinator.last_payload["status"], "resumed")
        finally:
            follower_release.set()
            await asyncio.gather(*follower_tasks, return_exceptions=True)

    async def test_recovery_failure_retries_at_most_three_times_and_then_resumes(self):
        class _FlakyEngine(_Engine):
            def __init__(self, *args, failures=0, **kwargs):
                super().__init__(*args, **kwargs)
                self.failures = failures
                self.teleport_attempts = 0

            async def teleport(self, lat, lng):
                self.teleport_attempts += 1
                if self.teleport_attempts <= self.failures:
                    raise RuntimeError("temporary location channel error")
                await super().teleport(lat, lng)

        self.coordinator = GroupSyncCoordinator(
            self.app_state,
            max_recovery_attempts=3,
            retry_delays=(0.01, 0.01),
        )
        self.coordinator.set_follower_starter(
            lambda follower, leader: self.followers.append((follower, leader))
        )
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")

        replacement = _FlakyEngine(
            SimulationState.IDLE, lat=25.0, lng=121.0, failures=2
        )
        self.app_state.simulation_engines["B"] = replacement
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.engine_created("B")
            await self.coordinator.member_reconnected("B")
            deadline = asyncio.get_running_loop().time() + 0.5
            while self.coordinator.is_recovering and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)

        self.assertEqual(replacement.teleport_attempts, 3)
        self.assertFalse(self.coordinator.is_recovering)
        self.assertEqual(self.coordinator.last_payload["status"], "resumed")

    async def test_automatic_retry_terminal_does_not_self_await(self):
        class _AlwaysFailEngine(_Engine):
            async def teleport(self, lat, lng):
                self.teleports.append((lat, lng))
                raise RuntimeError("location channel unavailable")

        self.coordinator = GroupSyncCoordinator(
            self.app_state,
            max_recovery_attempts=2,
            retry_delays=(0.01,),
            recovery_timeout=1.0,
        )
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            self.app_state.simulation_engines["B"] = _AlwaysFailEngine(
                SimulationState.IDLE, lat=25.0, lng=121.0
            )
            await self.coordinator.engine_created("B")
            await self.coordinator.member_reconnected("B")
            retry_task = self.coordinator._retry_task
            self.assertIsNotNone(retry_task)
            # The second failed reconciliation reaches _mark_exhausted from
            # inside this retry task.  It must complete normally rather than
            # trying to gather/await itself.
            await asyncio.wait_for(asyncio.shield(retry_task), timeout=0.5)

        self.assertEqual(self.coordinator.status_payload()["status"], "exhausted")
        self.assertEqual(
            self.coordinator.status_payload()["terminal_reason"],
            "recovery_attempts_exhausted",
        )

    async def test_health_recovery_waits_for_unscoped_follower_first_ack(self):
        release = asyncio.Event()
        initial_task = asyncio.create_task(release.wait())
        initial_task.follower_udid = "B"
        self.coordinator.register_follower_task(None, initial_task)

        ack_futures = []
        follower_tasks = []

        def start_follower(_follower, _leader, **_kwargs):
            route_task = asyncio.create_task(release.wait())
            follower_tasks.append(route_task)
            first_ack = asyncio.get_running_loop().create_future()
            ack_futures.append(first_ack)
            return {"task": route_task, "first_ack": first_ack}

        self.coordinator.set_follower_starter(start_follower)
        self.coordinator.freeze_membership(
            ["A", "B"], route_kind="auto_sync"
        )
        self.follower.state = SimulationState.NAVIGATING
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_degraded("B", reason="transient")

            # The replacement attach is held at its first ACK.  The leader
            # must remain paused while that readiness signal is unresolved.
            health_task = asyncio.create_task(
                self.coordinator.handle_location_health("B", "healthy")
            )
            deadline = asyncio.get_running_loop().time() + 0.5
            while not ack_futures and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.005)
            self.assertTrue(ack_futures)
            self.assertEqual(self.primary.resume_calls, 0)
            self.assertEqual(self.primary.state, SimulationState.PAUSED)

            ack_futures[0].set_result({"accepted": True})
            await asyncio.wait_for(health_task, timeout=0.5)

        self.assertEqual(self.primary.resume_calls, 1)
        self.assertEqual(self.coordinator.last_payload["status"], "resumed")
        release.set()
        await asyncio.gather(initial_task, *follower_tasks, return_exceptions=True)

    async def test_terminal_session_is_cleared_before_next_group_recovery(self):
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
        first_group = self.coordinator.last_payload["group_id"]

        replacement = _Engine(SimulationState.IDLE, lat=25.1, lng=121.5)
        self.app_state.simulation_engines["B"] = replacement
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_reconnected("B")

        self.assertFalse(self.coordinator.is_recovering)
        self.assertEqual(self.coordinator.last_payload["status"], "resumed")

        replacement.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")

        second_group = self.coordinator.last_payload["group_id"]
        self.assertNotEqual(first_group, second_group)
        self.assertTrue(self.coordinator.is_recovering)

    async def test_ack_telemetry_reports_delta_and_running_maximum(self):
        first = self.coordinator.record_position_ack(
            "A", 7, 25.1, 121.5, 10.0, 10.010,
        )
        second = self.coordinator.record_position_ack(
            "B", 7, 25.1, 121.5, 10.0, 10.052,
        )

        self.assertEqual(first["ack_latency_ms"], 10.0)
        self.assertEqual(second["ack_latency_ms"], 52.0)
        self.assertEqual(second["group_ack_delta_ms"], 42.0)
        self.assertEqual(second["group_max_ack_delta_ms"], 42.0)

    async def test_follower_wrapper_is_idempotent_for_engine_ack_callback(self):
        self.coordinator.note_group_position_target(
            "B", 25.1, 121.5, group_sequence=20,
        )
        callback_ack = self.coordinator.record_position_ack(
            "B", 2, 25.1, 121.5, 10.0, 10.1,
        )
        self.assertTrue(callback_ack["accepted"])

        # The follower loop has the leader sequence only after _set_position
        # returns, so its second bookkeeping call must acknowledge the same
        # local write rather than trip the group-sequence stale guard.
        wrapper_ack = self.coordinator.record_follower_position_ack(
            "B", "A", 20, 25.1, 121.5, 10.0, 10.1,
            local_sequence=2,
        )
        self.assertTrue(wrapper_ack["accepted"])
        self.assertNotIn("stale", wrapper_ack)

        # A genuinely different local write is still subject to the normal
        # monotonic sequence guard; idempotence is not a stale-check bypass.
        stale_ack = self.coordinator.record_follower_position_ack(
            "B", "A", 20, 25.1, 121.5, 10.0, 10.1,
            local_sequence=1,
        )
        self.assertFalse(stale_ack["accepted"])
        self.assertTrue(stale_ack["stale"])

    async def test_channel_recovery_pauses_the_triggering_route_and_peer(self):
        self.follower.state = SimulationState.NAVIGATING
        with patch("api.websocket.broadcast", self.broadcast):
            handled = await self.coordinator.member_degraded(
                "B", reason="TimeoutError"
            )

        self.assertTrue(handled)
        self.assertEqual(self.primary.state, SimulationState.PAUSED)
        self.assertEqual(self.follower.state, SimulationState.PAUSED)
        self.assertEqual(self.primary.pause_calls, 1)
        self.assertEqual(self.follower.pause_calls, 1)

        # A health-success callback is enough for an in-place channel recovery;
        # it does not require rebuilding the engine object.
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.handle_location_health("B", "healthy")

        self.assertEqual(self.primary.resume_calls, 1)
        self.assertEqual(self.follower.resume_calls, 1)
        self.assertFalse(self.coordinator.is_recovering)

    async def test_failed_retry_reaches_terminal_and_keeps_snapshot(self):
        class _AlwaysFailEngine(_Engine):
            async def teleport(self, lat, lng):
                self.teleports.append((lat, lng))
                raise RuntimeError("location channel unavailable")

        self.coordinator = GroupSyncCoordinator(
            self.app_state,
            max_recovery_attempts=1,
            retry_delays=(0.01,),
            recovery_timeout=1.0,
        )
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            group_id = self.coordinator.last_payload["group_id"]
            self.app_state.simulation_engines["B"] = _AlwaysFailEngine(
                SimulationState.IDLE, lat=25.0, lng=121.0
            )
            await self.coordinator.engine_created("B")
            await self.coordinator.member_reconnected("B")

        status = self.coordinator.status_payload()
        self.assertEqual(status["status"], "exhausted")
        self.assertTrue(status["terminal"])
        self.assertTrue(status["recovery_exhausted"])
        self.assertTrue(status["retry_available"])
        self.assertTrue(status["snapshot_available"])
        self.assertEqual(status["group_id"], group_id)
        self.assertFalse(self.coordinator.is_recovering)
        self.assertTrue(self.coordinator.holds_route)
        await self.coordinator.cancel_recovery(group_id)

    async def test_absent_member_deadline_becomes_terminal(self):
        self.coordinator = GroupSyncCoordinator(
            self.app_state,
            recovery_timeout=0.02,
            max_recovery_attempts=2,
        )
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            await asyncio.sleep(0.06)

        status = self.coordinator.status_payload()
        self.assertEqual(status["status"], "exhausted")
        self.assertEqual(status["terminal_reason"], "recovery_deadline")
        self.assertEqual(status["missing_udids"], ["B"])
        self.assertTrue(status["snapshot_available"])
        self.assertFalse(self.coordinator.is_recovering)
        self.assertTrue(self.coordinator.holds_route)
        cancelled = await self.coordinator.cancel_recovery(status["group_id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(self.coordinator.status_payload()["snapshot_available"])

    async def test_active_retry_is_noop_and_preserves_bounded_deadline(self):
        reconnect_requests = []
        self.coordinator = GroupSyncCoordinator(
            self.app_state,
            recovery_timeout=5.0,
            max_recovery_attempts=2,
        )
        self.coordinator.set_recovery_reconnector(
            lambda udid, group_id: reconnect_requests.append((udid, group_id))
        )
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            before = self.coordinator.status_payload()
            result = await self.coordinator.retry_recovery(before["group_id"])

        after = self.coordinator.status_payload()
        self.assertEqual(result["status"], "recovering")
        self.assertEqual(result["code"], "recovery_active")
        self.assertEqual(result["attempt"], before["attempt"])
        self.assertEqual(result["deadline_at"], before["deadline_at"])
        self.assertEqual(after["deadline_at"], before["deadline_at"])
        self.assertEqual(reconnect_requests, [])
        await self.coordinator.cancel_recovery(before["group_id"])

    async def test_terminal_retry_requests_only_missing_frozen_member(self):
        reconnect_requests = []

        async def reconnect(request):
            reconnect_requests.append(dict(request))
            return {"udid": request["udid"], "phase": "checking"}

        self.app_state.wifi_sessions = SimpleNamespace(connect=reconnect)
        self.coordinator = GroupSyncCoordinator(
            self.app_state,
            recovery_timeout=5.0,
            max_recovery_attempts=1,
        )
        self.coordinator.freeze_membership(["A", "B"], route_kind="navigate")
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            group_id = self.coordinator.last_payload["group_id"]
            await self.coordinator._mark_exhausted(
                group_id, reason="test_terminal"
            )
            result = await self.coordinator.retry_recovery(group_id)

        self.assertEqual(reconnect_requests, [{"udid": "B"}])
        self.assertEqual(result["status"], "recovering")
        self.assertEqual(result["reconnect_requested"], ["B"])
        self.assertEqual(result["reconnect_failed"], [])
        self.assertEqual(result["expected_count"], 2)
        self.assertTrue(result["membership_frozen"])
        await self.coordinator.cancel_recovery(group_id)

    async def test_manager_ready_reconnect_reconciles_existing_engine(self):
        reconnect_requests = []
        session_state = {"phase": "checking", "connected": False}

        async def reconnect(request):
            reconnect_requests.append(dict(request))
            # Simulate a healthy Network row reused by the connector.  No new
            # engine-created callback is emitted by that path.
            session_state.update(phase="ready", connected=True)
            self.follower.state = SimulationState.PAUSED
            return {"udid": request["udid"], **session_state}

        def session(_udid):
            return {"udid": "B", **session_state}

        self.app_state.wifi_sessions = SimpleNamespace(
            connect=reconnect,
            session=session,
        )
        self.coordinator = GroupSyncCoordinator(
            self.app_state,
            recovery_timeout=1.0,
            max_recovery_attempts=1,
        )
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            group_id = self.coordinator.last_payload["group_id"]
            await self.coordinator._mark_exhausted(
                group_id, reason="test_terminal"
            )
            await self.coordinator.retry_recovery(group_id)
            await asyncio.sleep(0.05)

        self.assertEqual(reconnect_requests, [{"udid": "B"}])
        self.assertEqual(self.coordinator.last_payload["status"], "resumed")
        self.assertFalse(self.coordinator.is_recovering)

    async def test_cancel_recovery_cancels_registered_follower_task(self):
        release = asyncio.Event()

        async def follow_forever():
            await release.wait()

        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            group_id = self.coordinator.last_payload["group_id"]
            task = asyncio.create_task(follow_forever())
            self.coordinator.register_follower_task(group_id, task)
            cancelled = await self.coordinator.cancel_recovery(group_id)

        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(task.cancelled())
        self.assertNotIn(group_id, self.coordinator._follower_tasks)

    async def test_unscoped_follower_task_is_retired_when_recovery_opens(self):
        release = asyncio.Event()

        async def follow_forever():
            await release.wait()

        task = asyncio.create_task(follow_forever())
        self.coordinator.register_follower_task(None, task)
        self.assertIn(task, self.coordinator._unscoped_follower_tasks)
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")

        self.assertTrue(task.cancelled())
        self.assertFalse(self.coordinator._unscoped_follower_tasks)

    async def test_late_group_ack_is_rejected_after_cancel(self):
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            group_id = self.coordinator.last_payload["group_id"]
            self.coordinator.note_group_position_target(
                "B", 25.1, 121.5, group_sequence=7, group_id=group_id
            )
            await self.coordinator.cancel_recovery(group_id)

        result = self.coordinator.record_follower_position_ack(
            "B", "A", 7, 25.1, 121.5, 1.0, 1.01, group_id=group_id
        )
        self.assertFalse(result["accepted"])
        self.assertTrue(result["stale"])
        self.assertNotIn("b", self.coordinator._acks)

    async def test_shutdown_blocks_late_disconnect_recovery(self):
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            self.assertTrue(await self.coordinator.member_lost("B"))
            await self.coordinator.shutdown()

        self.follower.state = SimulationState.DISCONNECTED
        self.assertTrue(self.coordinator.is_shutting_down)
        self.assertFalse(await self.coordinator.member_lost("B"))
        self.assertFalse(await self.coordinator.member_reconnected("B"))

    async def test_follower_attach_requires_first_ack_but_not_route_lifetime(self):
        route_release = asyncio.Event()
        started = asyncio.Event()
        route_tasks = []

        async def follow_forever():
            started.set()
            await route_release.wait()

        def start_follower(_follower, _leader, **_kwargs):
            task = asyncio.create_task(follow_forever())
            route_tasks.append(task)
            # The route task is deliberately long-lived; readiness never fires.
            return {"task": task, "first_ack": asyncio.Future()}

        self.coordinator = GroupSyncCoordinator(
            self.app_state,
            max_recovery_attempts=1,
            recovery_timeout=1.0,
            follower_ack_timeout=0.05,
        )
        self.coordinator.set_follower_starter(start_follower)
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            self.app_state.simulation_engines["B"] = _Engine(
                SimulationState.IDLE, lat=25.0, lng=121.0
            )
            await self.coordinator.engine_created("B")
            await self.coordinator.member_reconnected("B")
            await asyncio.wait_for(started.wait(), timeout=0.5)

        status = self.coordinator.status_payload()
        self.assertEqual(status["status"], "exhausted")
        self.assertEqual(status["terminal_reason"], "follower_attach_failed")
        self.assertTrue(status["failed"])
        self.assertEqual(status["failed"][0]["kind"], "follower_attach")
        self.assertIn("first position ACK timed out", status["failed"][0]["reason"])
        self.assertTrue(
            any(
                any(item.get("kind") == "follower_attach" for item in call.args[1].get("failed", []))
                for call in self.broadcast.await_args_list
                if len(call.args) > 1 and isinstance(call.args[1], dict)
            )
        )
        self.assertEqual(self.primary.state, SimulationState.PAUSED)
        route_release.set()
        await asyncio.gather(*route_tasks, return_exceptions=True)

    async def test_cancelled_recovery_ignores_late_reconcile_result(self):
        teleport_started = asyncio.Event()
        teleport_release = asyncio.Event()

        class _SlowEngine(_Engine):
            async def teleport(self, lat, lng):
                teleport_started.set()
                await teleport_release.wait()
                await super().teleport(lat, lng)

        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")
            self.app_state.simulation_engines["B"] = _SlowEngine(
                SimulationState.IDLE, lat=25.0, lng=121.0
            )
            reconnect_task = asyncio.create_task(
                self.coordinator.member_reconnected("B")
            )
            await asyncio.wait_for(teleport_started.wait(), timeout=0.5)
            cancelled = await self.coordinator.cancel_recovery()
            teleport_release.set()
            await reconnect_task

        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.coordinator.last_payload["status"], "cancelled")
        self.assertEqual(self.primary.resume_calls, 0)
        self.assertFalse(self.coordinator.is_recovering)
        self.assertTrue(self.coordinator.blocks_auto_resume)

    async def test_late_idle_member_is_excluded_from_frozen_group(self):
        self.coordinator.freeze_membership(["A", "B"], route_kind="navigate")
        self.app_state.simulation_engines["C"] = _Engine(
            SimulationState.IDLE, lat=26.0, lng=122.0
        )

        self.assertFalse(self.coordinator.is_member_expected("C"))
        self.follower.state = SimulationState.DISCONNECTED
        with patch("api.websocket.broadcast", self.broadcast):
            await self.coordinator.member_lost("B")

        status = self.coordinator.status_payload()
        self.assertEqual(status["expected_count"], 2)
        self.assertNotIn("C", status["missing_udids"])
        self.assertNotIn("C", status["lost_udids"])


if __name__ == "__main__":
    unittest.main()
