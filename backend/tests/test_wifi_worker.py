import asyncio
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from core.wifi_worker import (
    WifiTunnelWorker,
    WifiWorkerLocationService,
    WifiWorkerRequestError,
    WifiWorkerRunner,
    _WorkerLocation,
    _WorkerLocationTimeout,
    _enter_dvt_provider,
    ENABLE_LOCAL_DVT_RECOVERY,
    worker_main,
)
from core.device_manager import DeviceManager
from core.device_automation import AutomationBusyError, automation_registry
from services.location_service import DeviceLostError


class _FakeClient:
    def __init__(self):
        self.closed = asyncio.Event()

    async def wait_closed(self):
        await self.closed.wait()


class _FakeTunnel:
    def __init__(self):
        self.client = _FakeClient()


class WifiWorkerProtocolTests(unittest.IsolatedAsyncioTestCase):
    def test_private_controller_relay_never_enters_worker_status(self):
        worker = WifiTunnelWorker("phone", "192.0.2.1", 12345)
        worker._info = {
            "udid": "phone",
            "rsd_address": "fd00::1",
            "rsd_port": 12345,
            "controller_relay_socket": "/private/tmp/pmd3-owned/relay.sock",
        }
        status = worker.status()
        self.assertNotIn("controller_relay_socket", status)
        self.assertEqual(status["rsd_port"], 12345)

    def test_local_dvt_recovery_is_explicitly_opt_in(self):
        self.assertFalse(ENABLE_LOCAL_DVT_RECOVERY)

    async def test_dvt_provider_entry_cleans_up_when_cancelled(self):
        class Provider:
            def __init__(self):
                self.closed = 0

            async def __aenter__(self):
                raise asyncio.CancelledError()

            async def __aexit__(self, *_args):
                self.closed += 1

        provider = Provider()
        with self.assertRaises(asyncio.CancelledError):
            await _enter_dvt_provider(provider)
        self.assertEqual(provider.closed, 1)

    def test_worker_self_test_is_hardware_free_json(self):
        class Stdout:
            def __init__(self):
                self.buffer = io.BytesIO()

        stdout = Stdout()
        with patch("core.wifi_worker.sys.stdout", stdout), \
                patch("core.wifi_worker._tls_psk_supported", return_value=True):
            code = worker_main(["--wifi-worker", "--self-test"])
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(stdout.buffer.getvalue()),
            {"ok": True, "mode": "wifi-worker", "protocol": 1, "tls_psk": True},
        )

    def test_worker_self_test_fails_without_tls_psk(self):
        class Stdout:
            def __init__(self):
                self.buffer = io.BytesIO()

        stdout = Stdout()
        with patch("core.wifi_worker.sys.stdout", stdout), \
                patch("core.wifi_worker._tls_psk_supported", return_value=False):
            code = worker_main(["--wifi-worker", "--self-test"])
        self.assertEqual(code, 1)
        self.assertEqual(
            json.loads(stdout.buffer.getvalue()),
            {"ok": False, "mode": "wifi-worker", "protocol": 1, "tls_psk": False},
        )

    def test_worker_command_does_not_put_device_identity_in_argv(self):
        command, cwd = WifiWorkerRunner._command("UDID-SECRET", "192.0.2.41", 54321)
        self.assertNotIn("UDID-SECRET", command)
        self.assertNotIn("192.0.2.41", command)
        self.assertNotIn("54321", command)
        self.assertIn("--wifi-worker", command)
        self.assertTrue(cwd is None or Path(cwd).name == "backend")

    async def test_parent_watchdog_requests_shutdown_after_reparent(self):
        worker = WifiTunnelWorker("phone", "192.0.2.41", 54321)
        worker._parent_pid = 12345
        with patch("core.wifi_worker.os.getppid", return_value=1), patch(
            "core.wifi_worker.asyncio.sleep", new=AsyncMock(return_value=None)
        ), patch("core.wifi_worker.os._exit", side_effect=SystemExit(0)):
            with self.assertRaises(SystemExit):
                await worker._watch_parent()
        self.assertTrue(worker.stop_event.is_set())

    async def test_closed_socket_task_survives_health_command(self):
        worker = WifiTunnelWorker("phone", "192.0.2.41", 54321)
        tunnel = _FakeTunnel()
        worker._connect = AsyncMock(return_value=(tunnel, object()))
        sent = []

        async def send(payload):
            sent.append(payload)

        worker.protocol.send = send

        async def feed(queue):
            await queue.put({"id": 1, "op": "health"})
            await queue.put({"id": 2, "op": "shutdown"})

        worker._read_stdin = feed
        result = await worker.run()

        self.assertEqual(result, 0)
        self.assertEqual([item.get("id") for item in sent if "id" in item], [1, 2])
        self.assertEqual([item.get("ok") for item in sent if "id" in item], [True, True])
        self.assertTrue(worker._connect.await_count == 1)

    async def test_timeout_rebuilds_only_fresh_dvt_channel_and_never_replays_coordinate(self):
        class Provider:
            def __init__(self, name):
                self.name = name
                self.closed = 0

            async def __aexit__(self, *_args):
                self.closed += 1

        class HangingSimulation:
            def __init__(self, _provider):
                self.set_calls = []
                self.cancelled = False

            async def connect(self):
                return None

            async def set(self, lat, lng):
                self.set_calls.append((lat, lng))
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.cancelled = True
                    raise

        class WorkingSimulation:
            def __init__(self, _provider):
                self.set_calls = []
                self.connect_calls = 0

            async def connect(self):
                self.connect_calls += 1

            async def set(self, lat, lng):
                self.set_calls.append((lat, lng))

        old_provider = Provider("old")
        fresh_provider = Provider("fresh")
        hanging = HangingSimulation(None)
        working = WorkingSimulation(None)
        factory_calls = []

        async def fresh_dvt():
            factory_calls.append(True)
            return fresh_provider

        location = _WorkerLocation(old_provider, dvt_factory=fresh_dvt)
        location.SET_TIMEOUT = 0.01
        location.CANCEL_GRACE = 0.01
        with patch(
            "pymobiledevice3.services.dvt.instruments.location_simulation.LocationSimulation",
            side_effect=[hanging, working],
        ):
            with self.assertRaises(_WorkerLocationTimeout) as caught:
                await location.set(25.033, 121.565)

            timeout = caught.exception
            self.assertTrue(timeout.recoverable)
            self.assertEqual(timeout.recovery_stage, "dvt_rebuilt")
            self.assertEqual(timeout.telemetry()["worker_write_outcome"], "unknown")
            self.assertNotIn("25.033", json.dumps(timeout.telemetry()))
            self.assertEqual(hanging.set_calls, [(25.033, 121.565)])
            self.assertTrue(hanging.cancelled)
            self.assertEqual(old_provider.closed, 1)
            self.assertEqual(factory_calls, [True])
            # The recovery probe only opens a new channel. It must not replay
            # the timed-out coordinate.
            self.assertEqual(working.set_calls, [])

            await location.set(25.034, 121.566)
            self.assertEqual(working.set_calls, [(25.034, 121.566)])
            self.assertEqual(working.connect_calls, 1)

    async def test_timeout_with_incomplete_cancellation_forces_teardown(self):
        class Provider:
            def __init__(self):
                self.closed = 0

            async def __aexit__(self, *_args):
                self.closed += 1

        class StubbornSimulation:
            def __init__(self, _provider):
                self.release = asyncio.Event()
                self.cancel_seen = asyncio.Event()

            async def connect(self):
                return None

            async def set(self, _lat, _lng):
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    self.cancel_seen.set()
                    # Simulate a third-party awaitable that ignores one
                    # cancellation request. Releasing it makes test cleanup
                    # deterministic after the worker chooses teardown.
                    await self.release.wait()

        provider = Provider()
        sim = StubbornSimulation(None)
        factory = AsyncMock()
        location = _WorkerLocation(provider, dvt_factory=factory)
        location.SET_TIMEOUT = 0.01
        location.CANCEL_GRACE = 0.001
        with patch(
            "pymobiledevice3.services.dvt.instruments.location_simulation.LocationSimulation",
            return_value=sim,
        ):
            with self.assertRaises(_WorkerLocationTimeout) as caught:
                await location.set(25.0, 121.0)
            timeout = caught.exception
            self.assertFalse(timeout.recoverable)
            self.assertFalse(timeout.cancellation_complete)
            self.assertEqual(timeout.error_cause, "dvt_timeout_cancellation_incomplete")
            self.assertEqual(timeout.recovery_stage, "dvt_write_cancel_incomplete")
            factory.assert_not_awaited()
            self.assertEqual(provider.closed, 0)
            sim.release.set()
            await asyncio.sleep(0)

    async def test_worker_timeout_reply_keeps_fresh_channel_alive_without_replay(self):
        worker = WifiTunnelWorker("phone", "192.0.2.41", 54321)
        worker._state = "ready"
        timeout = _WorkerLocationTimeout(
            elapsed_ms=4010.0,
            stage="dvt_write",
            error_cause="dvt_timeout",
            cancellation_complete=True,
            recoverable=True,
            recovery_stage="dvt_rebuilt",
        )

        class Location:
            async def set(self, _lat, _lng):
                raise timeout

        worker._location = Location()
        sent = []

        async def send(payload):
            sent.append(payload)

        worker.protocol.send = send
        should_continue = await worker._handle_command(
            {"id": 7, "op": "set", "lat": 25.0, "lng": 121.0}
        )
        self.assertTrue(should_continue)
        self.assertFalse(worker.stop_event.is_set())
        response = next(item for item in sent if item.get("id") == 7)
        self.assertFalse(response["ok"])
        self.assertEqual(response["worker_recovery_stage"], "dvt_rebuilt")
        self.assertEqual(response["worker_write_outcome"], "unknown")
        self.assertEqual(response["worker_telemetry"]["stage"], "dvt_write")
        self.assertEqual(
            response["worker_telemetry"]["write_outcome"],
            response["worker_write_outcome"],
        )
        event = next(item for item in sent if item.get("event") == "health")
        self.assertEqual(event["state"], "recovering")
        self.assertEqual(event["phase"], "dvt_rebuilt")

    async def test_worker_next_request_is_the_only_fresh_write_after_timeout(self):
        worker = WifiTunnelWorker("phone", "192.0.2.41", 54321)
        worker._state = "ready"
        timeout = _WorkerLocationTimeout(
            elapsed_ms=4010.0,
            stage="dvt_write",
            error_cause="dvt_timeout",
            cancellation_complete=True,
            recoverable=True,
            recovery_stage="dvt_rebuilt",
        )

        class Location:
            def __init__(self):
                self.calls = []

            async def set(self, lat, lng):
                self.calls.append((lat, lng))
                if len(self.calls) == 1:
                    raise timeout
                return {
                    "active": True,
                    "last_position": {"lat": lat, "lng": lng},
                }

        location = Location()
        worker._location = location
        sent = []
        worker.protocol.send = AsyncMock(side_effect=lambda payload: sent.append(payload))

        self.assertTrue(
            await worker._handle_command(
                {"id": 10, "op": "set", "lat": 25.0, "lng": 121.0}
            )
        )
        self.assertTrue(
            await worker._handle_command(
                {"id": 11, "op": "set", "lat": 25.001, "lng": 121.001}
            )
        )
        self.assertEqual(location.calls, [(25.0, 121.0), (25.001, 121.001)])
        responses = {item["id"]: item for item in sent if "id" in item}
        self.assertFalse(responses[10]["ok"])
        self.assertTrue(responses[11]["ok"])
        health_events = [item for item in sent if item.get("event") == "health"]
        self.assertEqual([item["state"] for item in health_events], ["recovering", "healthy"])

    async def test_worker_unrecoverable_timeout_stops_with_tunnel_lost_event(self):
        worker = WifiTunnelWorker("phone", "192.0.2.41", 54321)
        worker._state = "ready"
        worker._location = type(
            "Location",
            (),
            {"set": AsyncMock(side_effect=_WorkerLocationTimeout(
                elapsed_ms=4200.0,
                stage="dvt_write_cancel_incomplete",
                error_cause="dvt_timeout_cancellation_incomplete",
                cancellation_complete=False,
                recoverable=False,
                recovery_stage="dvt_write_cancel_incomplete",
                recovery_error_cause="cancellation_incomplete",
            ))},
        )()
        sent = []
        worker.protocol.send = AsyncMock(side_effect=lambda payload: sent.append(payload))
        should_continue = await worker._handle_command(
            {"id": 8, "op": "set", "lat": 25.0, "lng": 121.0}
        )
        self.assertFalse(should_continue)
        self.assertTrue(worker.stop_event.is_set())
        self.assertTrue(worker._hard_teardown_required)
        event = next(item for item in sent if item.get("event") == "tunnel_lost")
        self.assertEqual(event["phase"], "dvt_write_cancel_incomplete")
        self.assertEqual(event["worker_error_cause"], "dvt_timeout_cancellation_incomplete")


class WifiWorkerLocationProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_proxy_forwards_location_and_health(self):
        class Runner:
            async def request(self, op, payload, *, timeout=None):
                self.last = (op, payload)
                return {"ok": True, "last_position": payload} if op == "set" else {"ok": True}

        runner = Runner()
        proxy = WifiWorkerLocationService(runner)
        callback = AsyncMock()
        proxy.set_health_callback(callback)

        await proxy.set(25.033, 121.565)
        await proxy.clear(strict=False)

        self.assertEqual(runner.last[0], "clear")
        callback.assert_any_await("healthy", {"recovered": False})
        self.assertFalse(proxy._active)

    async def test_proxy_classifies_dead_worker_for_recovery(self):
        class Runner:
            async def request(self, op, payload, *, timeout=None):
                raise RuntimeError("worker process is not running")

        proxy = WifiWorkerLocationService(Runner())
        with self.assertRaises(DeviceLostError) as caught:
            await proxy.set(25.033, 121.565)
        self.assertEqual(caught.exception.reason, DeviceLostError.REASON_TUNNEL_DEAD)

    async def test_proxy_preserves_recoverable_dvt_timeout_without_replaying(self):
        class Runner:
            async def request(self, op, payload, *, timeout=None):
                raise WifiWorkerRequestError(
                    "DVT location write timed out; delivery outcome is unknown",
                    operation=op,
                    telemetry={
                        "worker_operation": "set",
                        "worker_elapsed_ms": 4012.3,
                        "worker_error_cause": "dvt_timeout",
                        "worker_stage": "dvt_write",
                        "worker_recovery_stage": "dvt_rebuilt",
                        "worker_recovery_ready": True,
                        "worker_write_outcome": "unknown",
                    },
                )

        proxy = WifiWorkerLocationService(Runner())
        callback = AsyncMock()
        proxy.set_health_callback(callback)
        with self.assertRaises(DeviceLostError) as caught:
            await proxy.set(25.0, 121.0)
        self.assertEqual(caught.exception.reason, DeviceLostError.REASON_LOCKDOWN_DEAD)
        self.assertTrue(caught.exception.worker_recovery_ready)
        self.assertEqual(caught.exception.worker_telemetry["worker_write_outcome"], "unknown")
        callback.assert_awaited_once()
        details = callback.await_args.args[1]
        self.assertEqual(details["recovery_stage"], "dvt_rebuilt")
        self.assertNotIn("lat", details)
        self.assertNotIn("lng", details)

    def test_runner_caches_actionable_worker_telemetry(self):
        runner = WifiWorkerRunner()
        runner._observe_worker_message(
            {
                "worker_operation": "set",
                "worker_elapsed_ms": 4001.2,
                "worker_error_cause": "dvt_timeout",
                "worker_stage": "dvt_write",
                "worker_recovery_stage": "dvt_rebuilt",
                "worker_recovery_ready": True,
            }
        )
        self.assertEqual(runner.last_worker_operation, "set")
        self.assertEqual(runner.last_worker_elapsed_ms, 4001.2)
        self.assertEqual(runner.last_worker_error_cause, "dvt_timeout")
        self.assertEqual(runner.last_worker_stage, "dvt_write")
        self.assertEqual(runner.last_worker_recovery_stage, "dvt_rebuilt")
        self.assertTrue(runner.last_worker_recovery_ready)

    async def test_device_manager_adopts_proxy_without_touching_private_rsd(self):
        class Worker:
            udid = "phone-a"
            rsd = None
            info = {"udid": "phone-a", "name": "A", "ios_version": "18.0"}
            location_service = object()
            stop = AsyncMock()

        manager = DeviceManager()
        worker = Worker()
        info = await manager.connect_wifi_tunnel("fd00::1", 12345, worker=worker)
        self.assertEqual(info.udid, "phone-a")
        self.assertIs(manager._connections["phone-a"].location_service, worker.location_service)
        self.assertTrue(manager._connections["phone-a"].external_location_service)
        await manager.disconnect("phone-a", clear_location=False)
        worker.stop.assert_awaited_once()

    async def test_device_manager_worker_adoption_is_case_insensitive_and_idempotent(self):
        class Worker:
            udid = "PHONE-A"
            rsd = None
            info = {"udid": "PHONE-A", "name": "A", "ios_version": "18.0"}
            location_service = object()
            stop = AsyncMock()

        manager = DeviceManager()
        worker = Worker()
        first = await manager.connect_wifi_tunnel("fd00::1", 12345, worker=worker)
        second = await manager.connect_wifi_tunnel("fd00::1", 12345, worker=worker)

        self.assertEqual(first.udid, "PHONE-A")
        self.assertEqual(second.udid, "PHONE-A")
        self.assertEqual(list(manager._connections), ["PHONE-A"])
        worker.stop.assert_not_awaited()

    async def test_usb_to_wifi_handoff_cannot_replace_active_mushroom_connection(self):
        class Worker:
            udid = "PHONE-SCAN-HANDOFF"
            rsd = None
            info = {
                "udid": "PHONE-SCAN-HANDOFF",
                "name": "Scanning phone",
                "ios_version": "27.0",
            }
            location_service = object()
            stop = AsyncMock()

        manager = DeviceManager()
        existing_usb = type("Connection", (), {
            "udid": "phone-scan-handoff",
            "worker": None,
            "connection_type": "USB",
        })()
        manager._connections["phone-scan-handoff"] = existing_usb
        token = automation_registry.acquire("PHONE-SCAN-HANDOFF")
        try:
            with self.assertRaisesRegex(AutomationBusyError, "device_automation_busy"):
                await manager.connect_wifi_tunnel(
                    "fd00::scan",
                    58962,
                    worker=Worker(),
                )

            self.assertEqual(list(manager._connections), ["phone-scan-handoff"])
            self.assertIs(manager._connections["phone-scan-handoff"], existing_usb)
            self.assertEqual(manager.get_connection_type("PHONE-SCAN-HANDOFF"), "USB")
        finally:
            automation_registry.release("PHONE-SCAN-HANDOFF", token)

    async def test_usb_to_wifi_handoff_never_replaces_usb_without_lease(self):
        class Worker:
            udid = "PHONE-USB-PREFERRED"
            rsd = None
            info = {
                "udid": "PHONE-USB-PREFERRED",
                "name": "USB phone",
                "ios_version": "27.0",
            }
            location_service = object()
            stop = AsyncMock()

        manager = DeviceManager()
        existing_usb = type("Connection", (), {
            "udid": "phone-usb-preferred",
            "worker": None,
            "connection_type": "USB",
        })()
        manager._connections["phone-usb-preferred"] = existing_usb

        with self.assertRaisesRegex(AutomationBusyError, "usb_preferred"):
            await manager.connect_wifi_tunnel(
                "fd00::usb-preferred",
                58962,
                worker=Worker(),
            )

        self.assertEqual(list(manager._connections), ["phone-usb-preferred"])
        self.assertIs(manager._connections["phone-usb-preferred"], existing_usb)
        self.assertEqual(manager.get_connection_type("PHONE-USB-PREFERRED"), "USB")

    async def test_concurrent_worker_adoption_never_stops_shared_worker(self):
        class Worker:
            udid = "PHONE-A"
            rsd = None
            info = {"udid": "PHONE-A", "name": "A", "ios_version": "18.0"}
            location_service = object()
            stop = AsyncMock()

        manager = DeviceManager()
        worker = Worker()
        results = await asyncio.gather(
            manager.connect_wifi_tunnel("fd00::1", 12345, worker=worker),
            manager.connect_wifi_tunnel("fd00::2", 12346, worker=worker),
        )

        self.assertEqual([item.udid for item in results], ["PHONE-A", "PHONE-A"])
        self.assertEqual(list(manager._connections), ["PHONE-A"])
        self.assertIs(manager._connections["PHONE-A"].worker, worker)
        worker.stop.assert_not_awaited()

    async def test_concurrent_stop_waiter_has_a_bound(self):
        runner = WifiWorkerRunner()
        runner._stopping = True
        runner.STOP_TIMEOUT = 0.01
        runner.task = asyncio.create_task(asyncio.sleep(60))

        await asyncio.wait_for(runner.stop(), timeout=0.2)

        self.assertFalse(runner.task.done())
        runner.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await runner.task

    async def test_parent_controller_round_trips_against_a_worker_process(self):
        # This tiny protocol peer stands in for the frozen worker. It verifies
        # that start/health/stop are carried over stdin/stdout, independently
        # of pymobiledevice3 hardware availability.
        script = (
            "import sys,json\n"
            "for line in sys.stdin:\n"
            " c=json.loads(line)\n"
            " if c.get('op')=='start':\n"
            "  print(json.dumps({'event':'ready','udid':'phone','name':'A','ios_version':'18.0','rsd_address':'fd00::1','rsd_port':12345,'controller_relay_socket':'/private/tmp/pmd3-owned/relay.sock'}), flush=True)\n"
            " elif c.get('op')=='health':\n"
            "  print(json.dumps({'id':c.get('id'),'ok':True,'state':'ready'}), flush=True)\n"
            " elif c.get('op')=='shutdown':\n"
            "  print(json.dumps({'id':c.get('id'),'ok':True}), flush=True)\n"
            "  break\n"
        )
        runner = WifiWorkerRunner()
        with patch.object(
            WifiWorkerRunner,
            "_command",
            staticmethod(lambda *_args: ([sys.executable, "-u", "-c", script], None)),
        ):
            info = await runner.start("phone", "192.0.2.41", 54321, timeout=3)
            self.assertEqual(info["udid"], "phone")
            self.assertNotIn("controller_relay_socket", info)
            self.assertEqual(runner.controller_relay["relay_socket"], "/private/tmp/pmd3-owned/relay.sock")
            health = await runner.request("health", {})
            self.assertEqual(health["state"], "ready")
            await runner.stop()
        self.assertFalse(runner.is_running())


if __name__ == "__main__":
    unittest.main()
