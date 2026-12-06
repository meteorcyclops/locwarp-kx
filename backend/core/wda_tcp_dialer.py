"""WDA-only PyTCP dialer with a bounded source-port quarantine.

The userspace TCP stack chooses a deterministic first ephemeral port for a
given destination.  WDA, however, opens a new HTTP connection for each
request.  A short-lived connection can therefore leave a stale device-side
4-tuple behind while the local PyTCP socket has already been removed from the
socket table.  This adapter gives only WDA (device port 8100) an explicitly
bound, rotating source port and keeps the port out of this adapter's pool for
the teardown window.

This is deliberately an adapter around the injected PyTCP socket factory.  It
does not change PyTCP's global picker or timer values, does not retry a WDA
request, and does not create another tunnel.
"""

from __future__ import annotations

import errno
import secrets
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from pmd_pytcp.socket import AF_INET6, SOCK_STREAM, socket as pytcp_socket


# Use an inclusive upper bound: the WDA adapter owns only this private pool.
PORT_MIN = 49152
PORT_MAX = 65535
QUARANTINE_SECONDS = 180.0

# A bind collision is expected to be rare.  Keep retries finite so a broken
# PyTCP socket table cannot turn a controller request into an unbounded loop.
MAX_BIND_ATTEMPTS = 32


def _default_socket_factory() -> Any:
    """Create one raw PyTCP IPv6 stream socket for a WDA dial."""

    return pytcp_socket(AF_INET6, SOCK_STREAM)


def _close_socket(sock: Any) -> None:
    """Best-effort close that preserves the original dial exception.

    pmd-pytcp's ``close`` is synchronous.  Cleanup must not await another
    network operation: this helper is also used after task cancellation, so
    close errors must never replace ``CancelledError``.
    """

    if sock is None:
        return
    with suppress(BaseException):
        sock.close()


class WdaTcpDialer:
    """Open only the verified device's WDA TCP service.

    ``local_address`` is the userspace tunnel address owned by the PyTCP
    stack; ``device_address`` is the identity-verified phone address.  The
    callable signature matches the userspace tunnel's ``connect_tcp`` hook.
    Every successful call returns the connected PyTCP socket itself, ready for
    the WDA relay pumps.
    """

    def __init__(
        self,
        local_address: str,
        device_address: str,
        *,
        socket_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not isinstance(local_address, str) or not local_address:
            raise ValueError("local_address must be a non-empty IPv6 address")
        if not isinstance(device_address, str) or not device_address:
            raise ValueError("device_address must be a non-empty IPv6 address")
        self.local_address = local_address
        self.device_address = device_address
        self._socket_factory = socket_factory or _default_socket_factory
        self._clock = clock or time.monotonic
        # One secret-random starting point per dialer, then a synchronous
        # forward cursor. This avoids every WDA request converging on the
        # same deterministic PyTCP destination slot while remaining local to
        # this WDA adapter.
        self._next_offset = secrets.randbelow(self._port_count())
        # Values are expiry timestamps, not socket handles.  A port remains
        # quarantined after a failed bind/connect because a failed attempt can
        # still have emitted packets or left remote TCP state behind.
        self._quarantine: dict[int, float] = {}

    @staticmethod
    def _port_count() -> int:
        return PORT_MAX - PORT_MIN + 1

    def _purge_expired(self, now: float) -> None:
        for port, expiry in tuple(self._quarantine.items()):
            if expiry <= now:
                self._quarantine.pop(port, None)

    def _reserve_port(self, now: float) -> int | None:
        """Reserve the next candidate in one bounded forward scan.

        The cursor starts at a secret-random index when the dialer is created
        and advances synchronously for every candidate. Reservation happens
        before ``bind`` and is synchronous, so two concurrent asyncio tasks
        cannot select the same candidate between awaits.
        """

        port_count = self._port_count()
        for _ in range(port_count):
            port = PORT_MIN + self._next_offset
            self._next_offset = (self._next_offset + 1) % port_count
            if port in self._quarantine:
                continue
            self._quarantine[port] = now + QUARANTINE_SECONDS
            return port
        return None

    async def __call__(self, address: str, port: int) -> Any:
        """Bind a quarantined source port, then connect to WDA 8100.

        Destination validation occurs before socket creation.  Only
        ``EADDRINUSE`` from the explicit local ``bind`` is retried.  Refused,
        timed-out, cancelled, and all other connect errors close this socket
        and propagate unchanged; no HTTP request is replayed here.
        """

        if str(address) != self.device_address or type(port) is not int or port != 8100:
            raise ValueError("WDA dialer only permits the verified device on port 8100")

        now = float(self._clock())
        self._purge_expired(now)
        last_collision: OSError | None = None

        for _ in range(MAX_BIND_ATTEMPTS):
            chosen_port = self._reserve_port(now)
            if chosen_port is None:
                break

            sock = None
            try:
                # The factory is intentionally no-argument so root tracing can
                # observe the actual socket object without changing the dialer
                # contract used by pymobiledevice3.
                sock = self._socket_factory()
                sock.bind((self.local_address, chosen_port))
            except OSError as exc:
                _close_socket(sock)
                if exc.errno == errno.EADDRINUSE:
                    last_collision = exc
                    continue
                raise
            except BaseException:
                _close_socket(sock)
                raise

            try:
                await sock.connect((self.device_address, 8100))
                return sock
            except BaseException:
                _close_socket(sock)
                raise

        error = OSError(
            errno.EADDRINUSE,
            "WDA source-port quarantine exhausted after bounded bind attempts",
        )
        if last_collision is not None:
            raise error from last_collision
        raise error


__all__ = [
    "MAX_BIND_ATTEMPTS",
    "PORT_MAX",
    "PORT_MIN",
    "QUARANTINE_SECONDS",
    "WdaTcpDialer",
]
