import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import api.location as location_api
from core.simulation_engine import SimulationEngine
from models.schemas import Coordinate, MovementMode, SimulationState
from services.route_checkpoint import RouteCheckpointStore, make_checkpoint


def _snapshot(*, revision=1, session="session-a", state="looping"):
    return {
        "kind": "start_loop",
        "args": {
            "waypoints": [
                Coordinate(lat=25.0, lng=121.0),
                Coordinate(lat=25.1, lng=121.1),
            ],
            "mode": MovementMode.WALKING,
            "pause_enabled": True,
            "pause_min": 2.0,
            "pause_max": 4.0,
            "lap_count": None,
        },
        "current_pos": (25.05, 121.05),
        "segment_index": 3,
        "total_segments": 10,
        "user_waypoint_next": 1,
        "lap_count": 2,
        "distance_traveled": 123.4,
        "speed_was_applied": True,
        "position_sequence": 17,
        "state": state,
        "paused": state == "paused",
        "paused_from": "looping" if state == "paused" else None,
        "checkpoint_revision": revision,
        "session_id": session,
        "checkpoint_id": "checkpoint-a",
    }


class RouteCheckpointStoreTests(unittest.TestCase):
    def test_corrupt_file_is_preserved_and_does_not_become_a_blank_checkpoint(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "route_checkpoint.json"
            original = "{this is not json"
            path.write_text(original, encoding="utf-8")

            store = RouteCheckpointStore(path)

            self.assertEqual(store.list(), [])
            backups = list(path.parent.glob("route_checkpoint.json.bak-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), original)
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_atomic_round_trip_contains_route_evidence_and_json_values(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "route_checkpoint.json"
            store = RouteCheckpointStore(path)
            checkpoint = make_checkpoint("Phone-A", _snapshot())

            self.assertIsNotNone(checkpoint)
            self.assertTrue(store.save(checkpoint))
            loaded = RouteCheckpointStore(path).get("phone-a")

            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["udid"], "Phone-A")
            self.assertEqual(loaded["route"]["kind"], "start_loop")
            self.assertEqual(len(loaded["route"]["waypoints"]), 2)
            self.assertEqual(loaded["point"]["lap_count"], 2)
            self.assertTrue(loaded["pause"]["paused"] is False)
            self.assertEqual(loaded["position_sequence"], 17)
            self.assertEqual(loaded["snapshot"]["args"]["mode"], "walking")
            # The on-disk file must be valid JSON after the atomic replace.
            json.loads(path.read_text(encoding="utf-8"))

    def test_stale_revision_cannot_overwrite_same_session(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            self.assertTrue(store.save(make_checkpoint("A", _snapshot(revision=4))))
            self.assertFalse(store.save(make_checkpoint("A", _snapshot(revision=3))))
            self.assertEqual(store.get("A")["revision"], 4)
            # A new route session is allowed to start at revision zero.
            self.assertTrue(store.save(make_checkpoint("A", _snapshot(revision=0, session="session-b"))))
            self.assertEqual(store.get("A")["session_id"], "session-b")

    def test_group_discard_replaces_checkpoint_file_once(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "route_checkpoint.json"
            store = RouteCheckpointStore(path)
            self.assertTrue(store.save(make_checkpoint("A", _snapshot())))
            self.assertTrue(store.save(make_checkpoint("B", _snapshot(session="session-b"))))
            writes = 0
            original_write = store._write_locked

            def counted_write():
                nonlocal writes
                writes += 1
                return original_write()

            store._write_locked = counted_write
            self.assertEqual(set(store.delete_many(["A", "B"])), {"A", "B"})
            self.assertEqual(writes, 1)
            self.assertEqual(store.list(), [])


class SimulationEngineCheckpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_engine_without_udid_never_writes_checkpoint_file(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            service = SimpleNamespace(set=AsyncMock(), clear=AsyncMock())
            with patch("core.simulation_engine.get_route_checkpoint_store", return_value=store):
                engine = SimulationEngine(service)
                engine._last_sim_kind = "start_loop"
                engine._last_sim_args = {"waypoints": [], "mode": MovementMode.WALKING}
                engine._begin_route_session()

            self.assertFalse(store.path.exists())

    async def test_engine_persists_paused_route_without_starting_anything(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            service = SimpleNamespace(set=AsyncMock(), clear=AsyncMock())
            engine = SimulationEngine(service, udid="Phone-A", checkpoint_store=store)
            engine._last_sim_kind = "start_loop"
            engine._last_sim_args = {
                "waypoints": [Coordinate(lat=25.0, lng=121.0)],
                "mode": MovementMode.WALKING,
            }
            engine._route_session_id = "session-a"
            engine._route_checkpoint_id = "cp-a"
            engine._checkpoint_members = ["Phone-A", "Phone-B"]
            engine.current_position = Coordinate(lat=25.0, lng=121.0)
            engine._paused_from = SimulationState.LOOPING
            engine.state = SimulationState.PAUSED

            candidate = engine._persist_checkpoint(state="paused")

            self.assertIsNotNone(candidate)
            self.assertEqual(candidate["members"], ["Phone-A", "Phone-B"])
            self.assertTrue(candidate["pause"]["paused"])
            self.assertEqual(candidate["pause"]["paused_from"], "looping")
            self.assertEqual(engine.state, SimulationState.PAUSED)
            self.assertEqual(service.set.await_count, 0)

    async def test_position_checkpoint_writes_are_throttled_but_keep_latest_position(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            service = SimpleNamespace(set=AsyncMock(), clear=AsyncMock())
            engine = SimulationEngine(service, udid="Phone-A", checkpoint_store=store)
            engine._last_sim_kind = "start_loop"
            engine._last_sim_args = {
                "waypoints": [Coordinate(lat=25.0, lng=121.0)],
                "mode": MovementMode.WALKING,
            }
            engine._route_session_id = "session-a"
            engine.current_position = Coordinate(lat=25.0, lng=121.0)
            engine.state = SimulationState.LOOPING

            first = engine._persist_checkpoint(state="looping", force=True)
            engine.current_position = Coordinate(lat=25.0001, lng=121.0001)
            throttled = engine._persist_checkpoint(state="looping")
            self.assertIsNotNone(first)
            self.assertIsNone(throttled)
            self.assertEqual(store.get("Phone-A")["current_position"]["lat"], 25.0)

            # Simulate the next coalescing interval without sleeping a test.
            engine._checkpoint_last_write_monotonic -= 2.1
            latest = engine._persist_checkpoint(state="looping")
            self.assertIsNotNone(latest)
            self.assertEqual(
                store.get("Phone-A")["current_position"]["lat"],
                25.0001,
            )

    async def test_handler_failure_keeps_candidate_before_ui_state_cleanup(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            service = SimpleNamespace(set=AsyncMock(), clear=AsyncMock())
            events = []

            async def event_callback(event_type, data):
                events.append((event_type, data))

            engine = SimulationEngine(
                service,
                event_callback,
                udid="Phone-A",
                checkpoint_store=store,
            )
            engine._last_sim_kind = "start_loop"
            engine._last_sim_args = {
                "waypoints": [Coordinate(lat=25.0, lng=121.0)],
                "mode": MovementMode.WALKING,
            }
            engine._begin_route_session()
            engine.state = SimulationState.LOOPING

            async def fail():
                raise RuntimeError("route worker failed")

            await engine._run_handler(fail(), "test")

            candidate = store.get("Phone-A")
            self.assertIsNotNone(candidate)
            self.assertEqual(candidate["reason"], "handler_failed")
            self.assertEqual(engine.state, SimulationState.IDLE)
            self.assertTrue(
                any(
                    event_type == "state_change"
                    and data.get("route_failed") is True
                    for event_type, data in events
                )
            )

    async def test_internal_handler_cancellation_does_not_emit_route_failure(self):
        with TemporaryDirectory() as tmp:
            events = []

            async def event_callback(event_type, data):
                events.append((event_type, data))

            engine = SimulationEngine(
                SimpleNamespace(set=AsyncMock(), clear=AsyncMock()),
                event_callback,
                udid="Phone-A",
                checkpoint_store=RouteCheckpointStore(Path(tmp) / "route_checkpoint.json"),
            )
            entered = asyncio.Event()

            async def preparing():
                engine.state = SimulationState.TELEPORTING
                entered.set()
                await asyncio.Event().wait()

            task = asyncio.create_task(engine._run_handler(preparing(), "internal prep"))
            await asyncio.wait_for(entered.wait(), 1)
            await engine.stop()
            await asyncio.wait_for(task, 1)
            self.assertEqual(engine.state, SimulationState.IDLE)
            self.assertTrue(any(kind == "state_change" for kind, _ in events))
            self.assertFalse(any(data.get("route_failed") for _, data in events))

    async def test_position_transport_failure_propagates_to_handler_checkpoint(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            service = SimpleNamespace(
                set=AsyncMock(side_effect=RuntimeError("userspace dial plane is closed")),
                clear=AsyncMock(),
            )
            engine = SimulationEngine(service, udid="Phone-A", checkpoint_store=store)
            engine._last_sim_kind = "start_loop"
            engine._last_sim_args = {
                "waypoints": [
                    Coordinate(lat=25.0, lng=121.0),
                    Coordinate(lat=25.001, lng=121.001),
                ],
                "mode": MovementMode.WALKING,
            }
            engine._begin_route_session()
            engine.state = SimulationState.LOOPING
            coords = [
                Coordinate(lat=25.0, lng=121.0),
                Coordinate(lat=25.001, lng=121.001),
            ]
            profile = {"speed_mps": 5.0, "jitter": 0.0, "update_interval": 1.0}

            await engine._run_handler(
                engine._move_along_route(coords, profile),
                "test transport failure",
            )

            candidate = store.get("Phone-A")
            self.assertIsNotNone(candidate)
            self.assertEqual(candidate["reason"], "handler_failed")
            self.assertEqual(engine.state, SimulationState.IDLE)
            self.assertEqual(service.set.await_count, 1)

    async def test_json_checkpoint_arguments_are_normalised_for_resume(self):
        args = SimulationEngine._normalise_resume_args(
            "multi_stop",
            {
                "waypoints": [{"lat": 25.0, "lng": 121.0}],
                "mode": "walking",
            },
        )
        self.assertIsInstance(args["waypoints"][0], Coordinate)
        self.assertEqual(args["mode"], MovementMode.WALKING)


class RouteCheckpointApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_is_side_effect_free_and_confirmation_is_required(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            self.assertTrue(store.save(make_checkpoint("Phone-A", _snapshot())))
            engine = SimpleNamespace(state=SimulationState.IDLE, resume_from_checkpoint=AsyncMock())
            spawned = []

            def capture_spawn(coro):
                spawned.append(coro)
                coro.close()

            with (
                patch.object(location_api, "get_route_checkpoint_store", return_value=store),
                patch.object(location_api, "_engine", AsyncMock(return_value=engine)) as resolve,
                patch.object(location_api, "_spawn", side_effect=capture_spawn),
            ):
                preview = await location_api.resume_route_checkpoint(
                    location_api.RouteCheckpointResumeRequest(udid="Phone-A", confirm=False)
                )
                self.assertEqual(preview["status"], "preview")
                self.assertTrue(preview["requires_confirmation"])
                resolve.assert_not_awaited()
                self.assertEqual(spawned, [])

                started = await location_api.resume_route_checkpoint(
                    location_api.RouteCheckpointResumeRequest(udid="Phone-A", confirm=True)
                )
                self.assertEqual(started["status"], "started")
                resolve.assert_awaited_once_with("Phone-A")
                self.assertEqual(len(spawned), 1)

    async def test_multiple_candidates_require_an_explicit_target(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            store.save(make_checkpoint("Phone-A", _snapshot()))
            store.save(make_checkpoint("Phone-B", _snapshot(session="session-b")))
            with patch.object(location_api, "get_route_checkpoint_store", return_value=store):
                with self.assertRaises(HTTPException) as caught:
                    await location_api.resume_route_checkpoint(
                        location_api.RouteCheckpointResumeRequest(confirm=False)
                    )
            self.assertEqual(caught.exception.status_code, 400)
            self.assertEqual(caught.exception.detail["code"], "checkpoint_target_required")

    async def test_group_preview_is_read_only_and_reports_live_preflight(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            for udid, session in (("Phone-A", "session-a"), ("Phone-B", "session-b")):
                checkpoint = make_checkpoint(udid, _snapshot(session=session))
                checkpoint["members"] = ["Phone-A", "Phone-B"]
                self.assertTrue(store.save(checkpoint))

            class FakeEngine:
                state = SimulationState.IDLE

                async def resume_from_checkpoint(self, _checkpoint):
                    raise AssertionError("preview must not resume")

            engines = {"Phone-A": FakeEngine(), "Phone-B": FakeEngine()}
            app_state = SimpleNamespace(
                device_manager=SimpleNamespace(_connections={"Phone-A": object(), "Phone-B": object()}),
                simulation_engines=engines,
            )
            with (
                patch.object(location_api, "get_route_checkpoint_store", return_value=store),
                patch.object(location_api, "_checkpoint_app_state", return_value=app_state),
            ):
                preview = await location_api.resume_route_checkpoint_group(
                    location_api.RouteCheckpointGroupRequest(
                        udids=["Phone-A", "Phone-B"], confirm=False,
                    )
                )
            self.assertEqual(preview["status"], "preview")
            self.assertTrue(preview["requires_confirmation"])
            self.assertTrue(preview["preflight"]["ok"])

    async def test_group_confirm_rejects_busy_member_before_spawning_any_task(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            for udid, session in (("Phone-A", "session-a"), ("Phone-B", "session-b")):
                checkpoint = make_checkpoint(udid, _snapshot(session=session))
                checkpoint["members"] = ["Phone-A", "Phone-B"]
                store.save(checkpoint)

            class FakeEngine:
                state = SimulationState.LOOPING

            app_state = SimpleNamespace(
                device_manager=SimpleNamespace(_connections={"Phone-A": object(), "Phone-B": object()}),
                simulation_engines={"Phone-A": FakeEngine(), "Phone-B": FakeEngine()},
            )
            with (
                patch.object(location_api, "get_route_checkpoint_store", return_value=store),
                patch.object(location_api, "_checkpoint_app_state", return_value=app_state),
                patch.object(location_api, "_spawn") as spawn,
            ):
                with self.assertRaises(HTTPException) as caught:
                    await location_api.resume_route_checkpoint_group(
                        location_api.RouteCheckpointGroupRequest(
                            udids=["Phone-A", "Phone-B"], confirm=True,
                        )
                    )
            self.assertEqual(caught.exception.status_code, 409)
            self.assertEqual(caught.exception.detail["code"], "checkpoint_group_preflight_failed")
            spawn.assert_not_called()

    async def test_group_confirm_starts_all_targets_after_preflight(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            for udid, session in (("Phone-A", "session-a"), ("Phone-B", "session-b")):
                checkpoint = make_checkpoint(udid, _snapshot(session=session))
                checkpoint["members"] = ["Phone-A", "Phone-B"]
                store.save(checkpoint)

            class FakeEngine:
                def __init__(self):
                    self.state = SimulationState.IDLE
                    self.resume_calls = 0
                    self.resumed_checkpoint_ids = []

                async def resume_from_checkpoint(self, checkpoint):
                    self.resume_calls += 1
                    self.resumed_checkpoint_ids.append(checkpoint["checkpoint_id"])
                    self.state = SimulationState.LOOPING

                async def stop(self):
                    self.state = SimulationState.IDLE

            engines = {"Phone-A": FakeEngine(), "Phone-B": FakeEngine()}
            app_state = SimpleNamespace(
                device_manager=SimpleNamespace(_connections={"Phone-A": object(), "Phone-B": object()}),
                simulation_engines=engines,
                _primary_udid="Phone-A",
            )
            with (
                patch.object(location_api, "get_route_checkpoint_store", return_value=store),
                patch.object(location_api, "_checkpoint_app_state", return_value=app_state),
            ):
                started = await location_api.resume_route_checkpoint_group(
                    location_api.RouteCheckpointGroupRequest(
                        udids=["Phone-A", "Phone-B"], confirm=True,
                    )
                )
            self.assertEqual(started["status"], "started")
            self.assertEqual(started["udids"], ["Phone-A", "Phone-B"])
            self.assertEqual([engine.resume_calls for engine in engines.values()], [1, 1])
            self.assertEqual(
                [engine.resumed_checkpoint_ids for engine in engines.values()],
                [["checkpoint-a"], ["checkpoint-a"]],
            )

    async def test_group_confirm_rejects_mismatched_route_plans_before_start(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            checkpoint_a = make_checkpoint("Phone-A", _snapshot(session="session-a"))
            changed = _snapshot(session="session-b")
            changed["args"]["pause_min"] = 99.0
            checkpoint_b = make_checkpoint("Phone-B", changed)
            for checkpoint in (checkpoint_a, checkpoint_b):
                checkpoint["members"] = ["Phone-A", "Phone-B"]
                store.save(checkpoint)

            class FakeEngine:
                state = SimulationState.IDLE

            app_state = SimpleNamespace(
                device_manager=SimpleNamespace(_connections={"Phone-A": object(), "Phone-B": object()}),
                simulation_engines={"Phone-A": FakeEngine(), "Phone-B": FakeEngine()},
                _primary_udid="Phone-A",
            )
            with (
                patch.object(location_api, "get_route_checkpoint_store", return_value=store),
                patch.object(location_api, "_checkpoint_app_state", return_value=app_state),
                patch.object(location_api, "_spawn") as spawn,
            ):
                with self.assertRaises(HTTPException) as caught:
                    await location_api.resume_route_checkpoint_group(
                        location_api.RouteCheckpointGroupRequest(
                            udids=["Phone-A", "Phone-B"], confirm=True,
                        )
                    )
            self.assertEqual(caught.exception.status_code, 409)
            failures = caught.exception.detail["preflight"]["failed"]
            self.assertIn({"udid": "group", "reason": "route_plan_mismatch"}, failures)
            spawn.assert_not_called()

    async def test_group_partial_start_stops_started_member_and_reports_failure(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            for udid, session in (("Phone-A", "session-a"), ("Phone-B", "session-b")):
                checkpoint = make_checkpoint(udid, _snapshot(session=session))
                checkpoint["members"] = ["Phone-A", "Phone-B"]
                store.save(checkpoint)

            class FakeEngine:
                def __init__(self, fail=False):
                    self.state = SimulationState.IDLE
                    self.fail = fail
                    self.stop_calls = 0

                async def resume_from_checkpoint(self, _checkpoint):
                    if self.fail:
                        raise RuntimeError("worker failed")
                    self.state = SimulationState.LOOPING

                async def stop(self):
                    self.stop_calls += 1
                    self.state = SimulationState.IDLE

            engines = {"Phone-A": FakeEngine(), "Phone-B": FakeEngine(fail=True)}
            app_state = SimpleNamespace(
                device_manager=SimpleNamespace(_connections={"Phone-A": object(), "Phone-B": object()}),
                simulation_engines=engines,
            )
            with (
                patch.object(location_api, "get_route_checkpoint_store", return_value=store),
                patch.object(location_api, "_checkpoint_app_state", return_value=app_state),
            ):
                with self.assertRaises(HTTPException) as caught:
                    await location_api.resume_route_checkpoint_group(
                        location_api.RouteCheckpointGroupRequest(
                            udids=["Phone-A", "Phone-B"], confirm=True,
                        )
                    )
            self.assertEqual(caught.exception.status_code, 502)
            self.assertEqual(caught.exception.detail["code"], "checkpoint_group_start_failed")
            self.assertEqual(caught.exception.detail["started_udids"], ["Phone-A"])
            self.assertEqual(engines["Phone-A"].stop_calls, 1)
            self.assertEqual(engines["Phone-B"].stop_calls, 1)
            self.assertEqual(
                {item["udid"] for item in store.list()},
                {"Phone-A", "Phone-B"},
            )

    async def test_group_discard_is_explicit_and_does_not_start_any_engine(self):
        with TemporaryDirectory() as tmp:
            store = RouteCheckpointStore(Path(tmp) / "route_checkpoint.json")
            for udid, session in (("Phone-A", "session-a"), ("Phone-B", "session-b")):
                checkpoint = make_checkpoint(udid, _snapshot(session=session))
                checkpoint["members"] = ["Phone-A", "Phone-B"]
                store.save(checkpoint)
            with patch.object(location_api, "get_route_checkpoint_store", return_value=store):
                preview = await location_api.discard_route_checkpoint_group(
                    location_api.RouteCheckpointGroupRequest(
                        udids=["Phone-A", "Phone-B"], confirm=False,
                    )
                )
                self.assertEqual(preview["status"], "preview")
                self.assertEqual(len(store.list()), 2)
                discarded = await location_api.discard_route_checkpoint_group(
                    location_api.RouteCheckpointGroupRequest(
                        udids=["Phone-A", "Phone-B"], confirm=True,
                    )
                )
            self.assertEqual(discarded["status"], "discarded")
            self.assertEqual(set(discarded["udids"]), {"Phone-A", "Phone-B"})
            self.assertEqual(store.list(), [])


if __name__ == "__main__":
    unittest.main()
