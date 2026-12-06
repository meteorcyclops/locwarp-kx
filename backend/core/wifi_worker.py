"""One-device Wi-Fi tunnel worker and its parent-process controller.

On macOS, pymobiledevice3's root-free PyTCP implementation keeps a process
global userspace tunnel.  That is a useful property for a single device, but
it means two tunnels in one backend process race for the same ARP worker.  A
``WifiTunnelWorker`` therefore owns *one* iPhone's complete transport in a
child process.  The parent talks to it over a deliberately small JSONL
protocol and never tries to use the child's RSD/dial plane directly.

The worker process owns:

    RemotePairing -> userspace TCP tunnel -> RSD -> DvtProvider ->
    LocationSimulation

The parent receives only serialisable status and location acknowledgements.
This keeps devices isolated, lets the existing per-UDID watchdog restart one
worker without touching another, and also works in a PyInstaller-frozen
backend (the frozen executable is relaunched with ``--wifi-worker``).
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import os
import secrets
import signal
import ssl
import sys
import time
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import Any, Awaitable, Callable

from services.location_service import DeviceLostError, LocationService

logger = logging.getLogger("wifi_worker")

# A local DVT-only rebuild is safe at the transport layer, but enabling it
# also requires every route/group consumer to honor the "next fresh request
# only" contract. Keep production on the conservative full-worker teardown
# until that end-to-end handler is wired; unit tests exercise the helper with
# an explicit factory.
ENABLE_LOCAL_DVT_RECOVERY = False

# Relay capabilities stay between the worker, its parent and the petal worker;
# no public tunnel-status payload may carry them.
PRIVATE_RELAY_KEYS = frozenset({"controller_relay_socket", "controller_relay_token"})


def _short_device_id(value: object | None) -> str:
    """Keep worker diagnostics useful without logging a full UDID."""
    text = str(value or "")
    if len(text) <= 10:
        return text
    return f"{text[:4]}…{text[-4:]}"


def _json_line(payload: dict[str, Any]) -> bytes:
    """Encode one protocol message without allowing logs on stdout."""
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def _is_transport_error(exc: BaseException) -> bool:
    """Classify errors where restarting the whole worker is safest."""
    if isinstance(exc, (OSError, EOFError, BrokenPipeError, ConnectionError, asyncio.TimeoutError)):
        return True
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return (
        "connectionterminated" in name
        or "connectionreset" in name
        or "not connected" in text
        or "connection closed" in text
        or "remote xpc" in text
        or "tunnel" in text and "closed" in text
    )


def _error_cause(exc: BaseException, *, operation: str | None = None) -> str:
    """Return a stable, non-sensitive reason for worker telemetry.

    The exception text from pymobiledevice3 can contain endpoint details (and
    future versions may include other device metadata).  Protocol telemetry
    therefore carries a small reason code instead of forwarding that text.
    The human-readable ``error`` field remains available for the existing
    wire contract, but these fields are safe to expose in diagnostics.
    """
    if isinstance(exc, _WorkerLocationTimeout):
        return exc.error_cause
    if isinstance(exc, ValueError):
        return "invalid_input"
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout"
    if _is_transport_error(exc):
        return "tunnel_dead"
    if operation in {"set", "clear"}:
        return "dvt_error"
    return "worker_error"


class _BoundedOperationTimeout(asyncio.TimeoutError):
    """A timeout whose cancellation outcome is explicitly recorded."""

    def __init__(self, operation: str, stage: str, *, cancelled: bool) -> None:
        super().__init__(f"{operation} timed out during {stage}")
        self.operation = operation
        self.stage = stage
        self.cancelled = bool(cancelled)


class _WorkerLocationTimeout(asyncio.TimeoutError):
    """A DVT write timed out with an unknown device-side outcome.

    ``recoverable`` only means that a fresh DVT channel was rebuilt.  It does
    not mean the timed-out coordinate was delivered, and callers must never
    replay that coordinate automatically.
    """

    def __init__(
        self,
        *,
        elapsed_ms: float,
        stage: str,
        error_cause: str,
        cancellation_complete: bool,
        recoverable: bool,
        recovery_stage: str,
        recovery_error_cause: str | None = None,
    ) -> None:
        message = "DVT location write timed out; delivery outcome is unknown"
        if recoverable:
            message += "; fresh DVT channel ready for the next request"
        else:
            message += "; worker teardown required"
        super().__init__(message)
        self.elapsed_ms = float(elapsed_ms)
        self.stage = stage
        self.error_cause = error_cause
        self.cancellation_complete = bool(cancellation_complete)
        self.recoverable = bool(recoverable)
        self.recovery_stage = recovery_stage
        self.recovery_error_cause = recovery_error_cause

    def telemetry(self) -> dict[str, Any]:
        return {
            "worker_operation": "set",
            "worker_elapsed_ms": round(max(0.0, self.elapsed_ms), 1),
            "worker_error_cause": self.error_cause,
            "worker_stage": self.stage,
            "worker_recovery_stage": self.recovery_stage,
            "worker_recovery_ready": self.recoverable,
            "worker_write_outcome": "unknown",
            "worker_cancellation_complete": self.cancellation_complete,
            **(
                {"worker_recovery_error_cause": self.recovery_error_cause}
                if self.recovery_error_cause
                else {}
            ),
        }


class WifiWorkerRequestError(RuntimeError):
    """Structured parent-side error for a worker ``ok=false`` response."""

    def __init__(
        self,
        message: str,
        *,
        operation: str | None = None,
        telemetry: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.telemetry = dict(telemetry or {})
        self.recoverable = bool(self.telemetry.get("worker_recovery_ready"))


class _WorkerProtocol:
    """Small stdout writer used by the worker's asyncio loop."""

    def __init__(self) -> None:
        self._write_lock = asyncio.Lock()

    async def send(self, payload: dict[str, Any]) -> None:
        async with self._write_lock:
            data = _json_line(payload)
            # stdout is a regular pipe, not an asyncio transport.  Writes are
            # tiny and serialized; to_thread avoids blocking the tunnel loop
            # if the parent is momentarily busy reading another worker.
            await asyncio.to_thread(sys.stdout.buffer.write, data)
            await asyncio.to_thread(sys.stdout.buffer.flush)


class _WorkerLocation:
    """DVT location writer living entirely inside the worker process."""

    SET_TIMEOUT = 4.0
    CLEAR_TIMEOUT = 8.0
    # A timed-out DTX await may have left a reply pending in pymobiledevice3.
    # Give cancellation a short, separate grace period before deciding that
    # the old channel cannot be safely replaced in-process.
    CANCEL_GRACE = 0.10
    # Keep the complete post-SET timeout recovery below the parent's 8s IPC
    # bound: SET (4s) + close (0.5s) + fresh DVT/channel probe (1s) plus two
    # cancellation grace periods remains < 6s in the normal path.
    RECOVERY_BUDGET = 2.5
    DVT_CLOSE_TIMEOUT = 0.5
    DVT_REBUILD_TIMEOUT = 1.0

    def __init__(
        self,
        dvt_provider: Any,
        *,
        dvt_factory: Callable[[], Awaitable[Any]] | None = None,
        register_dvt: Callable[[Any], None] | None = None,
    ) -> None:
        from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation

        self._dvt = dvt_provider
        # A factory is deliberately optional.  Without one, the conservative
        # behavior is to tear down the worker after a timed-out write rather
        # than trying to reuse a potentially poisoned provider.
        self._dvt_factory = dvt_factory
        self._register_dvt = register_dvt
        self._sim: LocationSimulation | None = None
        self._active = False
        self._last_position: dict[str, float] | None = None
        self._last_set_at: float | None = None
        self._lock = asyncio.Lock()
        self._last_operation: str | None = None
        self._last_elapsed_ms: float | None = None
        self._last_error_cause: str | None = None
        self._last_stage: str | None = None
        self._recovery_stage: str | None = None
        self._recovery_ready = False

    async def _await_bounded(
        self,
        awaitable: Awaitable[Any],
        timeout: float,
        *,
        operation: str,
        stage: str,
    ) -> Any:
        """Await and cancel one operation without leaving it in-flight.

        ``asyncio.wait_for`` normally waits for cancellation to propagate, but
        a third-party/native awaitable can ignore cancellation.  In that case
        returning to the command loop would allow a second DTX operation to
        overlap the first one.  We report ``cancelled=False`` and the caller
        must keep the worker teardown path.
        """
        task = asyncio.ensure_future(awaitable)
        try:
            done, _ = await asyncio.wait({task}, timeout=max(0.0, float(timeout)))
            if task in done:
                return task.result()

            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=self.CANCEL_GRACE)
            if task not in done:
                raise _BoundedOperationTimeout(operation, stage, cancelled=False)
            # The call crossed its deadline even if it happened to finish
            # with a late ACK or exception during the cancellation grace.  Do
            # not turn that late result into a retryable ordinary exception:
            # the device-side write outcome remains unknown.
            with suppress(BaseException):
                task.result()
            raise _BoundedOperationTimeout(operation, stage, cancelled=True)
        except asyncio.CancelledError:
            # Shutdown may cancel the command itself.  Do not leave the DTX
            # operation running in the background; bounded cleanup is enough
            # here because the worker is already on its exit path.
            if not task.done():
                task.cancel()
                done, _ = await asyncio.wait({task}, timeout=self.CANCEL_GRACE)
                if task in done:
                    with suppress(BaseException):
                        task.result()
            raise

    async def _ensure_instrument(self):
        if self._sim is None:
            from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation

            self._sim = LocationSimulation(self._dvt)
            await self._sim.connect()
        return self._sim

    @staticmethod
    async def _close_provider(provider: Any, timeout: float, *, stage: str) -> None:
        """Close a DVT provider with a bound suitable for recovery."""
        close = getattr(provider, "__aexit__", None)
        if callable(close):
            result = close(None, None, None)
            if inspect.isawaitable(result):
                await _WorkerLocation._await_static_bounded(
                    result,
                    timeout,
                    operation="set",
                    stage=stage,
                )
            return
        close = getattr(provider, "close", None)
        if callable(close):
            result = close()
            if inspect.isawaitable(result):
                await _WorkerLocation._await_static_bounded(
                    result,
                    timeout,
                    operation="set",
                    stage=stage,
                )
            return
        raise RuntimeError("DVT provider has no async close operation")

    @staticmethod
    async def _await_static_bounded(
        awaitable: Awaitable[Any],
        timeout: float,
        *,
        operation: str,
        stage: str,
    ) -> Any:
        """Bound provider cleanup without requiring a ``_WorkerLocation``."""
        task = asyncio.ensure_future(awaitable)
        try:
            done, _ = await asyncio.wait({task}, timeout=max(0.0, float(timeout)))
            if task in done:
                return task.result()
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=_WorkerLocation.CANCEL_GRACE)
            if task not in done:
                raise _BoundedOperationTimeout(operation, stage, cancelled=False)
            with suppress(BaseException):
                task.result()
            raise _BoundedOperationTimeout(operation, stage, cancelled=True)
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
                done, _ = await asyncio.wait({task}, timeout=_WorkerLocation.CANCEL_GRACE)
                if task in done:
                    with suppress(BaseException):
                        task.result()
            raise

    async def _recover_dvt_service(self) -> tuple[bool, str, str | None]:
        """Replace only the DVT layer, never replaying the timed-out GPS.

        A fresh DvtProvider plus a fresh LocationSimulation channel handshake
        is the only probe used here.  It does not invoke ``set`` or ``clear``.
        Reusing the old ``DtxConnection`` would retain pymobiledevice3's
        cancelled pending reply, so it is explicitly forbidden.
        """
        if self._dvt_factory is None:
            return False, "dvt_rebuild_unavailable", "no_dvt_factory"

        old_dvt = self._dvt
        self._sim = None
        deadline = time.monotonic() + self.RECOVERY_BUDGET

        def remaining() -> float:
            return max(0.0, deadline - time.monotonic())

        if remaining() <= 0.0:
            return False, "recovery_budget_exhausted", "recovery_budget_exhausted"
        self._recovery_stage = "dvt_close"
        try:
            await self._close_provider(
                old_dvt,
                min(self.DVT_CLOSE_TIMEOUT, remaining()),
                stage="dvt_close",
            )
        except _BoundedOperationTimeout as exc:
            return False, "dvt_close_timeout", "cancellation_incomplete" if not exc.cancelled else "dvt_close_failed"
        except Exception:
            return False, "dvt_close_error", "dvt_close_failed"

        if remaining() <= 0.0:
            return False, "recovery_budget_exhausted", "recovery_budget_exhausted"
        self._recovery_stage = "dvt_rebuild"
        new_dvt: Any | None = None

        async def cleanup_replacement() -> None:
            if new_dvt is None:
                return
            with suppress(BaseException):
                remaining_timeout = min(self.DVT_CLOSE_TIMEOUT, remaining())
                if remaining_timeout > 0.0:
                    await self._close_provider(
                        new_dvt,
                        remaining_timeout,
                        stage="dvt_rebuild_cleanup",
                    )

        try:
            # The factory must create a new DvtProvider object.  This guards
            # against a test/adapter accidentally handing back the stale one.
            new_dvt = await self._await_bounded(
                self._dvt_factory(),
                min(self.DVT_REBUILD_TIMEOUT, remaining()),
                operation="set",
                stage="dvt_rebuild",
            )
            if new_dvt is None or new_dvt is old_dvt:
                return False, "dvt_rebuild_invalid", "same_provider"
            from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation

            new_sim = LocationSimulation(new_dvt)
            await self._await_bounded(
                new_sim.connect(),
                min(self.DVT_REBUILD_TIMEOUT, remaining()),
                operation="set",
                stage="dvt_channel_open",
            )
            if self._register_dvt is not None:
                self._register_dvt(new_dvt)
            self._dvt = new_dvt
            self._sim = new_sim
            self._recovery_stage = "dvt_rebuilt"
            self._recovery_ready = True
            return True, "dvt_rebuilt", None
        except _BoundedOperationTimeout as exc:
            await cleanup_replacement()
            return (
                False,
                exc.stage + "_timeout",
                "cancellation_incomplete" if not exc.cancelled else "dvt_rebuild_failed",
            )
        except asyncio.CancelledError:
            await cleanup_replacement()
            raise
        except Exception:
            await cleanup_replacement()
            return False, "dvt_rebuild_error", "dvt_rebuild_failed"

    def _set_telemetry(
        self,
        *,
        operation: str,
        started: float,
        stage: str,
        error_cause: str | None = None,
    ) -> None:
        self._last_operation = operation
        self._last_elapsed_ms = round(max(0.0, (time.monotonic() - started) * 1000.0), 1)
        self._last_stage = stage
        self._last_error_cause = error_cause

    def _timeout_from(
        self,
        exc: _BoundedOperationTimeout,
        *,
        started: float,
        recovery_stage: str,
        recoverable: bool,
        error_cause: str = "dvt_timeout",
        recovery_error_cause: str | None = None,
    ) -> _WorkerLocationTimeout:
        return _WorkerLocationTimeout(
            elapsed_ms=(time.monotonic() - started) * 1000.0,
            stage=exc.stage,
            error_cause=error_cause,
            cancellation_complete=exc.cancelled,
            recoverable=recoverable,
            recovery_stage=recovery_stage,
            recovery_error_cause=recovery_error_cause,
        )

    async def set(self, lat: float, lng: float) -> dict[str, Any]:
        async with self._lock:
            started = time.monotonic()
            self._recovery_stage = None
            self._recovery_ready = False
            async def write() -> None:
                sim = await self._ensure_instrument()
                await sim.set(lat, lng)

            try:
                await self._await_bounded(
                    write(),
                    self.SET_TIMEOUT,
                    operation="set",
                    stage="dvt_write",
                )
            except _BoundedOperationTimeout as exc:
                # The device may have accepted the request before its reply
                # stalled.  Never retry the old coordinates.  A fresh channel
                # can only be prepared for a later, caller-supplied request.
                if not exc.cancelled:
                    self._set_telemetry(
                        operation="set",
                        started=started,
                        stage=exc.stage,
                        error_cause="dvt_timeout_cancellation_incomplete",
                    )
                    raise self._timeout_from(
                        exc,
                        started=started,
                        recovery_stage="dvt_write_cancel_incomplete",
                        recoverable=False,
                        error_cause="dvt_timeout_cancellation_incomplete",
                        recovery_error_cause="cancellation_incomplete",
                    ) from exc
                recovered, recovery_stage, recovery_error = await self._recover_dvt_service()
                self._set_telemetry(
                    operation="set",
                    started=started,
                    stage=exc.stage,
                    error_cause="dvt_timeout",
                )
                raise self._timeout_from(
                    exc,
                    started=started,
                    recovery_stage=recovery_stage,
                    recoverable=recovered,
                    recovery_error_cause=recovery_error,
                ) from exc
            self._active = True
            self._last_position = {"lat": float(lat), "lng": float(lng)}
            self._last_set_at = time.time()
            self._set_telemetry(
                operation="set",
                started=started,
                stage="dvt_write_ack",
            )
            return self.status()

    async def clear(self, *, strict: bool = True) -> dict[str, Any]:
        async with self._lock:
            started = time.monotonic()
            self._recovery_stage = None
            self._recovery_ready = False
            if not self._active:
                self._set_telemetry(
                    operation="clear",
                    started=started,
                    stage="already_inactive",
                )
                return self.status()
            try:
                sim = await self._ensure_instrument()
                await self._await_bounded(
                    sim.clear(),
                    self.CLEAR_TIMEOUT,
                    operation="clear",
                    stage="dvt_clear",
                )
                self._set_telemetry(
                    operation="clear",
                    started=started,
                    stage="dvt_clear_ack",
                )
            except Exception as exc:
                self._set_telemetry(
                    operation="clear",
                    started=started,
                    stage="dvt_clear",
                    error_cause=_error_cause(exc, operation="clear"),
                )
                if strict:
                    raise
                logger.warning("best-effort worker location clear failed", exc_info=True)
            self._active = False
            return self.status()

    def status(self) -> dict[str, Any]:
        return {
            "active": bool(self._active),
            "last_position": self._last_position,
            "last_set_at": self._last_set_at,
            "location_last_operation": self._last_operation,
            "location_last_elapsed_ms": self._last_elapsed_ms,
            "location_last_error_cause": self._last_error_cause,
            "location_stage": self._last_stage,
            "location_recovery_stage": self._recovery_stage,
            "location_recovery_ready": self._recovery_ready,
        }


async def _enter_dvt_provider(provider: Any) -> Any:
    """Enter a DVT provider and close it if entry is interrupted.

    ``DtxServiceProvider.connect`` in pymobiledevice3 catches ordinary
    exceptions from its handshake, but ``asyncio.CancelledError`` is a
    ``BaseException`` and can interrupt ``__aenter__`` before the provider is
    returned to the caller.  Keep that partially-open provider from escaping
    the factory.  Cleanup is best-effort and bounded; a caller that needs a
    hard guarantee still tears down the worker when cleanup itself resists
    cancellation.
    """
    try:
        entered = provider.__aenter__()
        if inspect.isawaitable(entered):
            return await entered
        return entered
    except BaseException:
        with suppress(BaseException):
            cleanup = provider.__aexit__(None, None, None)
            if inspect.isawaitable(cleanup):
                await _WorkerLocation._await_static_bounded(
                    cleanup,
                    _WorkerLocation.DVT_CLOSE_TIMEOUT,
                    operation="set",
                    stage="dvt_factory_cleanup",
                )
        raise


class WifiTunnelWorker:
    """Child-process implementation for one RemotePairing endpoint."""

    def __init__(self, udid: str | None = None, ip: str | None = None, port: int | None = None) -> None:
        self.udid = udid
        self.ip = ip
        self.port = int(port) if port is not None else None
        self.protocol = _WorkerProtocol()
        self.stop_event = asyncio.Event()
        self._location: _WorkerLocation | None = None
        self._state = "starting"
        self._last_error: str | None = None
        self._context: AsyncExitStack | None = None
        self._rsd: Any | None = None
        self._info: dict[str, Any] = {}
        self._heartbeat: dict[str, Any] = {
            "heartbeat_probe": "rsd_get_date",
            "heartbeat_transport_alive": None,
            "heartbeat_last_probe_unix": None,
            "heartbeat_last_success_unix": None,
            "heartbeat_latency_ms": None,
            "heartbeat_error_cause": None,
        }
        self._parent_pid = os.getppid()
        # Set only when an in-flight native awaitable ignores cancellation.
        # The command loop then closes the transport and exits the child
        # instead of allowing that task to overlap a later command or stall
        # asyncio.run()'s shutdown cancellation.
        self._hard_teardown_required = False
        self._last_operation_telemetry: dict[str, Any] = {
            "worker_operation": None,
            "worker_elapsed_ms": None,
            "worker_error_cause": None,
            "worker_stage": None,
        }

    async def _send_event(self, event: str, **payload: Any) -> None:
        await self.protocol.send({"event": event, **payload})

    def _finish_operation(
        self,
        operation: str,
        started: float,
        *,
        stage: str,
        error_cause: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record bounded, non-sensitive command telemetry."""
        telemetry: dict[str, Any] = {
            "worker_operation": str(operation),
            "worker_elapsed_ms": round(max(0.0, (time.monotonic() - started) * 1000.0), 1),
            "worker_error_cause": error_cause,
            "worker_stage": str(stage),
        }
        if extra:
            # Only callers in this module provide already-sanitised primitive
            # values. Keep the payload additive and JSON-safe.
            telemetry.update(
                {
                    key: value
                    for key, value in extra.items()
                    if key != "worker_telemetry"
                }
            )
        telemetry["worker_telemetry"] = {
            key.removeprefix("worker_"): value
            for key, value in telemetry.items()
            if key.startswith("worker_") and key != "worker_telemetry"
        }
        self._last_operation_telemetry = telemetry
        return telemetry

    async def _watch_parent(self) -> None:
        """Stop if the backend disappears without closing our stdin pipe."""
        while not self.stop_event.is_set():
            await asyncio.sleep(0.5)
            if os.getppid() == self._parent_pid:
                continue
            logger.warning("backend parent exited; stopping WiFi worker")
            self.stop_event.set()
            # A RemotePairing handshake can be stuck in native/network code
            # and never observe stop_event. Give normal cleanup a short grace
            # period, then guarantee that an orphan worker cannot persist.
            await asyncio.sleep(5.0)
            os._exit(0)

    async def _connect(self) -> tuple[Any, Any]:
        import pymobiledevice3.remote.tunnel_service as tunnel_service
        from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
        from pymobiledevice3.remote.tunnel_service import (
            create_core_device_tunnel_service_using_remotepairing,
        )
        from pymobiledevice3.remote.userspace_tunnel import UserspaceDialPlane
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider

        if not self.udid or not self.ip or self.port is None:
            raise RuntimeError("worker start command is missing udid/ip/port")

        service = await create_core_device_tunnel_service_using_remotepairing(
            self.udid,
            self.ip,
            self.port,
            autopair=True,
        )
        stack = AsyncExitStack()
        try:
            await stack.__aenter__()
            stack.push_async_callback(service.close)

            # This module is imported in a fresh process, so its singleton is
            # independent from every other phone and from the backend's USB
            # connection.  Keep the flag local to this process only.
            tunnel_service.USE_USERSPACE_TUNNEL = True
            tunnel = await stack.enter_async_context(service.start_tcp_tunnel())
            tun = tunnel.client.tun
            tun.set_peer(tunnel.address)
            dial_plane = await stack.enter_async_context(
                UserspaceDialPlane(tun, tunnel.address)
            )
            # The dial plane already owns a private 0700 unix-socket relay.
            # A second LocWarp child can borrow that relay to open WDA/DVT
            # service connections without creating a competing iPhone
            # tunnel.  Keep this capability private to the parent process;
            # it is stripped from every public tunnel-status payload.
            relay_dir = getattr(dial_plane, "_socket_dir", None)
            controller_relay_socket = None
            if isinstance(relay_dir, str) and relay_dir:
                candidate = Path(relay_dir) / "relay.sock"
                if candidate.exists():
                    from core.wda_relay import WdaRelay
                    from core.wda_tcp_dialer import WdaTcpDialer
                    try:
                        await stack.enter_async_context(
                            WdaRelay(tun, tunnel.address, Path(relay_dir) / "wda.sock",
                                     connector=WdaTcpDialer(tun.addr, tunnel.address))
                        )
                        controller_relay_socket = str(candidate)
                    except (OSError, ValueError):
                        # Auxiliary phone control cannot take GPS offline.
                        # The Petal client will report relay_unavailable.
                        logger.warning("WDA relay unavailable; GPS tunnel remains enabled")
            controller_relay_token = None
            if relay_dir is None:
                # Windows: the dial plane relays over loopback TCP and has no
                # private socket directory.  Serve the same two relays on
                # 127.0.0.1, each gated by a fresh per-tunnel token.
                from core import loopback_relay
                from core.wda_relay import WdaRelay
                from core.wda_tcp_dialer import WdaTcpDialer
                token = secrets.token_bytes(loopback_relay.TOKEN_BYTES)
                try:
                    general = await stack.enter_async_context(
                        loopback_relay.DialRelay(dial_plane.dial, str(tunnel.address), token))
                    wda = await stack.enter_async_context(
                        WdaRelay(tun, tunnel.address, None,
                                 connector=WdaTcpDialer(tun.addr, tunnel.address), token=token))
                    controller_relay_socket = loopback_relay.describe(general.port, wda.port)
                    controller_relay_token = token.hex()
                except (OSError, ValueError):
                    logger.warning("Loopback controller relay unavailable; GPS tunnel remains enabled")
            rsd = RemoteServiceDiscoveryService(
                (tunnel.address, tunnel.port),
                open_connection=dial_plane.dial,
            )
            stack.push_async_callback(rsd.close)
            await rsd.connect()

            properties = (getattr(rsd, "peer_info", None) or {}).get("Properties", {})
            actual_udid = str(properties.get("UniqueDeviceID") or getattr(rsd, "udid", ""))
            if not actual_udid:
                raise RuntimeError("RemotePairing did not return a device identity")
            if actual_udid.lower() != self.udid.lower():
                raise RuntimeError(
                    "RemotePairing identity mismatch: requested "
                    f"{_short_device_id(self.udid)}, got {_short_device_id(actual_udid)}"
                )
            # Preserve the device's canonical identifier for the parent
            # registry and later per-UDID engine lookups (the candidate may
            # differ only by case/separator formatting).
            self.udid = actual_udid
            ios_version = str(properties.get("OSVersion") or "0.0")
            all_values = getattr(rsd, "all_values", None) or {}
            device_name = str(all_values.get("DeviceName") or properties.get("DeviceClass") or "iPhone")

            # Open DVT in the worker.  The main process receives only the
            # WorkerLocationService proxy, never this RSD object.
            dvt = DvtProvider(rsd)
            await _enter_dvt_provider(dvt)

            # Keep one exit callback whose target can be swapped after a
            # timeout recovery.  Pushing every replacement would retain an
            # unbounded chain of already-closed providers until worker exit.
            active_dvt: dict[str, Any | None] = {"provider": dvt}

            async def close_active_dvt() -> None:
                provider = active_dvt.pop("provider", None)
                if provider is not None:
                    await provider.__aexit__(None, None, None)

            stack.push_async_callback(close_active_dvt)
            self._context = stack
            self._rsd = rsd

            location_kwargs: dict[str, Any] = {}
            if ENABLE_LOCAL_DVT_RECOVERY:
                async def fresh_dvt() -> Any:
                    """Open a new DVT transport over the still-live RSD only."""
                    replacement = DvtProvider(rsd)
                    return await _enter_dvt_provider(replacement)

                def register_dvt(provider: Any) -> None:
                    # The replacement is now owned by the single exit
                    # callback. The previous provider has already been
                    # closed by _WorkerLocation before this callback runs.
                    active_dvt["provider"] = provider

                location_kwargs = {
                    "dvt_factory": fresh_dvt,
                    "register_dvt": register_dvt,
                }
            self._location = _WorkerLocation(dvt, **location_kwargs)
            self._info = {
                "udid": self.udid,
                "name": device_name,
                "ios_version": ios_version,
                "rsd_address": str(tunnel.address),
                "rsd_port": tunnel.port,
                "interface": getattr(tunnel, "interface", None),
                "protocol": str(getattr(tunnel, "protocol", "tcp")),
                "worker_pid": os.getpid(),
                "controller_relay_socket": controller_relay_socket,
                "controller_relay_token": controller_relay_token,
            }
            return tunnel, rsd
        except BaseException:
            with suppress(Exception):
                await stack.aclose()
            raise

    async def _probe_transport_date(self) -> None:
        """Use a short-lived control stream on the existing tunnel.

        The main RSD/lockdown connection can expire while DVT still delivers
        GPS. Never reconnect or close that GPS-owning provider as a heartbeat
        repair. A fresh RSD handshake proves identity, reads time, then closes
        only the probe's own streams. The caller bounds the whole operation.
        """
        from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
        if self._rsd is None:
            raise ConnectionError("RSD transport is unavailable")
        probe = RemoteServiceDiscoveryService(
            self._rsd.service.address, open_connection=self._rsd.open_connection,
        )
        try:
            await probe.connect()
            if str(probe.udid).casefold() != str(self.udid).casefold():
                raise ConnectionError("heartbeat identity mismatch")
            await probe.get_date()
        finally:
            await asyncio.wait_for(probe.close(), .3)

    async def _handle_command(self, command: dict[str, Any]) -> bool:
        """Handle a command. Return False when the worker should exit."""
        request_id = command.get("id")
        op = command.get("op")
        operation = str(op or "unknown")
        started = time.monotonic()

        async def reply(
            ok: bool,
            *,
            stage: str,
            error_cause: str | None = None,
            telemetry_extra: dict[str, Any] | None = None,
            **payload: Any,
        ) -> None:
            telemetry = self._finish_operation(
                operation,
                started,
                stage=stage,
                error_cause=error_cause,
                extra=telemetry_extra,
            )
            response: dict[str, Any] = {"id": request_id, "ok": ok}
            response.update(payload)
            response.update(telemetry)
            await self.protocol.send(response)

        try:
            if op == "shutdown":
                await reply(True, stage="shutdown_ack", state="stopping")
                self.stop_event.set()
                return False
            if op == "health":
                location = self._location.status() if self._location is not None else {}
                last_ack = location.get("last_set_at")
                # A recently ACKed GPS command is already an end-to-end
                # heartbeat. Do not add a competing lockdown request while
                # walking. Expose the evidence type instead of pretending
                # that a get_date probe was performed.
                fresh_gps = (
                    location.get("active") is True
                    and isinstance(last_ack, (int, float)) and not isinstance(last_ack, bool)
                    and 0 <= time.time() - last_ack < 3
                )
                if fresh_gps:
                    self._heartbeat.update({
                        "heartbeat_probe": "gps_ack",
                        "heartbeat_transport_alive": True,
                        "heartbeat_last_probe_unix": time.time(),
                        "heartbeat_last_success_unix": last_ack,
                        "heartbeat_latency_ms": location.get("location_last_elapsed_ms"),
                        "heartbeat_error_cause": None,
                    })
                elif bool(command.get("probe_transport", True)) or self._heartbeat.get("heartbeat_probe") == "gps_ack":
                    probe_started = time.monotonic()
                    probe_wall = time.time()
                    self._heartbeat["heartbeat_probe"] = "rsd_get_date"
                    try:
                        await asyncio.wait_for(self._probe_transport_date(), timeout=1.0)
                        self._heartbeat.update({
                            "heartbeat_transport_alive": True,
                            "heartbeat_last_probe_unix": probe_wall,
                            "heartbeat_last_success_unix": time.time(),
                            "heartbeat_latency_ms": round(max(0.0, (time.monotonic() - probe_started) * 1000.0), 1),
                            "heartbeat_error_cause": None,
                        })
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self._heartbeat.update({
                            "heartbeat_transport_alive": False,
                            "heartbeat_last_probe_unix": probe_wall,
                            "heartbeat_latency_ms": None,
                            "heartbeat_error_cause": _error_cause(exc, operation="health"),
                        })
                await reply(True, stage="transport_heartbeat", **self.status())
                return True
            if op == "set":
                if self._location is None:
                    raise RuntimeError("location service is not ready")
                lat = float(command["lat"])
                lng = float(command["lng"])
                if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
                    raise ValueError("coordinates out of range")
                result = await self._location.set(lat, lng)
                # A fresh, acknowledged request is new evidence.  Do not
                # keep the previous timeout reason greenlighting a stale
                # diagnostics error after recovery.
                self._last_error = None
                await reply(
                    True,
                    stage="location_ack",
                    telemetry_extra={
                        "worker_recovery_stage": None,
                        "worker_recovery_ready": False,
                        "worker_write_outcome": "ack",
                    },
                    **result,
                )
                await self._send_event(
                    "health",
                    state="healthy",
                    active=True,
                    **self._last_operation_telemetry,
                )
                return True
            if op in ("clear", "restore"):
                if self._location is not None:
                    result = await self._location.clear(strict=bool(command.get("strict", True)))
                else:
                    result = {}
                self._last_error = None
                await reply(
                    True,
                    stage="location_clear_ack",
                    telemetry_extra={
                        "worker_recovery_stage": None,
                        "worker_recovery_ready": False,
                        "worker_write_outcome": "ack",
                    },
                    **result,
                )
                return True
            raise ValueError(f"unknown worker operation: {op!r}")
        except asyncio.CancelledError:
            raise
        except _WorkerLocationTimeout as exc:
            self._last_error = str(exc)
            if (
                not exc.cancellation_complete
                or exc.recovery_error_cause == "cancellation_incomplete"
            ):
                self._hard_teardown_required = True
            await reply(
                False,
                stage=exc.stage,
                error_cause=exc.error_cause,
                telemetry_extra=exc.telemetry(),
                error=self._last_error,
                state=self._state,
            )
            telemetry = dict(self._last_operation_telemetry)
            if exc.recoverable:
                # The old DTX channel was closed and a fresh one passed its
                # channel handshake.  The failed request remains failed: its
                # device-side outcome is unknown, so only a later caller
                # request may write a new coordinate.
                await self._send_event(
                    "health",
                    state="recovering",
                    recovered=False,
                    phase=exc.recovery_stage,
                    error=self._last_error,
                    **telemetry,
                )
                return True
            await self._send_event(
                "tunnel_lost",
                reason=self._last_error,
                phase=exc.recovery_stage,
                **telemetry,
            )
            self.stop_event.set()
            return False
        except Exception as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            await reply(
                False,
                stage="command_error",
                error_cause=_error_cause(exc, operation=operation),
                error=self._last_error,
                state=self._state,
            )
            # A transport error means this worker's RSD is no longer safe to
            # reuse. Exit so the parent's per-device watchdog can rebuild it;
            # non-transport input errors stay recoverable.
            if _is_transport_error(exc):
                await self._send_event(
                    "tunnel_lost",
                    reason=self._last_error,
                    phase="command_error",
                    **self._last_operation_telemetry,
                )
                self.stop_event.set()
                return False
            return True

    def status(self) -> dict[str, Any]:
        location = self._location.status() if self._location is not None else {}
        public_info = {
            key: value for key, value in self._info.items()
            if key not in PRIVATE_RELAY_KEYS
        }
        return {
            "udid": self.udid,
            "state": self._state,
            "ready": self._state == "ready",
            "last_error": self._last_error,
            **self._last_operation_telemetry,
            **location,
            **public_info,
            **self._heartbeat,
        }

    async def _read_stdin(self, queue: asyncio.Queue[dict[str, Any] | None]) -> None:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                await queue.put(None)
                return
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("ignoring malformed worker command")
                continue
            if isinstance(value, dict):
                await queue.put(value)

    async def run(self) -> int:
        command_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        reader_task: asyncio.Task | None = None
        closed_task: asyncio.Task | None = None
        parent_task: asyncio.Task | None = None
        try:
            # Source/frozen parents send the target over stdin after spawn so
            # no UDID or LAN address appears in process listings.  Optional
            # CLI values remain supported for manual diagnostics.
            reader_task = asyncio.create_task(self._read_stdin(command_queue))
            parent_task = asyncio.create_task(self._watch_parent())
            if not (self.udid and self.ip and self.port is not None):
                initial = await command_queue.get()
                if initial is None or initial.get("op") != "start":
                    raise RuntimeError("worker requires an initial start command")
                try:
                    self.udid = str(initial["udid"])
                    self.ip = str(initial["ip"])
                    self.port = int(initial["port"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise RuntimeError("worker start command has invalid udid/ip/port") from exc

            tunnel, _rsd = await self._connect()
            self._state = "ready"
            await self._send_event("ready", **self._info)

            wait_closed = getattr(getattr(tunnel, "client", None), "wait_closed", None)
            if callable(wait_closed):
                closed_task = asyncio.create_task(wait_closed())

            while not self.stop_event.is_set():
                command_task = asyncio.create_task(command_queue.get())
                waiters = [command_task]
                if closed_task is not None:
                    waiters.append(closed_task)
                done, pending = await asyncio.wait(
                    waiters,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if closed_task is not None and closed_task in done:
                    # The command waiter is per-iteration and must be
                    # cancelled when the socket wins.  The long-lived
                    # ``closed_task`` must stay alive when a command wins;
                    # cancelling it here would make the next command look
                    # like an immediate tunnel death.
                    if command_task in pending:
                        command_task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await command_task
                    if not self.stop_event.is_set():
                        await self._send_event("tunnel_lost", reason="underlying tunnel socket closed")
                    return 2
                command = command_task.result()
                if command is None:
                    self.stop_event.set()
                    break
                if not await self._handle_command(command):
                    break
            return 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            self._state = "error"
            with suppress(Exception):
                await self._send_event("error", error=self._last_error)
            return 1
        finally:
            self._state = "stopped"
            for task in (reader_task, closed_task, parent_task):
                if task is not None and not task.done():
                    task.cancel()
            for task in (reader_task, closed_task, parent_task):
                if task is not None:
                    with suppress(asyncio.CancelledError, Exception):
                        await task
            if self._context is not None:
                try:
                    await _WorkerLocation._await_static_bounded(
                        self._context.aclose(),
                        5.0,
                        operation="shutdown",
                        stage="worker_context_close",
                    )
                except _BoundedOperationTimeout:
                    # A context close that ignores cancellation is the same
                    # hard boundary as a stuck DTX write: do not allow the
                    # event loop's global shutdown to wait for it forever.
                    self._hard_teardown_required = True
                except Exception:
                    pass
            if self._hard_teardown_required:
                # The pending native awaitable has already exceeded its
                # cancellation bound.  Do not let asyncio.run() wait for it
                # indefinitely during global task shutdown.
                os._exit(2)


def _configure_worker_logging() -> None:
    # stdout is reserved for JSONL.  Keep useful diagnostics in the parent's
    # stderr pipe and never let a logging handler corrupt protocol framing.
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        force=True,
    )


def _tls_psk_supported() -> bool:
    # The Wi-Fi RSD tunnel handshakes with TLS-PSK, which Python exposes only
    # from 3.13.  A backend frozen with 3.12 passes every other check and
    # then fails on the phone with "SSLError: NO_CIPHERS_AVAILABLE".
    return hasattr(ssl.SSLContext, "set_psk_client_callback")


def worker_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LocWarp one-device Wi-Fi worker")
    parser.add_argument("--wifi-worker", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    # Device identity/address are deliberately supplied through stdin after
    # spawn.  Keeping them out of argv prevents another local user from
    # learning the target iPhone/IP with ps while workers are running.
    parser.add_argument("--udid")
    parser.add_argument("--ip")
    parser.add_argument("--port", type=int)
    args = parser.parse_args(argv)
    if args.self_test:
        # Frozen-package smoke check: proves main.py dispatched into the
        # worker entrypoint, that JSONL stdout remains parseable and that the
        # frozen interpreter can do the tunnel's TLS-PSK handshake, without
        # touching pairing records, the network, or a connected phone.
        psk = _tls_psk_supported()
        sys.stdout.buffer.write(_json_line(
            {"ok": psk, "mode": "wifi-worker", "protocol": 1, "tls_psk": psk}))
        sys.stdout.buffer.flush()
        return 0 if psk else 1
    _configure_worker_logging()
    worker = WifiTunnelWorker(args.udid, args.ip, args.port)
    return asyncio.run(worker.run())


class WifiWorkerLocationService(LocationService):
    """Parent-side LocationService-compatible proxy for one worker."""

    def __init__(self, runner: "WifiWorkerRunner") -> None:
        self._runner = runner
        self._active = False
        self._last_position: dict[str, float] | None = None
        self._health_callback = None

    def set_health_callback(self, callback) -> None:
        """Match DvtLocationService's health observer contract."""
        self._health_callback = callback

    async def _notify_health(self, state: str, **details: Any) -> None:
        callback = self._health_callback
        if callback is None:
            return
        try:
            await callback(state, details)
        except Exception:
            logger.debug("worker location health callback failed", exc_info=True)

    async def set(self, lat: float, lng: float) -> None:
        try:
            result = await self._runner.request("set", {"lat": float(lat), "lng": float(lng)})
        except WifiWorkerRequestError as exc:
            details = {
                "reason": str(exc.telemetry.get("worker_error_cause") or type(exc).__name__),
                "phase": str(exc.telemetry.get("worker_stage") or "worker_proxy"),
                **{
                    key.removeprefix("worker_"): value
                    for key, value in exc.telemetry.items()
                    if key.startswith("worker_") and key not in {
                        "worker_operation",
                        "worker_error_cause",
                        "worker_telemetry",
                    }
                },
            }
            # The failed write may already have reached iOS.  Mark the
            # attempt as recovering but never replay its coordinates here.
            await self._notify_health("recovering", **details)
            reason = (
                DeviceLostError.REASON_LOCKDOWN_DEAD
                if exc.recoverable
                else DeviceLostError.REASON_TUNNEL_DEAD
            )
            failure = DeviceLostError(
                f"WiFi worker location write failed: {exc}",
                reason=reason,
            )
            # Additive attributes let the API/session layer preserve the
            # recovery decision without expanding the DeviceLostError wire
            # contract or copying any coordinate/device secrets.
            failure.worker_recovery_ready = exc.recoverable
            failure.worker_telemetry = dict(exc.telemetry)
            raise failure from exc
        except Exception as exc:
            await self._notify_health(
                "recovering",
                reason=type(exc).__name__,
                phase="worker_proxy",
            )
            if isinstance(exc, DeviceLostError):
                raise
            # The API recovery path is keyed on DeviceLostError.  Keep input
            # validation errors local, but classify a dead child/pipe as a
            # tunnel failure so the per-UDID watchdog can rebuild this worker.
            if not isinstance(exc, ValueError):
                raise DeviceLostError(
                    f"WiFi worker location write failed: {exc}",
                    reason=DeviceLostError.REASON_TUNNEL_DEAD,
                ) from exc
            raise
        self._active = True
        self._last_position = {"lat": float(lat), "lng": float(lng)}
        if isinstance(result, dict) and result.get("last_position"):
            self._last_position = result["last_position"]
        await self._notify_health("healthy", recovered=False)

    async def clear(self, *, strict: bool = True) -> None:
        try:
            await self._runner.request("clear", {"strict": bool(strict)})
        except Exception as exc:
            if strict and not isinstance(exc, ValueError):
                raise DeviceLostError(
                    f"WiFi worker location clear failed: {exc}",
                    reason=DeviceLostError.REASON_TUNNEL_DEAD,
                ) from exc
            raise
        self._active = False

    async def health(self) -> dict[str, Any]:
        try:
            result = await self._runner.request("health", {})
        except Exception as exc:
            if not isinstance(exc, DeviceLostError):
                raise DeviceLostError(
                    f"WiFi worker health check failed: {exc}",
                    reason=DeviceLostError.REASON_TUNNEL_DEAD,
                ) from exc
            raise
        if isinstance(result, dict):
            self._active = bool(result.get("active", self._active))
        return result


class WifiWorkerRunner:
    """Parent controller for one frozen/source worker process."""

    REQUEST_TIMEOUT = 8.0
    STOP_TIMEOUT = 3.0
    TRANSPORT_HEARTBEAT_INTERVAL = 5.0

    def __init__(self) -> None:
        self.info: dict[str, Any] | None = None
        self.controller_relay: dict[str, Any] | None = None
        self.rsd: None = None  # Deliberately no cross-process RSD object.
        self.tun: None = None
        self.task: asyncio.Task | None = None
        self.process: asyncio.subprocess.Process | None = None
        self.target_ip: str | None = None
        self.target_port: int | None = None
        self.udid: str | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._request_lock = asyncio.Lock()
        self._sequence = 0
        self._ready: asyncio.Future | None = None
        self._stopping = False
        # Read-only observations consumed by /api/diagnostics/system. These
        # wall-clock timestamps describe worker protocol traffic for the API
        # age display; they do not trigger an extra health probe.
        self.last_event_at_unix: float | None = None
        self.last_health_at_unix: float | None = None
        self.last_worker_state: str | None = None
        self.last_worker_error: str | None = None
        self.last_worker_operation: str | None = None
        self.last_worker_elapsed_ms: float | None = None
        self.last_worker_error_cause: str | None = None
        self.last_worker_stage: str | None = None
        self.last_worker_recovery_stage: str | None = None
        self.last_worker_recovery_ready: bool | None = None
        self.last_worker_telemetry: dict[str, Any] = {}
        self.last_health_result: dict[str, Any] | None = None
        self._last_transport_probe_mono: float | None = None
        # Multiple cleanup owners exist (API teardown, DeviceManager, and
        # lifespan shutdown). Serialize them so concurrent stop() callers do
        # not race on stdin/process handles or clear state while the first
        # caller is still waiting for the child.
        self._stop_lock = asyncio.Lock()
        self.location_service = WifiWorkerLocationService(self)

    async def _notify_health(self, state: str, **details: Any) -> None:
        await self.location_service._notify_health(state, **details)

    def is_running(self) -> bool:
        return self.task is not None and not self.task.done() and self.process is not None and self.process.returncode is None

    @staticmethod
    def _consume_task_result(task: asyncio.Task) -> None:
        with suppress(asyncio.CancelledError, Exception):
            task.exception()

    def _observe_worker_message(self, message: dict[str, Any]) -> None:
        """Cache only primitive worker telemetry for diagnostics/callbacks."""
        telemetry: dict[str, Any] = {}
        nested = message.get("worker_telemetry")
        if isinstance(nested, dict):
            for key, value in nested.items():
                if isinstance(key, str):
                    telemetry[key if key.startswith("worker_") else f"worker_{key}"] = value
        for key in (
            "worker_operation",
            "worker_elapsed_ms",
            "worker_error_cause",
            "worker_stage",
            "worker_recovery_stage",
            "worker_recovery_ready",
            "worker_write_outcome",
            "worker_cancellation_complete",
            "worker_recovery_error_cause",
        ):
            if key in message:
                telemetry[key] = message[key]
        safe: dict[str, Any] = {}
        for key, value in telemetry.items():
            if not isinstance(key, str) or not key.startswith("worker_"):
                continue
            if value is None or isinstance(value, (str, bool, int, float)):
                safe[key] = value
        if not safe:
            return
        self.last_worker_telemetry = dict(safe)
        operation = safe.get("worker_operation")
        if isinstance(operation, str):
            self.last_worker_operation = operation
        elif "worker_operation" in safe:
            self.last_worker_operation = None
        elapsed = safe.get("worker_elapsed_ms")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            self.last_worker_elapsed_ms = float(elapsed)
        elif "worker_elapsed_ms" in safe:
            self.last_worker_elapsed_ms = None
        cause = safe.get("worker_error_cause")
        if isinstance(cause, str):
            self.last_worker_error_cause = cause
        elif "worker_error_cause" in safe:
            self.last_worker_error_cause = None
        stage = safe.get("worker_stage")
        if isinstance(stage, str):
            self.last_worker_stage = stage
        elif "worker_stage" in safe:
            self.last_worker_stage = None
        recovery_stage = safe.get("worker_recovery_stage")
        if isinstance(recovery_stage, str):
            self.last_worker_recovery_stage = recovery_stage
        elif "worker_recovery_stage" in safe:
            self.last_worker_recovery_stage = None
        recovery_ready = safe.get("worker_recovery_ready")
        if isinstance(recovery_ready, bool):
            self.last_worker_recovery_ready = recovery_ready
        elif "worker_recovery_ready" in safe:
            self.last_worker_recovery_ready = None

    @staticmethod
    def _command(udid: str, ip: str, port: int) -> tuple[list[str], str | None]:
        if getattr(sys, "frozen", False):
            return [sys.executable, "--wifi-worker"], None
        backend_dir = Path(__file__).resolve().parents[1]
        # Execute main.py so source mode has the same CLI contract as a
        # frozen executable. main.py dispatches --wifi-worker before starting
        # FastAPI, while its directory supplies absolute backend imports.
        return [sys.executable, str(backend_dir / "main.py"), "--wifi-worker"], str(backend_dir)

    async def _send(self, payload: dict[str, Any]) -> None:
        proc = self.process
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise RuntimeError("WiFi worker process is not running")
        proc.stdin.write(_json_line(payload))
        await proc.stdin.drain()

    async def request(self, op: str, payload: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        async with self._request_lock:
            if not self.is_running():
                raise RuntimeError("WiFi worker process is not running")
            self._sequence += 1
            request_id = self._sequence
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            self._pending[request_id] = future
            try:
                await self._send({"id": request_id, "op": op, **payload})
                try:
                    result = await asyncio.wait_for(future, timeout=timeout or self.REQUEST_TIMEOUT)
                except asyncio.TimeoutError:
                    # A command that outlives its bound can leave the child
                    # parked inside a dead RemoteXPC call.  Tear down the
                    # worker so the normal per-UDID watchdog/reconnect path
                    # can create a clean RSD/DVT session rather than queueing
                    # more writes behind the stuck one.
                    logger.warning("WiFi worker %s command %s timed out; stopping child", _short_device_id(self.udid), op)
                    await self.stop()
                    raise
                if isinstance(result, dict):
                    self._observe_worker_message(result)
                    observed_at = time.time()
                    self.last_event_at_unix = observed_at
                    if op == "health":
                        self.last_health_at_unix = observed_at
                    state = result.get("state")
                    if isinstance(state, str) and state:
                        self.last_worker_state = state
                    error = result.get("last_error") or result.get("error")
                    if isinstance(error, str) and error:
                        self.last_worker_error = error
                    elif result.get("ok", False):
                        # A successful response is fresh evidence that a
                        # previous transient worker error is no longer the
                        # current terminal reason.
                        self.last_worker_error = None
                if not result.get("ok", False):
                    raise WifiWorkerRequestError(
                        result.get("error", f"worker {op} failed"),
                        operation=op,
                        telemetry=self.last_worker_telemetry,
                    )
                return result
            finally:
                self._pending.pop(request_id, None)

    async def health(self) -> dict[str, Any]:
        """Probe worker/RSD liveness without queueing behind a GPS write."""
        if self._request_lock.locked():
            result = {
                "ok": True,
                "state": "busy",
                "ready": self.is_running(),
                "heartbeat_busy": True,
                "heartbeat_transport_alive": None,
            }
            self.last_health_result = result
            return result
        now = time.monotonic()
        probe_transport = (
            self._last_transport_probe_mono is None
            or now - self._last_transport_probe_mono >= self.TRANSPORT_HEARTBEAT_INTERVAL
            or (
                self.last_health_result is not None
                and self.last_health_result.get("heartbeat_transport_alive") is False
            )
        )
        result = await self.request("health", {"probe_transport": probe_transport}, timeout=2.0)
        if probe_transport:
            self._last_transport_probe_mono = now
        self.last_health_result = dict(result)
        return result

    async def _read_stdout(self) -> None:
        proc = self.process
        if proc is None or proc.stdout is None:
            return
        try:
            async for raw in proc.stdout:
                try:
                    message = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    logger.warning("Ignoring malformed WiFi worker output for %s", _short_device_id(self.udid))
                    continue
                if not isinstance(message, dict):
                    continue
                self._observe_worker_message(message)
                request_id = message.get("id")
                if isinstance(request_id, int):
                    future = self._pending.get(request_id)
                    if future is not None and not future.done():
                        future.set_result(message)
                    continue
                event = message.get("event")
                if event == "ready":
                    self.last_event_at_unix = time.time()
                    self.last_worker_state = "ready"
                    relay_socket = message.get("controller_relay_socket")
                    rsd_address = message.get("rsd_address")
                    rsd_port = message.get("rsd_port")
                    if (isinstance(relay_socket, str) and relay_socket
                            and isinstance(rsd_address, str) and rsd_address
                            and type(rsd_port) is int and 1 <= rsd_port <= 65535):
                        self.controller_relay = {
                            "relay_socket": relay_socket,
                            "rsd_address": rsd_address,
                            "rsd_port": rsd_port,
                            "udid": message.get("udid"),
                        }
                        relay_token = message.get("controller_relay_token")
                        if isinstance(relay_token, str) and relay_token:
                            self.controller_relay["relay_token"] = relay_token
                    else:
                        self.controller_relay = None
                    self.info = {
                        k: v for k, v in message.items()
                        if k != "event" and k not in PRIVATE_RELAY_KEYS
                    }
                    if self._ready is not None and not self._ready.done():
                        self._ready.set_result(self.info)
                elif event in ("error", "tunnel_lost"):
                    reason = message.get("error") or message.get("reason") or event
                    self.last_event_at_unix = time.time()
                    self.last_worker_state = "error" if event == "error" else "lost"
                    self.last_worker_error = str(reason)
                    if self._ready is not None and not self._ready.done():
                        self._ready.set_exception(RuntimeError(str(reason)))
                    logger.warning("WiFi worker %s %s: %s", _short_device_id(self.udid), event, reason)
                    await self._notify_health(
                        "recovering",
                        reason=str(reason),
                        phase="worker",
                        **self.last_worker_telemetry,
                    )
                elif event == "health":
                    self.last_event_at_unix = time.time()
                    state = str(message.get("state") or "healthy")
                    self.last_worker_state = state
                    if message.get("error"):
                        self.last_worker_error = str(message["error"])
                    else:
                        self.last_worker_error = None
                    await self._notify_health(
                        state,
                        recovered=bool(message.get("recovered")),
                        phase=str(message.get("phase") or "worker"),
                        **self.last_worker_telemetry,
                    )
        finally:
            error = RuntimeError(f"WiFi worker exited before responding ({self.udid})")
            if self._ready is not None and not self._ready.done():
                self._ready.set_exception(error)
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(error)
            if not self._stopping:
                await self._notify_health(
                    "recovering",
                    reason="worker_exited",
                    phase="worker",
                )

    async def _read_stderr(self) -> None:
        proc = self.process
        if proc is None or proc.stderr is None:
            return
        async for raw in proc.stderr:
            text = raw.decode("utf-8", errors="replace").rstrip()
            if text:
                logger.info("[worker:%s] %s", _short_device_id(self.udid), text)

    async def _wait_process(self) -> int:
        proc = self.process
        if proc is None:
            return -1
        code = await proc.wait()
        if self._reader_task is not None and not self._reader_task.done():
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self._reader_task, timeout=0.5)
        return code

    async def start(self, udid: str, ip: str, port: int, timeout: float = 20.0) -> dict[str, Any]:
        if self.is_running():
            raise RuntimeError("WiFi worker is already running")
        self.udid = udid
        self.target_ip = ip
        self.target_port = int(port)
        self.info = None
        self.controller_relay = None
        self._stopping = False
        self.last_event_at_unix = None
        self.last_health_at_unix = None
        self.last_worker_state = "starting"
        self.last_worker_error = None
        self.last_worker_operation = None
        self.last_worker_elapsed_ms = None
        self.last_worker_error_cause = None
        self.last_worker_stage = None
        self.last_worker_recovery_stage = None
        self.last_worker_recovery_ready = None
        self.last_worker_telemetry = {}
        self._ready = asyncio.get_running_loop().create_future()
        command, cwd = self._command(udid, ip, int(port))
        self.process = await asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=(sys.platform != "win32"),
        )
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())
        self.task = asyncio.create_task(self._wait_process())
        self.task.add_done_callback(self._consume_task_result)
        try:
            # Send target details over the private pipe instead of argv. The
            # child validates the resulting RSD peer identity before it emits
            # ready, so an IP alone can never silently select another phone.
            await self._send({
                "id": 0,
                "op": "start",
                "udid": udid,
                "ip": ip,
                "port": int(port),
            })
            return dict(await asyncio.wait_for(self._ready, timeout=timeout))
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        async with self._stop_lock:
            await self._stop_unlocked()

    async def _stop_unlocked(self) -> None:
        if self._stopping:
            if self.task is not None:
                # A prior cleanup owner may have been cancelled after
                # setting _stopping. Never let a concurrent stop waiter hang
                # forever on that stale process task; shield it so the
                # timeout does not cancel the shared waiter itself.
                with suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(
                        asyncio.shield(self.task),
                        timeout=self.STOP_TIMEOUT + 1.0,
                    )
            return
        self._stopping = True
        proc = self.process
        if proc is not None and proc.returncode is None:
            # Send shutdown best effort, then close stdin so a worker blocked
            # in its line reader cannot keep a thread alive after shutdown.
            with suppress(Exception):
                await self._send({"id": 0, "op": "shutdown"})
            if proc.stdin is not None:
                with suppress(Exception):
                    proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=self.STOP_TIMEOUT)
            except asyncio.TimeoutError:
                logger.warning("WiFi worker %s did not stop in %.1fs; killing", _short_device_id(self.udid), self.STOP_TIMEOUT)
                with suppress(ProcessLookupError, OSError):
                    if sys.platform == "win32":
                        proc.kill()
                    else:
                        # start_new_session gives each worker a private process
                        # group. Kill the exact group so helper descendants
                        # cannot survive a wedged worker shutdown.
                        os.killpg(proc.pid, signal.SIGKILL)
                with suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._reader_task, self._stderr_task, self.task):
            if task is not None:
                with suppress(asyncio.CancelledError, Exception):
                    await task
        self._reader_task = None
        self._stderr_task = None
        self.task = None
        self.process = None
        self.info = None
        self.controller_relay = None
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(RuntimeError("WiFi worker stopped"))
        self._pending.clear()
