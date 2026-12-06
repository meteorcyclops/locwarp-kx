"""
LocWarp Location Service

Provides a unified interface for iOS location simulation across different
iOS versions, wrapping pymobiledevice3's location simulation capabilities.
"""

from __future__ import annotations

import logging
import inspect
import time
from abc import ABC, abstractmethod
from typing import Awaitable, Callable

import asyncio

from pymobiledevice3.exceptions import ConnectionTerminatedError
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.simulate_location import DtSimulateLocation

logger = logging.getLogger(__name__)


def _is_not_connected_runtime_error(exc: Exception) -> bool:
    """Return True for pymobiledevice3's stale-channel RuntimeError."""
    return isinstance(exc, RuntimeError) and "not connected" in str(exc)


class _WriteSummary:
    """Collapse per-write success lines into one INFO line per window.

    A route writes about once a second; one line per write (with its
    coordinates) filled ~95% of backend.log and rotated it every ~2 hours.
    Coordinates are never logged here. The summary keeps the write count and
    the longest gap, and a pause of PAUSE_SECONDS or more gets its own line,
    so a stalled route stays visible.
    """

    WINDOW_SECONDS = 60.0
    PAUSE_SECONDS = 15.0

    def __init__(self, label: str, clock: Callable[[], float] = time.monotonic) -> None:
        self._label = label
        self._clock = clock
        self._window_start: float | None = None
        self._last: float | None = None
        self._count = 0
        self._max_gap = 0.0

    def record(self) -> None:
        now = self._clock()
        if self._last is None:
            logger.info("%s: writes started", self._label)
            self._window_start = now
        elif now - self._last >= self.PAUSE_SECONDS:
            self.flush()
            logger.info("%s: writes resumed after %.0fs", self._label, now - self._last)
            self._window_start = now
        else:
            self._max_gap = max(self._max_gap, now - self._last)
        self._last = now
        self._count += 1
        if now - self._window_start >= self.WINDOW_SECONDS:
            self.flush()
            self._window_start = now

    def flush(self) -> None:
        if self._count and self._window_start is not None and self._last is not None:
            logger.info(
                "%s: %d writes ok in %.0fs, longest gap %.1fs",
                self._label, self._count, self._last - self._window_start, self._max_gap,
            )
        self._count = 0
        self._max_gap = 0.0


class DeviceLostError(RuntimeError):
    """Raised when a location service determines the underlying device
    connection is no longer recoverable (e.g. USB unplugged, tunnel dead).
    Callers should drop any cached engine/connection and force a fresh
    discover+connect on the next user action.

    The optional ``reason`` slot categorises the root cause so the API
    layer can pick a specific user-facing message:

    * ``tunnel_dead``   — WiFi tunnel (RemotePairing) is gone
    * ``lockdown_dead`` — RSD / lockdown is unreachable but tunnel is up
    * ``ddi_missing``   — Personalized DDI is no longer mounted
    * ``usb_gone``      — USB cable disconnected / device removed
    * ``unknown``       — fallback when the cause cannot be classified
    """

    REASON_TUNNEL_DEAD = "tunnel_dead"
    REASON_LOCKDOWN_DEAD = "lockdown_dead"
    REASON_DDI_MISSING = "ddi_missing"
    REASON_USB_GONE = "usb_gone"
    REASON_UNKNOWN = "unknown"

    def __init__(self, *args, reason: str = "unknown") -> None:
        super().__init__(*args)
        self.reason = reason


class LocationService(ABC):
    """
    Abstract base for location simulation services.

    Subclasses implement version-specific simulation using either the DVT
    instrumentation channel (iOS 17+) or the legacy DtSimulateLocation
    service (iOS < 17).
    """

    @abstractmethod
    async def set(self, lat: float, lng: float) -> None:
        """Simulate the device location to the given coordinates."""

    @abstractmethod
    async def clear(self, *, strict: bool = True) -> None:
        """Stop simulating and restore the real device location."""


class DvtLocationService(LocationService):
    """
    Location simulation for iOS 17+ devices via the DVT LocationSimulation
    instrument.

    Holds a reference to the underlying lockdown/RSD service so it can
    fully recreate the DvtProvider when the channel drops (e.g. screen
    lock over WiFi).

    Parameters
    ----------
    dvt_provider
        An active DvtProvider session connected to the target device.
    lockdown
        The lockdown or RSD service used to create the DvtProvider.
        Needed for the legacy reconnect path when no factory is supplied.
    dvt_factory
        Async callable returning a fresh DvtProvider for this device.
        When provided (the preferred path), ``_reconnect`` defers to it
        instead of rebuilding directly from the cached lockdown — this
        lets device_manager wait for an in-flight WiFi tunnel restart
        and hand back a DvtProvider built on the live lockdown.
    """

    CLEAR_TIMEOUT_SECONDS = 8.0
    SET_TIMEOUT_SECONDS = 4.0

    def __init__(
        self,
        dvt_provider: DvtProvider,
        lockdown=None,
        dvt_factory: Callable[[], Awaitable[DvtProvider]] | None = None,
        health_callback: Callable[[str, dict], Awaitable[None]] | None = None,
    ) -> None:
        self._dvt = dvt_provider
        self._lockdown = lockdown
        self._dvt_factory = dvt_factory
        self._health_callback = health_callback
        self._location_sim: LocationSimulation | None = None
        self._active = False
        self._reconnect_lock = asyncio.Lock()
        self._op_lock = asyncio.Lock()
        self._writes = _WriteSummary("DVT set")

    def set_health_callback(
        self,
        callback: Callable[[str, dict], Awaitable[None]] | None,
    ) -> None:
        """Attach a low-noise observer for location-channel transitions."""
        self._health_callback = callback

    async def _notify_health(self, state: str, **details) -> None:
        if self._health_callback is None:
            return
        try:
            await self._health_callback(state, details)
        except Exception:
            logger.debug("Location health callback failed", exc_info=True)

    async def _ensure_instrument(self) -> LocationSimulation:
        """Lazily create, connect, and cache the LocationSimulation instrument."""
        if self._location_sim is None:
            self._location_sim = LocationSimulation(self._dvt)
            await self._location_sim.connect()
            logger.debug("DVT LocationSimulation instrument initialised and connected")
        return self._location_sim

    async def _reconnect(self) -> None:
        """Tear down and fully recreate the DVT provider and instrument.

        Preferred path (``dvt_factory`` provided): defer rebuild to
        device_manager. The factory probes tunnel health, waits for any
        in-flight WiFi tunnel restart, and hands back a DvtProvider built
        on the *current* live lockdown. This is what aligns this service
        with the WiFi tunnel auto-recovery added in v0.2.119 — the cached
        ``self._lockdown`` reference can become an orphan after a tunnel
        restart, so we no longer rebuild against it directly.

        Legacy path (no factory): keeps the original ~2s fast-fail loop
        rebuilding from the cached lockdown, for callers that haven't
        wired up the factory yet (and for unit tests).
        """
        async with self._reconnect_lock:
            # Close the old DVT provider gracefully.
            try:
                await self._dvt.__aexit__(None, None, None)
            except Exception:
                logger.debug("Ignoring error while closing old DvtProvider")

            self._location_sim = None

            if self._dvt_factory is not None:
                try:
                    self._dvt = await self._dvt_factory()
                    logger.info("DVT provider re-acquired via factory (phase=provider_reacquire)")
                    return
                except DeviceLostError:
                    raise
                except Exception as exc:
                    logger.error("DVT factory raised: %s", exc)
                    raise DeviceLostError(
                        f"DVT factory failed: {exc}",
                        reason=DeviceLostError.REASON_LOCKDOWN_DEAD,
                    ) from exc

            if self._lockdown is None:
                raise DeviceLostError(
                    "Cannot reconnect DVT: no lockdown reference and no factory",
                    reason=DeviceLostError.REASON_LOCKDOWN_DEAD,
                )

            # Legacy fast-fail (kept only for back-compat).
            delays = [0.5, 1.5]
            last_exc: Exception | None = None
            for attempt, delay in enumerate(delays, start=1):
                try:
                    new_dvt = DvtProvider(self._lockdown)
                    await new_dvt.__aenter__()
                    self._dvt = new_dvt
                    logger.info("DVT provider reconnected on attempt %d (phase=provider_reacquire)", attempt)
                    return
                except Exception as exc:
                    last_exc = exc
                    logger.warning(
                        "DVT reconnect attempt %d/%d failed (%s); retrying in %.1fs",
                        attempt, len(delays), type(exc).__name__, delay,
                    )
                    await asyncio.sleep(delay)
            try:
                new_dvt = DvtProvider(self._lockdown)
                await new_dvt.__aenter__()
                self._dvt = new_dvt
                logger.info("DVT provider reconnected on final attempt (phase=provider_reacquire)")
                return
            except Exception as exc:
                last_exc = exc
            logger.error("DVT provider reconnect exhausted — device likely lost")
            raise DeviceLostError(
                f"DVT reconnect failed: {last_exc}",
                reason=DeviceLostError.REASON_LOCKDOWN_DEAD,
            ) from last_exc

    async def _clear_once(self, *, phase: str) -> None:
        logger.debug(
            "DVT clear phase=%s starting (timeout=%.1fs)",
            phase,
            self.CLEAR_TIMEOUT_SECONDS,
        )
        sim = await self._ensure_instrument()
        await asyncio.wait_for(sim.clear(), timeout=self.CLEAR_TIMEOUT_SECONDS)

    async def _set_once(self, lat: float, lng: float) -> None:
        """Bound one DVT write so a dead RSD channel cannot hang silently."""
        async def _write() -> None:
            sim = await self._ensure_instrument()
            await sim.set(lat, lng)

        await asyncio.wait_for(_write(), timeout=self.SET_TIMEOUT_SECONDS)

    async def set(self, lat: float, lng: float) -> None:
        """Simulate the device location using the DVT instrument channel."""
        async with self._op_lock:
            try:
                await self._set_once(lat, lng)
                self._active = True
                await self._notify_health("healthy", recovered=False)
                self._writes.record()
            except (ConnectionTerminatedError, OSError, EOFError, BrokenPipeError,
                    ConnectionResetError, asyncio.TimeoutError) as exc:
                logger.warning(
                    "DVT set phase=initial dropped (%s: %s); reconnecting and retrying",
                    type(exc).__name__, exc,
                )
                await self._notify_health(
                    "recovering",
                    reason=type(exc).__name__,
                    phase="provider_reacquire",
                    timeout_seconds=self.SET_TIMEOUT_SECONDS,
                )
                await self._reconnect()
                await self._set_once(lat, lng)
                self._active = True
                await self._notify_health("healthy", recovered=True)
                logger.info("DVT set phase=after_reconnect ok")
                self._writes.record()
            except RuntimeError as exc:
                if not _is_not_connected_runtime_error(exc):
                    logger.exception("Failed to set DVT simulated location")
                    raise
                logger.warning("DVT set phase=initial saw stale service (%s); reconnecting", exc)
                self._location_sim = None
                await self._notify_health(
                    "recovering",
                    reason=type(exc).__name__,
                    phase="provider_reacquire",
                )
                await self._reconnect()
                await self._set_once(lat, lng)
                self._active = True
                await self._notify_health("healthy", recovered=True)
                logger.info("DVT set phase=after_stale_service_reconnect ok")
                self._writes.record()
            except Exception:
                logger.exception("Failed to set DVT simulated location")
                raise

    async def clear(self, *, strict: bool = True) -> None:
        """Clear the simulated location via the DVT instrument channel."""
        async with self._op_lock:
            self._writes.flush()
            if not self._active:
                logger.debug("DVT clear called but no simulation is active")
                return
            try:
                await self._clear_once(phase="initial")
                self._active = False
                logger.info("DVT clear phase=initial succeeded")
            except (ConnectionTerminatedError, OSError, EOFError, BrokenPipeError,
                    ConnectionResetError, asyncio.TimeoutError) as exc:
                logger.warning(
                    "DVT clear phase=initial dropped (%s: %s); reconnecting (strict=%s)",
                    type(exc).__name__, exc, strict,
                )
                await self._reconnect()
                if not strict:
                    self._active = False
                    logger.warning(
                        "DVT clear phase=after_reconnect switched to best-effort; "
                        "skipping immediate clear replay on the fresh provider",
                    )
                    return
                try:
                    await self._clear_once(phase="after_reconnect")
                except (ConnectionTerminatedError, OSError, EOFError, BrokenPipeError,
                        ConnectionResetError, asyncio.TimeoutError) as retry_exc:
                    logger.error(
                        "DVT clear phase=after_reconnect still failing (%s: %s)",
                        type(retry_exc).__name__, retry_exc,
                    )
                    raise DeviceLostError(
                        f"DVT clear failed after reconnect: {retry_exc}",
                        reason=DeviceLostError.REASON_LOCKDOWN_DEAD,
                    ) from retry_exc
                self._active = False
                logger.info("DVT clear phase=after_reconnect succeeded")
            except RuntimeError as exc:
                if not _is_not_connected_runtime_error(exc):
                    logger.exception("Failed to clear DVT simulated location")
                    raise
                logger.warning(
                    "DVT clear phase=initial saw stale service (%s); reconnecting (strict=%s)",
                    exc, strict,
                )
                self._location_sim = None
                await self._reconnect()
                if not strict:
                    self._active = False
                    logger.warning(
                        "DVT clear phase=after_stale_service_reconnect switched to best-effort; "
                        "skipping immediate clear replay on the fresh provider",
                    )
                    return
                try:
                    await self._clear_once(phase="after_stale_service_reconnect")
                except (ConnectionTerminatedError, OSError, EOFError, BrokenPipeError,
                        ConnectionResetError, asyncio.TimeoutError, RuntimeError) as retry_exc:
                    if isinstance(retry_exc, RuntimeError) and not _is_not_connected_runtime_error(retry_exc):
                        raise
                    logger.error(
                        "DVT clear phase=after_stale_service_reconnect still failing (%s: %s)",
                        type(retry_exc).__name__, retry_exc,
                    )
                    raise DeviceLostError(
                        f"DVT clear failed after stale-service reconnect: {retry_exc}",
                        reason=DeviceLostError.REASON_LOCKDOWN_DEAD,
                    ) from retry_exc
                self._active = False
                logger.info("DVT clear phase=after_stale_service_reconnect succeeded")
            except Exception:
                logger.exception("Failed to clear DVT simulated location")
                raise


class LegacyLocationService(LocationService):
    """
    Location simulation for iOS < 17 devices via DtSimulateLocation.

    Parameters
    ----------
    lockdown_client
        A lockdown service provider (LockdownClient) for the target device.
    """

    def __init__(self, lockdown_client) -> None:
        self._lockdown = lockdown_client
        self._service: DtSimulateLocation | None = None
        self._active = False
        self._writes = _WriteSummary("Legacy location set")

    def _ensure_service(self) -> DtSimulateLocation:
        """Lazily create and cache the DtSimulateLocation service."""
        if self._service is None:
            self._service = DtSimulateLocation(self._lockdown)
            logger.debug("Legacy DtSimulateLocation service initialised")
        return self._service

    async def _maybe_await(self, result) -> None:
        """Support both sync and async DtSimulateLocation methods."""
        if inspect.isawaitable(result):
            await result

    def _reset_service(self) -> None:
        """Drop the cached DtSimulateLocation so the next call reconstructs it."""
        try:
            if self._service is not None and hasattr(self._service, "close"):
                self._service.close()
        except Exception:
            logger.debug("Error closing stale DtSimulateLocation", exc_info=True)
        self._service = None

    async def set(self, lat: float, lng: float) -> None:
        """Simulate the device location using the legacy service."""
        try:
            svc = self._ensure_service()
            await self._maybe_await(svc.set(lat, lng))
            self._active = True
            self._writes.record()
        except (OSError, EOFError, BrokenPipeError, ConnectionResetError) as exc:
            logger.warning("Legacy location channel dropped (%s: %s); reconnecting and retrying",
                           type(exc).__name__, exc)
            self._reset_service()
            try:
                svc = self._ensure_service()
                await self._maybe_await(svc.set(lat, lng))
                self._active = True
                logger.info("Legacy location set ok after reconnect")
                self._writes.record()
            except Exception as retry_exc:
                logger.error("Legacy reconnect failed — device likely lost (%s)", retry_exc)
                raise DeviceLostError(
                    f"Legacy reconnect failed: {retry_exc}",
                    reason=DeviceLostError.REASON_LOCKDOWN_DEAD,
                ) from retry_exc
        except Exception:
            logger.exception("Failed to set legacy simulated location")
            raise

    async def clear(self, *, strict: bool = True) -> None:
        """Clear the simulated location using the legacy service."""
        self._writes.flush()
        if not self._active:
            logger.debug("Legacy clear called but no simulation is active")
            return
        try:
            svc = self._ensure_service()
            await self._maybe_await(svc.clear())
            self._active = False
            logger.info("Legacy simulated location cleared")
        except (OSError, EOFError, BrokenPipeError, ConnectionResetError) as exc:
            logger.warning("Legacy clear channel dropped (%s: %s); reconnecting",
                           type(exc).__name__, exc)
            self._reset_service()
            try:
                svc = self._ensure_service()
                await self._maybe_await(svc.clear())
                self._active = False
            except Exception:
                logger.exception("Legacy clear failed after reconnect")
        except Exception:
            logger.exception("Failed to clear legacy simulated location")
            raise
