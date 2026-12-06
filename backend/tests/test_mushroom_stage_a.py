"""Stage A resilience: skip a bad post-GPS read, wait out cooldown, reconnect.

Hardware-free: fake clock, fake controller and in-memory store only.
"""

from __future__ import annotations

from copy import deepcopy
from unittest import IsolatedAsyncioTestCase

from core.mushroom_controller import MushroomControllerError
from core.mushroom_session import (
    CONTROLLER_RECONNECT_CODES,
    MAX_CONSECUTIVE_SKIPPED_POINTS,
    MAX_CONTROLLER_RECONNECTS,
    FinderError,
)
from tests.test_mushroom_resilient_scan import (
    FakeClock,
    MemoryStore,
    RadarObserver,
    make_service,
    start_plan,
)


class FlakyObserver(RadarObserver):
    """Fails the post-GPS read on the listed (1-based) inspection calls."""

    def __init__(self, clock, fail_on, code="map_frame_not_stable", **kwargs):
        super().__init__(clock, **kwargs)
        self.fail_on = set(fail_on)
        self.code = code

    async def inspect_candidates(self, **kwargs):
        if len(self.inspect_calls) + 1 in self.fail_on:
            self.inspect_calls.append(deepcopy(kwargs))
            raise MushroomControllerError(self.code)
        return await super().inspect_candidates(**kwargs)


class SkipPointTests(IsolatedAsyncioTestCase):
    async def test_covered_map_after_gps_waits_in_place_then_observes(self):
        clock = FakeClock()
        # A popup is the user's to close: re-read here, do not skip or move.
        observer = FlakyObserver(clock, fail_on={1}, code="dark_map_card_detected")
        store = MemoryStore()
        service = make_service(clock, observer, store=store)
        await start_plan(service, cities=3, max_unknown_streak=8)
        status = service.status()
        self.assertNotEqual(status["state"], "needs_attention")
        self.assertEqual(status["skipped_point_count"], 0)
        written = [point["id"] for _udid, point in service._test_writes]
        self.assertEqual(len(written), len(set(written)))
        self.assertIn(written[0], [record["point_id"] for record in store.records])

    async def test_unreadable_point_after_gps_is_skipped_and_scan_continues(self):
        clock = FakeClock()
        # Not retryable and not the user's to fix: skip the point after the move.
        observer = FlakyObserver(clock, fail_on={1}, code="map_capture_time_order_invalid")
        store = MemoryStore()
        service = make_service(clock, observer, store=store)
        await start_plan(service, cities=3, max_unknown_streak=8)

        status = service.status()
        self.assertNotEqual(status["state"], "needs_attention")
        self.assertEqual(status["skipped_point_count"], 1)
        # The skipped point was moved to once and never replayed.
        written = [point["id"] for _udid, point in service._test_writes]
        self.assertEqual(len(written), len(set(written)))
        self.assertGreaterEqual(len(store.records), 2)
        self.assertNotIn(written[0], [record["point_id"] for record in store.records])

    async def test_consecutive_skips_still_stop_the_run(self):
        clock = FakeClock()
        observer = FlakyObserver(clock, fail_on=range(1, 100))
        service = make_service(clock, observer)
        await start_plan(service, cities=MAX_CONSECUTIVE_SKIPPED_POINTS + 3, max_unknown_streak=8)

        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "map_frame_not_stable")
        self.assertEqual(len(service._test_writes), MAX_CONSECUTIVE_SKIPPED_POINTS)

    async def test_blank_screen_is_not_skipped(self):
        clock = FakeClock()
        observer = FlakyObserver(clock, fail_on=range(1, 100), code="screenshot_blank")
        service = make_service(clock, observer)
        await start_plan(service, cities=3, max_unknown_streak=8)

        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "screenshot_blank")
        self.assertEqual(len(service._test_writes), 1)

    async def test_failure_before_gps_is_never_skipped(self):
        clock = FakeClock()

        class NoMap(RadarObserver):
            async def before_move(self, **kwargs):
                self.before_move_calls.append(deepcopy(kwargs))
                clock.advance(10)
                raise MushroomControllerError("dark_map_card_detected")

        observer = NoMap(clock)
        service = make_service(clock, observer)
        await start_plan(service, cities=3, max_unknown_streak=8)

        self.assertEqual(service.status()["state"], "needs_attention")
        self.assertEqual(service._test_writes, [])


class CooldownWaitTests(IsolatedAsyncioTestCase):
    async def test_cooldown_is_waited_out_instead_of_ending_the_run(self):
        clock = FakeClock()
        observer = RadarObserver(clock)
        service = make_service(clock, observer)
        calls = {"count": 0}

        async def preflight(_udid):
            calls["count"] += 1
            # Admission (1st call) is fine; the 2nd and 3rd write checks
            # land inside a cooldown window.
            if calls["count"] in (2, 3):
                raise FinderError("cooldown_active", 429)

        service.preflight = preflight
        await start_plan(service, cities=2, max_unknown_streak=8)

        status = service.status()
        self.assertNotEqual(status["state"], "needs_attention")
        self.assertGreaterEqual(len(service._test_writes), 2)
        self.assertGreaterEqual(calls["count"], 4)


class ReconnectTests(IsolatedAsyncioTestCase):
    def _service_with_factory(self, clock, observers):
        service = make_service(clock, observers[0])
        created = []

        def factory(*_args):
            observer = observers[min(len(created), len(observers) - 1)]
            created.append(observer)
            return observer

        service.controller_factory = factory
        service._created_observers = created
        return service

    async def test_dropped_controller_is_rebuilt_and_scan_continues(self):
        self.assertIn("device_connection_changed", CONTROLLER_RECONNECT_CODES)
        clock = FakeClock()
        broken = FlakyObserver(clock, fail_on={1}, code="device_connection_changed")
        healthy = RadarObserver(clock)
        service = self._service_with_factory(clock, [broken, healthy])
        await start_plan(service, cities=3, max_unknown_streak=8)

        status = service.status()
        self.assertNotEqual(status["state"], "needs_attention")
        self.assertEqual(status["controller_reconnect_count"], 1)
        self.assertEqual(len(service._created_observers), 2)
        self.assertGreaterEqual(len(healthy.inspect_calls), 3)

    async def test_reconnects_are_bounded(self):
        clock = FakeClock()
        broken = FlakyObserver(clock, fail_on=range(1, 100), code="runner_exited")
        service = self._service_with_factory(clock, [broken])
        await start_plan(service, cities=3, max_unknown_streak=8)

        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "runner_exited")
        self.assertEqual(status["controller_reconnect_count"], MAX_CONTROLLER_RECONNECTS)

    async def test_no_reconnect_while_old_controller_cleanup_is_unverified(self):
        clock = FakeClock()
        broken = FlakyObserver(clock, fail_on={1}, code="device_connection_changed")
        broken.cleanup_verified = False
        healthy = RadarObserver(clock)
        service = self._service_with_factory(clock, [broken, healthy])
        await start_plan(service, cities=3, max_unknown_streak=8)

        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["controller_reconnect_count"], 0)
        self.assertEqual(healthy.inspect_calls, [])
