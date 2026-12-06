"""Hardware-free integration contracts for the .38 resilient Mushroom scan.

These tests intentionally exercise the service orchestration with a fake clock,
controller and observation store.  They do not start the app, connect to a
phone, or write the production observation database.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from unittest import IsolatedAsyncioTestCase

from core.device_automation import DeviceAutomationRegistry
from core.mushroom_controller import MushroomControllerError
from core.mushroom_probe import MAX_PHONE_FRAME_AGE_SECONDS
from core.mushroom_session import FinderError, MushroomFinderService
from api.mushrooms import StartRequest


UDID = "target_device"


class FakeClock:
    """Wall and monotonic time that can be advanced without sleeping."""

    def __init__(self, start: float = 1_000.0):
        self.wall = start
        self.mono = 0.0

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.wall += float(seconds)
        self.mono += float(seconds)


class MemoryStore:
    """Store spy: useful for proving rejected evidence never becomes history."""

    def __init__(self):
        self.records = []
        self.checkpoints = []

    def append(self, entry, image_bytes=None):
        del image_bytes
        saved = deepcopy(entry)
        self.records.append(saved)
        return saved

    def list_records(self, limit=200):
        return deepcopy(self.records[-limit:])

    def save_checkpoint(self, checkpoint):
        self.checkpoints.append(deepcopy(checkpoint))

    def load_checkpoint(self):
        return deepcopy(self.checkpoints[-1]) if self.checkpoints else None


class Profiles:
    def get(self, _udid):
        # Radar is explicitly allowed to run without a calibrated navigation
        # profile; the factory still receives a profile-shaped value.
        return None

    def devices(self):
        return []


class RadarObserver:
    """Read-only controller double with an evidence binding surface."""

    def __init__(self, clock: FakeClock, *, identity=UDID, result=None,
                 transient_checks=0, advance_per_observation=0.0):
        self.clock = clock
        self.identity = identity
        self.result = result or {
            "outcome": "unknown",
            "reason": "radar_candidates_observed",
            "items": [],
            "density_count": None,
            "pending_candidates": [{"reason": "radar_candidate_unverified"}],
        }
        self.transient_checks = transient_checks
        self.advance_per_observation = advance_per_observation
        self.read_only_scan = False
        self.cleanup_verified = True
        self.diagnostics = {}
        self.check_count = 0
        self.before_move_calls = []
        self.inspect_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def check(self):
        self.check_count += 1
        if self.transient_checks:
            self.transient_checks -= 1
            raise MushroomControllerError("status_not_ready")
        return {"ready": True}

    async def before_move(self, **kwargs):
        self.before_move_calls.append(deepcopy(kwargs))
        return {"screen_state": "map", "radar_map_ready": True}

    async def inspect_candidates(self, **kwargs):
        self.inspect_calls.append(deepcopy(kwargs))
        if self.advance_per_observation:
            self.clock.advance(self.advance_per_observation)
        captured_at = self.clock.time()
        epoch = kwargs["epoch"]
        evidence = {
            "device_udid": self.identity,
            "location_epoch": epoch,
            "captured_at": captured_at,
            "radar_observation_verified": True,
            "map_navigation_verified": True,
        }
        return {"result": deepcopy(self.result), "evidence": evidence, "image_bytes": b""}


def make_service(clock: FakeClock, observer: RadarObserver, *, store=None,
                 write_point=None):
    registry = DeviceAutomationRegistry()
    writes = []

    async def write(udid, point):
        writes.append((udid, deepcopy(point)))
        if write_point is not None:
            return await write_point(udid, point)
        return {"gps_ack_at": clock.time(), "position_sequence": len(writes)}

    async def no_sleep(seconds):
        # Read recovery and settle waits must be test-time bounded, while the
        # fake clock still observes their elapsed duration.
        clock.advance(seconds)

    service = MushroomFinderService(
        registry=registry,
        clock=clock.time,
        monotonic=clock.monotonic,
        preflight=lambda _udid: asyncio.sleep(0),
        observer_factory=lambda _udid: observer,
        controller_factory=lambda *_args: observer,
        calibration_store=Profiles(),
        write_point=write,
        store=store or MemoryStore(),
    )
    service._sleep = no_sleep
    service._test_writes = writes
    return service


async def start_plan(service, *, cities=3, duration=1_800,
                     search_mode="radar", max_unknown_streak=1,
                     max_points=None, points_per_city=1):
    max_points = cities if max_points is None else max_points
    plan = await service.preview(
        [{"id": f"city-{index}", "name": f"City {index}",
          "lat": 25.0 + index * .01, "lng": 121.0}
         for index in range(cities)],
        {"max_cities": cities, "max_points": max_points,
         "points_per_city": points_per_city, "max_duration_seconds": duration},
    )
    started = await service.start(
        plan["plan_id"], UDID, dry_run=False, confirmed=True,
        acknowledge_gps_risk=True, settle_seconds=2,
        max_unknown_streak=max_unknown_streak, search_mode=search_mode,
    )
    await service._task
    return started


class ResilientRadarScanTests(IsolatedAsyncioTestCase):
    async def test_loading_before_first_gps_recovers_instead_of_terminating(self):
        clock = FakeClock()

        class LoadingObserver(RadarObserver):
            async def before_move(self, **kwargs):
                self.before_move_calls.append(deepcopy(kwargs))
                clock.advance(10)
                if len(self.before_move_calls) <= 2:
                    raise MushroomControllerError("map_frame_not_stable")
                return {"screen_state": "map", "radar_map_ready": True}

        observer = LoadingObserver(clock, advance_per_observation=1800)
        service = make_service(clock, observer)
        await start_plan(service)
        status = service.status()
        self.assertEqual(status["state"], "completed")
        self.assertEqual(status["read_recovery_count"], 1)
        self.assertEqual(len(observer.before_move_calls), 3)
        self.assertEqual(len(service._test_writes), 1)
        self.assertTrue(all(call["allow_navigation"] is False for call in observer.before_move_calls))
        self.assertEqual(status["visited_count"], 1)
        self.assertFalse(status["read_recovery_until_scan_end"])

    async def test_map_loading_after_gps_recaptures_without_resending_gps(self):
        clock = FakeClock()

        class LoadingObserver(RadarObserver):
            async def inspect_candidates(self, **kwargs):
                if len(self.inspect_calls) < 2:
                    self.inspect_calls.append(deepcopy(kwargs))
                    clock.advance(10)
                    raise MushroomControllerError("screenshot_blank")
                return await super().inspect_candidates(**kwargs)

        observer = LoadingObserver(clock, advance_per_observation=1800)
        service = make_service(clock, observer)
        await start_plan(service)
        self.assertEqual(service.status()["state"], "completed")
        self.assertEqual(len(service._test_writes), 1)
        self.assertEqual(len(observer.inspect_calls), 3)
        self.assertEqual(service.status()["read_recovery_count"], 1)

    async def test_permanent_unstable_map_is_bounded_and_never_moves_gps(self):
        clock = FakeClock()

        class LoadingObserver(RadarObserver):
            async def before_move(self, **kwargs):
                self.before_move_calls.append(deepcopy(kwargs))
                clock.advance(10)
                raise MushroomControllerError("map_frame_not_stable")

        observer = LoadingObserver(clock)
        service = make_service(clock, observer)
        await start_plan(service)
        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["reason"], "map_frame_not_stable")
        self.assertEqual(status["failure_reason"], "map_frame_not_stable")
        self.assertEqual(status["read_recovery_state"], "failed")
        self.assertEqual(status["visited_count"], 0)
        self.assertEqual(service._test_writes, [])
        self.assertGreaterEqual(len(observer.before_move_calls), 3)
        # Before the move an unsettled map waits for the user (3 min); fake
        # reads advance in 10-second chunks, so they can overshoot slightly.
        self.assertGreaterEqual(clock.monotonic(), 180)
        self.assertLess(clock.monotonic(), 200)

    async def test_lock_during_radar_waits_for_unlock_before_gps(self):
        clock = FakeClock()

        class LockedObserver(RadarObserver):
            async def check(self):
                self.check_count += 1
                if self.check_count <= 2:
                    clock.advance(10)
                    raise MushroomControllerError("device_locked_or_unknown")

        observer = LockedObserver(clock, advance_per_observation=1800)
        service = make_service(clock, observer)
        await start_plan(service)
        self.assertEqual(service.status()["state"], "completed")
        self.assertEqual(len(service._test_writes), 1)
        self.assertEqual(service.status()["visited_count"], 1)
        self.assertEqual(service.status()["read_recovery_count"], 1)

    async def test_late_ready_map_does_not_write_after_deadline_or_stop(self):
        for reason in ('deadline', 'stop'):
            with self.subTest(reason=reason):
                clock = FakeClock()

                class LateObserver(RadarObserver):
                    async def before_move(self, **kwargs):
                        if reason == 'deadline':
                            clock.advance(91)
                        else:
                            service._stop.set()
                        return {'screen_state': 'map', 'radar_map_ready': True}

                service = make_service(clock, LateObserver(clock))
                await start_plan(service, duration=90)
                self.assertEqual(service.status()['state'], 'needs_attention' if reason == 'deadline' else 'stopped')
                self.assertEqual(service._test_writes, [])
                self.assertEqual(service.status()['gps_write_attempts'], 0)

    async def test_recovery_timeout_after_gps_preserves_unobserved_point_without_replay(self):
        clock = FakeClock()

        class BlackObserver(RadarObserver):
            async def inspect_candidates(self, **kwargs):
                self.inspect_calls.append(deepcopy(kwargs))
                clock.advance(10)
                raise MushroomControllerError("screenshot_blank")

        observer = BlackObserver(clock)
        service = make_service(clock, observer)
        await start_plan(service, duration=90)
        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "screenshot_blank")
        # A blank screen waits for the user (bounded by the scan) before
        # stopping; it is never reported as a completed scan.
        self.assertLess(clock.monotonic(), 200)
        self.assertEqual(status["visited_count"], 0)
        self.assertEqual(status["gps_write_attempts"], 1)
        self.assertEqual(status["current_point_phase"], "gps_sent_waiting_frame")
        self.assertEqual(len(service._test_writes), 1)
        checkpoint = service.store.checkpoints[-1]
        self.assertEqual(checkpoint["current_point"], status["current_point"])
        self.assertEqual(checkpoint["current_point_phase"], "gps_sent_waiting_frame")
        self.assertEqual(checkpoint["gps_write_attempts"], 1)
        self.assertFalse(checkpoint["automatic_resume"])
        self.assertEqual(service.store.records, [])

    async def test_stop_during_map_loading_recovery_sends_no_gps(self):
        clock = FakeClock()

        class LoadingObserver(RadarObserver):
            async def before_move(self, **kwargs):
                self.before_move_calls.append(deepcopy(kwargs))
                raise MushroomControllerError("map_frame_not_stable")

        observer = LoadingObserver(clock)
        service = make_service(clock, observer)
        async def stop_sleep(_seconds):
            self.assertEqual(service.status()["state"], "recovering")
            service._stop.set()
        service._sleep = stop_sleep
        await start_plan(service)
        self.assertEqual(service.status()["state"], "stopped")
        self.assertEqual(len(observer.before_move_calls), 1)
        self.assertEqual(service._test_writes, [])

    async def test_thirty_minutes_continues_past_seed_plan_into_unique_surrounding_points(self):
        clock = FakeClock()
        observer = RadarObserver(clock, advance_per_observation=16)
        service = make_service(clock, observer)
        await start_plan(service, cities=20, duration=1_800, max_points=20,
                         points_per_city=1)
        status = service.status()
        writes = service._test_writes
        self.assertEqual(status["state"], "completed")
        self.assertEqual(len(writes), 100)
        self.assertEqual(status["planned_point_count"], 20)
        self.assertEqual(status["planned_points_visited_count"], 20)
        self.assertTrue(all(point[1].get("base_point_id") for point in writes[20:]))
        self.assertEqual(len({point[1]["id"] for point in writes}), 100)
        self.assertEqual(len({(round(point[1]["lat"], 8), round(point[1]["lng"], 8))
                              for point in writes}), 100)
        self.assertGreaterEqual(status["elapsed_seconds"], 1800)

    async def test_unverified_radar_map_never_creates_revisit_clues_or_valid_observation_time(self):
        clock = FakeClock()

        class UnchangedMapObserver(RadarObserver):
            async def inspect_candidates(self, **kwargs):
                report = await super().inspect_candidates(**kwargs)
                report["result"].update(reason="map_refresh_unverified", icon_candidates=[{"type": "electric"}])
                report["evidence"].update(radar_observation_verified=False,
                                          observed_icon_candidates=[{"type": "electric"}])
                return report

        service = make_service(clock, UnchangedMapObserver(clock, advance_per_observation=900))
        await start_plan(service, cities=2, duration=1800)
        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "map_refresh_unverified")
        self.assertEqual(status["candidate_count"], 0)
        self.assertIsNone(status["last_observation_at"])
        self.assertIsNotNone(status["last_progress_at"])
        for entry in status["results"]:
            for key in ("pending_candidates", "icon_candidates", "observed_icon_candidates"):
                self.assertNotIn(key, entry)

    async def test_fake_clock_thirty_minutes_covers_hundred_unique_city_and_surrounding_points(self):
        """A fast clock still exercises the first city round and refinements."""
        clock = FakeClock()
        observer = RadarObserver(clock, advance_per_observation=16)
        service = make_service(clock, observer, store=MemoryStore())

        # Twenty cities x five points = 100 points.  At 16 seconds of fake
        # observation time plus the 2-second settle, all points fit exactly in
        # the 30-minute budget without making the test wait in real time.
        await start_plan(service, cities=20, duration=1_800, max_points=100,
                         points_per_city=5)

        status = service.status()
        writes = service._test_writes
        self.assertEqual(status["state"], "completed")
        self.assertEqual(status["reason"], "scan_time_budget_complete")
        self.assertGreaterEqual(status["elapsed_seconds"], 1_800.0)
        self.assertLess(status["elapsed_seconds"], 1_860.0)
        self.assertEqual(len(writes), 100)
        self.assertEqual(len({point[1]["id"] for point in writes}), 100)
        coordinates = {(round(point[1]["lat"], 8), round(point[1]["lng"], 8))
                       for point in writes}
        self.assertEqual(len(coordinates), 100)
        self.assertEqual([point[1]["kind"] for point in writes[:20]], ["seed"] * 20)
        self.assertTrue(all(point[1]["kind"] == "refinement" for point in writes[20:]))
        self.assertEqual({point[1]["city_id"] for point in writes[:20]},
                         {f"city-{index}" for index in range(20)})
        self.assertEqual({point[1]["city_id"] for point in writes[20:]},
                         {f"city-{index}" for index in range(20)})
        self.assertEqual(status["found_count"], 0)
        self.assertTrue(all(entry["outcome"] == "unknown"
                            for entry in status["results"]))

    async def test_radar_runs_full_thirty_minutes_without_replaying_gps(self):
        """A long radar run writes each planned point once and stays unknown."""
        clock = FakeClock()
        observer = RadarObserver(clock, transient_checks=1,
                                 advance_per_observation=600)
        store = MemoryStore()
        service = make_service(clock, observer, store=store)

        await start_plan(service)

        status = service.status()
        self.assertEqual(status["state"], "completed")
        self.assertEqual(status["reason"], "scan_time_budget_complete")
        self.assertEqual(status["search_mode"], "radar")
        self.assertTrue(status["capabilities"]["live_channel_available"])
        self.assertFalse(status["capabilities"]["icon_navigation_calibrated"])
        # Settling/recovery time is part of the stage budget, so the fake
        # clock can finish just after (never before) the 30-minute boundary.
        self.assertGreaterEqual(status["elapsed_seconds"], 1_800.0)
        self.assertLess(status["elapsed_seconds"], 1_860.0)
        self.assertEqual(len(service._test_writes), 3)
        self.assertEqual(len({point[1]["id"] for point in service._test_writes}), 3)
        self.assertEqual(len(store.records), 3)
        self.assertGreaterEqual(status["read_recovery_count"], 1)
        self.assertIsNotNone(status["last_observation_at"])
        self.assertIsNotNone(status["last_progress_at"])
        self.assertGreaterEqual(status["stage_elapsed_seconds"], 0)
        self.assertEqual(observer.check_count, 4)  # one transient + three reads
        self.assertTrue(all(call["allow_navigation"] is False
                            for call in observer.before_move_calls))
        self.assertTrue(all(call["inspect_details"] is False
                            for call in observer.inspect_calls))
        self.assertTrue(all(entry["outcome"] == "unknown"
                            and entry["reason"] == "radar_candidates_observed"
                            for entry in status["results"]))

    async def test_radar_unknown_candidates_do_not_consume_unknown_streak(self):
        """Verified radar clues are safe unknowns, so a one-point limit is not tripped."""
        clock = FakeClock()
        observer = RadarObserver(clock, advance_per_observation=900)
        service = make_service(clock, observer)

        await start_plan(service, cities=2, duration=1_800, max_unknown_streak=1)

        self.assertEqual(service.status()["state"], "completed")
        self.assertNotEqual(service.status()["reason"], "too_many_unknown_frames")
        self.assertEqual(len(service._test_writes), 2)

    async def test_radar_found_payload_is_rejected_before_history(self):
        """Radar may report clues, never a fabricated positive target."""
        clock = FakeClock()
        observer = RadarObserver(clock, result={
            "outcome": "found",
            "reason": "target_found_map_card_phone",
            "items": [{"target": True, "size": "large", "type": "fire"}],
            "density_count": 1,
        })
        store = MemoryStore()
        service = make_service(clock, observer, store=store)

        await start_plan(service, cities=1)

        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "radar_cannot_confirm_target")
        self.assertEqual(status["results"], [])
        self.assertEqual(store.records, [])
        self.assertEqual(len(service._test_writes), 1)

    async def test_wrong_identity_pollution_stops_and_never_enters_history(self):
        """A foreign frame is terminal evidence pollution, not a second GPS attempt."""
        clock = FakeClock()
        observer = RadarObserver(clock, identity="different-device")
        store = MemoryStore()
        service = make_service(clock, observer, store=store)

        await start_plan(service, cities=2)

        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "frame_binding_unverified")
        self.assertEqual(store.records, [])
        self.assertEqual(len(service._test_writes), 1)
        self.assertEqual(len(observer.inspect_calls), 1)

    async def test_uncertain_gps_delivery_is_never_retried(self):
        """The write path is outside read recovery, including delivery uncertainty."""
        clock = FakeClock()
        observer = RadarObserver(clock)
        calls = 0

        async def uncertain_write(_udid, _point):
            nonlocal calls
            calls += 1
            raise FinderError("gps_delivery_uncertain", 503)

        service = make_service(clock, observer, write_point=uncertain_write)
        await start_plan(service, cities=2)

        self.assertEqual(service.status()["state"], "needs_attention")
        self.assertEqual(service.status()["failure_reason"], "gps_delivery_uncertain")
        self.assertEqual(calls, 1)
        self.assertEqual(observer.inspect_calls, [])

    async def test_stop_during_read_recovery_exits_before_gps_write(self):
        """A stop request wins while a transient read is recovering."""
        clock = FakeClock()
        observer = RadarObserver(clock, transient_checks=1)
        service = make_service(clock, observer)
        recovery_states = []

        async def stop_sleep(_seconds):
            recovery_states.append(service.status()["state"])
            service._stop.set()

        service._sleep = stop_sleep
        await start_plan(service, cities=2)

        status = service.status()
        self.assertEqual(status["state"], "stopped")
        self.assertEqual(status["reason"], "stopped_location_not_restored")
        self.assertEqual(service._test_writes, [])
        self.assertEqual(observer.check_count, 1)
        self.assertEqual(recovery_states, ["recovering"])

    async def test_stop_during_gps_dispatch_preserves_uncertain_delivery(self):
        clock = FakeClock()
        observer = RadarObserver(clock)
        dispatch_started = asyncio.Event()

        async def pending_write(_udid, _point):
            dispatch_started.set()
            await asyncio.Event().wait()

        service = make_service(clock, observer, write_point=pending_write)
        run = asyncio.create_task(start_plan(service, cities=2))
        await asyncio.wait_for(dispatch_started.wait(), 2)
        status = await service.stop(service._session_id)
        await asyncio.wait_for(run, 2)

        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "gps_delivery_uncertain")
        self.assertEqual(status["current_point_phase"], "gps_delivery_uncertain")
        self.assertEqual(status["gps_write_attempts"], 1)
        self.assertEqual(status["visited_count"], 0)
        self.assertEqual(len(service._test_writes), 1)
        self.assertEqual(observer.inspect_calls, [])
        self.assertEqual(service.store.checkpoints[-1]["state"], "needs_attention")


class RetryContractTests(IsolatedAsyncioTestCase):
    async def test_pre_gps_map_loading_is_retried_in_every_mode(self):
        # before_move only captures, so every mode may wait for a loading map
        # before its single GPS write (device run f9ca39624598 stopped here).
        for mode in ("radar", "verified", "label"):
            with self.subTest(mode=mode):
                clock = FakeClock()
                service = make_service(clock, RadarObserver(clock))
                service._search_mode = mode
                calls = 0
                async def operation():
                    nonlocal calls
                    calls += 1
                    raise MushroomControllerError("map_frame_not_stable")
                with self.assertRaisesRegex(MushroomControllerError, "map_frame_not_stable"):
                    await service._read_only_retry("map_check_before_gps", operation, recovery_seconds=45)
                self.assertGreater(calls, 1)

    async def test_map_loading_retry_is_only_allowed_for_two_radar_read_stages(self):
        for mode, stage in [("radar", "legacy"), ("verified", "radar_observation"),
                            ("label", "radar_observation")]:
            with self.subTest(mode=mode, stage=stage):
                clock = FakeClock()
                service = make_service(clock, RadarObserver(clock))
                service._search_mode = mode
                calls = 0
                async def operation():
                    nonlocal calls
                    calls += 1
                    raise MushroomControllerError("map_frame_not_stable")
                with self.assertRaisesRegex(MushroomControllerError, "map_frame_not_stable"):
                    await service._read_only_retry(stage, operation, recovery_seconds=45)
                self.assertEqual(calls, 1)

    async def test_view_and_overlay_faults_wait_for_the_user(self):
        for code in ["map_view_unverified", "map_overlay_text_visible", "dark_map_card_detected"]:
            with self.subTest(code=code):
                clock = FakeClock()
                service = make_service(clock, RadarObserver(clock))
                service._search_mode = "radar"
                service._scan_deadline = 10_000
                calls = 0
                async def operation():
                    nonlocal calls
                    calls += 1
                    if calls < 6:
                        raise MushroomControllerError(code)
                    return {"screen_state": "map"}
                result = await service._read_only_retry("map_check_before_gps", operation, recovery_seconds=45)
                self.assertEqual(result, {"screen_state": "map"})
                self.assertEqual(calls, 6)

    async def test_identity_faults_are_not_retried(self):
        for code in ["device_identity_unverified"]:
            with self.subTest(code=code):
                clock = FakeClock()
                service = make_service(clock, RadarObserver(clock))
                service._search_mode = "radar"
                calls = 0
                async def operation():
                    nonlocal calls
                    calls += 1
                    raise MushroomControllerError(code)
                with self.assertRaisesRegex(MushroomControllerError, code):
                    await service._read_only_retry("map_check_before_gps", operation, recovery_seconds=45)
                self.assertEqual(calls, 1)

    def test_api_search_mode_contract_defaults_to_verified_and_accepts_radar(self):
        default = StartRequest(plan_id="plan", confirmed=True)
        radar = StartRequest(plan_id="plan", confirmed=True, search_mode="radar")
        self.assertEqual(default.search_mode, "verified")
        self.assertEqual(radar.search_mode, "radar")

    async def test_legacy_read_only_retry_keeps_three_attempt_contract(self):
        clock = FakeClock()
        observer = RadarObserver(clock)
        service = make_service(clock, observer)
        service._sleep = lambda _seconds: asyncio.sleep(0)
        attempts = 0

        async def always_transient():
            nonlocal attempts
            attempts += 1
            raise FinderError("status_not_ready")

        with self.assertRaises(FinderError) as raised:
            await service._read_only_retry("legacy", always_transient,
                                           attempts=3, recovery_seconds=0)
        self.assertEqual(raised.exception.code, "status_not_ready")
        self.assertEqual(attempts, 3)

    async def test_permanent_read_hang_exits_with_small_recovery_budget(self):
        clock = FakeClock()
        observer = RadarObserver(clock)
        service = make_service(clock, observer)

        async def hang_forever():
            await asyncio.Future()

        with self.assertRaises(FinderError) as raised:
            await service._read_only_retry("permanent_hang", hang_forever,
                                           recovery_seconds=.02)
        self.assertEqual(raised.exception.code, "read_recovery_timeout")


class DeadlineAndCleanupTests(IsolatedAsyncioTestCase):
    async def test_finished_deadline_never_retains_active_recovery_status(self):
        clock = FakeClock()
        observer = RadarObserver(clock, transient_checks=1)
        service = make_service(clock, observer)

        async def reach_deadline(_seconds):
            clock.advance(1800)

        service._sleep = reach_deadline
        await start_plan(service)
        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertFalse(status["running"])
        self.assertNotEqual(status["read_recovery_state"], "retrying")
        self.assertEqual(service._test_writes, [])

    async def test_read_timeout_at_scan_deadline_keeps_failure_without_observations(self):
        clock = FakeClock()

        class DeadlineTimeoutObserver(RadarObserver):
            async def check(self):
                # The read itself reports its timeout after the fake scan
                # deadline; zero observations must retain the read failure.
                clock.advance(31)
                raise TimeoutError()

        observer = DeadlineTimeoutObserver(clock)
        service = make_service(clock, observer)
        await start_plan(service, cities=2, duration=30)

        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["reason"], "read_operation_timeout")
        self.assertEqual(status["failure_reason"], "read_operation_timeout")
        self.assertEqual(service._test_writes, [])

    async def test_original_failure_and_cleanup_reason_remain_separate(self):
        clock = FakeClock()

        class FailingCleanupObserver(RadarObserver):
            cleanup_verified = False

            async def check(self):
                raise FinderError("identity_mismatch", 409)

        observer = FailingCleanupObserver(clock)
        observer.cleanup_verified = False
        service = make_service(clock, observer)
        await start_plan(service, cities=2)

        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["reason"], "identity_mismatch")
        self.assertEqual(status["failure_reason"], "identity_mismatch")
        self.assertEqual(status["cleanup_reason"], "observer_cleanup_unverified")


class BindingPollutionTests(IsolatedAsyncioTestCase):
    async def test_boolean_epoch_is_not_accepted_as_numeric_frame_binding(self):
        clock = FakeClock()

        class BooleanEpochObserver(RadarObserver):
            async def inspect_candidates(self, **kwargs):
                report = await super().inspect_candidates(**kwargs)
                # True compares equal to 1 in Python, so the type check is
                # essential to prevent a foreign/bogus epoch from binding.
                report["evidence"]["location_epoch"] = True
                return report

        observer = BooleanEpochObserver(clock)
        store = MemoryStore()
        service = make_service(clock, observer, store=store)
        await start_plan(service, cities=2)

        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "frame_binding_unverified")
        self.assertEqual(store.records, [])
        self.assertEqual(len(service._test_writes), 1)

    async def test_stale_captured_at_is_not_accepted_as_current_evidence(self):
        clock = FakeClock()

        class StaleEvidenceObserver(RadarObserver):
            async def inspect_candidates(self, **kwargs):
                # Advance beyond the acknowledged GPS time, then report a
                # timestamp that is still after the ACK but outside freshness.
                clock.advance(MAX_PHONE_FRAME_AGE_SECONDS + 2)
                report = await super().inspect_candidates(**kwargs)
                report["evidence"]["captured_at"] = (
                    clock.time() - MAX_PHONE_FRAME_AGE_SECONDS - 1
                )
                return report

        observer = StaleEvidenceObserver(clock)
        store = MemoryStore()
        service = make_service(clock, observer, store=store)
        await start_plan(service, cities=2)

        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "frame_binding_unverified")
        self.assertEqual(store.records, [])
        self.assertEqual(len(service._test_writes), 1)


if __name__ == "__main__":
    import unittest

    unittest.main()
