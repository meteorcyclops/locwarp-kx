"""Regression: Wi-Fi RSD exists while usbmux is empty; never redirect to USB."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
from pymobiledevice3.service_connection import ServiceConnection
from petal_controller_transport import (
    BorrowedUserspaceRsdTunnel,
    ControllerFault,
    native_wda_client,
    ensure_controller_unowned,
)
import petal_device_control as control
from core.petal_service import _sanitize_diagnostics

TARGET_DEVICE = control.TARGET_DEVICE


class FakeConnection:
    def __init__(self):
        self.sent, self.closed = [], False

    async def __aenter__(self): return self
    async def __aexit__(self, *args): self.closed = True
    async def sendall(self, value): self.sent.append(value)
    async def recv_any(self, size):
        body = b'{"value":{"ready":true}}'
        return b'HTTP/1.1 200 OK\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body


@unittest.skipIf(os.name == "nt", "controller relay uses unix sockets; Windows relay is not built yet")
class ControllerTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_borrowed_wifi_relay_is_owner_only_and_writes_exact_port_header(self):
        received = []

        async def accept(reader, writer):
            received.append(await reader.readexactly(2))
            writer.write(b"ok")
            await writer.drain()
            writer.close()

        with tempfile.TemporaryDirectory() as folder:
            os.chmod(folder, 0o700)
            socket_path = str(Path(folder) / "relay.sock")
            server = await asyncio.start_unix_server(accept, socket_path)
            try:
                tunnel = BorrowedUserspaceRsdTunnel(
                    relay_socket=socket_path,
                    rsd_address="fd00::1",
                    rsd_port=12345,
                    udid=TARGET_DEVICE,
                )
                tunnel._validate_socket()
                reader, writer = await tunnel._open_connection("fd00::1", 12345)
                self.assertEqual(await reader.readexactly(2), b"ok")
                writer.close()
                await writer.wait_closed()
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual(received, [b"\x30\x39"])

    async def test_borrowed_wifi_relay_rejects_wrong_host_without_connecting(self):
        tunnel = BorrowedUserspaceRsdTunnel(
            relay_socket="/tmp/not-used/relay.sock",
            rsd_address="fd00::1",
            rsd_port=12345,
            udid=TARGET_DEVICE,
        )
        with self.assertRaisesRegex(RuntimeError, "borrowed_relay_unavailable"):
            await tunnel._open_connection("fd00::2", 8100)

    async def test_wifi_only_uses_matched_rsd_never_usbmux(self):
        dialer = object()
        rsd = RemoteServiceDiscoveryService(("::1", 1234), open_connection=dialer)
        rsd.udid = TARGET_DEVICE  # set by the real RSD handshake
        connection = FakeConnection()
        dial = AsyncMock(return_value=connection)
        with patch.object(ServiceConnection, "create_using_tcp", new=dial), \
             patch.object(ServiceConnection, "create_using_usbmux", side_effect=AssertionError("USB forbidden")):
            client = native_wda_client(rsd, TARGET_DEVICE)
            result = await client._request_json("GET", "/status", None)
        self.assertTrue(result["value"]["ready"])
        dial.assert_awaited_once_with("::1", 8100, open_connection=dialer,
                                      create_connection_timeout=5)
        self.assertTrue(connection.closed)
        self.assertTrue(connection.sent[0].startswith(b"GET /status HTTP/1.1"))

    async def test_identity_and_port_are_checked_before_any_dial(self):
        rsd = SimpleNamespace(udid="other-device", create_service_connection=AsyncMock())
        with self.assertRaisesRegex(RuntimeError, "identity_mismatch"):
            native_wda_client(rsd, TARGET_DEVICE)
        rsd.udid = TARGET_DEVICE
        client = native_wda_client(rsd, TARGET_DEVICE)
        with self.assertRaisesRegex(RuntimeError, "identity_mismatch"):
            await client.service_provider.create_service_connection(12345)
        rsd.udid = "replaced"
        with self.assertRaisesRegex(RuntimeError, "identity_mismatch"):
            await client._request_json("GET", "/status", None)
        rsd.create_service_connection.assert_not_called()

    async def test_post_failure_is_not_replayed_or_retargeted(self):
        dialer = object()
        rsd = RemoteServiceDiscoveryService(("::1", 1234), open_connection=dialer)
        rsd.udid = TARGET_DEVICE
        client = native_wda_client(rsd, TARGET_DEVICE)
        dial = AsyncMock(side_effect=ConnectionResetError())
        with patch.object(ServiceConnection, "create_using_tcp", new=dial):
            with self.assertRaises(ConnectionResetError):
                await client._request_json("POST", "/session/owned/wda/tap", {"x":1,"y":2})
        dial.assert_awaited_once_with("::1", 8100, open_connection=dialer,
                                      create_connection_timeout=5)

    async def test_wda_dial_timeout_uses_explicit_five_second_budget(self):
        dialer = object()
        rsd = RemoteServiceDiscoveryService(("::1", 1234), open_connection=dialer)
        rsd.udid = TARGET_DEVICE
        client = native_wda_client(rsd, TARGET_DEVICE)
        dial = AsyncMock(side_effect=TimeoutError("dial_timeout"))
        with patch.object(ServiceConnection, "create_using_tcp", new=dial):
            with self.assertRaises(TimeoutError):
                await client._request_json("GET", "/status", None)
        dial.assert_awaited_once_with("::1", 8100, open_connection=dialer,
                                      create_connection_timeout=5)

    async def test_occupied_or_unknown_controller_cannot_be_replaced(self):
        for outcome in ({"sessionId":"foreign", "value":{"ready":True}},
                        {"value":{"ready":True}}, TimeoutError(), ValueError()):
            client = SimpleNamespace(_request_json=AsyncMock())
            if isinstance(outcome, Exception):
                client._request_json.side_effect = outcome
            else:
                client._request_json.return_value = outcome
            with self.assertRaises(Exception): await ensure_controller_unowned(client)
            client._request_json.assert_awaited_once_with("GET", "/status", None)
        client = SimpleNamespace(_request_json=AsyncMock(side_effect=ConnectionRefusedError()))
        await ensure_controller_unowned(client)

    async def test_occupied_controller_does_not_launch_or_cancel_foreign_runner(self):
        tunnel = SimpleNamespace(aopen=AsyncMock(return_value=SimpleNamespace(udid=TARGET_DEVICE)), aclose=AsyncMock())
        client = SimpleNamespace(_request_json=AsyncMock(return_value={"sessionId":"foreign"}))
        with patch.object(control, "NativeRemotedTunnel", return_value=tunnel), \
             patch.object(control, "native_wda_client", return_value=client), \
             patch.object(control, "XCUITestService") as runner, patch.object(control, "TestConfig") as config:
            with self.assertRaisesRegex(ControllerFault, "existing_session_do_not_replace"):
                async with control.connect(TARGET_DEVICE, Path("unused")): self.fail("unowned session")
            runner.assert_not_called()
            config.create_for.assert_not_called()
        tunnel.aclose.assert_awaited_once()

    def test_fault_diagnostics_are_closed_and_preserve_stage(self):
        fault = ControllerFault("wda_ready", ConnectionRefusedError("secret endpoint/token"), 2.7)
        self.assertEqual(str(fault), "controller_wda_ready_failed")
        self.assertEqual(fault.diagnostics["controller_error"], "connection_refused")
        self.assertNotIn("secret", json.dumps(fault.diagnostics))
        self.assertEqual(_sanitize_diagnostics(fault.diagnostics), fault.diagnostics)
        self.assertEqual(_sanitize_diagnostics({"controller_stage":"/private/path", "controller_error":{},
                                               "controller_transport":"token=secret", "controller_elapsed_seconds":-1}), {})
        unknown = ControllerFault("runner_config", ValueError("very secret"), 1)
        self.assertEqual(unknown.diagnostics["controller_error"], "unknown")

    async def test_tunnel_failure_reports_stage_and_closes_only_owned_handle(self):
        tunnel = SimpleNamespace(aopen=AsyncMock(side_effect=TimeoutError("secret")), aclose=AsyncMock())
        progress = []
        with patch.object(control, "NativeRemotedTunnel", return_value=tunnel):
            with self.assertRaises(ControllerFault) as captured:
                async with control.connect(TARGET_DEVICE, Path("unused"), report=progress.append):
                    self.fail("must not reach screenshots")
        self.assertEqual(str(captured.exception), "controller_native_tunnel_failed")
        self.assertEqual(captured.exception.diagnostics["controller_error"], "timeout")
        self.assertEqual(progress[0]["controller_stage"], "native_tunnel")
        tunnel.aclose.assert_awaited_once()

    async def test_stop_cancels_startup_and_closes_without_runner_or_touch(self):
        waiting = asyncio.Event()
        async def open_forever():
            waiting.set()
            await asyncio.Event().wait()
        tunnel = SimpleNamespace(aopen=open_forever, aclose=AsyncMock())
        async def run():
            async with control.connect(TARGET_DEVICE, Path("unused")):
                self.fail("must not connect")
        with patch.object(control, "NativeRemotedTunnel", return_value=tunnel), patch.object(control, "XCUITestService") as runner:
            task = asyncio.create_task(run())
            await waiting.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
            runner.assert_not_called()
        tunnel.aclose.assert_awaited_once()

    async def test_cancellation_during_delete_still_closes_owned_tunnel(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def delete(*args):
            entered.set()
            await release.wait()
        with patch.object(control, "request", side_effect=delete), \
             patch.object(control, "_cleanup", new_callable=AsyncMock, return_value={"runner":"cancelled","tunnel":"closed"}) as cleanup:
            task = asyncio.create_task(control._finish_owned_controller(object(), "owned", object(), object()))
            await entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            release.set()
            failed, cancelled = await asyncio.wait_for(task, 1)
        self.assertFalse(failed)
        self.assertTrue(cancelled)
        cleanup.assert_awaited_once()

    async def test_cleanup_failure_does_not_erase_original_startup_fault(self):
        tunnel = SimpleNamespace(aopen=AsyncMock(side_effect=TimeoutError()), aclose=AsyncMock(side_effect=RuntimeError()))
        with patch.object(control, "NativeRemotedTunnel", return_value=tunnel):
            with self.assertRaises(ControllerFault) as captured:
                async with control.connect(TARGET_DEVICE, Path("unused")): self.fail("startup failed")
        self.assertEqual(str(captured.exception), "controller_native_tunnel_failed")
        self.assertEqual(captured.exception.diagnostics["controller_error"], "timeout")
        self.assertEqual(captured.exception.petal_cleanup_error, "cleanup_unverified")

    async def test_simultaneous_stop_cannot_turn_startup_fault_into_off(self):
        from contextlib import asynccontextmanager
        import petal_watch_worker as worker
        @asynccontextmanager
        async def failed(*args, **kwargs):
            raise ControllerFault("wda_ready", ConnectionRefusedError(), 1)
            yield
        async def stopped(stop, controls=None): stop.set()
        emitted = []
        loop = asyncio.get_running_loop()
        with patch.object(control, "connect", failed), patch.object(worker, "commands", stopped), \
             patch.object(worker, "emit", emitted.append), patch.object(loop, "add_signal_handler"):
            await worker.run(SimpleNamespace(ocr=Path("unused")))
        self.assertEqual(emitted[-1]["state"], "needs_attention")
        self.assertEqual(emitted[-1]["reason"], "controller_wda_ready_failed")
        self.assertNotIn("off", [x.get("state") for x in emitted])

    async def test_timeout_preserves_last_safe_transport_error(self):
        from petal_wda_runner import _wait_for_ready
        client = SimpleNamespace(_request_json=AsyncMock(side_effect=ConnectionRefusedError("secret")))
        runner = SimpleNamespace(done=lambda:False)
        clock = asyncio.get_running_loop().time
        with self.assertRaises(Exception) as captured:
            await _wait_for_ready(client, runner, deadline=clock()+.01, clock=clock)
        fault = ControllerFault("wda_ready", captured.exception, .01)
        self.assertEqual(fault.diagnostics["controller_error"], "timeout")
        self.assertEqual(fault.diagnostics["controller_last_error"], "connection_refused")
        self.assertEqual(_sanitize_diagnostics(fault.diagnostics), fault.diagnostics)


if __name__ == "__main__": unittest.main()
