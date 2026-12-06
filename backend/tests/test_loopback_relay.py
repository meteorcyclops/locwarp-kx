"""Windows controller relay: token-gated loopback TCP (core/loopback_relay.py)."""
import asyncio
import os
import secrets
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))

from core import loopback_relay
from core.loopback_relay import DialRelay
from core.wda_relay import WdaRelay
from core.wifi_worker import PRIVATE_RELAY_KEYS
from petal_controller_transport import BorrowedUserspaceRsdTunnel, WdaPortNotListening

DEVICE = "fd00::1"


async def echo_server():
    async def handle(reader, writer):
        while data := await reader.read(1024):
            writer.write(data)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


class LoopbackRelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.token = secrets.token_bytes(loopback_relay.TOKEN_BYTES)
        self.echo, self.echo_port = await echo_server()
        self.addAsyncCleanup(self._close_echo)
        self.dialed = []

        async def dial(host, port):
            self.dialed.append((host, port))
            return await asyncio.open_connection("127.0.0.1", self.echo_port)

        self.dial = dial

    async def _close_echo(self):
        self.echo.close()
        await self.echo.wait_closed()

    def test_descriptor_round_trip_and_rejections(self):
        self.assertEqual(loopback_relay.parse(loopback_relay.describe(50001, 50002)), (50001, 50002))
        for bad in ("tcp://0.0.0.0:1/2", "tcp://127.0.0.1:0/2", "/tmp/relay.sock", None, "tcp://127.0.0.1:1"):
            self.assertIsNone(loopback_relay.parse(bad), bad)
        self.assertEqual(loopback_relay.parse_token("ab" * 32), bytes.fromhex("ab" * 32))
        for bad in ("AB" * 32, "ab" * 31, None, 5):
            self.assertIsNone(loopback_relay.parse_token(bad), bad)

    async def test_general_relay_requires_the_token_and_fixes_the_device(self):
        async with DialRelay(self.dial, DEVICE, self.token) as relay:
            reader, writer = await asyncio.open_connection("127.0.0.1", relay.port)
            writer.write(self.token + (62078).to_bytes(2, "big") + b"hello")
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.readexactly(5), 2), b"hello")
            writer.close()
            self.assertEqual(self.dialed, [(DEVICE, 62078)])

            reader, writer = await asyncio.open_connection("127.0.0.1", relay.port)
            writer.write(secrets.token_bytes(32) + (62078).to_bytes(2, "big"))
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.read(), 3), b"")
            writer.close()
            self.assertEqual(len(self.dialed), 1)

    async def test_wda_relay_token_mode(self):
        attempts = []

        async def refused(address, port):
            attempts.append((address, port))
            raise ConnectionRefusedError

        async with WdaRelay(None, DEVICE, None, connector=refused, token=self.token) as relay:
            self.assertIsNone(relay.path)
            reader, writer = await asyncio.open_connection("127.0.0.1", relay.port)
            writer.write(b"\0" * 32 + b"LWDA1\n")
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.read(), 3), b"")
            writer.close()
            self.assertEqual(attempts, [])

            reader, writer = await asyncio.open_connection("127.0.0.1", relay.port)
            writer.write(self.token + b"LWDA1\n")
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.read(), 3), b"REFUSED\n")
            writer.close()
            self.assertEqual(attempts, [(DEVICE, 8100)])

    async def test_borrowed_transport_uses_tcp_relays_with_the_env_token(self):
        async def refused(address, port):
            raise ConnectionRefusedError

        async with DialRelay(self.dial, DEVICE, self.token) as general, \
                WdaRelay(None, DEVICE, None, connector=refused, token=self.token) as wda:
            descriptor = loopback_relay.describe(general.port, wda.port)
            with patch.dict(os.environ, {loopback_relay.TOKEN_ENV: self.token.hex()}):
                tunnel = BorrowedUserspaceRsdTunnel(relay_socket=descriptor, rsd_address=DEVICE,
                                                    rsd_port=58783, udid="phone")
            reader, writer = await tunnel._open_connection(DEVICE, 58783)
            writer.write(b"rsd")
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.readexactly(3), 2), b"rsd")
            writer.close()
            with self.assertRaises(WdaPortNotListening):
                await tunnel._open_wda_connection()

    def test_missing_token_fails_closed(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(loopback_relay.TOKEN_ENV, None)
            tunnel = BorrowedUserspaceRsdTunnel(relay_socket="tcp://127.0.0.1:50001/50002",
                                                rsd_address=DEVICE, rsd_port=58783, udid="phone")
        with self.assertRaisesRegex(RuntimeError, "borrowed_relay_unavailable"):
            tunnel._validate_socket()

    def test_relay_capabilities_are_private(self):
        self.assertEqual(PRIVATE_RELAY_KEYS, {"controller_relay_socket", "controller_relay_token"})


class PetalTokenHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_token_reaches_the_child_env_not_its_argv(self):
        import tempfile
        from core import petal_service as module

        captured = {}

        async def spawn(command, **kwargs):
            captured["command"], captured["kwargs"] = command, kwargs
            raise OSError("not starting in a test")

        token = "cd" * 32
        relay = {"relay_socket": "tcp://127.0.0.1:50001/50002", "rsd_address": DEVICE,
                 "rsd_port": 58783, "udid": module.DEVICE_UDID, "relay_token": token}
        with tempfile.TemporaryDirectory() as logs:
            service = module.PetalService(spawn=spawn, availability_checker=lambda: (True, None),
                                          log_dir=logs)
            with patch("api.device.get_wifi_controller_relay", return_value=relay):
                command, cwd = service._build_command(Path("builtin-windows-ocr"))
            with self.assertRaises(OSError):
                await service._spawn_child(command, cwd)
            module.close_petal_file_logging()
        self.assertNotIn(token, " ".join(captured["command"]))
        self.assertIn("tcp://127.0.0.1:50001/50002", captured["command"])
        self.assertEqual(captured["kwargs"]["env"][loopback_relay.TOKEN_ENV], token)


if __name__ == "__main__":
    unittest.main()
