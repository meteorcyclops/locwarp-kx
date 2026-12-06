"""Unit tests for the WDA-only source-port quarantine dialer."""

from __future__ import annotations

import asyncio
import errno
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).parents[2]
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

from core.wda_tcp_dialer import (  # noqa: E402
    MAX_BIND_ATTEMPTS,
    PORT_MAX,
    PORT_MIN,
    QUARANTINE_SECONDS,
    WdaTcpDialer,
)


DEVICE = "fd00::1"
LOCAL = "fd00::2"


class FakeSocket:
    def __init__(self, *, bind_error: BaseException | None = None, connect_error: BaseException | None = None):
        self.bind_error = bind_error
        self.connect_error = connect_error
        self.calls: list[tuple[str, object]] = []
        self.closed = False

    def bind(self, address):
        self.calls.append(("bind", address))
        if self.bind_error is not None:
            raise self.bind_error

    async def connect(self, address):
        self.calls.append(("connect", address))
        if self.connect_error is not None:
            raise self.connect_error

    def close(self):
        self.closed = True
        self.calls.append(("close", None))


class BlockingSocket(FakeSocket):
    def __init__(self):
        super().__init__()
        self.connect_started = asyncio.Event()
        self.release = asyncio.Event()

    async def connect(self, address):
        self.calls.append(("connect", address))
        self.connect_started.set()
        await self.release.wait()


class WdaTcpDialerTests(unittest.IsolatedAsyncioTestCase):
    def make_dialer(self, *args, start=0, **kwargs):
        with patch("core.wda_tcp_dialer.secrets.randbelow", return_value=start):
            return WdaTcpDialer(*args, **kwargs)

    async def test_destination_identity_and_port_are_checked_before_factory(self):
        created = []
        dialer = self.make_dialer(LOCAL, DEVICE, socket_factory=lambda: created.append(True))

        with self.assertRaises(ValueError):
            await dialer("fd00::9", 8100)
        with self.assertRaises(ValueError):
            await dialer(DEVICE, 12345)
        self.assertEqual(created, [])

    async def test_prebinds_local_address_and_only_then_connects(self):
        sock = FakeSocket()
        dialer = self.make_dialer(LOCAL, DEVICE, socket_factory=lambda: sock)
        result = await dialer(DEVICE, 8100)

        self.assertIs(result, sock)
        self.assertEqual(sock.calls[:2], [
            ("bind", (LOCAL, PORT_MIN)),
            ("connect", (DEVICE, 8100)),
        ])
        self.assertFalse(sock.closed)

    async def test_successful_dials_rotate_forward_from_secret_start(self):
        created = []

        def make_socket():
            sock = FakeSocket()
            created.append(sock)
            return sock

        # PORT_MAX-1, PORT_MAX, then wrap to PORT_MIN.
        start = PORT_MAX - PORT_MIN - 1
        dialer = self.make_dialer(LOCAL, DEVICE, start=start, socket_factory=make_socket)
        await dialer(DEVICE, 8100)
        await dialer(DEVICE, 8100)
        await dialer(DEVICE, 8100)

        self.assertEqual(
            [sock.calls[0][1][1] for sock in created],
            [PORT_MAX - 1, PORT_MAX, PORT_MIN],
        )

    async def test_quarantine_survives_failure_and_expires_at_180_seconds(self):
        now = [100.0]
        first = FakeSocket(connect_error=ConnectionRefusedError(errno.ECONNREFUSED, "refused"))
        second = FakeSocket()
        sockets = [first, second]
        dialer = self.make_dialer(LOCAL, DEVICE, socket_factory=lambda: sockets.pop(0), clock=lambda: now[0])
        with patch("core.wda_tcp_dialer.secrets.randbelow", return_value=0):
            with self.assertRaises(ConnectionRefusedError):
                await dialer(DEVICE, 8100)
            now[0] += QUARANTINE_SECONDS - 0.001
            await dialer(DEVICE, 8100)

        self.assertTrue(first.closed)
        self.assertEqual(second.calls[0], ("bind", (LOCAL, PORT_MIN + 1)))

        # Once the first lease expires, a fresh dial may use the original
        # first slot again (the second slot remains quarantined).
        third = FakeSocket()
        dialer._socket_factory = lambda: third
        now[0] += 0.001
        dialer._next_offset = 0  # Simulate reaching this port after a full wrap.
        with patch("core.wda_tcp_dialer.secrets.randbelow", return_value=0):
            await dialer(DEVICE, 8100)
        self.assertEqual(third.calls[0], ("bind", (LOCAL, PORT_MIN)))

    async def test_eaddrinuse_retries_forward_and_closes_colliding_sockets(self):
        collision = FakeSocket(bind_error=OSError(errno.EADDRINUSE, "busy"))
        success = FakeSocket()
        sockets = [collision, success]
        dialer = self.make_dialer(LOCAL, DEVICE, socket_factory=lambda: sockets.pop(0))
        with patch("core.wda_tcp_dialer.secrets.randbelow", return_value=0):
            result = await dialer(DEVICE, 8100)

        self.assertIs(result, success)
        self.assertTrue(collision.closed)
        self.assertEqual(collision.calls[0], ("bind", (LOCAL, PORT_MIN)))
        self.assertEqual(success.calls[0], ("bind", (LOCAL, PORT_MIN + 1)))

    async def test_non_eaddrinuse_bind_failure_is_not_retried(self):
        failure = FakeSocket(bind_error=OSError(errno.EACCES, "denied"))
        created = [failure]
        dialer = self.make_dialer(LOCAL, DEVICE, socket_factory=lambda: created.pop(0))
        with patch("core.wda_tcp_dialer.secrets.randbelow", return_value=0):
            with self.assertRaises(OSError) as raised:
                await dialer(DEVICE, 8100)

        self.assertEqual(raised.exception.errno, errno.EACCES)
        self.assertTrue(failure.closed)
        self.assertEqual(failure.calls, [("bind", (LOCAL, PORT_MIN)), ("close", None)])

    async def test_connect_refusal_closes_socket_without_retry(self):
        failure = FakeSocket(connect_error=ConnectionRefusedError(errno.ECONNREFUSED, "refused"))
        created = [failure]
        dialer = self.make_dialer(LOCAL, DEVICE, socket_factory=lambda: created.pop(0))
        with patch("core.wda_tcp_dialer.secrets.randbelow", return_value=0):
            with self.assertRaises(ConnectionRefusedError):
                await dialer(DEVICE, 8100)

        self.assertTrue(failure.closed)
        self.assertEqual([kind for kind, _ in failure.calls], ["bind", "connect", "close"])

    async def test_cancelled_connect_closes_socket_and_keeps_port_reserved(self):
        sock = BlockingSocket()
        dialer = self.make_dialer(LOCAL, DEVICE, socket_factory=lambda: sock)
        with patch("core.wda_tcp_dialer.secrets.randbelow", return_value=0):
            task = asyncio.create_task(dialer(DEVICE, 8100))
            await sock.connect_started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertTrue(sock.closed)
        self.assertEqual([kind for kind, _ in sock.calls], ["bind", "connect", "close"])

    async def test_exhaustion_is_bounded_and_reports_eaddrinuse(self):
        created: list[FakeSocket] = []

        def make_socket():
            sock = FakeSocket(bind_error=OSError(errno.EADDRINUSE, "busy"))
            created.append(sock)
            return sock

        dialer = self.make_dialer(LOCAL, DEVICE, socket_factory=make_socket)
        with patch("core.wda_tcp_dialer.secrets.randbelow", return_value=0):
            with self.assertRaises(OSError) as raised:
                await dialer(DEVICE, 8100)

        self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
        self.assertEqual(len(created), MAX_BIND_ATTEMPTS)
        self.assertTrue(all(sock.closed for sock in created))

    async def test_full_quarantine_pool_fails_without_creating_socket(self):
        dialer = self.make_dialer(LOCAL, DEVICE, socket_factory=lambda: self.fail("pool full"), clock=lambda: 1)
        dialer._quarantine = {port: 181 for port in range(PORT_MIN, PORT_MAX + 1)}
        with self.assertRaises(OSError) as raised:
            await dialer(DEVICE, 8100)
        self.assertEqual(raised.exception.errno, errno.EADDRINUSE)

    async def test_wrap_skips_unexpired_port_even_after_previous_socket_closed(self):
        first, second = FakeSocket(), FakeSocket()
        sockets = [first, second]
        dialer = self.make_dialer(LOCAL, DEVICE, socket_factory=lambda: sockets.pop(0), clock=lambda: 1)
        await dialer(DEVICE, 8100)
        first.close()
        dialer._next_offset = 0
        await dialer(DEVICE, 8100)
        self.assertEqual(second.calls[0], ("bind", (LOCAL, PORT_MIN + 1)))
