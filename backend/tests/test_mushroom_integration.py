"""Hardware-free acceptance checks for the Mushroom Finder boundary.

These tests intentionally inject every device adapter.  They must not start
LocWarp, open a phone channel, send GPS, or create a WDA session.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from api import mushrooms
from core.device_automation import DeviceAutomationRegistry
from core.mushroom_observer import GAME, ObservationError, PhoneMushroomObserver
from core.mushroom_session import FinderError, MushroomFinderService


def _city(city_id: str = "alpha") -> dict:
    return {"id": city_id, "name": "Alpha", "lat": 25.0, "lng": 121.0}


async def _no_sleep(_seconds: float) -> None:
    return None


class MushroomApiInputTests(unittest.TestCase):
    def test_confirmation_is_literal_true_and_models_forbid_command_fields(self):
        valid = mushrooms.StartRequest.model_validate(
            {"plan_id": "plan", "confirmed": True}
        )
        self.assertIs(valid.confirmed, True)

        for value in (False, 0, 1, "true", None):
            with self.subTest(confirmed=value), self.assertRaises(ValidationError):
                mushrooms.StartRequest.model_validate(
                    {"plan_id": "plan", "confirmed": value}
                )

        for extra in ({"path": "/tmp/frame.png"}, {"command": "tap"}):
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                mushrooms.StartRequest.model_validate(
                    {"plan_id": "plan", "confirmed": True, **extra}
                )

    def test_limits_are_strictly_bounded(self):
        for field, value in (
            ("settle_seconds", 1.99),
            ("settle_seconds", 60.01),
            ("settle_seconds", True),
            ("max_unknown_streak", 0),
            ("max_unknown_streak", 11),
            ("max_unknown_streak", 3.0),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                mushrooms.StartRequest.model_validate(
                    {"plan_id": "plan", "confirmed": True, field: value}
                )

        with self.assertRaises(ValidationError):
            mushrooms.PlanOptions.model_validate({"max_points": 101})
        with self.assertRaises(ValidationError):
            mushrooms.PlanOptions.model_validate({"offset_meters": 1001.0})
        with self.assertRaises(ValidationError):
            mushrooms.PreviewRequest.model_validate(
                {"cities": [_city()], "unexpected_path": "/tmp"}
            )


class MushroomApiStartGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_start_is_closed_until_map_binding_is_calibrated(self):
        request = mushrooms.StartRequest.model_validate(
            {
                "plan_id": "any-plan",
                "udid": "device-live",
                "dry_run": False,
                "confirmed": True,
                "acknowledge_gps_risk": True,
            }
        )

        with self.assertRaises(HTTPException) as caught:
            await mushrooms.start(request)

        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail["code"], "map_navigation_not_calibrated")


class MushroomServiceAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    async def _planned_service(self, **kwargs):
        service = MushroomFinderService(**kwargs)
        plan = await service.preview(
            [_city()],
            {
                "max_cities": 1,
                "max_points": 2,
                "points_per_city": 2,
                "offset_meters": 100,
                "max_duration_seconds": 30,
            },
        )
        return service, plan

    async def test_dry_run_uses_no_phone_location_or_observer_adapter(self):
        preflight = AsyncMock()
        write_point = AsyncMock()
        observer_factory = Mock()

        def unknown_classifier(_ocr, **_kwargs):
            return {
                "outcome": "unknown",
                "screen_state": "unknown",
                "reason": "fixture_unknown",
                "items": [],
                "density_count": None,
            }

        service, plan = await self._planned_service(
            preflight=preflight,
            observer_factory=observer_factory,
            write_point=write_point,
            classifier=unknown_classifier,
        )

        started = await service.start(
            plan["plan_id"],
            "not-used-in-dry-run",
            dry_run=True,
            confirmed=True,
            settle_seconds=2,
        )
        await service._task
        final = service.status()

        self.assertEqual(started["state"], "starting")
        self.assertEqual(final["state"], "completed")
        self.assertEqual(len(final["results"]), 2)
        # The synthetic fixture is deliberately not game-screen evidence.
        self.assertEqual(final["results"][0]["outcome"], "unknown")
        self.assertNotEqual(final["results"][0]["outcome"], "no_target")
        preflight.assert_not_awaited()
        write_point.assert_not_awaited()
        observer_factory.assert_not_called()

    async def test_stop_before_task_enters_does_not_leave_lease_or_replay_gps(self):
        registry = DeviceAutomationRegistry()
        preflight = AsyncMock()
        write_point = AsyncMock()
        observer_factory = Mock()
        service, plan = await self._planned_service(
            preflight=preflight,
            observer_factory=observer_factory,
            write_point=write_point,
            registry=registry,
        )

        started = await service.start(
            plan["plan_id"],
            "device-before-task",
            dry_run=False,
            confirmed=True,
            acknowledge_gps_risk=True,
            settle_seconds=2,
        )
        # No scheduling point is inserted before stop: this exercises the
        # cancellation window immediately after create_task().
        stopped = await service.stop(started["session_id"])

        self.assertEqual(stopped["state"], "stopped")
        self.assertEqual(write_point.await_count, 0)
        self.assertEqual(registry.status(), [])

    async def test_cancel_during_gps_write_calls_writer_once_and_releases_lease(self):
        registry = DeviceAutomationRegistry()
        write_started = asyncio.Event()
        cancelled = asyncio.Event()
        calls = 0

        async def preflight(_udid):
            return None

        class Observer:
            async def check(self):
                return None

            async def observe(self, *_args):
                raise AssertionError("observer must not run after a cancelled GPS write")

        @contextlib.asynccontextmanager
        async def observer_factory(_udid):
            yield Observer()

        async def write_point(_udid, _point):
            nonlocal calls
            calls += 1
            write_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        service, plan = await self._planned_service(
            preflight=preflight,
            observer_factory=observer_factory,
            write_point=write_point,
            registry=registry,
        )
        started = await service.start(
            plan["plan_id"],
            "device-cancel-write",
            dry_run=False,
            confirmed=True,
            acknowledge_gps_risk=True,
            settle_seconds=2,
        )
        await write_started.wait()
        stopped = await service.stop(started["session_id"])

        self.assertTrue(cancelled.is_set())
        self.assertEqual(calls, 1)
        self.assertEqual(stopped["state"], "needs_attention")
        self.assertEqual(stopped["failure_reason"], "gps_delivery_uncertain")
        self.assertEqual(stopped["current_point_phase"], "gps_delivery_uncertain")
        self.assertEqual(registry.status(), [])

    async def test_uncertain_gps_failure_is_terminal_and_not_retried(self):
        registry = DeviceAutomationRegistry()
        calls = 0

        async def preflight(_udid):
            return None

        class Observer:
            async def check(self):
                return None

        @contextlib.asynccontextmanager
        async def observer_factory(_udid):
            yield Observer()

        async def write_point(_udid, _point):
            nonlocal calls
            calls += 1
            raise FinderError("gps_delivery_uncertain", 503)

        service, plan = await self._planned_service(
            preflight=preflight,
            observer_factory=observer_factory,
            write_point=write_point,
            registry=registry,
        )
        await service.start(
            plan["plan_id"],
            "device-uncertain-gps",
            dry_run=False,
            confirmed=True,
            acknowledge_gps_risk=True,
            settle_seconds=2,
        )
        await service._task

        final = service.status()
        self.assertEqual(calls, 1)
        self.assertEqual(final["state"], "needs_attention")
        self.assertEqual(final["reason"], "gps_delivery_uncertain")
        self.assertEqual(registry.status(), [])

    async def test_unverified_observer_cleanup_retains_lease_until_stop_retry_succeeds(self):
        registry = DeviceAutomationRegistry()

        async def preflight(_udid):
            return None

        async def write_point(_udid, _point):
            return {"gps_ack_at": time.time(), "position_sequence": 1}

        class FailingObserver:
            def __init__(self):
                self.cleanup_verified = False
                self.exit_calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                self.exit_calls += 1
                if self.exit_calls == 1:
                    self.cleanup_verified = False
                    raise ObservationError("observer_cleanup_unverified")
                self.cleanup_verified = True

            async def check(self):
                raise ObservationError("controller_read_failed")

        observer = FailingObserver()

        def observer_factory(_udid):
            return observer

        service, plan = await self._planned_service(
            preflight=preflight,
            observer_factory=observer_factory,
            write_point=write_point,
            registry=registry,
        )
        started = await service.start(
            plan["plan_id"],
            "device-cleanup-retain",
            dry_run=False,
            confirmed=True,
            acknowledge_gps_risk=True,
            settle_seconds=2,
        )
        await service._task

        self.assertEqual(service.status()["reason"], "observer_cleanup_unverified")
        self.assertEqual(len(registry.status()), 1)
        self.assertEqual(observer.exit_calls, 1)

        stopped = await service.stop(started["session_id"])
        self.assertEqual(stopped["state"], "needs_attention")
        self.assertEqual(registry.status(), [])
        self.assertTrue(observer.cleanup_verified)

    async def test_frame_context_mismatch_is_rejected_even_when_top_level_binding_matches(self):
        registry = DeviceAutomationRegistry()
        service = MushroomFinderService(
            registry=registry,
            classifier=lambda _ocr, **_kwargs: {
                "outcome": "found",
                "screen_state": "mushroom_details",
                "reason": "test_found",
                "items": [{"size": "large", "type": "red"}],
            },
            clock=lambda: 1_000.0,
        )
        service._dry_run = False
        service._udid = "device-context"
        service._epoch = 4
        service._stop = asyncio.Event()
        service._sleep = _no_sleep

        frame = {
            "ocr": {"synthetic": True},
            "captured_at": 995.0,
            "screenshot_hash": "same-frame",
            "device_udid": "device-context",
            "location_epoch": 4,
            # Deliberately misbound even though the outer fields look right.
            "context": {
                "source": "phone",
                "device_udid": "other-device",
                "expected_udid": "other-device",
                "location_epoch": 3,
                "expected_epoch": 3,
                "captured_at": 995.0,
                "gps_ack_at": 990.0,
                "app_verified": True,
            },
        }

        class Observer:
            async def observe(self, *_args):
                return copy.deepcopy(frame)

        with self.assertRaises(ObservationError):
            await service._observe(
                Observer(),
                {"id": "point"},
                990.0,
                0,
            )


class MushroomObserverReadOnlyTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_wda_observer_only_gets_health_and_screenshot(self):
        connection = SimpleNamespace(udid="device-read-only")
        calls: list[tuple[str, str, object]] = []

        class Client:
            async def _request_json(self, method, path, body):
                calls.append((method, path, body))
                if method != "GET":
                    raise AssertionError("mushroom observer attempted a WDA mutation")
                if path == "/wda/locked":
                    return {"value": False}
                if path == "/wda/activeAppInfo":
                    return {"value": {"bundleId": GAME}}
                raise AssertionError(f"unexpected WDA path: {path}")

        class Screen:
            def __init__(self):
                self.calls: list[str] = []

            async def get_screenshot(self):
                self.calls.append("get_screenshot")
                return b"frame-bytes"

        app_state = SimpleNamespace(
            device_manager=SimpleNamespace(
                _connection_for=lambda _udid: connection,
            )
        )
        observer = PhoneMushroomObserver("device-read-only", app_state)
        observer.connection = connection
        observer.client = Client()
        observer.screen = Screen()

        async def fake_screen(_data, *, mode="auto"):
            return {
                "ocr": {"width": 1179, "height": 2556, "lines": []},
                "width": 1179,
                "height": 2556,
                "screenshot_hash": "frame-hash",
            }

        with patch("core.mushroom_observer.inspect_screen", fake_screen):
            result = await observer.observe(
                {"id": "point"},
                epoch=7,
                ack_at=time.time() - 1,
            )

        self.assertEqual(observer.screen.calls, ["get_screenshot"])
        self.assertTrue(calls)
        self.assertTrue(all(method == "GET" for method, _path, _body in calls))
        self.assertEqual(
            [path for _method, path, _body in calls],
            ["/wda/locked", "/wda/activeAppInfo"] * 2,
        )
        self.assertEqual(result["context"]["location_epoch"], 7)
        self.assertEqual(result["context"]["expected_udid"], "device-read-only")
        self.assertNotIn("tap", observer.screen.calls)

    async def test_cleanup_failure_is_reported_and_not_silently_marked_verified(self):
        class FailingOwnedStream:
            async def __aexit__(self, *_args):
                raise RuntimeError("cleanup failed")

        observer = PhoneMushroomObserver("device-cleanup", SimpleNamespace())
        observer.screen = FailingOwnedStream()

        with self.assertRaises(ObservationError) as caught:
            await observer.__aexit__(None, None, None)

        self.assertEqual(str(caught.exception), "observer_cleanup_unverified")
        self.assertFalse(observer.cleanup_verified)

    async def test_cancelled_cleanup_still_attempts_every_owned_stream(self):
        calls: list[str] = []

        class CancelledStream:
            async def __aexit__(self, *_args):
                calls.append("screen")
                raise asyncio.CancelledError()

        class DvtStream:
            async def __aexit__(self, *_args):
                calls.append("dvt")

        class BorrowedStream:
            async def aclose(self):
                calls.append("borrowed")

        observer = PhoneMushroomObserver("device-cleanup-cancel", SimpleNamespace())
        observer.screen = CancelledStream()
        observer.dvt = DvtStream()
        observer.borrowed = BorrowedStream()

        with self.assertRaises(ObservationError) as caught:
            await observer.__aexit__(None, None, None)

        self.assertEqual(str(caught.exception), "observer_cleanup_unverified")
        self.assertEqual(calls, ["screen", "dvt", "borrowed"])
        self.assertFalse(observer.cleanup_verified)
