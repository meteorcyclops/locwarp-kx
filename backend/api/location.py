import asyncio
import inspect
import json
import time
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from services.location_service import DeviceLostError
from services.route_checkpoint import get_route_checkpoint_store

from models.schemas import (
    MovementMode,
    TeleportRequest,
    NavigateRequest,
    LoopRequest,
    MultiStopRequest,
    RandomWalkRequest,
    JoystickStartRequest,
    GoldDittoCycleRequest,
    SimulationStatus,
    SimulationState,
    Coordinate,
    CooldownSettings,
    CooldownStatus,
    CoordFormatRequest,
    CoordinateFormat,
)

router = APIRouter(prefix="/api/location", tags=["location"])

# Recovery is serialized per device.  A single global lock used to make a
# dead secondary phone hold every other phone's first teleport until its
# discovery/reconnect budget expired.  Keep a separate lock for each identity
# while retaining one primary lock for legacy callers that omit ``udid``.
_engine_recovery_lock = asyncio.Lock()
_engine_recovery_locks: dict[str, asyncio.Lock] = {}
_ENGINE_RECOVERY_LOCK_LIMIT = 64


def _recovery_lock_key(udid: str | None) -> str:
    value = str(udid or "").strip().casefold()
    return f"udid:{value}" if value else "primary"


def _engine_recovery_lock_for(udid: str | None) -> asyncio.Lock:
    """Return a bounded, identity-scoped recovery lock.

    UDIDs come from the caller and should not grow this process-local map
    forever.  Locks with no owner/waiters are safe to discard once the cap is
    reached; an active lock remains reachable by its waiting task and is never
    removed here.
    """
    key = _recovery_lock_key(udid)
    # Preserve the original object for the primary/legacy path.  A few older
    # integrations import it directly when testing the single-device flow.
    if key == "primary":
        return _engine_recovery_lock
    lock = _engine_recovery_locks.get(key)
    if lock is not None:
        return lock
    if len(_engine_recovery_locks) >= _ENGINE_RECOVERY_LOCK_LIMIT:
        for stale_key, stale_lock in list(_engine_recovery_locks.items()):
            waiters = getattr(stale_lock, "_waiters", None)
            if not stale_lock.locked() and not waiters:
                _engine_recovery_locks.pop(stale_key, None)
                if len(_engine_recovery_locks) < _ENGINE_RECOVERY_LOCK_LIMIT:
                    break
        # A pathological caller can still present more unique identities than
        # the bounded registry while every existing lock is active.  Do not
        # grow the map or silently replace an active lock (which would allow
        # two recoveries for the same UDID to overlap); the legacy lock is a
        # safe overflow lane until an idle keyed lock can be reclaimed.
        if len(_engine_recovery_locks) >= _ENGINE_RECOVERY_LOCK_LIMIT:
            return _engine_recovery_lock
    lock = _engine_recovery_locks.setdefault(key, asyncio.Lock())
    return lock


class BatchTeleportRequest(BaseModel):
    lat: float
    lng: float
    udids: list[str]
    require_idle: bool = True


class RouteCheckpointResumeRequest(BaseModel):
    """Explicit confirmation gate for restarting a persisted route."""

    udid: str | None = None
    confirm: bool = False


class RouteCheckpointGroupRequest(BaseModel):
    """Explicit target set for strict multi-device checkpoint actions."""

    udids: list[str]
    confirm: bool = False


class GroupRecoveryRequest(BaseModel):
    """Optional group id guard for explicit retry/cancel actions."""

    group_id: str | None = None


class GroupMembershipRequest(BaseModel):
    """Include or exclude one UDID before the next group route starts."""

    udid: str
    enabled: bool = True
    # ``resting`` is optional for integrations that want a named temporary
    # rest state; ``enabled=false`` remains the stable public contract.
    resting: bool | None = None


class GroupPolicyRequest(BaseModel):
    """Select resilient (continue) or all-members (strict) group policy."""

    mode: str


def _freeze_group_route_start(
    udid: str | None,
    *,
    route_kind: str,
    members: list[str] | None = None,
) -> dict[str, Any] | None:
    """Freeze group membership immediately before a route task is spawned.

    Existing API callers that omit ``udid`` intentionally retain the legacy
    primary-only behavior.  The renderer's group fan-out sends an explicit
    UDID for each member, so the first request captures the connected enabled
    set and subsequent requests reuse that frozen snapshot.
    """
    try:
        from main import app_state
        _assert_automation_available(udid)
        if members:
            for member in members:
                _assert_automation_available(member)

        coordinator = getattr(app_state, "group_sync", None)
        if coordinator is None:
            return None
        if (
            getattr(coordinator, "recovery_group_id", None)
            and not getattr(coordinator, "is_recovering", False)
        ):
            status = coordinator.status_payload()
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "recovery_exhausted",
                    "message": "群組復原已停止，請先按重試或取消",
                    "group": status,
                },
            )
        return coordinator.freeze_membership(
            members,
            requested_udid=udid,
            allow_implicit_group=udid is not None,
            route_kind=route_kind,
        )
    except HTTPException:
        raise
    except Exception:
        import logging as _logging

        _logging.getLogger("locwarp").debug(
            "group membership freeze failed; preserving route start", exc_info=True
        )
        return None


@router.get("/group/status")
async def group_status():
    """Return the frozen strict-group/recovery state without device I/O."""
    from main import app_state

    coordinator = getattr(app_state, "group_sync", None)
    if coordinator is None:
        return {
            "status": "disabled",
            "strict_sync": False,
            "mode": "continue",
            "policy": "continue",
            "expected_count": 0,
            "ready_count": 0,
            "members": [],
        }
    return coordinator.status_payload()


@router.post("/group/policy")
async def group_policy(req: GroupPolicyRequest):
    """Change group loss policy before a route starts.

    ``continue`` keeps healthy members moving while a missing phone is
    recovered; ``strict`` preserves the historical pause-until-all-ready
    behavior. The coordinator persists only this small policy setting through
    AppState settings and never persists a live member snapshot here.
    """
    from main import app_state

    coordinator = getattr(app_state, "group_sync", None)
    if coordinator is None:
        raise HTTPException(status_code=404, detail={"code": "group_sync_unavailable"})
    setter = getattr(coordinator, "set_policy", None)
    if not callable(setter):
        raise HTTPException(status_code=501, detail={"code": "group_policy_unsupported"})
    result = setter(req.mode)
    if not result.get("ok"):
        status = 400 if result.get("code") == "invalid_group_mode" else 409
        raise HTTPException(status_code=status, detail=result)
    return {"status": "updated", **result}


@router.post("/group/recovery/retry")
async def group_recovery_retry(req: GroupRecoveryRequest | None = None):
    """Explicitly retry a terminal group recovery using its saved snapshot."""
    from main import app_state

    coordinator = getattr(app_state, "group_sync", None)
    if coordinator is None:
        raise HTTPException(status_code=404, detail={"code": "no_recovery"})
    payload = await coordinator.retry_recovery(getattr(req, "group_id", None))
    if payload.get("code") in {"no_recovery", "group_id_mismatch", "recovery_cancelled"}:
        raise HTTPException(status_code=409, detail=payload)
    return payload


@router.post("/group/recovery/cancel")
async def group_recovery_cancel(req: GroupRecoveryRequest | None = None):
    """Cancel recovery and suppress any late reconnect/resume result."""
    from main import app_state

    coordinator = getattr(app_state, "group_sync", None)
    if coordinator is None:
        raise HTTPException(status_code=404, detail={"code": "no_recovery"})
    payload = await coordinator.cancel_recovery(getattr(req, "group_id", None))
    if payload.get("code") in {"no_recovery", "group_id_mismatch"}:
        raise HTTPException(status_code=409, detail=payload)
    return payload


@router.post("/group/membership")
async def group_membership(req: GroupMembershipRequest):
    """Configure one member for the next group route/follower session."""
    from main import app_state

    coordinator = getattr(app_state, "group_sync", None)
    if coordinator is None:
        raise HTTPException(status_code=404, detail={"code": "group_sync_unavailable"})
    result = coordinator.set_member_enabled(
        req.udid, req.enabled, resting=req.resting,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result)
    return {"status": "updated", **result}


def _lookup_engine(app_state, udid: str | None):
    """Look up an explicitly requested engine without falling back to primary.

    usbmux/RSD versions have differed in UDID casing.  Recovery must tolerate
    that cosmetic difference while still preserving the caller's device
    identity; ``get_engine(None)`` is intentionally never used for an
    explicit target.
    """
    get_engine = getattr(app_state, "get_engine", None)
    if udid is None:
        return get_engine(None) if callable(get_engine) else None
    engine = (
        get_engine(udid)
        if callable(get_engine)
        else getattr(app_state, "simulation_engines", {}).get(udid)
    )
    if engine is not None:
        return engine
    target = str(udid).lower()
    for stored_udid, candidate in app_state.simulation_engines.items():
        if str(stored_udid).lower() == target:
            return candidate
    return None


def _assert_automation_available(udid: str | None) -> None:
    from main import app_state
    from core.device_automation import automation_registry, AutomationBusyError
    target = udid or getattr(app_state, "_primary_udid", None)
    if target:
        try:
            automation_registry.assert_available(target)
        except AutomationBusyError as exc:
            raise HTTPException(409, detail={"code": "device_automation_busy"}) from exc


def _assert_device_enabled(udid: str | None) -> None:
    """Reject position-changing calls for an explicitly resting device.

    Wi-Fi preferences survive a restart in ``WifiSessionManager`` while the
    group coordinator's membership map is process-local.  Check the manager
    here before lazy engine recovery, so a stale USB engine cannot turn an
    ``enabled=false`` preference into a hidden location write.
    """
    from main import app_state
    _assert_automation_available(udid)

    target = str(udid or getattr(app_state, "_primary_udid", "") or "").strip()
    if not target:
        return
    manager = (
        getattr(app_state, "wifi_sessions", None)
        or getattr(app_state, "wifi_session_manager", None)
    )
    if manager is not None:
        try:
            session = manager.session(target)
        except Exception:
            session = None
        if isinstance(session, dict) and session.get("enabled") is False:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "device_resting",
                    "message": "此裝置目前設定為休息，未送出定位動作",
                    "udid": target,
                    "enabled": False,
                    "resting": True,
                },
            )
    coordinator = getattr(app_state, "group_sync", None)
    enabled_check = getattr(coordinator, "is_member_enabled", None)
    if callable(enabled_check) and not enabled_check(target):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "device_resting",
                "message": "此裝置目前設定為休息，未送出定位動作",
                "udid": target,
                "enabled": False,
                "resting": True,
            },
        )


def _lookup_connection_key(dm, udid: str | None) -> str | None:
    """Return the live connection-table key for an explicit UDID."""
    if udid is None:
        return None
    if udid in dm._connections:
        return udid
    target = str(udid).lower()
    return next(
        (stored for stored in dm._connections if str(stored).lower() == target),
        None,
    )


async def _engine(udid: str | None = None):
    """Return an engine, serializing lazy recovery per device.

    A bookmark click can produce overlapping UI requests. If the device has
    just disappeared, both requests used to run the hard-reset path and create
    competing tunnels. Recheck after taking the identity-scoped lock so
    followers use the engine built by the first request, while a different
    device can recover in parallel.
    """
    from main import app_state

    eng = _lookup_engine(app_state, udid)
    if eng is not None:
        return eng

    recovery_lock = _engine_recovery_lock_for(udid)
    async with recovery_lock:
        eng = _lookup_engine(app_state, udid)
        if eng is not None:
            return eng
        return await _recover_engine(udid)


async def _recover_engine(udid: str | None = None):
    """Return the active SimulationEngine for *udid* (or the primary one if
    unspecified), lazily rebuilding when the slot is empty. On the first
    attempt we just rebuild the engine; if that fails we force a full
    disconnect + reconnect + engine rebuild (covers the common iOS 17+ case
    where the RSD tunnel is alive but the DVT channel has silently gone stale)."""
    from main import app_state
    import logging as _logging
    _log = _logging.getLogger("locwarp")

    # Direct hit on the requested udid.
    if udid is not None:
        eng = _lookup_engine(app_state, udid)
        if eng is not None:
            return eng

    if udid is None and app_state.simulation_engine is not None:
        return app_state.simulation_engine

    dm = app_state.device_manager

    # Pick a target UDID — requested udid first, then already-connected, then any discoverable device.
    target_udid = udid or next(iter(dm._connections.keys()), None)
    target_connection_key = _lookup_connection_key(dm, target_udid)
    if target_connection_key is not None:
        target_udid = target_connection_key
    if target_udid is None:
        import asyncio as _asyncio
        for attempt in range(10):
            try:
                discovered = await dm.discover_devices()
                if discovered:
                    target_udid = discovered[0].udid
                    if attempt > 0:
                        _log.info("discover_devices returned device on attempt %d", attempt + 1)
                    break
            except Exception:
                _log.exception("discover_devices failed during lazy rebuild (attempt %d)", attempt + 1)
            await _asyncio.sleep(1.0)

    if target_udid is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "no_device", "message": "尚未連接任何 iOS 裝置,請先透過 USB 連線"},
        )

    # Attempt 1: rebuild engine on top of existing connection
    _log.info("simulation_engine missing; attempt 1 (rebuild) for %s", target_udid)
    try:
        await app_state.create_engine_for_device(target_udid)
        if _lookup_engine(app_state, target_udid) is not None:
            _log.info("Engine rebuild succeeded on attempt 1")
            return _lookup_engine(app_state, target_udid)
    except Exception:
        _log.exception("Engine rebuild (attempt 1) failed for %s", target_udid)

    # Attempt 2: hard reset — disconnect + reconnect + rebuild
    _log.info("attempt 2 (hard reset) for %s", target_udid)
    try:
        # A worker-backed WiFi connection owns the RSD/DVT objects in its
        # child process.  Calling the generic USB ``connect`` path here would
        # tear that worker down and can silently switch the target transport.
        # Route Network recovery through the per-UDID worker watchdog instead.
        current_key = _lookup_connection_key(dm, target_udid) or target_udid
        current_conn = dm._connections.get(current_key)
        if current_conn is not None and getattr(current_conn, "connection_type", "") == "Network":
            recovered = await dm.full_reconnect(current_key)
            if not recovered:
                raise RuntimeError("WiFi worker reconnect did not recover the target")
        else:
            try:
                await dm.disconnect(current_key, clear_location=False)
            except Exception:
                _log.warning("disconnect during hard reset failed; proceeding", exc_info=True)
            await dm.connect(current_key)
        await app_state.create_engine_for_device(current_key)
        if _lookup_engine(app_state, current_key) is not None:
            _log.info("Engine rebuild succeeded on attempt 2")
            return _lookup_engine(app_state, current_key)
    except Exception:
        _log.exception("Engine rebuild (attempt 2, hard reset) failed for %s", target_udid)

    raise HTTPException(
        status_code=400,
        detail={
            "code": "no_device",
            "message": "裝置連線已失效,請嘗試重新插拔 USB 或重新啟動 LocWarp(詳見 ~/.locwarp/logs/backend.log)",
        },
    )


_DEVICE_LOST_REASON_MESSAGES: dict[str, str] = {
    DeviceLostError.REASON_TUNNEL_DEAD: (
        "WiFi 連線中斷,請確認手機 WiFi 與電腦同網段、解鎖手機後再試"
    ),
    DeviceLostError.REASON_LOCKDOWN_DEAD: (
        "裝置回應停止,請解鎖手機螢幕後再試"
    ),
    DeviceLostError.REASON_DDI_MISSING: (
        "Developer Disk Image 未掛載,請重新插拔 USB 或重新啟動裝置"
    ),
    DeviceLostError.REASON_USB_GONE: (
        "USB 已拔除,請重新插上後再操作"
    ),
    DeviceLostError.REASON_UNKNOWN: (
        "裝置連線中斷(USB 拔除或 Tunnel 死亡),請重新插上 USB 後再操作"
    ),
}


def _device_lost_message(exc: Exception) -> tuple[str, str]:
    """Map a DeviceLostError (or wrapped) to a (reason, message) tuple."""
    cause: Exception | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, DeviceLostError):
            reason = getattr(cause, "reason", DeviceLostError.REASON_UNKNOWN) or DeviceLostError.REASON_UNKNOWN
            return reason, _DEVICE_LOST_REASON_MESSAGES.get(
                reason, _DEVICE_LOST_REASON_MESSAGES[DeviceLostError.REASON_UNKNOWN],
            )
        cause = cause.__cause__
    return (
        DeviceLostError.REASON_UNKNOWN,
        _DEVICE_LOST_REASON_MESSAGES[DeviceLostError.REASON_UNKNOWN],
    )


def _location_owner(app_state, udid: str | None) -> tuple:
    """Capture actual objects, not a reusable UDID, for a location attempt."""
    dm = app_state.device_manager
    key = _lookup_connection_key(dm, udid)
    return (dm._connections.get(key), _lookup_engine(app_state, udid))


def _tag_failed_location_owner(exc: Exception, owner: tuple) -> None:
    # An engine may wrap DeviceLostError. Preserve the attempt identity on
    # the cause too, because the endpoint unwraps it before cleanup.
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        cause._locwarp_failed_owner = owner
        cause = cause.__cause__


def _same_location_owner(left: tuple, right: tuple) -> bool:
    return all(a is b for a, b in zip(left, right))


def _is_wifi_location_owner(owner: tuple) -> bool:
    # Having saved Wi-Fi preferences must not disable USB's existing
    # factory/reconnect recovery while the phone is actually using a cable.
    return str(getattr(owner[0], "connection_type", "")).casefold() == "network"


async def _try_with_recovery_retry(udid: str | None, op):
    """Run *op* (a 0-arg async callable). On DeviceLostError, attempt
    one ``device_manager.full_reconnect(udid)``; if that succeeds, retry
    *op* once. Caller is responsible for re-resolving the engine inside
    *op* (full_reconnect rebuilds it, so a captured reference is stale).

    This is the (B) safety net — last-chance recovery on top of the (A)
    factory-driven _reconnect inside the location service. Most failures
    are caught by (A); (B) only matters when the WiFi tunnel watchdog has
    already given up, or USB really did blip and re-enumerate.
    """
    _assert_automation_available(udid)
    from main import app_state

    async def attempt():
        owner = _location_owner(app_state, udid)
        try:
            return await op()
        except Exception as exc:
            _tag_failed_location_owner(exc, owner)
            raise

    try:
        return await attempt()
    except DeviceLostError as exc:
        if not udid:
            raise
        # A concurrent watchdog may already have replaced the failed
        # connection. Never restart that new session or replay an older GPS
        # command into it simply because it has the same device identifier.
        if not _same_location_owner(exc._locwarp_failed_owner, _location_owner(app_state, udid)):
            raise
        from api.device import request_managed_wifi_recovery
        if _is_wifi_location_owner(exc._locwarp_failed_owner) and await request_managed_wifi_recovery(
            udid, reason="location_write_failed",
        ):
            # The managed owner rebuilds the channel. This failed request
            # must neither run a second reconnect nor replay an old target.
            exc._locwarp_managed_recovery = True
            raise
        import logging as _logging
        _log = _logging.getLogger("locwarp")
        _log.warning(
            "DeviceLostError on %s; attempting full_reconnect safety-net retry", udid,
        )
        try:
            recovered = await app_state.device_manager.full_reconnect(udid)
        except Exception:
            _log.exception("full_reconnect raised during safety-net retry")
            recovered = False
        if not recovered:
            _log.warning("full_reconnect failed for %s; surfacing original error", udid)
            raise
        _log.info("full_reconnect succeeded for %s; retrying op once", udid)
        return await attempt()


async def _handle_device_lost(exc: Exception, udid: str | None = None) -> "HTTPException":
    """Clean up after a DeviceLostError for the SPECIFIC udid that failed.

    Previous behaviour disconnected every currently-connected device, which
    was a dual-device mode bug: unplug A while B is fine → B also gets
    torn down. Now the caller passes the udid of the failing action and
    only that device is cleaned up. When udid is None (legacy callers not
    yet updated), we fall back to disconnecting all as before to preserve
    behaviour, but log a warning.
    """
    from main import app_state
    from api.websocket import broadcast
    import logging as _logging
    _log = _logging.getLogger("locwarp")

    dm = app_state.device_manager
    reason, message = _device_lost_message(exc)
    response = HTTPException(
        status_code=503,
        detail={"code": "device_lost", "reason": reason, "message": message},
    )
    failed_owner = getattr(exc, "_locwarp_failed_owner", None)
    if udid is not None and failed_owner is not None and not _same_location_owner(
        failed_owner, _location_owner(app_state, udid),
    ):
        _log.info("Ignoring stale device_lost cleanup: a newer connection owns this device")
        return response
    if udid is not None:
        from api.device import request_managed_wifi_recovery
        owner = failed_owner or _location_owner(app_state, udid)
        if getattr(exc, "_locwarp_managed_recovery", False) or (
            _is_wifi_location_owner(owner) and await request_managed_wifi_recovery(
                udid, reason="location_write_failed",
            )
        ):
            # Keep the route snapshot/other phone under the coordinator's
            # control. Per-request teardown is not a second recovery owner.
            return response
    if udid is not None:
        current_key = _lookup_connection_key(dm, udid)
        lost_udids = [current_key] if current_key is not None else []
        if not lost_udids:
            _log.info("device_lost: udid %s no longer in _connections; nothing to clean", udid)
    else:
        _log.warning("device_lost called without udid; falling back to clearing all devices")
        lost_udids = list(dm._connections.keys())

    cleaned_udids = []
    for u in lost_udids:
        from api.device import _registered_tunnel, _tear_down_tunnel
        old_conn = dm._connections.get(u)
        old_runner = _registered_tunnel(u)
        # Stop any in-flight simulation on THIS engine so random-walk /
        # loop / multi-stop handlers exit cleanly instead of flooding a
        # dead DVT channel with push attempts.
        old_eng = app_state.simulation_engines.get(u)
        if old_eng is not None:
            try:
                old_eng._stop_event.set()
                old_eng._pause_event.set()
                active = getattr(old_eng, "_active_task", None)
                if active is not None and not active.done():
                    active.cancel()
            except Exception:
                _log.debug("device_lost: failed to stop old engine %s", u, exc_info=True)
        try:
            await dm.disconnect(u, clear_location=False, expected_connection=old_conn)
            _log.info("device_lost cleanup: disconnected %s", u)
        except Exception:
            _log.exception("device_lost cleanup: disconnect failed for %s", u)
        if _lookup_connection_key(dm, u) is not None:
            # A replacement was adopted while the old resource was closing.
            continue
        # A worker can stop itself after a command timeout before its
        # watchdog detaches the registry. DeviceManager disconnect only owns
        # the adopted connection; remove the same-UDID runner/watchdog too so
        # diagnostics and future auto-connect never inherit a dead owner.
        try:
            if old_runner is not None:
                await _tear_down_tunnel(u, caller="device_lost_cleanup", expected_runner=old_runner)
        except Exception:
            _log.exception("device_lost cleanup: tunnel detach failed for %s", u)
        # Only remove this udid's engine; the legacy `= None` setter clears
        # every engine (bad for dual mode).
        if _lookup_connection_key(dm, u) is not None:
            continue
        if app_state.simulation_engines.get(u) is old_eng:
            app_state.simulation_engines.pop(u, None)
        if app_state._primary_udid == u and u not in app_state.simulation_engines:
            remaining = next(iter(app_state.simulation_engines.keys()), None)
            app_state._primary_udid = remaining
        cleaned_udids.append(u)

    try:
        if cleaned_udids:
            await broadcast("device_disconnected", {
                "udids": cleaned_udids,
                "reason": "device_lost",
                "error": str(exc),
                "remaining_count": len(dm._connections),
            })
    except Exception:
        _log.exception("Failed to broadcast device_disconnected")

    return response


def _cooldown():
    from main import app_state
    return app_state.cooldown_timer


def _coord_fmt():
    from main import app_state
    return app_state.coord_formatter


# ── Simulation modes ─────────────────────────────────────

class ApplySpeedRequest(BaseModel):
    mode: MovementMode = MovementMode.WALKING
    speed_kmh: float | None = None
    speed_min_kmh: float | None = None
    speed_max_kmh: float | None = None
    udid: str | None = None


@router.post("/apply-speed")
async def apply_speed(req: ApplySpeedRequest):
    """Hot-swap the active navigation's speed profile. The current
    _move_along_route loop re-interpolates from the current position
    with the new speed; already-completed progress is kept."""
    from config import resolve_speed_profile
    engine = await _engine(getattr(req, "udid", None) if 'req' in dir() else None)
    profile = resolve_speed_profile(
        req.mode.value,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh,
        speed_max_kmh=req.speed_max_kmh,
    )
    swapped = engine.apply_speed(profile)
    if not swapped:
        raise HTTPException(
            status_code=400,
            detail={"code": "no_active_route",
                    "message": "目前沒有進行中的路線,無法套用新速度"},
        )
    return {"status": "applied", "speed_mps": profile["speed_mps"]}


@router.post("/teleport")
async def teleport(req: TeleportRequest):
    _assert_device_enabled(getattr(req, "udid", None))
    engine = await _engine(getattr(req, "udid", None) if 'req' in dir() else None)
    cooldown = _cooldown()

    # Group mode (2+ engines): bypass cooldown entirely. The UI also locks the
    # toggle off, but the saved cooldown_enabled value is preserved so single-
    # device mode restores the user's preference automatically.
    from main import app_state as _app_state
    dual_mode = len(_app_state.simulation_engines) >= 2

    # Enforce cooldown server-side: if enabled and currently active,
    # refuse the teleport so API clients cannot bypass the UI guard.
    if not dual_mode and cooldown.enabled and cooldown.is_active and cooldown.remaining > 0:
        raise HTTPException(
            status_code=429,
            detail={
                "code": "cooldown_active",
                "message": f"冷卻中,還需等待 {int(cooldown.remaining)} 秒",
                "remaining_seconds": cooldown.remaining,
            },
        )

    old_pos = engine.current_position
    # Resolve which udid this action was targeting so device_lost cleanup
    # can be scoped to JUST that device in dual-device mode.
    action_udid = getattr(req, "udid", None) or _app_state._primary_udid

    # The op closure re-resolves the engine each call: full_reconnect
    # rebuilds it, so a captured reference would point at the dead one.
    async def _do_teleport():
        eng = await _engine(action_udid)
        if req.require_idle and eng.state != SimulationState.IDLE:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "simulation_not_idle",
                    "message": "路線或其他定位動作執行中，已取消 GPS 自動瞬移",
                    "state": eng.state.value,
                },
            )
        await eng.teleport(req.lat, req.lng)

    try:
        await _try_with_recovery_retry(action_udid, _do_teleport)
    except HTTPException:
        raise
    except DeviceLostError as e:
        raise (await _handle_device_lost(e, action_udid))
    except Exception as e:
        import traceback, logging
        logging.getLogger("locwarp").error("Teleport failed:\n%s", traceback.format_exc())
        # Also inspect the cause — nested DeviceLostError (e.g. re-raised from
        # the simulation engine retry loop) should still trigger cleanup.
        cause = e
        while cause is not None:
            if isinstance(cause, DeviceLostError):
                raise (await _handle_device_lost(cause, action_udid))
            cause = cause.__cause__
        raise HTTPException(status_code=500, detail=str(e))

    # Start cooldown if enabled and there was a previous position.
    # Skipped in dual mode for the same reason the check above is skipped.
    if old_pos and cooldown.enabled and not dual_mode:
        await cooldown.start(old_pos.lat, old_pos.lng, req.lat, req.lng)

    return {"status": "ok", "lat": req.lat, "lng": req.lng}


@router.post("/teleport/batch")
async def teleport_batch(req: BatchTeleportRequest):
    """Dispatch one GPS observation to a fixed device snapshot in parallel.

    The preflight resolves every requested engine and verifies the complete
    group is idle before the first write starts. Delivery is then launched in
    the same event-loop turn and aggregated per UDID. DVT itself cannot offer
    a distributed transaction across phones, so the response explicitly
    reports partial delivery; GPS Watch treats any partial result as terminal
    and stops before another coordinate can widen the divergence.
    """
    unique_udids: list[str] = []
    seen: set[str] = set()
    for raw_udid in req.udids:
        udid = str(raw_udid or "").strip()
        key = udid.lower()
        if not udid or key in seen:
            continue
        seen.add(key)
        unique_udids.append(udid)
    if len(unique_udids) < 2 or len(unique_udids) > 3:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_group_size",
                "message": "同步 GPS 需要 2 至 3 台不重複的裝置",
            },
        )

    for udid in unique_udids:
        _assert_device_enabled(udid)
    engines = await asyncio.gather(*(_engine(udid) for udid in unique_udids))
    if req.require_idle:
        busy = [
            {"udid": udid, "state": engine.state.value}
            for udid, engine in zip(unique_udids, engines)
            if engine.state != SimulationState.IDLE
        ]
        if busy:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "group_not_idle",
                    "message": "至少一台裝置正在執行路線，未送出同步座標",
                    "devices": busy,
                },
            )

    async def deliver(udid: str) -> dict:
        try:
            await teleport(TeleportRequest(
                lat=req.lat,
                lng=req.lng,
                udid=udid,
                require_idle=req.require_idle,
            ))
            return {"udid": udid, "ok": True}
        except HTTPException as exc:
            detail = exc.detail
            if isinstance(detail, dict):
                reason = str(detail.get("message") or detail.get("code") or detail)
            else:
                reason = str(detail)
            return {"udid": udid, "ok": False, "reason": reason, "status_code": exc.status_code}
        except Exception as exc:
            return {"udid": udid, "ok": False, "reason": str(exc) or type(exc).__name__}

    outcomes = await asyncio.gather(*(deliver(udid) for udid in unique_udids))
    succeeded = [item["udid"] for item in outcomes if item["ok"]]
    failed = [
        {key: value for key, value in item.items() if key != "ok"}
        for item in outcomes
        if not item["ok"]
    ]
    return {
        "status": "ok" if not failed else "partial_failed",
        "ok": succeeded,
        "failed": failed,
        "total": len(unique_udids),
        "lat": req.lat,
        "lng": req.lng,
    }


# Module-level background task set to keep strong references to fire-and-forget
# tasks. Without this, asyncio only keeps weak refs and Python can GC a task
# mid-execution (documented asyncio footgun). Tasks self-remove on completion.
_bg_tasks: set = set()


def _spawn(coro):
    import asyncio
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)

    def _on_done(t):
        _bg_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            import logging as _logging
            _logging.getLogger("locwarp").exception(
                "background task crashed: %s", exc, exc_info=exc
            )

    task.add_done_callback(_on_done)
    return task


@router.post("/navigate")
async def navigate(req: NavigateRequest):
    _assert_device_enabled(req.udid)
    engine = await _engine(getattr(req, "udid", None) if 'req' in dir() else None)
    _freeze_group_route_start(req.udid, route_kind="navigate")
    _spawn(engine.navigate(
        Coordinate(lat=req.lat, lng=req.lng), req.mode,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        straight_line=req.straight_line,
        route_engine=req.route_engine,
    ))
    return {"status": "started", "destination": {"lat": req.lat, "lng": req.lng}, "mode": req.mode}


@router.post("/loop")
async def loop(req: LoopRequest):
    _assert_device_enabled(req.udid)
    engine = await _engine(getattr(req, "udid", None) if 'req' in dir() else None)
    _freeze_group_route_start(req.udid, route_kind="start_loop")
    _spawn(engine.start_loop(
        req.waypoints, req.mode,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        pause_enabled=req.pause_enabled, pause_min=req.pause_min, pause_max=req.pause_max,
        straight_line=req.straight_line,
        route_engine=req.route_engine,
        lap_count=req.lap_count,
        jump_mode=req.jump_mode, jump_pre_delay=req.jump_pre_delay, jump_post_delay=req.jump_post_delay,
    ))
    return {"status": "started", "waypoints": len(req.waypoints), "mode": req.mode}


@router.post("/multistop")
async def multi_stop(req: MultiStopRequest):
    _assert_device_enabled(req.udid)
    engine = await _engine(getattr(req, "udid", None) if 'req' in dir() else None)
    _freeze_group_route_start(req.udid, route_kind="multi_stop")
    _spawn(engine.multi_stop(
        req.waypoints, req.mode, req.stop_duration, req.loop,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        pause_enabled=req.pause_enabled, pause_min=req.pause_min, pause_max=req.pause_max,
        straight_line=req.straight_line,
        route_engine=req.route_engine,
        jump_mode=req.jump_mode, jump_pre_delay=req.jump_pre_delay, jump_post_delay=req.jump_post_delay,
    ))
    return {"status": "started", "stops": len(req.waypoints), "mode": req.mode}


class InsertWaypointRequest(BaseModel):
    after_index: int
    lat: float
    lng: float
    udid: str | None = None


@router.post("/insert_waypoint")
async def insert_waypoint(req: InsertWaypointRequest):
    """Insert a new waypoint into the running multi-stop / loop route at
    after_index+1 without requiring the user to Stop+Start. See
    SimulationEngine.live_insert_waypoint for the splice / resume contract."""
    _assert_automation_available(req.udid)
    engine = await _engine(req.udid)
    _assert_automation_available(req.udid)
    try:
        result = await engine.live_insert_waypoint(req.after_index, req.lat, req.lng)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return result


@router.post("/randomwalk")
async def random_walk(req: RandomWalkRequest):
    _assert_device_enabled(req.udid)
    engine = await _engine(getattr(req, "udid", None) if 'req' in dir() else None)
    _freeze_group_route_start(req.udid, route_kind="random_walk")
    _spawn(engine.random_walk(
        req.center, req.radius_m, req.mode,
        speed_kmh=req.speed_kmh,
        speed_min_kmh=req.speed_min_kmh, speed_max_kmh=req.speed_max_kmh,
        pause_enabled=req.pause_enabled, pause_min=req.pause_min, pause_max=req.pause_max,
        seed=req.seed,
        straight_line=req.straight_line,
        route_engine=req.route_engine,
        center_mode=req.center_mode,
        forward_enabled=req.forward_enabled,
        forward_turn_deg=req.forward_turn_deg,
    ))
    return {"status": "started", "radius_m": req.radius_m, "mode": req.mode}


@router.post("/joystick/start")
async def joystick_start(req: JoystickStartRequest):
    _assert_device_enabled(req.udid)
    engine = await _engine(getattr(req, "udid", None) if 'req' in dir() else None)
    _freeze_group_route_start(req.udid, route_kind="joystick")
    try:
        await engine.joystick_start(req.mode)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "started", "mode": req.mode}


@router.post("/joystick/stop")
async def joystick_stop(udid: str | None = None):
    _assert_automation_available(udid)
    engine = await _engine(udid)
    await engine.joystick_stop()
    return {"status": "stopped"}


@router.post("/pause")
async def pause(udid: str | None = None):
    _assert_automation_available(udid)
    engine = await _engine(udid)
    _assert_automation_available(udid)
    await engine.pause()
    # A user pause is an explicit lifecycle boundary. In particular, do not
    # let a late reconnect callback resume a group that the operator just
    # paused while a phone was missing. ``cancel_recovery`` is idempotent and
    # also fences an already-frozen route when no recovery had opened yet.
    from main import app_state as _app_state
    coordinator = getattr(_app_state, "group_sync", None)
    if coordinator is not None:
        cancel_recovery = getattr(coordinator, "cancel_recovery", None)
        if callable(cancel_recovery):
            await cancel_recovery()
    return {"status": "paused"}


@router.post("/resume")
async def resume(udid: str | None = None):
    _assert_device_enabled(udid)
    engine = await _engine(udid)
    await engine.resume()
    return {"status": "resumed"}


@router.post("/goldditto/cycle")
async def goldditto_cycle(req: GoldDittoCycleRequest):
    from main import app_state as _app_state
    _assert_device_enabled(req.udid)
    action_udid = req.udid or _app_state._primary_udid

    async def _do_cycle():
        eng = await _engine(action_udid)
        await eng.goldditto_cycle(req.lat, req.lng, req.hold_ms)

    try:
        await _try_with_recovery_retry(action_udid, _do_cycle)
    except HTTPException:
        raise
    except DeviceLostError as e:
        raise (await _handle_device_lost(e, action_udid))
    except Exception as e:
        import traceback, logging
        logging.getLogger("locwarp").error("Gold Ditto cycle failed:\n%s", traceback.format_exc())
        cause = e
        while cause is not None:
            if isinstance(cause, DeviceLostError):
                raise (await _handle_device_lost(cause, action_udid))
            cause = cause.__cause__
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "ok", "lat": req.lat, "lng": req.lng}


@router.post("/restore")
async def restore(udid: str | None = None):
    _assert_automation_available(udid)
    from main import app_state as _app_state
    action_udid = udid or _app_state._primary_udid

    async def _do_restore():
        eng = await _engine(action_udid)
        await eng.restore()

    try:
        await _try_with_recovery_retry(action_udid, _do_restore)
    except DeviceLostError as e:
        raise (await _handle_device_lost(e, action_udid))
    coordinator = getattr(_app_state, "group_sync", None)
    if coordinator is not None:
        await coordinator.cancel_recovery()
        coordinator.cancel_pending_route_start(action_udid)
    return {"status": "restored"}


@router.post("/stop")
async def stop_movement(udid: str | None = None):
    """Stop active movement without clearing the simulated location.
    Keeps the device at its last reported position instead of restoring
    real GPS. restore() is a separate endpoint for that."""
    _assert_automation_available(udid)
    engine = await _engine(udid)
    await engine.stop()
    from main import app_state as _app_state
    coordinator = getattr(_app_state, "group_sync", None)
    if coordinator is not None:
        await coordinator.cancel_recovery()
        coordinator.cancel_pending_route_start(udid or _app_state._primary_udid)
    return {"status": "stopped"}


@router.delete("/simulation")
async def stop_simulation(udid: str | None = None):
    """Legacy endpoint: stop + restore. Kept for backwards compatibility,
    prefer /stop (movement only) or /restore (clear location)."""
    _assert_automation_available(udid)
    engine = await _engine(udid)
    await engine.restore()
    from main import app_state as _app_state
    coordinator = getattr(_app_state, "group_sync", None)
    if coordinator is not None:
        await coordinator.cancel_recovery()
        coordinator.cancel_pending_route_start(udid or _app_state._primary_udid)
    return {"status": "stopped"}


@router.get("/checkpoint")
async def get_route_checkpoint(udid: str | None = None):
    """Return crash-recovery route candidates without touching any device.

    The backend deliberately does not auto-resume a candidate on startup:
    callers receive a preview and must POST the same endpoint with
    ``confirm=true`` before a route task is created.
    """
    store = get_route_checkpoint_store()
    if udid:
        checkpoint = store.get(udid)
        return {
            "status": "available" if checkpoint else "none",
            "udid": udid,
            "checkpoint": checkpoint,
        }
    checkpoints = store.list()
    return {
        "status": "available" if checkpoints else "none",
        "count": len(checkpoints),
        "checkpoints": checkpoints,
    }


_CHECKPOINT_GROUP_START_TIMEOUT_SECONDS = 15.0
_CHECKPOINT_ROUTE_KINDS = frozenset({
    "navigate", "start_loop", "multi_stop", "random_walk",
})
_CHECKPOINT_DYNAMIC_STATES = frozenset({
    SimulationState.NAVIGATING.value,
    SimulationState.LOOPING.value,
    SimulationState.MULTI_STOP.value,
    SimulationState.RANDOM_WALK.value,
})


def _checkpoint_group_udids(raw_udids: list[str]) -> list[str]:
    """Normalise a user-selected target set without changing display casing."""
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_udids:
        value = str(raw or "").strip()
        key = value.casefold()
        if value and key not in seen:
            seen.add(key)
            result.append(value)
    return result


def _checkpoint_kind(checkpoint: dict[str, Any]) -> str:
    route = checkpoint.get("route")
    route = route if isinstance(route, dict) else {}
    snapshot = checkpoint.get("snapshot")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    return str(route.get("kind") or snapshot.get("kind") or "").strip()


def _checkpoint_plan_fingerprint(checkpoint: dict[str, Any]) -> str:
    """Stable route-plan identity, excluding per-device runtime progress."""
    snapshot = checkpoint.get("snapshot")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    args = snapshot.get("args")
    args = args if isinstance(args, dict) else {}
    try:
        return json.dumps(
            {"kind": _checkpoint_kind(checkpoint), "args": args},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        return ""


def _checkpoint_members(checkpoint: dict[str, Any]) -> set[str]:
    """Return persisted group identity, including the candidate's own UDID."""
    values = checkpoint.get("members")
    values = values if isinstance(values, list) else []
    result = {
        str(value or "").strip().casefold()
        for value in values
        if str(value or "").strip()
    }
    own = str(checkpoint.get("udid") or "").strip().casefold()
    if own:
        result.add(own)
    return result


def _checkpoint_app_state():
    """Resolve app state lazily so read-only checkpoint storage stays reusable."""
    from main import app_state

    return app_state


def _checkpoint_group_candidates(
    udids: list[str],
    store,
    *,
    require_all: bool,
) -> dict[str, Any]:
    """Validate persisted identity before any device operation is attempted."""
    expected = {value.casefold() for value in udids}
    candidates: dict[str, tuple[str, dict[str, Any]]] = {}
    missing: list[str] = []
    failures: list[dict[str, str]] = []
    for udid in udids:
        checkpoint = store.get(udid)
        if checkpoint is None:
            missing.append(udid)
            continue
        key = str(checkpoint.get("udid") or udid).strip().casefold()
        candidates[key] = (str(checkpoint.get("udid") or udid), checkpoint)

    if require_all and missing:
        failures.extend({"udid": udid, "reason": "checkpoint_missing"} for udid in missing)

    kinds: set[str] = set()
    plan_fingerprints: set[str] = set()
    for key, (udid, checkpoint) in candidates.items():
        kind = _checkpoint_kind(checkpoint)
        if kind not in _CHECKPOINT_ROUTE_KINDS:
            failures.append({"udid": udid, "reason": "route_kind_invalid"})
        else:
            kinds.add(kind)
            fingerprint = _checkpoint_plan_fingerprint(checkpoint)
            if fingerprint:
                plan_fingerprints.add(fingerprint)
            else:
                failures.append({"udid": udid, "reason": "route_plan_invalid"})
        members = _checkpoint_members(checkpoint)
        # A strict group candidate must carry the same persisted membership
        # set. This prevents two unrelated single-device crashes being
        # silently stitched into one route merely because the user selected
        # both rows in the UI.
        if len(expected) > 1 and members != expected:
            failures.append({"udid": udid, "reason": "group_membership_unverified"})

    if len(kinds) > 1:
        failures.append({"udid": "group", "reason": "route_kind_mismatch"})
    if len(plan_fingerprints) > 1:
        failures.append({"udid": "group", "reason": "route_plan_mismatch"})

    return {
        "expected": expected,
        "candidates": candidates,
        "missing": missing,
        "failures": failures,
    }


def _checkpoint_live_preflight(udids: list[str], app_state) -> dict[str, Any]:
    """Check live connection and idle state without lazy recovery side effects."""
    dm = app_state.device_manager
    engines: dict[str, Any] = {}
    failures: list[dict[str, str]] = []
    for udid in udids:
        key = udid.casefold()
        connection_key = _lookup_connection_key(dm, udid)
        if connection_key is None:
            failures.append({"udid": udid, "reason": "device_not_connected"})
            continue
        engine = _lookup_engine(app_state, udid)
        if engine is None:
            failures.append({"udid": udid, "reason": "engine_missing"})
            continue
        engines[key] = engine
        state = getattr(getattr(engine, "state", None), "value", getattr(engine, "state", None))
        if state != SimulationState.IDLE.value:
            failures.append({
                "udid": udid,
                "reason": "simulation_not_idle",
                "state": str(state or "unknown"),
            })
    return {"engines": engines, "failures": failures}


def _checkpoint_group_preflight_payload(
    udids: list[str],
    structural: dict[str, Any],
    live: dict[str, Any],
) -> dict[str, Any]:
    failures = [*structural["failures"], *live["failures"]]
    return {
        "ok": not failures and not structural["missing"],
        "failed": failures,
        "missing_udids": list(structural["missing"]),
        "udids": list(udids),
    }


async def _wait_for_checkpoint_group_start(
    udids: list[str],
    tasks: list[asyncio.Task],
    engines: dict[str, Any],
    *,
    timeout: float = _CHECKPOINT_GROUP_START_TIMEOUT_SECONDS,
) -> tuple[list[str], list[dict[str, str]]]:
    """Wait only for route startup, never for the route's full lifetime."""
    ready: set[str] = set()
    failures: list[dict[str, str]] = []
    failure_keys: set[str] = set()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.1, float(timeout))

    def add_failure(udid: str, reason: str) -> None:
        key = udid.casefold()
        if key in failure_keys:
            return
        failure_keys.add(key)
        failures.append({"udid": udid, "reason": reason})

    while True:
        for udid, task in zip(udids, tasks):
            key = udid.casefold()
            engine = engines.get(key)
            state = getattr(getattr(engine, "state", None), "value", getattr(engine, "state", None))
            if state in _CHECKPOINT_DYNAMIC_STATES:
                ready.add(key)
            elif state == SimulationState.DISCONNECTED.value:
                add_failure(udid, "device_disconnected_during_start")
            if task.done() and key not in ready:
                if task.cancelled():
                    add_failure(udid, "resume_task_cancelled")
                else:
                    try:
                        task.result()
                    except Exception as exc:
                        add_failure(udid, str(exc) or type(exc).__name__)
                    else:
                        # resume_from_snapshot deliberately catches handler
                        # failures; a completed task without a dynamic engine
                        # state is therefore still a failed startup.
                        add_failure(udid, "resume_did_not_start")

        if failures:
            return [udid for udid in udids if udid.casefold() in ready], failures
        if len(ready) == len(udids):
            return list(udids), []
        if loop.time() >= deadline:
            for udid in udids:
                if udid.casefold() not in ready:
                    add_failure(udid, "resume_start_timeout")
            return [udid for udid in udids if udid.casefold() in ready], failures
        await asyncio.sleep(0.05)


async def _abort_checkpoint_group(
    tasks: list[asyncio.Task],
    engines: dict[str, Any],
) -> None:
    """Cancel launch tasks, then stop every route that managed to start."""
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    stop_calls = []
    for engine in engines.values():
        stop = getattr(engine, "stop", None)
        if callable(stop):
            try:
                result = stop()
                if inspect.isawaitable(result):
                    stop_calls.append(result)
            except Exception:
                continue
    if stop_calls:
        await asyncio.gather(*stop_calls, return_exceptions=True)


@router.post("/checkpoint/resume")
async def resume_route_checkpoint(req: RouteCheckpointResumeRequest):
    """Preview or explicitly resume one persisted route candidate.

    ``confirm`` defaults to false and is intentionally a no-op preview.  A
    confirmed request starts a normal background route task only after the
    target engine is idle; no route is silently revived during app startup.
    """
    store = get_route_checkpoint_store()
    candidates = store.list() if not req.udid else []
    target_udid = req.udid
    if target_udid is None:
        if len(candidates) == 1:
            target_udid = str(candidates[0].get("udid") or "")
        elif len(candidates) > 1:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "checkpoint_target_required",
                    "message": "有多個路線續跑候選，請指定 udid",
                    "udids": [item.get("udid") for item in candidates],
                },
            )
    if not target_udid:
        return {"status": "none", "checkpoint": None}

    checkpoint = store.get(target_udid)
    if checkpoint is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "checkpoint_not_found", "message": "找不到可續跑的路線候選"},
        )
    if not req.confirm:
        return {
            "status": "preview",
            "requires_confirmation": True,
            "udid": target_udid,
            "checkpoint": checkpoint,
        }

    _assert_device_enabled(target_udid)
    engine = await _engine(target_udid)
    if engine.state != SimulationState.IDLE:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "simulation_not_idle",
                "message": "裝置目前仍有定位動作，請先停止後再續跑",
                "state": engine.state.value,
            },
        )
    # _spawn retains a strong reference and lets this API return immediately;
    # the explicit confirmation is the only path that creates this task.
    _spawn(engine.resume_from_checkpoint(checkpoint))
    return {
        "status": "started",
        "udid": target_udid,
        "kind": checkpoint.get("snapshot", {}).get("kind"),
        "checkpoint_id": checkpoint.get("checkpoint_id"),
    }


@router.post("/checkpoint/resume-group")
async def resume_route_checkpoint_group(req: RouteCheckpointGroupRequest):
    """Resume a strict multi-device route as one preflighted operation.

    Unlike the legacy per-device endpoint, this path never calls the lazy
    ``_engine`` recovery helper. Every persisted member, live connection and
    idle engine must be present before the first background route task is
    created. If a route task fails to enter a dynamic state during the bounded
    startup window, all launched tasks are cancelled/stopped and the API
    reports the partial result instead of letting the phones diverge.
    """
    udids = _checkpoint_group_udids(req.udids)
    if len(udids) < 2 or len(udids) > 3:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_group_size",
                "message": "同步續跑需要 2 至 3 台不重複的裝置",
            },
        )

    if req.confirm:
        for udid in udids:
            _assert_device_enabled(udid)

    store = get_route_checkpoint_store()
    structural = _checkpoint_group_candidates(udids, store, require_all=True)
    app_state = _checkpoint_app_state()
    live = _checkpoint_live_preflight(udids, app_state)
    preflight = _checkpoint_group_preflight_payload(udids, structural, live)
    if not preflight["ok"]:
        if req.confirm:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "checkpoint_group_preflight_failed",
                    "message": "同步續跑未啟動：請確認所有路線候選都存在、裝置已連線且目前閒置",
                    "preflight": preflight,
                },
            )
        # Keep the read-only preview useful: the UI can show exactly which
        # member is missing/busy before the user presses the explicit action.
        return {
            "status": "preview",
            "requires_confirmation": True,
            "strict_sync": True,
            "preflight": preflight,
            "checkpoints": [item[1] for item in structural["candidates"].values()],
        }

    if not req.confirm:
        return {
            "status": "preview",
            "requires_confirmation": True,
            "strict_sync": True,
            "preflight": preflight,
            "checkpoints": [item[1] for item in structural["candidates"].values()],
        }

    # No await occurs between this final preflight and task creation. The
    # event loop cannot interleave a disconnect in the critical launch turn.
    group_sync = getattr(app_state, "group_sync", None)
    if group_sync is not None:
        group_sync.freeze_membership(udids, route_kind="checkpoint")
    primary_key = str(getattr(app_state, "_primary_udid", "") or "").casefold()
    leader_key = primary_key if primary_key in structural["candidates"] else udids[0].casefold()
    # Every member resumes from the same persisted progress snapshot.  Using
    # per-device samples (written on independent two-second timers) can start
    # the phones a few route points apart even when their plans match.
    leader_checkpoint = structural["candidates"][leader_key][1]
    tasks: list[asyncio.Task] = []
    for udid in udids:
        key = udid.casefold()
        tasks.append(_spawn(live["engines"][key].resume_from_checkpoint(leader_checkpoint)))

    started, failures = await _wait_for_checkpoint_group_start(
        udids, tasks, live["engines"],
    )
    if failures:
        await _abort_checkpoint_group(tasks, live["engines"])
        if group_sync is not None:
            group_sync.cancel_pending_route_start()
        originals = [
            structural["candidates"][udid.casefold()][1]
            for udid in udids
        ]
        if not store.replace_many(originals):
            failures.append({"udid": "group", "reason": "checkpoint_restore_failed"})
        raise HTTPException(
            status_code=502,
            detail={
                "code": "checkpoint_group_start_failed",
                "message": f"同步續跑啟動失敗，已停止 {len(started)}/{len(udids)} 台，未允許分岔",
                "strict_sync": True,
                "started_udids": started,
                "failed": failures,
            },
        )

    first_checkpoint = structural["candidates"][udids[0].casefold()][1]
    return {
        "status": "started",
        "strict_sync": True,
        "udids": udids,
        "kind": _checkpoint_kind(first_checkpoint),
        "checkpoint_ids": [
            structural["candidates"][udid.casefold()][1].get("checkpoint_id")
            for udid in udids
        ],
    }


@router.post("/checkpoint/discard-group")
async def discard_route_checkpoint_group(req: RouteCheckpointGroupRequest):
    """Explicitly discard a persisted strict-group candidate set atomically."""
    udids = _checkpoint_group_udids(req.udids)
    if len(udids) < 2 or len(udids) > 3:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_group_size",
                "message": "同步丟棄需要 2 至 3 台不重複的裝置",
            },
        )
    store = get_route_checkpoint_store()
    structural = _checkpoint_group_candidates(udids, store, require_all=False)
    if structural["failures"]:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "checkpoint_group_invalid",
                "message": "路線候選的同步群組資訊不一致，未丟棄任何候選",
                "failed": structural["failures"],
            },
        )
    if not structural["candidates"]:
        return {"status": "none", "udids": [], "missing_udids": udids}
    if not req.confirm:
        return {
            "status": "preview",
            "requires_confirmation": True,
            "udids": [item[0] for item in structural["candidates"].values()],
            "missing_udids": structural["missing"],
        }
    removed = store.delete_many(udids)
    if not removed:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "checkpoint_group_discard_failed",
                "message": "路線候選未能原子丟棄，請稍後重試",
            },
        )
    return {
        "status": "discarded",
        "udids": removed,
        "missing_udids": structural["missing"],
    }


@router.delete("/checkpoint")
async def discard_route_checkpoint(udid: str | None = None):
    """Discard a recovery candidate after the user explicitly rejects it."""
    store = get_route_checkpoint_store()
    if udid:
        return {"status": "discarded" if store.delete(udid) else "none", "udid": udid}
    candidates = store.list()
    if len(candidates) > 1:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "checkpoint_target_required",
                "message": "有多個路線候選，請指定 udid",
            },
        )
    if not candidates:
        return {"status": "none"}
    target = str(candidates[0].get("udid") or "")
    return {"status": "discarded" if store.delete(target) else "none", "udid": target}


@router.get("/debug")
async def debug_info():
    """Debug endpoint to check engine and location service state."""
    from main import app_state
    engine = app_state.simulation_engine
    if engine is None:
        return {"engine": None}
    loc_svc = engine.location_service
    return {
        "engine": type(engine).__name__,
        "state": engine.state.value if engine.state else None,
        "current_position": {"lat": engine.current_position.lat, "lng": engine.current_position.lng} if engine.current_position else None,
        "location_service": type(loc_svc).__name__ if loc_svc else None,
        "location_service_active": getattr(loc_svc, '_active', None),
    }


@router.get("/status", response_model=SimulationStatus)
async def get_status(udid: str | None = None):
    from main import app_state

    # Fast path for "no device connected" so polling /api/location/status
    # does not block for ~10 seconds in _engine()'s lazy-discovery retry
    # loop, which the frontend currently surfaces as a timeout.
    if udid is None:
        if app_state.simulation_engine is None and not app_state.device_manager._connections:
            status = SimulationStatus(state=SimulationState.DISCONNECTED)
            cooldown = _cooldown()
            cs = cooldown.get_status()
            status.cooldown_remaining = cs["remaining_seconds"]
            return status
    else:
        if app_state.get_engine(udid) is None and udid not in app_state.device_manager._connections:
            status = SimulationStatus(state=SimulationState.DISCONNECTED)
            cooldown = _cooldown()
            cs = cooldown.get_status()
            status.cooldown_remaining = cs["remaining_seconds"]
            return status

    engine = await _engine(udid)
    status = engine.get_status()
    cooldown = _cooldown()
    cs = cooldown.get_status()
    status.cooldown_remaining = cs["remaining_seconds"]
    return status


@router.get("/snapshot")
async def get_simulation_snapshot():
    """Return the current in-memory simulation-engine status snapshot.

    This endpoint is intentionally a cache read for UI hydration.  It must
    not call :func:`_engine`, discover devices, connect to a tunnel, or mark
    connection/GPS health.  Device discovery and recovery remain owned by
    their existing background/lifecycle paths; callers should treat an
    empty ``devices`` list as the current backend cache, not as a hardware
    scan result.
    """
    from main import app_state

    # Copy the registry before asking engines for their synchronous status so
    # a concurrent disconnect/replacement cannot mutate the dict while this
    # request is constructing its response.  Do not use AppState.get_engine()
    # or the legacy primary accessor here: hydration must reflect every engine
    # currently owned by this backend instance.
    engines = getattr(app_state, "simulation_engines", {}) or {}
    try:
        current_engines = list(engines.items())
    except AttributeError:
        current_engines = []

    devices = []
    for stored_udid, engine in current_engines:
        status = engine.get_status()
        # SimulationEngine returns SimulationStatus.  Keep the boundary
        # explicit so enums/nested Coordinates are JSON values and so this
        # endpoint remains a pure read of the engine's cached state.
        payload = status.model_dump(mode="json")
        if not isinstance(payload, dict):
            payload = dict(payload)
        payload["udid"] = str(stored_udid).strip().casefold()

        # ``SimulationStatus`` describes the current leg.  Multi-stop and
        # looping handlers retain the distance of future legs on this
        # private, in-memory offset and include it in their position-update
        # events.  Keep both views in this hydration snapshot so a polling
        # refresh cannot make a whole-route ETA jump back to the next leg.
        leg_remaining = payload.get("distance_remaining", 0.0)
        leg_eta = payload.get("eta_seconds", 0.0)
        try:
            leg_remaining = float(getattr(engine, "distance_remaining", leg_remaining))
        except (TypeError, ValueError):
            leg_remaining = float(payload.get("distance_remaining") or 0.0)
        try:
            leg_eta = float(leg_eta)
        except (TypeError, ValueError):
            leg_eta = 0.0
        try:
            route_offset = float(getattr(engine, "_route_offset_remaining", 0.0) or 0.0)
        except (TypeError, ValueError):
            route_offset = 0.0
        if route_offset:
            try:
                speed_mps = float(getattr(engine, "_current_speed_mps", payload.get("speed_mps", 0.0)) or 0.0)
            except (TypeError, ValueError):
                speed_mps = 0.0
            leg_eta = leg_remaining / speed_mps if speed_mps > 0.0 else 0.0
            payload["distance_remaining"] = leg_remaining + route_offset
            payload["eta_seconds"] = payload["distance_remaining"] / speed_mps if speed_mps > 0.0 else 0.0
        payload["leg_distance_remaining"] = leg_remaining
        payload["leg_eta_seconds"] = leg_eta
        # This is deliberately an attribute read: status hydration must not
        # probe or otherwise touch the location service.
        payload["location_active"] = getattr(
            getattr(engine, "location_service", None), "_active", None
        )
        devices.append(payload)

    primary = getattr(app_state, "_primary_udid", None)
    primary_udid = None if primary is None else str(primary).strip().casefold()
    response = {"devices": devices, "primary_udid": primary_udid}
    # Keep hydration read-only: the group coordinator only reads in-memory
    # engines, policy and bounded history. Older embedders/tests without a
    # coordinator retain the original response shape.
    coordinator = getattr(app_state, "group_sync", None)
    if coordinator is not None:
        status_reader = getattr(coordinator, "status_payload", None)
        if callable(status_reader):
            response["group_sync"] = status_reader()
    return response


# ── Cooldown ──────────────────────────────────────────────

@router.get("/cooldown/status", response_model=CooldownStatus, tags=["cooldown"])
async def cooldown_status():
    cd = _cooldown()
    s = cd.get_status()
    return CooldownStatus(**s)


@router.put("/cooldown/settings", tags=["cooldown"])
async def cooldown_settings(req: CooldownSettings):
    cd = _cooldown()
    cd.enabled = req.enabled
    if not req.enabled:
        await cd.dismiss()
    return {"enabled": cd.enabled}


@router.post("/cooldown/dismiss", tags=["cooldown"])
async def cooldown_dismiss():
    cd = _cooldown()
    await cd.dismiss()
    return {"status": "dismissed"}


# ── Coordinate format ────────────────────────────────────

@router.get("/settings/coord-format", tags=["settings"])
async def get_coord_format():
    fmt = _coord_fmt()
    return {"format": fmt.format.value}


@router.put("/settings/coord-format", tags=["settings"])
async def set_coord_format(req: CoordFormatRequest):
    fmt = _coord_fmt()
    fmt.format = req.format
    return {"format": fmt.format.value}


# --- Initial map position (persisted in settings.json) ---

class _InitialPosRequest(BaseModel):
    lat: float | None = None
    lng: float | None = None


@router.get("/settings/initial-position", tags=["settings"])
async def get_initial_position():
    from main import app_state
    pos = app_state._initial_map_position
    return {"position": pos}  # {"position": null} or {"position": {"lat","lng"}}


@router.put("/settings/initial-position", tags=["settings"])
async def set_initial_position(req: _InitialPosRequest):
    """Pass `{lat: null, lng: null}` (or omit) to clear the custom initial
    map center and fall back to the default on next launch."""
    from main import app_state
    if req.lat is None or req.lng is None:
        app_state._initial_map_position = None
    else:
        if not (-90 <= req.lat <= 90) or not (-180 <= req.lng <= 180):
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_coord", "message": "lat must be in [-90, 90], lng in [-180, 180]"},
            )
        app_state._initial_map_position = {"lat": float(req.lat), "lng": float(req.lng)}
    app_state.save_settings()
    return {"position": app_state._initial_map_position}
