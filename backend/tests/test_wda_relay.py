"""Protocol tests for the private userspace WDA relay.

These tests deliberately use a real AF_UNIX listener, the real
``ServiceConnection`` adapter, and pymobiledevice3's WDA HTTP parser.  The
device side is represented only by a small async socket double; no iPhone,
WDA runner, or app is started.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import errno
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
import socket


REPO_ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from pymobiledevice3.exceptions import WdaError
from pymobiledevice3.service_connection import ServiceConnection

from core.wda_relay import WdaRelay
from petal_controller_transport import (
    BorrowedUserspaceRsdTunnel,
    ensure_controller_unowned,
    native_wda_client,
)


UDID = "00008000-0000000000000001"
ADDRESS = "fd00::1"


class FakePytcpSocket:
    """Minimal async surface exposed by pmd-pytcp's TCP socket."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.sent: list[bytes] = []
        self._incoming: asyncio.Queue[bytes] = asyncio.Queue()
        self.closed = False
        self.sent_event = asyncio.Event()

    async def send(self, payload: bytes) -> None:
        self.sent.append(payload)
        self.sent_event.set()
        if self.mode == "valid":
            body = b'{"value":{"ready":true}}'
            await self._incoming.put(
                b"HTTP/1.1 200 OK\r\nContent-Length: "
                + str(len(body)).encode("ascii")
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
            await self._incoming.put(b"")
        elif self.mode == "empty":
            # An accepted TCP connection which closes before emitting HTTP is
            # not evidence that the port was refused.
            await self._incoming.put(b"")

    async def recv(self, _size: int) -> bytes:
        return await self._incoming.get()

    def close(self) -> None:
        self.closed = True


class FakeTunnel:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.calls: list[tuple[str, int]] = []
        self.sockets: list[FakePytcpSocket] = []

    async def connect_tcp(self, address: str, port: int) -> FakePytcpSocket:
        self.calls.append((address, port))
        if self.mode == 'slow_valid':
            await asyncio.sleep(1.2)
        if self.mode == "refused":
            raise ConnectionRefusedError(errno.ECONNREFUSED, "device port refused")
        if self.mode == "timeout":
            raise TimeoutError("device connect timed out")
        if self.mode == "error":
            raise OSError(errno.EIO, "device transport failed")
        sock = FakePytcpSocket('valid' if self.mode == 'slow_valid' else self.mode)
        self.sockets.append(sock)
        return sock


class BlockingTunnel(FakeTunnel):
    def __init__(self) -> None:
        super().__init__("blocking")
        self.started = asyncio.Event()
        self.cancelled = False

    async def connect_tcp(self, address: str, port: int) -> FakePytcpSocket:
        self.calls.append((address, port))
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("blocking connect unexpectedly returned")


async def _legacy_listener(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Keep the general relay socket valid; this test never sends WDA through it."""

    try:
        await reader.read(2)
    finally:
        writer.close()
        await writer.wait_closed()


@asynccontextmanager
async def relay_harness(mode: str):
    with tempfile.TemporaryDirectory(prefix="locwarp-wda-relay-test-") as folder:
        directory = Path(folder)
        os.chmod(directory, 0o700)
        legacy_path = directory / "relay.sock"
        wda_path = directory / "wda.sock"
        legacy_server = await asyncio.start_unix_server(_legacy_listener, str(legacy_path))
        tunnel = FakeTunnel(mode)
        relay = WdaRelay(tunnel, ADDRESS, wda_path)
        try:
            async with relay:
                borrowed = BorrowedUserspaceRsdTunnel(
                    relay_socket=legacy_path,
                    rsd_address=ADDRESS,
                    rsd_port=12345,
                    udid=UDID,
                )
                rsd = SimpleNamespace(udid=UDID,
                    service=SimpleNamespace(address=(ADDRESS,12345)),
                    open_connection=borrowed._open_connection)
                yield tunnel, relay, borrowed, native_wda_client(rsd, UDID)
        finally:
            legacy_server.close()
            await legacy_server.wait_closed()


@unittest.skipIf(os.name == "nt", "WDA relay uses unix sockets; Windows relay is not built yet")
class WdaRelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_parser_accepts_one_second_plus_dial_without_replay(self):
        async with relay_harness('slow_valid') as (tunnel, relay, _borrowed, client):
            response=await asyncio.wait_for(client._request_json('GET','/status',None),4)
            self.assertTrue(response['value']['ready'])
            self.assertEqual(tunnel.calls,[(ADDRESS,8100)])
        self.assertFalse(relay.path.exists())

    async def test_actual_af_unix_relay_preserves_http_for_wda_parser(self):
        async with relay_harness("valid") as (tunnel, relay, _borrowed, client):
            self.assertTrue(relay.path.exists())
            result = await client._request_json("GET", "/status", None)

            self.assertEqual(result, {"value": {"ready": True}})
            self.assertEqual(tunnel.calls, [(ADDRESS, 8100)])
            self.assertTrue(tunnel.sockets[0].sent[0].startswith(b"GET /status HTTP/1.1"))
        self.assertFalse(relay.path.exists())
        self.assertTrue(tunnel.sockets[0].closed)
        self.assertEqual(relay.tasks, set())

    async def test_refused_device_port_reaches_controller_guard_as_refused(self):
        async with relay_harness("refused") as (tunnel, _relay, _borrowed, client):
            # The private relay's explicit REFUSED frame becomes the exact
            # ConnectionRefusedError that the pre-run guard is allowed to
            # interpret as "no controller owns port 8100".
            await ensure_controller_unowned(client)
            self.assertEqual(tunnel.calls, [(ADDRESS, 8100)])

    async def test_stale_local_wda_socket_is_not_device_refusal(self):
        """A dead AF_UNIX listener must never authorize runner replacement."""

        with tempfile.TemporaryDirectory(prefix="locwarp-wda-stale-socket-") as folder:
            directory = Path(folder)
            os.chmod(directory, 0o700)
            legacy_path = directory / "relay.sock"
            wda_path = directory / "wda.sock"
            legacy_server = await asyncio.start_unix_server(
                _legacy_listener, str(legacy_path)
            )
            stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stale.bind(str(wda_path))
            stale.listen(1)
            stale.close()  # Keep the pathname, but leave no listener behind.
            borrowed = BorrowedUserspaceRsdTunnel(
                relay_socket=legacy_path,
                rsd_address=ADDRESS,
                rsd_port=12345,
                udid=UDID,
            )
            rsd = SimpleNamespace(udid=UDID,
                service=SimpleNamespace(address=(ADDRESS,12345)),
                open_connection=borrowed._open_connection)
            client = native_wda_client(rsd, UDID)
            try:
                with self.assertRaises(ConnectionError) as captured:
                    await ensure_controller_unowned(client)
                self.assertNotIsInstance(captured.exception, ConnectionRefusedError)
            finally:
                legacy_server.close()
                await legacy_server.wait_closed()
                with suppress(FileNotFoundError):
                    wda_path.unlink()

    async def test_connected_valid_http_is_treated_as_occupied(self):
        async with relay_harness("valid") as (_tunnel, _relay, _borrowed, client):
            with self.assertRaisesRegex(RuntimeError, "existing_session_do_not_replace"):
                await ensure_controller_unowned(client)

    async def test_empty_http_is_not_treated_as_refused(self):
        async with relay_harness("empty") as (_tunnel, _relay, _borrowed, client):
            with self.assertRaises(WdaError):
                await client._request_json("GET", "/status", None)

        async with relay_harness("empty") as (_tunnel, _relay, _borrowed, client):
            # ``ensure_controller_unowned`` has no safe interpretation for a
            # malformed/empty HTTP stream, so the WDA parser error must remain
            # fail-closed rather than being converted to refusal.
            with self.assertRaises(WdaError):
                await ensure_controller_unowned(client)

    async def test_unknown_or_timeout_connect_error_is_fail_closed(self):
        expected = {"error": ConnectionError, "timeout": TimeoutError}
        for mode in ("error", "timeout"):
            with self.subTest(mode=mode):
                async with relay_harness(mode) as (_tunnel, _relay, _borrowed, client):
                    with self.assertRaises(expected[mode]):
                        await ensure_controller_unowned(client)

    async def test_non_wda_service_port_still_uses_general_relay_header(self):
        received: list[bytes] = []

        async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            received.append(await reader.readexactly(2))
            writer.close()
            await writer.wait_closed()

        with tempfile.TemporaryDirectory(prefix="locwarp-wda-legacy-test-") as folder:
            directory = Path(folder)
            os.chmod(directory, 0o700)
            legacy_path = directory / "relay.sock"
            wda_path = directory / "wda.sock"
            server = await asyncio.start_unix_server(accept, str(legacy_path))
            try:
                tunnel = BorrowedUserspaceRsdTunnel(
                    relay_socket=legacy_path,
                    rsd_address=ADDRESS,
                    rsd_port=12345,
                    udid=UDID,
                )
                reader, writer = await tunnel._open_connection(ADDRESS, 12345)
                await reader.read()
                writer.close()
                await writer.wait_closed()
            finally:
                server.close()
                await server.wait_closed()
            self.assertEqual(received, [(12345).to_bytes(2, "big")])

    async def test_invalid_handshake_never_dials_device(self):
        with tempfile.TemporaryDirectory(prefix="locwarp-wda-handshake-test-") as folder:
            path = Path(folder) / "wda.sock"
            tunnel = FakeTunnel("valid")
            async with WdaRelay(tunnel, ADDRESS, path):
                reader, writer = await asyncio.open_unix_connection(str(path))
                writer.write(b"NOT-WDA")
                await writer.drain()
                self.assertEqual(await asyncio.wait_for(reader.read(), 1), b"")
                writer.close()
                await writer.wait_closed()
            self.assertEqual(tunnel.calls, [])

    async def test_private_connector_is_used_without_general_tunnel_dial(self):
        with tempfile.TemporaryDirectory(prefix="locwarp-wda-isolated-dial-") as folder:
            path = Path(folder) / "wda.sock"
            general, private = FakeTunnel("error"), FakeTunnel("valid")
            async with WdaRelay(general, ADDRESS, path, connector=private.connect_tcp):
                reader, writer = await asyncio.open_unix_connection(str(path))
                writer.write(b"LWDA1\n")
                await writer.drain()
                self.assertEqual(await asyncio.wait_for(reader.readline(), 1), b"OK\n")
                writer.close()
                await writer.wait_closed()
            self.assertEqual(general.calls, [])
            self.assertEqual(private.calls, [(ADDRESS, 8100)])
            self.assertTrue(private.sockets[0].closed)

    async def test_close_cleans_inflight_connect_and_handler_bookkeeping(self):
        with tempfile.TemporaryDirectory(prefix="locwarp-wda-close-test-") as folder:
            path = Path(folder) / "wda.sock"
            tunnel = BlockingTunnel()
            relay = WdaRelay(tunnel, ADDRESS, path)
            await relay.__aenter__()
            reader, writer = await asyncio.open_unix_connection(str(path))
            writer.write(b"LWDA1\n")
            await writer.drain()
            await asyncio.wait_for(tunnel.started.wait(), 1)

            await asyncio.wait_for(relay.__aexit__(None, None, None), 1)
            writer.close()
            await writer.wait_closed()
            self.assertTrue(tunnel.cancelled)
            self.assertEqual(relay.tasks, set())
            self.assertFalse(path.exists())

    async def test_close_closes_an_active_device_socket(self):
        """Cancellation must not strand a pmd-pytcp socket in a pump."""

        with tempfile.TemporaryDirectory(prefix="locwarp-wda-active-close-") as folder:
            directory = Path(folder)
            os.chmod(directory, 0o700)
            legacy_path = directory / "relay.sock"
            wda_path = directory / "wda.sock"
            legacy_server = await asyncio.start_unix_server(
                _legacy_listener, str(legacy_path)
            )
            tunnel = FakeTunnel("holding")
            relay = WdaRelay(tunnel, ADDRESS, wda_path)
            await relay.__aenter__()
            borrowed = BorrowedUserspaceRsdTunnel(
                relay_socket=legacy_path,
                rsd_address=ADDRESS,
                rsd_port=12345,
                udid=UDID,
            )
            reader, writer = await borrowed._open_wda_connection()
            writer.write(b"GET /status HTTP/1.1\r\n\r\n")
            await writer.drain()
            await asyncio.wait_for(tunnel.sockets[0].sent_event.wait(), 1)

            await asyncio.wait_for(relay.__aexit__(None, None, None), 1)
            writer.close()
            await writer.wait_closed()
            legacy_server.close()
            await legacy_server.wait_closed()
            self.assertTrue(tunnel.sockets[0].closed)
            self.assertEqual(relay.tasks, set())
            self.assertFalse(wda_path.exists())


if __name__ == "__main__":
    unittest.main()
