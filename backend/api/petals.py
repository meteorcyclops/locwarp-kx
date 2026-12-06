"""Authenticated desktop API for the isolated ordinary-petal watcher.

The normal ``DesktopApiSecurityMiddleware`` mounted by ``main.py`` protects
this router.  This module intentionally has no alternate token, LAN route,
raw command, OCR path, or device-control endpoint: clients can request only
the fixed iPhone watcher status/start/stop operations.
"""

from __future__ import annotations

import inspect
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, StrictInt, StrictBool, Field

from core.petal_service import (
    DEVICE_UDID,
    PetalBusyError,
    PetalInputError,
    PetalService,
    PetalServiceError,
    PetalStartError,
    PetalUnavailableError,
)
from core.runner_renewal import RunnerRenewal, RunnerRenewalError


router = APIRouter(prefix="/api/petals", tags=["petals"])

# One application-owned supervisor.  Construction performs only a local
# capability check; it never enumerates or connects to a device.  main.py's
# lifespan imports this name to await shutdown, while tests can replace it
# through ``set_petal_service`` or the private fallback below.
service = PetalService()
_petal_service: PetalService | None = service


def _route_speed_mps() -> float | None:
    """The iPhone GPS engine's current route speed (None when not moving).

    Read-only: lets the planting rate be compared per speed.  ``main`` is the
    module uvicorn imported (``main:app``), the same state api/mushrooms uses.
    """

    try:
        from main import app_state

        engine = next((engine for key, engine in app_state.simulation_engines.items()
                       if str(key).casefold() == DEVICE_UDID.casefold()), None)
        speed = engine.get_status().speed_mps if engine is not None else None
    except Exception:
        return None
    return float(speed) if isinstance(speed, (int, float)) and speed > 0 else None


service.speed_reader = _route_speed_mps


class PetalStartRequest(BaseModel):
    """The UI must repeat both the exact target and an explicit confirmation."""

    udid: str
    confirmed: Literal[True]


class QueueEntry(BaseModel):
    flower_id: str
    reserve: StrictInt = Field(ge=0,le=10000)


class PetalQueueRequest(BaseModel):
    revision: StrictInt = Field(ge=0)
    entries: list[QueueEntry] = Field(max_length=240)
    repeat: StrictBool


def get_petal_service() -> PetalService:
    """Return the process-owned supervisor without importing ``main``.

    Importing the backend application here would create a circular startup
    path and make a small TestClient import initialize unrelated GPS state.
    ``main.py`` mounts this router and imports the module-level ``service``
    for its awaited shutdown hook.
    """

    global _petal_service
    if _petal_service is None:
        _petal_service = service
    return _petal_service


def set_petal_service(petal_service: PetalService | None) -> None:
    """Inject the single application-owned supervisor (or clear test state)."""

    global _petal_service, service
    service = petal_service if petal_service is not None else PetalService()
    _petal_service = service


def _raise_service_error(error: PetalServiceError) -> None:
    detail = {"code": error.code}
    raise HTTPException(status_code=error.status_code, detail=detail) from error


_WATCHER_ACTIVE_STATES = {"starting", "watching", "waiting", "switching", "verifying", "stopping"}


def _mushroom_in_use() -> bool:
    try:
        from api.mushrooms import service as mushroom_service

        mushroom = mushroom_service.status()
    except Exception:
        return False
    return bool(mushroom.get("running") or mushroom.get("operation_busy"))


def _runner_in_use() -> str | None:
    """Which feature holds the phone runner right now (None when free)."""

    snapshot = get_petal_service().snapshot()
    if snapshot.get("worker_running") or snapshot.get("state") in _WATCHER_ACTIVE_STATES:
        return "assistant_running"
    if _mushroom_in_use():
        return "mushroom_running"
    return None


async def _runner_profile(udid: str, *, refresh: bool = False) -> dict:
    """The phone's installed runner profile (read-only, cached by the mushroom API)."""

    try:
        from api.mushrooms import runner_profile_check

        return await runner_profile_check(udid, refresh=refresh)
    except Exception:
        return {"status": "unknown", "reason": "runner_profile_unreadable"}


async def _refresh_runner_profile(udid: str) -> None:
    await _runner_profile(udid, refresh=True)


runner_renewal = RunnerRenewal(busy=_runner_in_use, profile_refresh=_refresh_runner_profile)


def _refuse_during_renewal() -> None:
    if runner_renewal.busy:
        raise HTTPException(status_code=409, detail={"code": "runner_renewal_busy"})


async def _maybe_await(value):
    """Keep router tests/integrators tolerant of a synchronous fake service."""

    return await value if inspect.isawaitable(value) else value


@router.get("/status")
async def petal_status():
    return await _maybe_await(get_petal_service().status())


@router.post("/start")
async def petal_start(request: PetalStartRequest):
    _refuse_during_renewal()
    try:
        return await _maybe_await(get_petal_service().start(request.udid, request.confirmed))
    except (PetalInputError, PetalUnavailableError, PetalBusyError, PetalStartError) as error:
        _raise_service_error(error)


@router.post("/stop")
async def petal_stop():
    try:
        return await _maybe_await(get_petal_service().stop())
    except PetalServiceError as error:
        _raise_service_error(error)


@router.post("/catalog/scan")
async def petal_catalog_scan(request: PetalStartRequest):
    _refuse_during_renewal()
    try:
        return await get_petal_service().scan_catalog(request.udid, request.confirmed)
    except PetalServiceError as error:
        _raise_service_error(error)


@router.post("/queue")
async def petal_queue(request: PetalQueueRequest):
    try:
        return await get_petal_service().update_queue(request.model_dump())
    except PetalServiceError as error:
        _raise_service_error(error)


@router.get("/runner")
async def petal_runner():
    """Runner signing: the phone's installed profile and the renewal state."""

    return {"profile": await _runner_profile(DEVICE_UDID), "renewal": runner_renewal.status()}


@router.post("/runner/renew")
async def petal_runner_renew(request: PetalStartRequest):
    if request.udid != DEVICE_UDID:
        raise HTTPException(status_code=403, detail={"code": "device_not_allowed"})
    try:
        renewal = await runner_renewal.start(DEVICE_UDID)
    except RunnerRenewalError as error:
        raise HTTPException(status_code=error.status_code, detail={"code": error.code}) from error
    return {"profile": await _runner_profile(DEVICE_UDID), "renewal": renewal}


__all__ = [
    "DEVICE_UDID",
    "PetalStartRequest",
    "get_petal_service",
    "runner_renewal",
    "set_petal_service",
    "service",
    "router",
]
