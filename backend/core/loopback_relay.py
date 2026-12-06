"""Windows controller relay: token-authenticated loopback TCP.

On macOS the Wi-Fi worker hands the petal worker two unix sockets inside the
dial plane's private 0700 directory (``relay.sock`` for any device service,
``wda.sock`` for WDA on port 8100).  pymobiledevice3 has no unix sockets on
Windows, and any local account can connect to a loopback TCP port, so the
Windows relay listens on 127.0.0.1 only and every connection must open with
the worker's random 32-byte token before anything reaches the phone.

The relay is described to the petal worker as ``tcp://127.0.0.1:<general>/<wda>``;
the token travels separately, in the child's environment, never on a command
line or in a public status payload.
"""
from __future__ import annotations

import asyncio
import hmac
import os
import re
from contextlib import suppress
from typing import Any, Awaitable, Callable

TOKEN_BYTES = 32
TOKEN_ENV = "LOCWARP_CONTROLLER_RELAY_TOKEN"
HOST = "127.0.0.1"
TOKEN_TIMEOUT = 2.0
DIAL_TIMEOUT = 5.0
MAX_CONNECTIONS = 16

_DESCRIPTOR = re.compile(r"tcp://127\.0\.0\.1:(\d{1,5})/(\d{1,5})")
_TOKEN_HEX = re.compile(r"[0-9a-f]{64}")


def describe(general_port: int, wda_port: int) -> str:
    return f"tcp://{HOST}:{int(general_port)}/{int(wda_port)}"


def parse(value: Any) -> tuple[int, int] | None:
    """(general_port, wda_port) for a loopback relay descriptor, else None."""
    match = _DESCRIPTOR.fullmatch(str(value)) if isinstance(value, str) else None
    if match is None:
        return None
    ports = int(match.group(1)), int(match.group(2))
    return ports if all(1 <= port <= 65535 for port in ports) else None


def parse_token(value: Any) -> bytes | None:
    if not isinstance(value, str) or _TOKEN_HEX.fullmatch(value) is None:
        return None
    return bytes.fromhex(value)


def token_from_env() -> bytes | None:
    return parse_token(os.environ.get(TOKEN_ENV))


async def accept_token(reader: asyncio.StreamReader, token: bytes) -> bool:
    """Read the token preface; a wrong, short or slow preface is rejected."""
    try:
        presented = await asyncio.wait_for(reader.readexactly(TOKEN_BYTES), TOKEN_TIMEOUT)
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
        return False
    return hmac.compare_digest(presented, token)


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with suppress(OSError, asyncio.IncompleteReadError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    with suppress(Exception):
        if writer.can_write_eof():
            writer.write_eof()


Dial = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


class DialRelay:
    """General device-service relay: token, 2-byte port, then a raw stream.

    The device address is fixed by the worker; a client chooses only the
    port, exactly like the dial plane's own unix-socket relay.
    """

    def __init__(self, dial: Dial, address: str, token: bytes) -> None:
        if len(token) != TOKEN_BYTES:
            raise ValueError("relay token must be 32 bytes")
        self.dial, self.address, self.token = dial, address, token
        self.server: asyncio.base_events.Server | None = None
        self.port: int | None = None
        self.tasks: set[asyncio.Task] = set()
        self.closing = False

    async def __aenter__(self) -> "DialRelay":
        self.server = await asyncio.start_server(self._handle, HOST, 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *args: Any) -> None:
        self.closing = True
        if self.server is not None:
            self.server.close()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
        if self.server is not None:
            with suppress(Exception):
                await self.server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if self.closing or len(self.tasks) >= MAX_CONNECTIONS:
            writer.close()
            return
        self.tasks.add(task)
        device_writer = None
        pumps: list[asyncio.Task] = []
        try:
            if not await accept_token(reader, self.token):
                return
            try:
                header = await asyncio.wait_for(reader.readexactly(2), TOKEN_TIMEOUT)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
                return
            port = int.from_bytes(header, "big")
            if not 1 <= port <= 65535:
                return
            try:
                device_reader, device_writer = await asyncio.wait_for(
                    self.dial(self.address, port), DIAL_TIMEOUT)
            except Exception:
                # Same as the unix relay: a failed device connect is an EOF.
                return
            pumps = [asyncio.create_task(_pump(reader, device_writer)),
                     asyncio.create_task(_pump(device_reader, writer))]
            await asyncio.wait(pumps, return_when=asyncio.ALL_COMPLETED)
        finally:
            for pump in pumps:
                pump.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            for stream in (device_writer, writer):
                if stream is not None:
                    stream.close()
                    with suppress(Exception):
                        await asyncio.wait_for(stream.wait_closed(), 1)
            self.tasks.discard(task)


__all__ = [
    "DialRelay", "TOKEN_BYTES", "TOKEN_ENV", "accept_token", "describe", "parse",
    "parse_token", "token_from_env",
]
