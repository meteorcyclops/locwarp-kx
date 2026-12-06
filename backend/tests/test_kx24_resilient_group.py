import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.group_sync import GroupSyncCoordinator
from models.schemas import Coordinate, SimulationState


class _Engine:
    """Small engine double that keeps route progress observable."""

    def __init__(self, state, *, lat=25.0, lng=121.0, snapshot=None):
        self.state = state
        self.current_position = Coordinate(lat=lat, lng=lng)
        self.snapshot = snapshot
        self.pause_calls = 0
        self.resume_calls = 0
        self.resume_snapshots = []
        self.teleports = []
        self.position_writes = []
        self._stop_event = asyncio.Event()
        self._position_sequence = 0
        # A real route owns this task. Follower doubles intentionally leave it
        # unset so a leader handoff must promote them from the route snapshot.
        self._active_task = None

    async def _set_position(self, lat, lng):
        if self.state == SimulationState.DISCONNECTED:
            raise ConnectionError("device disconnected")
        self._position_sequence += 1
        self.current_position = Coordinate(lat=lat, lng=lng)
        self.position_writes.append((lat, lng))

    async def pause(self):
        self.pause_calls += 1
        self.state = SimulationState.PAUSED

    async def resume(self):
        self.resume_calls += 1
        self.state = SimulationState.NAVIGATING

    async def teleport(self, lat, lng):
        self.teleports.append((lat, lng))
        self.current_position = Coordinate(lat=lat, lng=lng)
        self.state = SimulationState.IDLE

    async def resume_from_snapshot(self, snapshot):
        self.resume_snapshots.append(dict(snapshot))
        current = snapshot.get("current_pos")
        if current:
            self.current_position = Coordinate(lat=current[0], lng=current[1])
        self.state = SimulationState.NAVIGATING

    def capture_resumable_snapshot(self, *, allow_disconnected=False):
        if self.snapshot is not None:
            return dict(self.snapshot)
        dynamic = {
            SimulationState.NAVIGATING,
            SimulationState.LOOPING,
            SimulationState.MULTI_STOP,
            SimulationState.RANDOM_WALK,
        }
        if self.state in dynamic or (
            allow_disconnected and self.state == SimulationState.DISCONNECTED
        ):
            return {
                "kind": "start_loop",
                "args": {"waypoints": [], "mode": "walking"},
                "current_pos": (
                    self.current_position.lat,
                    self.current_position.lng,
                ),
                "segment_index": 7,
                "lap_count": 2,
            }
        return None


def _app(engines, primary="A"):
    return SimpleNamespace(
        simulation_engines=engines,
        _primary_udid=primary,
    )


class Kx24ResilientGroupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.broadcast = AsyncMock()

    def _starter(self, coordinator, tasks, calls):
        def start(follower, leader, **kwargs):
            task = asyncio.create_task(asyncio.sleep(60))
            task.follower_udid = follower
            task.primary_udid = leader
            task.group_generation = coordinator.follower_generation(follower)
            ready = asyncio.get_running_loop().create_future()
            ready.set_result({"accepted": True})
            tasks.append(task)
            calls.append((follower, leader, kwargs))
            return {"task": task, "first_ack": ready}

        return start

    async def test_continue_peer_loss_keeps_live_leader_and_rejoins_latest_position(self):
        engines = {
            "A": _Engine(SimulationState.NAVIGATING, lat=25.1, lng=121.1),
            "B": _Engine(SimulationState.DISCONNECTED, lat=25.0, lng=121.0),
            "C": _Engine(SimulationState.NAVIGATING, lat=25.1, lng=121.1),
        }
        app = _app(engines)
        coordinator = GroupSyncCoordinator(
            app, mode="continue", recovery_timeout=0.2,
        )
        coordinator.freeze_membership(["A", "B", "C"], route_kind="loop")
        tasks = []
        calls = []
        coordinator.set_follower_starter(self._starter(coordinator, tasks, calls))

        with patch("api.websocket.broadcast", self.broadcast):
            self.assertTrue(await coordinator.member_lost("B", reason="usb_unplugged"))

            # The healthy leader remains dynamic and is never paused. The
            # third phone is not part of the recovery trigger.
            self.assertEqual(engines["A"].state, SimulationState.NAVIGATING)
            self.assertEqual(engines["A"].pause_calls, 0)
            status = coordinator.status_payload()
            self.assertEqual(status["mode"], "continue")
            self.assertEqual(status["policy"], "continue")
            self.assertEqual(status["leader_udid"], "A")
            self.assertEqual(
                {row["udid"]: row["activity"] for row in status["members"]}["B"],
                "offline",
            )
            self.assertTrue(status["recent_events"])

            # Move the leader after the loss; rejoin must align to this live
            # coordinate, never to B's stale pre-disconnect position.
            engines["A"].current_position = Coordinate(lat=25.9, lng=121.9)
            engines["B"] = _Engine(SimulationState.IDLE, lat=25.0, lng=121.0)
            await coordinator.engine_created("B")
            await coordinator.member_reconnected("B")

        self.assertEqual(engines["B"].teleports, [(25.9, 121.9)])
        self.assertFalse(coordinator.is_recovering)
        self.assertEqual(coordinator.last_payload["status"], "resumed")
        self.assertEqual(coordinator.last_payload["leader_udid"], "A")
        self.assertEqual(calls[0][:2], ("B", "A"))
        await coordinator.shutdown()

    async def test_continue_leader_loss_promotes_survivor_from_snapshot_and_attaches_other_survivor(self):
        snapshot = {
            "kind": "start_loop",
            "args": {"waypoints": [{"lat": 25.0, "lng": 121.0}]},
            "current_pos": (25.2, 121.2),
            "segment_index": 8,
            "lap_count": 3,
        }
        engines = {
            "A": _Engine(
                SimulationState.DISCONNECTED,
                lat=25.2,
                lng=121.2,
                snapshot=snapshot,
            ),
            # This is a former follower. It has no active route task, even if
            # its state was last reported as navigating.
            "B": _Engine(SimulationState.NAVIGATING, lat=25.7, lng=121.7),
            "C": _Engine(SimulationState.NAVIGATING, lat=25.7, lng=121.7),
        }
        app = _app(engines)
        coordinator = GroupSyncCoordinator(
            app, mode="continue", recovery_timeout=0.2,
        )
        coordinator.freeze_membership(["A", "B", "C"], route_kind="loop")
        tasks = []
        calls = []
        coordinator.set_follower_starter(self._starter(coordinator, tasks, calls))

        with patch("api.websocket.broadcast", self.broadcast):
            await coordinator.member_lost("A", reason="leader_unplugged")

        self.assertEqual(app._primary_udid, "B")
        self.assertEqual(len(engines["B"].resume_snapshots), 1)
        handoff = engines["B"].resume_snapshots[0]
        # The survivor's latest position wins over the old leader snapshot,
        # while route segment/lap progress remains from that snapshot.
        self.assertEqual(handoff["current_pos"], (25.7, 121.7))
        self.assertEqual(handoff["segment_index"], 8)
        self.assertEqual(engines["C"].teleports, [(25.7, 121.7)])
        self.assertIn(("C", "B"), [call[:2] for call in calls])
        self.assertEqual(coordinator.status_payload()["leader_udid"], "B")
        await coordinator.shutdown()

    async def test_continue_leader_degraded_handoffs_once_and_repeated_callback_is_idempotent(self):
        engines = {
            "A": _Engine(SimulationState.NAVIGATING, lat=25.2, lng=121.2),
            "B": _Engine(SimulationState.NAVIGATING, lat=25.6, lng=121.6),
            "C": _Engine(SimulationState.NAVIGATING, lat=25.6, lng=121.6),
        }
        app = _app(engines)
        coordinator = GroupSyncCoordinator(
            app, mode="continue", recovery_timeout=0.02,
        )
        coordinator.freeze_membership(["A", "B", "C"], route_kind="loop")
        tasks = []
        calls = []
        coordinator.set_follower_starter(self._starter(coordinator, tasks, calls))

        with patch("api.websocket.broadcast", self.broadcast):
            self.assertTrue(
                await coordinator.member_degraded(
                    "A", reason="dvt_recovering",
                )
            )

        self.assertEqual(app._primary_udid, "B")
        self.assertEqual(len(engines["B"].resume_snapshots), 1)
        self.assertEqual(engines["C"].teleports, [(25.6, 121.6)])
        self.assertEqual(coordinator.status_payload()["leader_udid"], "B")

        # A duplicate recovering callback must not replay the handoff snapshot
        # or create another leader route while A is still degraded.
        with patch("api.websocket.broadcast", self.broadcast):
            await coordinator.member_degraded("A", reason="dvt_recovering_again")
        self.assertEqual(len(engines["B"].resume_snapshots), 1)
        await coordinator.shutdown()

    async def test_continue_deadline_keeps_healthy_route_and_late_rejoin_rearms(self):
        engines = {
            "A": _Engine(SimulationState.NAVIGATING, lat=25.1, lng=121.1),
            "B": _Engine(SimulationState.DISCONNECTED, lat=25.0, lng=121.0),
        }
        app = _app(engines)
        coordinator = GroupSyncCoordinator(
            app, mode="continue", recovery_timeout=0.02,
        )
        coordinator.freeze_membership(["A", "B"], route_kind="loop")
        tasks = []
        calls = []
        coordinator.set_follower_starter(self._starter(coordinator, tasks, calls))

        with patch("api.websocket.broadcast", self.broadcast):
            await coordinator.member_lost("B")
            await asyncio.sleep(0.06)
            self.assertEqual(coordinator.status_payload()["status"], "exhausted")
            self.assertEqual(engines["A"].state, SimulationState.NAVIGATING)

            engines["A"].current_position = Coordinate(lat=26.2, lng=122.2)
            engines["B"] = _Engine(SimulationState.IDLE, lat=24.0, lng=120.0)
            # A return after the bounded deadline is a fresh bounded rejoin,
            # not a stale snapshot replay and not a permanent rejection.
            self.assertTrue(await coordinator.member_reconnected("B"))

        self.assertEqual(engines["B"].teleports, [(26.2, 122.2)])
        self.assertFalse(coordinator.is_recovering)
        self.assertEqual(coordinator.status_payload()["status"], "active")
        await coordinator.shutdown()

    async def test_all_lost_keeps_checkpoint_without_auto_replay(self):
        snapshot = {
            "kind": "start_loop",
            "args": {"waypoints": [], "mode": "walking"},
            "current_pos": (25.3, 121.3),
            "segment_index": 4,
        }
        engines = {
            "A": _Engine(SimulationState.DISCONNECTED, snapshot=snapshot),
            "B": _Engine(SimulationState.DISCONNECTED, snapshot=snapshot),
        }
        app = _app(engines)
        coordinator = GroupSyncCoordinator(
            app, mode="continue", recovery_timeout=0.02,
        )
        coordinator.freeze_membership(["A", "B"], route_kind="loop")
        with patch("api.websocket.broadcast", self.broadcast):
            await coordinator.member_lost("A")
            await coordinator.member_lost("B")
            await asyncio.sleep(0.06)

        status = coordinator.status_payload()
        self.assertEqual(status["status"], "exhausted")
        self.assertTrue(status["snapshot_available"])
        self.assertTrue(status["retry_available"])
        self.assertEqual(status["leader_udid"], None)
        self.assertEqual(engines["A"].resume_snapshots, [])
        self.assertEqual(engines["B"].resume_snapshots, [])
        await coordinator.cancel_recovery(status["group_id"])

    async def test_terminal_duplicate_loss_keeps_checkpoint_and_new_leader_loss_reuses_group(self):
        snapshot = {
            "kind": "start_loop",
            "args": {"waypoints": [], "mode": "walking"},
            "current_pos": (25.4, 121.4),
            "segment_index": 6,
        }
        engines = {
            "A": _Engine(SimulationState.NAVIGATING, snapshot=snapshot),
            "B": _Engine(SimulationState.DISCONNECTED, lat=25.0, lng=121.0),
        }
        app = _app(engines)
        coordinator = GroupSyncCoordinator(
            app, mode="continue", recovery_timeout=1.0,
        )
        coordinator.freeze_membership(["A", "B"], route_kind="loop")

        with patch("api.websocket.broadcast", self.broadcast):
            await coordinator.member_lost("B")
            group_id = coordinator.status_payload()["group_id"]
            await coordinator._mark_exhausted(group_id, reason="test_terminal")
            terminal = coordinator.status_payload()
            deadline = terminal["deadline_at"]
            self.assertEqual(terminal["status"], "exhausted")

            # A duplicate callback from the same missing phone is a no-op;
            # in particular it must not refresh the deadline or route
            # checkpoint.
            self.assertTrue(await coordinator.member_lost("B"))
            duplicate = coordinator.status_payload()
            self.assertEqual(duplicate["status"], "exhausted")
            self.assertEqual(duplicate["group_id"], group_id)
            self.assertEqual(duplicate["deadline_at"], deadline)
            self.assertEqual(duplicate["missing_udids"], ["B"])

            # A subsequent loss of the current live leader reuses the same
            # recovery object, preserving B's missing marker for the next
            # handoff instead of silently starting a fresh two-phone group.
            engines["A"].state = SimulationState.DISCONNECTED
            self.assertTrue(await coordinator.member_lost("A"))

        rearmed = coordinator.status_payload()
        self.assertEqual(rearmed["group_id"], group_id)
        self.assertEqual(rearmed["status"], "waiting_device")
        self.assertEqual(set(rearmed["missing_udids"]), {"A", "B"})
        await coordinator.cancel_recovery(group_id)

    async def test_cancel_generation_fence_rejects_late_follower_write(self):
        engines = {
            "A": _Engine(SimulationState.NAVIGATING),
            "B": _Engine(SimulationState.IDLE),
        }
        app = _app(engines)
        coordinator = GroupSyncCoordinator(app, mode="continue")
        coordinator.freeze_membership(["A", "B"], route_kind="loop")
        generation = coordinator.follower_generation("B")
        self.assertTrue(
            coordinator.follower_task_allowed(
                "B", "A", generation=generation,
            )
        )
        await coordinator.cancel_recovery()
        self.assertFalse(
            coordinator.follower_task_allowed(
                "B", "A", generation=generation,
            )
        )
        self.assertEqual(coordinator.status_payload()["status"], "cancelled")

    async def test_continue_cancel_during_rejoin_teleport_cannot_attach_stale_follower(self):
        teleport_started = asyncio.Event()
        teleport_release = asyncio.Event()

        class _SlowEngine(_Engine):
            async def teleport(self, lat, lng):
                teleport_started.set()
                await teleport_release.wait()
                await super().teleport(lat, lng)

        engines = {
            "A": _Engine(SimulationState.NAVIGATING, lat=25.5, lng=121.5),
            "B": _Engine(SimulationState.DISCONNECTED),
        }
        app = _app(engines)
        coordinator = GroupSyncCoordinator(app, mode="continue")
        coordinator.freeze_membership(["A", "B"], route_kind="loop")
        tasks = []
        calls = []
        coordinator.set_follower_starter(self._starter(coordinator, tasks, calls))

        with patch("api.websocket.broadcast", self.broadcast):
            await coordinator.member_lost("B")
            engines["B"] = _SlowEngine(SimulationState.IDLE)
            reconnect_task = asyncio.create_task(
                coordinator.member_reconnected("B")
            )
            await asyncio.wait_for(teleport_started.wait(), timeout=0.5)
            cancelled = await coordinator.cancel_recovery()
            teleport_release.set()
            await reconnect_task

        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(coordinator.last_payload["status"], "cancelled")
        self.assertEqual(calls, [])
        self.assertFalse(coordinator.is_recovering)
        await coordinator.shutdown()

    async def test_main_follower_loop_keeps_unrelated_third_phone_after_peer_loss(self):
        # Exercise the production follower loop and starter, not just the
        # coordinator's bookkeeping. Importing main is intentionally scoped to
        # this test; its logger honours LOCWARP_LOG_DIR in the test runner.
        import main as backend_main

        engines = {
            "A": _Engine(SimulationState.NAVIGATING, lat=25.1, lng=121.1),
            "B": _Engine(SimulationState.NAVIGATING, lat=25.1, lng=121.1),
            "C": _Engine(SimulationState.NAVIGATING, lat=25.1, lng=121.1),
        }
        app = _app(engines)
        coordinator = GroupSyncCoordinator(
            app, mode="continue", recovery_timeout=0.02,
        )
        app.group_sync = coordinator
        backend_main.app_state, old_app_state = app, backend_main.app_state
        tasks = []
        try:
            coordinator.freeze_membership(["A", "B", "C"], route_kind="loop")
            with patch("api.websocket.broadcast", self.broadcast):
                backend_main._start_group_follower("B", "A")
                backend_main._start_group_follower("C", "A")
                await asyncio.sleep(0.04)
                before_c = len(engines["C"].position_writes)
                engines["B"].state = SimulationState.DISCONNECTED
                await coordinator.member_lost("B")
                engines["A"].current_position = Coordinate(lat=25.8, lng=121.8)
                # The production follower intentionally polls at 500 ms; wait
                # one full interval to prove the unaffected C writer survives
                # B's recovery boundary, including its bounded deadline.
                await asyncio.sleep(0.6)

            self.assertGreater(len(engines["C"].position_writes), before_c)
            self.assertEqual(coordinator.status_payload()["status"], "exhausted")
            self.assertEqual(engines["A"].state, SimulationState.NAVIGATING)
            self.assertEqual(engines["A"].pause_calls, 0)
            self.assertTrue(
                any(
                    row["udid"] == "C" and row["activity"] == "following"
                    for row in coordinator.status_payload()["members"]
                )
            )
        finally:
            backend_main.app_state = old_app_state
            for task in list(getattr(app, "_group_follower_tasks", set())):
                if not task.done():
                    task.cancel()
            live = list(getattr(app, "_group_follower_tasks", set()))
            if live:
                await asyncio.gather(*live, return_exceptions=True)
            await coordinator.shutdown()


if __name__ == "__main__":
    unittest.main()
