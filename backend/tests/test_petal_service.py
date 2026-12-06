"""Hardware-free lifecycle and API tests for the petal supervisor."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import petals
from core import petal_service as petal_service_module
from core.petal_service import (
    DEVICE_UDID,
    FLOWER_ORDER,
    MAX_OUTPUT_LINE,
    PetalBusyError,
    PetalInputError,
    PetalStartError,
    PetalService,
)


class _FakeLineStream:
    def __init__(self) -> None:
        self._lines: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def readline(self) -> bytes:
        value = await self._lines.get()
        return b"" if value is None else value

    async def put(self, value: bytes) -> None:
        await self._lines.put(value)

    async def close(self) -> None:
        await self._lines.put(None)


class _FakeStdin:
    def __init__(self, on_write=None) -> None:
        self.writes: list[bytes] = []
        self._on_write = on_write
        self.closed = False

    def write(self, payload: bytes) -> None:
        self.writes.append(payload)
        if self._on_write is not None:
            self._on_write(payload)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class _FakeProcess:
    def __init__(self, *, stop_exits: bool = True) -> None:
        self.stdout = _FakeLineStream()
        self.stderr = _FakeLineStream()
        self.exited = asyncio.Event()
        self.returncode: int | None = None
        self.terminate_calls = 0
        self.kill_calls = 0
        self.stdin = _FakeStdin(self._on_stdin)
        self.stop_exits = stop_exits

    def _on_stdin(self, payload: bytes) -> None:
        if self.stop_exits and json.loads(payload.decode("utf-8")).get("command") == "stop":
            self.exit(0)

    def exit(self, code: int = 0) -> None:
        if self.returncode is None:
            self.returncode = code
            self.exited.set()

    async def wait(self) -> int:
        await self.exited.wait()
        return int(self.returncode or 0)

    def terminate(self) -> None:
        self.terminate_calls += 1
        self.exit(-15)

    def kill(self) -> None:
        self.kill_calls += 1
        self.exit(-9)


class PetalServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # The service installs a real rotating handler.  Every test gets an
        # isolated directory so lifecycle coverage never writes to the
        # developer's ~/.locwarp/logs or touches a device.
        self._log_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._log_directory.cleanup)
        self.addCleanup(petal_service_module.close_petal_file_logging)

    def make_service(
        self,
        process: _FakeProcess | None = None,
        *,
        stop_exits: bool = True,
        monotonic=None,
        startup_timeout: float = 65.0,
        telemetry_timeout: float = 45.0,
        watchdog_interval: float = 1.0,
        spawn_timeout: float = 5.0,
        spawn_factory=None,
    ):
        created: list[_FakeProcess] = []
        if process is not None:
            created.append(process)

        async def default_spawn(command, **kwargs):
            del command, kwargs
            child = process or _FakeProcess(stop_exits=stop_exits)
            if process is None:
                created.append(child)
            return child

        service = PetalService(
            spawn=spawn_factory or default_spawn,
            availability_checker=lambda: (True, None),
            ocr_resolver=lambda: Path("/app/Resources/locwarp-petal-ocr"),
            worker_resolver=lambda: Path("/app/scripts/petal_watch_worker.py"),
            clock=lambda: 100.0,
            monotonic=monotonic,
            graceful_stop_timeout=0.02,
            terminate_timeout=0.02,
            kill_timeout=0.02,
            startup_timeout=startup_timeout,
            telemetry_timeout=telemetry_timeout,
            watchdog_interval=watchdog_interval,
            spawn_timeout=spawn_timeout,
            log_dir=self._log_directory.name,
        )
        service._test_created = created
        return service

    async def test_status_contract_is_safe_and_fixed(self):
        service = self.make_service()
        status = await service.status()
        self.assertEqual(status["device_udid"], DEVICE_UDID)
        self.assertEqual(status["device_name"], "My iPhone")
        self.assertEqual(status["state"], "off")
        self.assertFalse(status["enabled"])
        self.assertEqual(status["threshold"], 5)
        self.assertEqual(status["order"], list(FLOWER_ORDER))
        self.assertEqual(status["inventory"], {flower: None for flower in FLOWER_ORDER})
        self.assertIsNone(status["session_id"])

    async def test_start_spawns_fixed_command_and_applies_telemetry(self):
        service = self.make_service()
        started = await service.start(DEVICE_UDID, True)
        self.assertEqual(started["state"], "starting")
        process = service._test_created[0]
        await process.stdout.put(
            json.dumps(
                {
                    "type": "status",
                    "state": "watching",
                    "reason": "watching_menu",
                    "current_flower": "白色花瓣",
                    "remaining": 4,
                    "inventory": {"白色花瓣": 4, "黃色花瓣": 88, "紅色花瓣": None, "藍色花瓣": 9},
                    "observed_at": 123.5,
                    "last_switch_at": None,
                    "switch_count": 2,
                },
                ensure_ascii=False,
            ).encode()
            + b"\n"
        )
        await asyncio.sleep(0)
        status = await service.status()
        self.assertEqual(status["state"], "watching")
        self.assertTrue(status["enabled"])
        self.assertEqual(status["remaining"], 4)
        self.assertEqual(status["switch_count"], 2)
        self.assertEqual(status["inventory"]["黃色花瓣"], 88)
        await service.stop()
        command = service._test_created[0]  # type: ignore[index]
        self.assertEqual(json.loads(command.stdin.writes[0].decode()), {"command": "stop"})

    def test_build_command_borrows_live_wifi_relay_without_exposing_http_capability(self):
        service = self.make_service()
        relay = {
            "relay_socket": "/private/tmp/pmd3-owned/relay.sock",
            "rsd_address": "fd00::1",
            "rsd_port": 12345,
            "udid": DEVICE_UDID,
        }
        with patch("api.device.get_wifi_controller_relay", return_value=relay):
            command, _cwd = service._build_command(Path("/app/Resources/locwarp-petal-ocr"))
        self.assertEqual(command[command.index("--relay-socket") + 1], relay["relay_socket"])
        self.assertEqual(command[command.index("--rsd-address") + 1], relay["rsd_address"])
        self.assertEqual(command[command.index("--rsd-port") + 1], "12345")

    async def test_transition_event_has_same_frame_diagnostics(self):
        process = _FakeProcess()
        service = self.make_service(process)
        await service.start(DEVICE_UDID, True)
        session = service.snapshot()["session_id"]
        for state, reason, code in (("waiting", "inventory_or_screen_unverified", "confidence_low"),
                                    ("watching", "planting", "card_missing")):
            service._handle_worker_line(session, process, json.dumps({
                "state": state, "reason": reason, "remaining": 65,
                "diagnostics": {"issues": [{"code": code}]},
            }).encode())
        event = next(e for e in reversed(service.snapshot()["events"]) if e["reason"] == "planting")
        self.assertEqual(event["state"], "watching")
        self.assertEqual(event["diagnostics"]["issues"], [{"code":"card_missing"}])
        await service.stop()
        await service.shutdown()

    async def test_scan_retry_evidence_reaches_status_and_log(self):
        service = self.make_service()
        started = await service.start(DEVICE_UDID, True)
        process = service._test_created[0]
        for retry in (0, 1, 2):
            service._apply_worker_status({"state": "waiting", "reason": "catalog_page_retry",
                "diagnostics": {"scan_phase": "page_settling", "scan_page": 2,
                    "scan_retry": retry, "scan_max_retries": 3,
                    "scan_frame_names_changed": True, "scan_frame_max_y_delta": .025,
                    "scan_frame_count_before": 6, "scan_frame_count_after": 5,
                    "raw_ocr": "must not persist"}},
                session_id=started["session_id"], process=process)
        status = await service.status()
        self.assertEqual(status["diagnostics"]["scan_retry"], 2)
        self.assertEqual(status["diagnostics"]["scan_phase"], "page_settling")
        self.assertTrue(status["diagnostics"]["scan_frame_names_changed"])
        self.assertNotIn("raw_ocr", status["diagnostics"])
        retries = {event.get("diagnostics", {}).get("scan_retry") for event in status["events"]}
        self.assertTrue({0, 1, 2}.issubset(retries))
        await service.stop()

    async def test_diagnostics_are_sanitized_propagated_and_logged_safely(self):
        service = self.make_service()
        await service.start(DEVICE_UDID, True)
        process = service._test_created[0]
        payload = {
            "type": "status",
            "state": "watching",
            "reason": "watching_menu",
            "diagnostics": {
                "issues": [
                    {
                        "code": "screen_stale",
                        "flower": "藍色花瓣",
                        "confidence": 0.5,
                        "screenshot": "/private/screen.png",
                        "raw": "OCR text must not persist",
                    }
                ],
                "skipped": [{"code": "card_missing", "flower": "紅色花瓣", "count": 3}],
                "frame_age_seconds": 2.5,
                "planting": True,
                "header_remaining": 4,
                "wait_elapsed_seconds": 1.0,
                "retry_in_seconds": 2,
                "recovery_attempt": 1,
                "max_recovery_attempts": 3,
                "source": "藍色花瓣",
                "target": "藍色花瓣",
                "action": "open_menu",
                "action_stage": "requested",
                "ack_at": 1788769234.0,
                "updated_at": 1788769234.0,
                "screenshot": "/private/screen.png",
                "token": "X-LocWarp-Desktop-Token=secret",
                "unknown": "do not copy",
            },
        }
        await process.stdout.put(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        status = await service.status()
        self.assertEqual(
            status["diagnostics"],
            {
                "issues": [{"code": "screen_stale", "flower": "藍色花瓣", "confidence": 0.5}],
                "skipped": [{"code": "card_missing", "flower": "紅色花瓣", "count": 3}],
                "frame_age_seconds": 2.5,
                "planting": True,
                "header_remaining": 4,
                "wait_elapsed_seconds": 1.0,
                "retry_in_seconds": 2,
                "recovery_attempt": 1,
                "max_recovery_attempts": 3,
                "source": "藍色花瓣",
                "target": "藍色花瓣",
                "action": "open_menu",
                "action_stage": "requested",
                "ack_at": 1788769234.0,
                "updated_at": 1788769234.0,
            },
        )
        handler = service._petal_log_handler
        self.assertIsNotNone(handler)
        self.assertEqual(handler.maxBytes, 1024 * 1024)
        self.assertEqual(handler.backupCount, 3)
        log_text = (Path(self._log_directory.name) / "petals.log").read_text(encoding="utf-8")
        self.assertIn('"session_id"', log_text)
        self.assertIn('"diagnostics"', log_text)
        self.assertNotIn("X-LocWarp-Desktop-Token", log_text)
        self.assertNotIn("/private/screen.png", log_text)
        self.assertNotIn("OCR text must not persist", log_text)
        await service.stop()

    async def test_acknowledged_passive_verification_remains_enabled_and_observable(self):
        process = _FakeProcess()
        service = self.make_service(process)
        await service.start(DEVICE_UDID, True)
        session = service.snapshot()['session_id']
        for elapsed in (65, 190, 900):
            service._handle_worker_line(session, process, json.dumps({
                'state': 'verifying', 'reason': 'post_tap_waiting_for_screen',
                'switch_count': 0, 'diagnostics': {
                    'action': 'switch', 'action_stage': 'unconfirmed',
                    'source': FLOWER_ORDER[0], 'target': FLOWER_ORDER[1],
                    'ack_at': 1788782361, 'observation_only': True,
                    'needs_manual_check': True, 'wait_elapsed_seconds': elapsed,
                    'retry_in_seconds': 30, 'issues': [{'code': 'device_locked_or_unknown'}],
                },
            }).encode())
            status = service.snapshot()
            self.assertTrue(status['enabled'])
            self.assertEqual(status['state'], 'verifying')
            self.assertEqual(status['switch_count'], 0)
            self.assertTrue(status['diagnostics']['observation_only'])
            self.assertTrue(status['diagnostics']['needs_manual_check'])
            self.assertEqual(status['diagnostics']['action_stage'], 'unconfirmed')
            self.assertIsNone(process.returncode)
        await service.stop()
        await service.shutdown()

    async def test_terminal_omitted_diagnostics_are_retained_until_new_session(self):
        service = self.make_service(stop_exits=False)
        await service.start(DEVICE_UDID, True)
        process = service._test_created[0]
        session = service._session_id or ""
        service._handle_worker_line(
            session,
            process,
            b'{"type":"status","state":"watching","reason":"ok",'
            b'"diagnostics":{"issues":[{"code":"screen_stale"}],"planting":true}}\n',
        )
        service._handle_worker_line(
            session,
            process,
            b'{"type":"final","state":"off","reason":"done"}\n',
        )
        retained = (await service.status())["diagnostics"]
        self.assertEqual(retained, {"issues": [{"code": "screen_stale"}], "planting": True})
        await service.stop()
        self.assertEqual((await service.status())["diagnostics"], retained)

        await service.start(DEVICE_UDID, True)
        self.assertIsNone((await service.status())["diagnostics"])
        await service.stop()

    async def test_diagnostic_events_ignore_frame_and_count_churn_and_summarize(self):
        now = [0.0]
        service = self.make_service(monotonic=lambda: now[0])
        await service.start(DEVICE_UDID, True)
        process = service._test_created[0]
        session = service._session_id or ""

        def send(diagnostics):
            return service._handle_worker_line(
                session,
                process,
                (
                    json.dumps(
                        {
                            "type": "status",
                            "state": "watching",
                            "reason": "ok",
                            "diagnostics": diagnostics,
                        }
                    ).encode()
                    + b"\n"
                ),
            )

        send({"issues": [{"code": "screen_stale", "confidence": 0.5}], "frame_age_seconds": 1, "header_remaining": 4})
        first_count = len(service.snapshot()["events"])
        send({"issues": [{"code": "screen_stale", "confidence": 0.6}], "frame_age_seconds": 3, "header_remaining": 3})
        self.assertEqual(len(service.snapshot()["events"]), first_count)
        now[0] = 29.9
        send({"issues": [{"code": "screen_stale", "confidence": 0.7}], "frame_age_seconds": 5, "header_remaining": 2})
        self.assertEqual(len(service.snapshot()["events"]), first_count)
        now[0] = 30.1
        send({"issues": [{"code": "screen_stale", "confidence": 0.8}], "frame_age_seconds": 7, "header_remaining": 1})
        self.assertEqual(service.snapshot()["events"][-1]["reason"], "diagnostics_summary")
        summary_count = len(service.snapshot()["events"])
        send({"issues": [{"code": "capture_failed"}], "frame_age_seconds": 8})
        self.assertEqual(len(service.snapshot()["events"]), summary_count + 1)
        self.assertEqual(service.snapshot()["events"][-1]["reason"], "diagnostics_changed")
        await service.stop()

    async def test_invalid_and_stale_telemetry_cannot_control_current_session(self):
        first = _FakeProcess()
        service = self.make_service(first, stop_exits=False)
        await service.start(DEVICE_UDID, True)
        old_session = service._session_id
        await service.stop()
        # A process which ignored graceful stop was force-stopped by the fake;
        # create a fresh service to make the stale-session check explicit.
        second = _FakeProcess()
        service = self.make_service(second)
        await service.start(DEVICE_UDID, True)
        new_session = service._session_id
        self.assertNotEqual(old_session, new_session)
        service._handle_worker_line(
            old_session or "old",
            first,
            b'{"type":"status","state":"switching","reason":"stale"}\n',
        )
        service._handle_worker_line(
            new_session or "new",
            second,
            b'{"type":"status","state":"not_a_state","reason":"bad"}\n',
        )
        status = await service.status()
        self.assertNotEqual(status["state"], "switching")
        self.assertEqual(status["state"], "needs_attention")
        self.assertFalse(status["enabled"])
        await service.stop()

    async def test_start_stop_race_does_not_spawn_duplicate(self):
        process = _FakeProcess(stop_exits=False)
        service = self.make_service(process)
        await service.start(DEVICE_UDID, True)
        stopping = asyncio.create_task(service.stop())
        await asyncio.sleep(0)
        with self.assertRaises(PetalBusyError):
            await service.start(DEVICE_UDID, True)
        await stopping
        self.assertIsNone(service._process)

    async def test_stop_escalates_without_replaying_stop_command(self):
        process = _FakeProcess(stop_exits=False)
        service = self.make_service(process, stop_exits=False)
        await service.start(DEVICE_UDID, True)
        result = await service.stop()
        self.assertEqual(result["state"], "off")
        self.assertEqual(process.stdin.writes, [b'{"command":"stop"}\n'])
        self.assertEqual(process.terminate_calls, 1)
        self.assertEqual(process.kill_calls, 0)

    async def test_graceful_final_reason_is_preserved_after_stop(self):
        process = _FakeProcess(stop_exits=False)
        service = self.make_service(process, stop_exits=False)
        await service.start(DEVICE_UDID, True)

        async def exit_after_final():
            await asyncio.sleep(0)
            await process.stdout.put(
                b'{"type":"final","state":"off","reason":"stopped_action_unverified"}\n'
            )
            await asyncio.sleep(0)
            process.exit(0)

        asyncio.create_task(exit_after_final())
        status = await service.stop()
        self.assertEqual(status["state"], "off")
        self.assertEqual(status["reason"], "stopped_action_unverified")

    async def test_stderr_is_consumed_without_logging_private_text(self):
        process = _FakeProcess()
        service = self.make_service(process)
        await service.start(DEVICE_UDID, True)
        with self.assertLogs("locwarp.petal", level=logging.WARNING) as captured:
            await process.stderr.put(b"/private/screenshot/path and screen text\n")
            await asyncio.sleep(0)
        self.assertTrue(captured.records)
        self.assertNotIn("/private/screenshot/path", "\n".join(captured.output))
        await service.stop()

    async def test_startup_watchdog_stops_child_when_no_status_arrives(self):
        now = [0.0]
        process = _FakeProcess(stop_exits=False)
        service = self.make_service(
            process,
            stop_exits=False,
            monotonic=lambda: now[0],
            startup_timeout=0.01,
            watchdog_interval=0.001,
        )
        await service.start(DEVICE_UDID, True)
        now[0] = 1.0
        async with asyncio.timeout(1):
            while service.snapshot()['state'] != 'needs_attention':
                await asyncio.sleep(0.005)
        status = await service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["reason"], "worker_stalled")
        self.assertEqual(process.stdin.writes, [b'{"command":"stop"}\n'])

    async def test_active_watchdog_stops_child_after_telemetry_silence(self):
        now = [0.0]
        process = _FakeProcess(stop_exits=False)
        service = self.make_service(
            process,
            stop_exits=False,
            monotonic=lambda: now[0],
            telemetry_timeout=0.01,
            watchdog_interval=0.001,
        )
        await service.start(DEVICE_UDID, True)
        await process.stdout.put(b'{"type":"status","state":"watching","reason":"ok"}\n')
        async with asyncio.timeout(2):
            while service.snapshot()['state'] != 'watching':
                await asyncio.sleep(0.005)
        now[0] = 1.0
        # Wait for the lifecycle result, not a scheduling-dependent 60ms nap.
        async with asyncio.timeout(2):
            while service.snapshot()['state'] != 'needs_attention':
                await asyncio.sleep(0.005)
        status = await service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["reason"], "worker_stalled")

    async def test_oversized_stdout_fails_closed_and_stops_once(self):
        process = _FakeProcess(stop_exits=False)
        service = self.make_service(process, stop_exits=False)
        await service.start(DEVICE_UDID, True)
        await process.stdout.put(b"x" * (MAX_OUTPUT_LINE + 1) + b"\n")
        await asyncio.sleep(0.06)
        status = await service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["reason"], "worker_output_oversize")
        self.assertEqual(process.stdin.writes, [b'{"command":"stop"}\n'])

    async def test_spawn_is_bounded_and_does_not_leave_starting_state(self):
        async def hanging_spawn(command, **kwargs):
            del command, kwargs
            await asyncio.Event().wait()

        service = self.make_service(spawn_factory=hanging_spawn, spawn_timeout=0.01)
        with self.assertRaises(PetalStartError) as caught:
            await service.start(DEVICE_UDID, True)
        self.assertEqual(caught.exception.code, "worker_start_timeout")
        status = await service.status()
        self.assertEqual(status["state"], "needs_attention")
        self.assertEqual(status["reason"], "worker_start_timeout")


class PetalApiTests(unittest.TestCase):
    def setUp(self):
        self.service = SimpleNamespace(
            status=lambda: _status(),
            start=lambda udid, confirmed: _start(udid, confirmed),
            stop=lambda: _stop(),
        )
        app = FastAPI()
        app.include_router(petals.router)
        self.client = TestClient(app)
        self.patch = patch.object(petals, "_petal_service", self.service)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_start_requires_literal_confirmation_and_exact_udid(self):
        response = self.client.post("/api/petals/start", json={"udid": DEVICE_UDID, "confirmed": False})
        self.assertEqual(response.status_code, 422)
        response = self.client.post("/api/petals/start", json={"udid": "other", "confirmed": True})
        self.assertEqual(response.status_code, 400)

    def test_status_and_stop_have_no_client_command_fields(self):
        status = self.client.get("/api/petals/status")
        self.assertEqual(status.status_code, 200)
        self.assertNotIn("command", status.json())
        stopped = self.client.post("/api/petals/stop")
        self.assertEqual(stopped.status_code, 200)


def _status():
    return {
        "available": True,
        "unavailable_reason": None,
        "device_udid": DEVICE_UDID,
        "device_name": "My iPhone",
        "state": "off",
        "enabled": False,
        "reason": "off",
        "current_flower": None,
        "remaining": None,
        "inventory": {flower: None for flower in FLOWER_ORDER},
        "observed_at": None,
        "last_switch_at": None,
        "switch_count": 0,
        "events": [],
        "threshold": 5,
        "order": list(FLOWER_ORDER),
        "session_id": None,
    }


async def _start(udid, confirmed):
    if udid != DEVICE_UDID or confirmed is not True:
        raise PetalInputError(code="device_not_allowed")
    return _status()


async def _stop():
    return _status()


if __name__ == "__main__":
    unittest.main()
