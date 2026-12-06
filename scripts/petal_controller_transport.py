"""Bind WDA to the same identity-verified native RSD as XCTest and screenshots.

pymobiledevice3's default WDA client redirects RSD providers to usbmux. That
breaks a Wi-Fi-only phone even when its native RSD is healthy. This narrow
adapter retains the library HTTP parser but opens only port 8100 through the
verified RSD. No IP guessing, LAN scan, USB fallback or request replay.
"""
import asyncio
import os
from pathlib import Path
import stat
from contextlib import suppress
from pymobiledevice3.services.wda import WdaServiceClient
from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
from pymobiledevice3.service_connection import ServiceConnection

from core import loopback_relay


class WdaPortNotListening(ConnectionRefusedError):
    """Explicit refusal from the verified phone, never a local relay failure."""


class _VerifiedRsdPort:
    def __init__(self, rsd, udid):
        if not udid or rsd.udid != udid:
            raise RuntimeError("identity_mismatch")
        self._rsd, self._udid = rsd, udid

    async def create_service_connection(self, port):
        if port != 8100 or self._rsd.udid != self._udid:
            raise RuntimeError("identity_mismatch")
        # Keep the dial on this identity-verified RSD and make the connect
        # budget explicit.  RSD's helper currently delegates with
        # ServiceConnection.DEFAULT_TIMEOUT=1, which is shorter than the
        # userspace relay's bounded device TCP/protocol handshake.
        return await ServiceConnection.create_using_tcp(
            self._rsd.service.address[0],
            port,
            open_connection=self._rsd.open_connection,
            create_connection_timeout=5,
        )


def native_wda_client(rsd, udid):
    # Deliberately not a RemoteServiceDiscoveryService subclass: the upstream
    # isinstance branch would otherwise redirect every request back to USB.
    return WdaServiceClient(service_provider=_VerifiedRsdPort(rsd, udid), port=8100, timeout=3)


async def ensure_controller_unowned(client):
    """Check BEFORE launching XCTest, which could replace a foreign runner.

    Only a refused port proves there is no current listener. A response,
    timeout, or malformed server must not authorize replacing someone else's
    runner/session. No request is replayed and nothing is stopped here.
    """
    try:
        await asyncio.wait_for(client._request_json("GET", "/status", None), 3)
    except ConnectionRefusedError:
        return
    raise RuntimeError("existing_session_do_not_replace")


class BorrowedUserspaceRsdTunnel:
    """RSD client borrowing the live Wi-Fi worker's private dial relay.

    The Wi-Fi worker remains the sole tunnel owner.  This adapter creates
    only service streams through its 0700 unix socket, so GPS and petal
    control can coexist without competing RemotePairing/native tunnels.
    On Windows the same two relays are token-gated loopback TCP ports
    (``tcp://127.0.0.1:<general>/<wda>``, token from the environment).
    """

    def __init__(self, *, relay_socket, rsd_address, rsd_port, udid):
        self.tcp_ports = loopback_relay.parse(relay_socket)
        self.tcp_token = loopback_relay.token_from_env() if self.tcp_ports else None
        self.relay_socket = Path(relay_socket)
        self.rsd_address = str(rsd_address)
        self.rsd_port = int(rsd_port)
        self.udid = str(udid)
        self.rsd = None

    async def _open_tcp(self, port, preface):
        reader, writer = await asyncio.open_connection(loopback_relay.HOST, port)
        writer.write(self.tcp_token + preface)
        await writer.drain()
        return reader, writer

    def _validate_socket(self):
        if self.tcp_ports is not None:
            if (self.tcp_token is None or not self.rsd_address
                    or not 1 <= self.rsd_port <= 65535 or not self.udid):
                raise RuntimeError("borrowed_relay_unavailable")
            return
        if (not self.relay_socket.is_absolute() or self.relay_socket.name != "relay.sock"
                or not self.rsd_address or not 1 <= self.rsd_port <= 65535
                or not self.udid):
            raise RuntimeError("borrowed_relay_unavailable")
        try:
            socket_stat = self.relay_socket.stat()
            parent_stat = self.relay_socket.parent.stat()
        except OSError as exc:
            raise RuntimeError("borrowed_relay_unavailable") from exc
        if (not stat.S_ISSOCK(socket_stat.st_mode)
                or socket_stat.st_uid != os.getuid()
                or parent_stat.st_uid != os.getuid()
                or stat.S_IMODE(parent_stat.st_mode) & 0o077):
            raise RuntimeError("borrowed_relay_unavailable")

    async def _open_connection(self, host, port):
        if str(host) != self.rsd_address or type(port) is not int or not 1 <= port <= 65535:
            raise RuntimeError("borrowed_relay_unavailable")
        if port == 8100:
            return await self._open_wda_connection()
        if self.tcp_ports is not None:
            self._validate_socket()
            return await self._open_tcp(self.tcp_ports[0], int(port).to_bytes(2, "big"))
        reader, writer = await asyncio.open_unix_connection(str(self.relay_socket))
        writer.write(int(port).to_bytes(2, "big"))
        await writer.drain()
        return reader, writer

    async def _open_wda_connection(self):
        # Never treat the general relay's empty response as proof the port is
        # unused. The WDA relay sends an explicit TCP result before any HTTP.
        self._validate_socket()
        if self.tcp_ports is None:
            path = self.relay_socket.with_name("wda.sock")
            try:
                info = path.stat()
            except OSError as exc:
                raise RuntimeError("borrowed_relay_unavailable") from exc
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError("borrowed_relay_unavailable")
        writer = None
        try:
            if self.tcp_ports is not None:
                reader, writer = await self._open_tcp(self.tcp_ports[1], b"LWDA1\n")
            else:
                reader, writer = await asyncio.open_unix_connection(str(path))
                writer.write(b"LWDA1\n")
                await writer.drain()
            async with asyncio.timeout(4):
                # Replies are a closed vocabulary, at most eight bytes.
                result = b""
                while not result.endswith(b"\n") and len(result) < 8:
                    result += await reader.readexactly(1)
            if result == b"REFUSED\n":
                raise WdaPortNotListening("wda_port_not_listening")
            if result == b"TIMEOUT\n":
                raise TimeoutError("wda_connect_timeout")
            if result != b"OK\n":
                raise ConnectionError("wda_relay_connect_failed")
            return reader, writer
        except BaseException as exc:
            if writer:
                writer.close()
                with suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), 1)
            # A local socket disappearing is NOT a refused device port.
            if isinstance(exc, ConnectionRefusedError) and not isinstance(exc, WdaPortNotListening):
                raise ConnectionError("wda_relay_unavailable") from exc
            raise

    async def aopen(self):
        self._validate_socket()
        rsd = RemoteServiceDiscoveryService(
            (self.rsd_address, self.rsd_port),
            open_connection=self._open_connection,
        )
        try:
            await rsd.connect()
        except BaseException:
            await rsd.close()
            raise
        if str(getattr(rsd, "udid", "")).lower() != self.udid.lower():
            await rsd.close()
            raise RuntimeError("identity_mismatch")
        self.rsd = rsd
        return rsd

    async def aclose(self):
        rsd, self.rsd = self.rsd, None
        if rsd is not None:
            await rsd.close()


STAGES = frozenset({"native_tunnel", "identity", "controller_probe", "runner_config", "runner_start",
                    "runner_wait", "wda_ready", "foreground", "session", "screen", "ready", "cleanup"})
ERRORS = frozenset({"timeout", "device_not_found", "runner_missing", "runner_exited",
                    "connection_refused", "connection_lost", "permission_denied",
                    "invalid_response", "empty_response", "relay_unavailable",
                    "testmanagerd_unavailable", "runner_signature_invalid", "unknown"})


def error_code(exc):
    """No exception messages, addresses, screenshots or credentials in logs."""
    if str(exc) == "borrowed_relay_unavailable":
        return "relay_unavailable"
    if type(exc).__name__ == "WdaError" and str(exc) == "WDA response did not contain headers terminator":
        return "empty_response"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(exc, (ConnectionError, EOFError)):
        return "connection_lost"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    # Use a finite mapping, not dynamically generated class names as telemetry.
    classes = {cls.__name__ for cls in type(exc).__mro__}
    if "DTXNsError" in classes:
        # Inspect Apple's structured domains/codes only, never localized
        # payloads. SpringBoard error 3 rejects the runner's code signature,
        # entitlements or profile trust before a process can start.
        error = getattr(exc, "error", None)
        for _ in range(6):
            if error is None:
                break
            if (getattr(error, "domain", None) == "FBSOpenApplicationErrorDomain"
                    and getattr(error, "code", None) == 3):
                return "runner_signature_invalid"
            info = getattr(error, "user_info", None)
            error = info.get("NSUnderlyingError") if isinstance(info, dict) else None
    if "InvalidServiceError" in classes:
        # XCUITestService needs Apple's testmanagerd remote service. Preserve
        # this safe diagnosis without exposing the exception's raw message.
        return "testmanagerd_unavailable"
    for name, code in (("DeviceNotFoundError", "device_not_found"),
                       ("NoDeviceConnectedError", "device_not_found"),
                       ("ConnectionTerminatedError", "connection_lost"),
                       ("AppNotInstalledError", "runner_missing"),
                       ("RunnerExitedError", "runner_exited"),
                       ("HealthCheckError", "invalid_response"),
                       ("WdaError", "invalid_response")):
        if name in classes:
            return code
    if getattr(exc, "code", None) == "startup_timeout":
        return "timeout"
    return "unknown"


class ControllerFault(RuntimeError):
    def __init__(self, stage, exc, elapsed):
        stage = stage if stage in STAGES else "native_tunnel"
        code = error_code(exc)
        known = {"device_locked_or_unknown", "active_app_mismatch", "existing_session_do_not_replace",
                 "uncalibrated_screen", "identity_mismatch", "cleanup_unverified"}
        reason = str(exc) if str(exc) in known else (
            code if code in {"runner_missing", "runner_exited"} else f"controller_{stage}_failed")
        super().__init__(reason)
        self.diagnostics = {"controller_stage": stage, "controller_error": code,
                            "controller_transport": "native_rsd",
                            "controller_elapsed_seconds": round(max(0, elapsed), 2)}
        last = getattr(exc, "last_error", None)
        if isinstance(last, str) and last in ERRORS:
            self.diagnostics["controller_last_error"] = last
