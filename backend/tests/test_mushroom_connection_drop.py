"""Radar run 93c7fc8f: the phone link died 21.6 min into a 30 min scan.

The check before the next GPS failed at once on every read, the old
controller could not confirm its cleanup through the dead tunnel, and the
scan stopped.  These cases pin the recovery: rebuild once the link is back,
never send GPS to a point twice, and keep every stop that is not a dropped
link.  Hardware-free.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE
from core.mushroom_session import MAX_CONTROLLER_RECONNECTS, RECONNECT_WINDOW_SECONDS
from tests.test_mushroom_resilient_scan import FakeClock, RadarObserver, make_service, start_plan


class DroppedLinkObserver(RadarObserver):
    """Healthy until ``drop_after`` observations, then the link is gone."""

    def __init__(self, clock, *, drop_after, code="connection_lost", at="check", **kwargs):
        super().__init__(clock, **kwargs)
        self.drop_after, self.code, self.at = drop_after, code, at

    def _dropped(self):
        return len(self.inspect_calls) >= self.drop_after

    async def check(self):
        if self.at == "check" and self._dropped():
            self.cleanup_verified = False   # DELETE /session cannot reach the phone
            raise MushroomControllerError(self.code)
        return await super().check()

    async def inspect_candidates(self, **kwargs):
        if self.at == "inspect" and len(self.inspect_calls) + 1 > self.drop_after:
            self.inspect_calls.append(dict(kwargs))
            self.cleanup_verified = False
            raise MushroomControllerError(self.code)
        return await super().inspect_candidates(**kwargs)


class StartupFailure(RadarObserver):
    """A rebuilt controller that cannot start yet (link still down)."""

    def __init__(self, clock, code, *, last_error=None):
        super().__init__(clock)
        self.code = code
        if last_error:
            self.diagnostics["controller_last_error"] = last_error

    async def __aenter__(self):
        raise MushroomControllerError(self.code)


def service_with(clock, observers):
    service = make_service(clock, observers[0])
    created = []

    def factory(*_args):
        observer = observers[min(len(created), len(observers) - 1)]
        created.append(observer)
        return observer

    service.controller_factory = factory
    service._created = created
    return service


class DroppedLinkTests(IsolatedAsyncioTestCase):
    def assert_gps_once_per_point(self, service):
        written = [point["id"] for _udid, point in service._test_writes]
        self.assertEqual(len(written), len(set(written)), written)

    async def test_dead_tunnel_before_gps_is_rebuilt_and_scan_continues(self):
        clock = FakeClock()
        dropped = DroppedLinkObserver(clock, drop_after=2)
        healthy = RadarObserver(clock)
        service = service_with(clock, [dropped, healthy])
        await start_plan(service, cities=6, max_unknown_streak=8)
        status = service.status()
        self.assertNotEqual(status["state"], "needs_attention")
        self.assertEqual(status["controller_reconnect_count"], 1)
        self.assertGreaterEqual(len(healthy.inspect_calls), 3)
        self.assert_gps_once_per_point(service)

    async def test_link_not_back_yet_is_waited_for_inside_the_window(self):
        clock = FakeClock()
        dropped = DroppedLinkObserver(clock, drop_after=1)
        waiting = [StartupFailure(clock, "device_not_connected"),
                   StartupFailure(clock, "existing_session_do_not_replace")]
        healthy = RadarObserver(clock)
        service = service_with(clock, [dropped, *waiting, healthy])
        await start_plan(service, cities=5, max_unknown_streak=8)
        status = service.status()
        self.assertNotEqual(status["state"], "needs_attention")
        # Two failed startups inside one drop are one reconnect, not three.
        self.assertEqual(status["controller_reconnect_count"], 1)
        self.assertGreaterEqual(len(healthy.inspect_calls), 2)
        self.assert_gps_once_per_point(service)

    async def test_link_that_never_returns_ends_after_the_window(self):
        clock = FakeClock()
        dropped = DroppedLinkObserver(clock, drop_after=1)
        never = StartupFailure(clock, "device_not_connected")
        service = service_with(clock, [dropped, never])
        started = clock.monotonic()
        await start_plan(service, cities=5, max_unknown_streak=8)
        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["failure_reason"], "device_not_connected")
        self.assertGreaterEqual(clock.monotonic() - started, RECONNECT_WINDOW_SECONDS)
        self.assertLess(clock.monotonic() - started, RECONNECT_WINDOW_SECONDS + 120)

    async def test_expired_runner_signature_is_never_retried(self):
        clock = FakeClock()
        dropped = DroppedLinkObserver(clock, drop_after=1)
        expired = StartupFailure(clock, "runner_exited", last_error="runner_signature_invalid")
        healthy = RadarObserver(clock)
        service = service_with(clock, [dropped, expired, healthy])
        await start_plan(service, cities=5, max_unknown_streak=8)
        self.assertEqual(service.status()["state"], "needs_attention")
        self.assertEqual(healthy.inspect_calls, [])

    async def test_drop_after_gps_skips_that_point_instead_of_resending(self):
        clock = FakeClock()
        dropped = DroppedLinkObserver(clock, drop_after=1, at="inspect")
        healthy = RadarObserver(clock)
        service = service_with(clock, [dropped, healthy])
        await start_plan(service, cities=4, max_unknown_streak=8)
        status = service.status()
        self.assertNotEqual(status["state"], "needs_attention")
        self.assertEqual(status["skipped_point_count"], 1)
        self.assert_gps_once_per_point(service)
        first = service._test_writes[0][1]["id"]
        self.assertNotIn(first, [call["point"]["id"] for call in healthy.inspect_calls])

    async def test_other_unverified_cleanups_still_stop(self):
        # A replaced connection object is not a dead tunnel: keep the rule.
        clock = FakeClock()
        broken = DroppedLinkObserver(clock, drop_after=1, code="device_connection_changed")
        healthy = RadarObserver(clock)
        service = service_with(clock, [broken, healthy])
        await start_plan(service, cities=3, max_unknown_streak=8)
        self.assertEqual(service.status()["state"], "needs_attention")
        self.assertEqual(healthy.inspect_calls, [])

    async def test_repeated_drops_are_still_bounded(self):
        clock = FakeClock()
        observers = [DroppedLinkObserver(clock, drop_after=1) for _ in range(MAX_CONTROLLER_RECONNECTS + 2)]
        service = service_with(clock, observers)
        await start_plan(service, cities=12, max_unknown_streak=8)
        status = service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["controller_reconnect_count"], MAX_CONTROLLER_RECONNECTS)
        self.assert_gps_once_per_point(service)


class CheckCauseTests(IsolatedAsyncioTestCase):
    def controller(self, error):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1000.0)

        async def check():
            raise error
        c._device = SimpleNamespace(check=check)
        c._entered = True
        return c

    async def test_a_closed_link_is_connection_lost_with_its_cause(self):
        c = self.controller(ConnectionError("userspace dial plane is closed"))
        with self.assertRaisesRegex(MushroomControllerError, "^connection_lost$"):
            await c._check_once()
        self.assertEqual(c.diagnostics["controller_error"], "connection_lost")
        self.assertNotIn("dial plane", repr(c.diagnostics))   # closed code, never the message

    async def test_an_unknown_failure_keeps_its_code_but_records_a_cause(self):
        c = self.controller(ValueError("boom"))
        with self.assertRaisesRegex(MushroomControllerError, "^controller_check_failed$"):
            await c._check_once()
        self.assertEqual(c.diagnostics["controller_error"], "unknown")

    async def test_known_codes_are_unchanged(self):
        c = self.controller(RuntimeError("active_app_mismatch"))
        with patch.object(ManagedMushroomController, "_assert_connection_binding", lambda self: None):
            with self.assertRaisesRegex(MushroomControllerError, "^active_app_mismatch$"):
                await c._check_once()
        self.assertNotIn("controller_error", c.diagnostics)
