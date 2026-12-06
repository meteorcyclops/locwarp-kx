from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Literal
from contextlib import suppress
import math
import time

from models.schemas import DeviceInfo
from core.device_automation import AutomationBusyError, automation_registry
from core.wifi_sessions import WifiSessionManager, WifiSessionError

router = APIRouter(prefix="/api/device", tags=["device"])


def _dm():
    from main import app_state
    return app_state.device_manager


# The session manager is created lazily so importing this router remains safe
# for the worker child and for hardware-free tests.  AppState may inject one
# during startup under either name; the local fallback keeps the new API
# usable while older main.py revisions are still running.
_wifi_session_manager: WifiSessionManager | None = None


def get_wifi_session_manager() -> WifiSessionManager:
    global _wifi_session_manager
    try:
        from main import app_state
        injected = getattr(app_state, "wifi_sessions", None) or getattr(
            app_state, "wifi_session_manager", None
        )
        if injected is not None:
            _wifi_session_manager = injected
            return injected
    except (ImportError, AttributeError):
        pass
    if _wifi_session_manager is None:
        _wifi_session_manager = WifiSessionManager(
            connect_callback=_default_wifi_session_connect,
            discover_callback=_default_wifi_session_discover,
            discover_fallback_callback=_default_wifi_session_discover_fallback,
            health_callback=_default_wifi_session_health,
            disconnect_callback=_default_wifi_session_disconnect,
            route_active_callback=_default_wifi_session_route_active,
            pause_route_callback=_default_wifi_session_pause_route,
            resume_route_callback=_default_wifi_session_resume_route,
            usb_repair_callback=_default_wifi_session_usb_repair,
            ddi_mount_callback=_default_wifi_session_ddi_mount,
            reveal_developer_mode_callback=_default_wifi_session_reveal_developer_mode,
        )
    return _wifi_session_manager


def set_wifi_session_manager(manager: WifiSessionManager | None) -> None:
    """Inject/replace the manager from AppState or hardware-free tests."""

    global _wifi_session_manager
    _wifi_session_manager = manager


def _wifi_session_manager_if_present() -> WifiSessionManager | None:
    """Read an injected manager without creating one from legacy paths."""

    if _wifi_session_manager is not None:
        return _wifi_session_manager
    try:
        from main import app_state
        manager = getattr(app_state, "wifi_sessions", None) or getattr(
            app_state, "wifi_session_manager", None
        )
        return manager if isinstance(manager, WifiSessionManager) else None
    except (ImportError, AttributeError):
        return None


async def request_managed_wifi_recovery(
    udid: str,
    *,
    reason: str = "transport_lost",
    request: dict | None = None,
) -> bool:
    """Hand a transport loss to the managed owner when it owns this UDID.

    Legacy location/watchdog code can observe a dead channel at the same time
    as the session manager.  Once a session has persisted preferences (or
    already has a managed operation in flight), this helper routes the event
    to that owner and returns ``True`` even when the owner deliberately parks
    a disabled/cancelled/USB-preferred device.  Callers use the boolean as a
    fail-closed boundary: a managed UDID must never fall through to another
    full-reconnect loop or destructive cleanup.  An unconfigured inventory
    row is only discovery state, so legacy recovery remains available for it.
    """
    manager = _wifi_session_manager_if_present()
    if manager is None:
        return False

    try:
        snapshot = manager.session(str(udid))
    except Exception:
        _tunnel_logger.warning(
            "Could not inspect managed WiFi session for %s",
            _short_udid(udid),
            exc_info=True,
        )
        # A present manager is the ownership boundary.  Do not let a broken
        # inspection path revive the old owner for a device that may already
        # be managed; the next explicit connect can repair the state.
        return True
    if snapshot is None:
        return False

    configured = bool(snapshot.get("preferences_configured")) if isinstance(snapshot, dict) else False
    try:
        pending = bool(manager.has_pending_operation(str(udid)))
    except Exception:
        pending = bool(
            isinstance(snapshot, dict)
            and snapshot.get("operation_id")
            and snapshot.get("phase") in {
                "checking",
                "discovering",
                "connecting",
                "verifying",
            }
        )
    if not configured and not pending:
        return False

    notify = getattr(manager, "notify_transport_lost", None)
    if not callable(notify):
        _tunnel_logger.warning(
            "Managed WiFi session has no recovery callback for %s; holding legacy owner",
            _short_udid(udid),
        )
        return True
    try:
        recovery_request = dict(request or {})
        # A transport-loss event is already an unplanned handoff.  Give the
        # managed owner permission to park the route/coordinator snapshot so
        # an active route does not turn a safe recovery request into a
        # misleading ``route_active`` action-required state.
        recovery_request.setdefault("pause_route", True)
        result = notify(
            str(udid),
            reason=str(reason or "transport_lost"),
            request=recovery_request,
        )
        if hasattr(result, "__await__"):
            result = await result
        # A non-null snapshot means the manager accepted the event, including
        # an intentional parked/disabled response.  Treat an unexpected null
        # as managed too: the session existed when ownership was checked, and
        # falling back could start a sibling worker.
        del result
        return True
    except Exception:
        _tunnel_logger.warning(
            "Managed WiFi recovery request failed for %s; legacy recovery held",
            _short_udid(udid),
            exc_info=True,
        )
        return True


async def _default_wifi_session_discover(session, network):
    del session, network
    # The managed session tries fresh Bonjour advertisements before paying for
    # a subnet/full-port scan.  A separate fallback callback is invoked only
    # when those candidates fail to connect or verify.
    return await _wifi_tunnel_discover_impl(include_fallback=False)


async def _default_wifi_session_discover_fallback(session, network):
    del session, network
    # One shared deadline covers subnet probes and port scans.  Collect partial
    # results inside that deadline rather than racing an outer wait_for against
    # the scan's own timeout and discarding already-discovered phones.
    return await _wifi_tunnel_discover_impl(
        include_mdns=False,
        include_fallback=True,
        fallback_deadline=asyncio.get_running_loop().time() + WIFI_DISCOVERY_BUDGET,
    )


async def _default_wifi_session_connect(udid, endpoint, session):
    """Adapt the owned-session operation to the legacy tunnel primitives.

    ``wifi_tunnel_start_and_connect`` performs the RemotePairing UDID
    handshake before returning.  The manager therefore treats its result as
    verified, while still recording the requested endpoint separately from
    the RSD address returned by the worker.
    """

    del session
    request = WifiTunnelStartRequest(
        ip=str(endpoint.get("ip") or ""),
        port=int(endpoint.get("port") or 49152),
        ports=[int(p) for p in (endpoint.get("ports") or []) if str(p).isdigit()],
        udid=str(udid),
        rescan=False,
    )
    try:
        result = await wifi_tunnel_start_and_connect(request)
    except HTTPException as exc:
        detail = exc.detail
        if isinstance(detail, dict):
            raise WifiSessionError(
                str(detail.get("message") or detail.get("code") or "WiFi connect failed"),
                code=str(detail.get("code") or "connect_failed"),
                # Legacy start only has an authoritative identity after a
                # successful worker handshake; an error never proves the
                # target pair record is invalid.
                verified_target=bool(detail.get("verified_target", False)),
            ) from exc
        raise
    payload = dict(result or {})
    returned_udid = str(payload.get("udid") or payload.get("device_udid") or "").strip()
    if not returned_udid:
        raise WifiSessionError(
            "WiFi tunnel did not return a verified device identity",
            code="identity_unverified",
            verified_target=False,
        )
    if _normalize_udid(returned_udid) != _normalize_udid(udid):
        raise WifiSessionError(
            "WiFi tunnel identity does not match the requested device",
            code="identity_mismatch",
            verified_target=False,
        )
    return {
        **payload,
        "udid": returned_udid,
        "verified": True,
        "verified_ip": str(endpoint.get("ip") or ""),
        "port": int((result or {}).get("port") or endpoint.get("port") or 49152),
        "transport": "wifi",
        "connected": True,
    }


async def _default_wifi_session_health(udid, session, result):
    del result
    try:
        from main import app_state
        dm = app_state.device_manager
        conn = dm._connection_for(udid)
        if conn is None:
            return {"connected": False, "terminal": True}
        healthy = await _network_connection_is_healthy(udid, conn)
        # A failed read-only control probe is not proof that DVT/GPS stopped.
        # Revalidate ownership after the await and retain the independent ACK
        # evidence below, even when the probe failed or the worker was busy.
        worker = getattr(conn, "worker", None)
        worker_running = getattr(worker, "is_running", None)
        userspace = getattr(conn, "userspace_tunnel", None)
        tunnel_dead = False
        if userspace is not None:
            tun = getattr(userspace, "tun", None)
            watcher = getattr(tun, "_transport_watcher", None) if tun is not None else None
            tunnel_dead = (
                getattr(userspace, "rsd", None) is None or tun is None
                or bool(getattr(tun, "_closed", False))
                or bool(watcher is not None and watcher.done())
            )
        terminal = bool(
            dm._connection_for(udid) is not conn
            or (callable(worker_running) and not worker_running()) or tunnel_dead
        )
        transport = getattr(conn, "connection_type", None) or "Network"
        snapshot: dict[str, object] = {
            "ready": healthy and not terminal,
            "connected": healthy and not terminal,
            "terminal": terminal,
            "transport": transport,
            "gps_ack_fresh": False,
            "gps_ready": False,
        }
        worker_health = getattr(worker, "last_health_result", None)
        if isinstance(worker_health, dict):
            snapshot.update({
                "heartbeat_busy": worker_health.get("heartbeat_busy") is True,
                "heartbeat_transport_alive": worker_health.get("heartbeat_transport_alive"),
                "heartbeat_probe": worker_health.get("heartbeat_probe"),
                "heartbeat_last_probe_unix": worker_health.get("heartbeat_last_probe_unix"),
                "heartbeat_last_success_unix": worker_health.get("heartbeat_last_success_unix"),
                "heartbeat_latency_ms": worker_health.get("heartbeat_latency_ms"),
                "heartbeat_error_cause": worker_health.get("heartbeat_error_cause"),
            })
        # Existing location health is read-only evidence.  A health check
        # must never issue an arbitrary coordinate write just to turn the
        # indicator green.
        tracker = getattr(app_state, "connection_health", None)
        health = tracker.get_device(udid) if tracker is not None else None
        if isinstance(health, dict):
            last_success = health.get("last_location_success_unix")
            channel_state = health.get("location_channel_state")
            active = health.get("location_active") is True
            valid_timestamp = (
                isinstance(last_success, (int, float))
                and not isinstance(last_success, bool) and math.isfinite(last_success)
            )
            age = time.time() - last_success if valid_timestamp else float("inf")
            # Preserve historical evidence for the displayed last-success
            # clock, but never use an ACK from before this connection as its
            # first verification. An idle successful teleport remains verified;
            # only a running route requires continuously fresh updates.
            if valid_timestamp:
                snapshot["last_success_unix"] = last_success
            boundary = max(
                float(getattr(session, "connected_since_unix", None) or 0),
                float(health.get("connected_since_unix") or 0),
            )
            own_ack = valid_timestamp and last_success >= boundary and age >= 0
            fresh_ack = bool(
                not terminal and own_ack and active
                and channel_state == "healthy" and age < 3.0
            )
            snapshot["gps_ack_fresh"] = fresh_ack
            if fresh_ack:
                snapshot.update(connected=True, ready=True)
            if (
                not terminal and own_ack and (healthy or fresh_ack)
                and channel_state in {"healthy", "idle"}
                and (not active or age < 12.0)
            ):
                snapshot["gps_ready"] = True
            else:
                snapshot["gps_ready"] = False
        return snapshot
    except Exception:
        return {"ready": False, "connected": False, "terminal": False, "gps_ready": False}


async def _default_wifi_session_disconnect(
    udid,
    session=None,
    result=None,
    cleanup_token=None,
    operation_id=None,
    generation=None,
    reason=None,
):
    del session, result, operation_id, generation, reason
    # A cancel/network change can leave a best-effort cleanup callback alive
    # while a replacement operation starts.  Refuse a stale token before the
    # UDID-wide legacy cleanup helper looks at DeviceManager.
    manager = _wifi_session_manager_if_present()
    if manager is not None and cleanup_token is not None:
        if not manager.cleanup_is_current(str(udid), str(cleanup_token)):
            return False
    with suppress(Exception):
        await _cleanup_wifi_connection_for(str(udid), caller="wifi_session_owner")
    with suppress(Exception):
        await _tear_down_tunnel(str(udid), caller="wifi_session_owner")


async def _default_wifi_session_route_active(udid, session=None):
    del session
    try:
        from main import app_state
        engine = app_state.simulation_engines.get(udid)
        if engine is None:
            engine = next(
                (
                    value
                    for key, value in app_state.simulation_engines.items()
                    if _normalize_udid(key) == _normalize_udid(udid)
                ),
                None,
            )
        if engine is None:
            return False
        state = getattr(getattr(engine, "state", None), "value", getattr(engine, "state", None))
        return state not in (None, "idle", "disconnected", "paused")
    except Exception:
        return False


async def _default_wifi_session_pause_route(udid, session=None):
    from main import app_state
    engine = app_state.simulation_engines.get(udid)
    if engine is None:
        engine = next(
            (
                value
                for key, value in app_state.simulation_engines.items()
                if _normalize_udid(key) == _normalize_udid(udid)
            ),
            None,
        )
    capture = getattr(engine, "capture_resumable_snapshot", None)
    snapshot = capture(allow_disconnected=True) if callable(capture) else None
    coordinator = getattr(app_state, "group_sync", None)
    begin = getattr(coordinator, "begin_transport_switch", None)
    if not callable(begin):
        begin = getattr(coordinator, "transport_switch_begin", None)
    group_switch = None
    if callable(begin):
        try:
            group_switch = await begin(
                str(udid),
                from_transport=getattr(session, "transport", None),
                to_transport="Network",
                reason="wifi_session_transport_switch",
                snapshot=snapshot,
            )
        except Exception:
            _tunnel_logger.warning(
                "Group transport-switch begin failed for %s; refusing local-only route pause",
                udid,
                exc_info=True,
            )
            raise WifiSessionError(
                "Could not pause the owning route for transport switch",
                code="route_pause_failed",
            )

    if isinstance(group_switch, dict) and group_switch.get("ok") is False:
        # A terminal/cancelled strict-group recovery owns the route decision;
        # do not silently pause/resume a single engine around it.
        return {
            "route_snapshot": snapshot,
            "group_switch": group_switch,
            "switch_blocked": True,
        }

    group_handled = bool(
        isinstance(group_switch, dict)
        and group_switch.get("ok")
        and group_switch.get("status") not in {"not_group", "no_recovery"}
    )
    if not group_handled:
        pause = getattr(engine, "pause", None)
        if callable(pause):
            value = pause()
            if hasattr(value, "__await__"):
                await value
    return {
        "route_snapshot": snapshot,
        "group_switch": group_switch,
        "local_paused": not group_handled,
    }


async def _default_wifi_session_resume_route(
    udid,
    snapshot=None,
    session=None,
    success=True,
):
    from main import app_state
    switch = snapshot.get("group_switch") if isinstance(snapshot, dict) else None
    coordinator = getattr(app_state, "group_sync", None)
    group_handled = bool(
        isinstance(switch, dict)
        and switch.get("ok")
        and switch.get("status") not in {"not_group", "no_recovery"}
    )
    if group_handled and coordinator is not None:
        if success:
            complete = getattr(coordinator, "complete_transport_switch", None)
            if not callable(complete):
                complete = getattr(coordinator, "transport_switch_complete", None)
            if callable(complete):
                await complete(
                    str(udid),
                    transport=getattr(session, "transport", None) or "Network",
                    position_ack=None,
                    group_id=switch.get("group_id"),
                )
        else:
            failed = getattr(coordinator, "fail_transport_switch", None)
            if not callable(failed):
                failed = getattr(coordinator, "transport_switch_failed", None)
            if callable(failed):
                await failed(
                    str(udid),
                    reason="wifi_session_transport_switch_failed",
                    retryable=False,
                    group_id=switch.get("group_id"),
                )
        # The coordinator owns all group members and the retained snapshot.
        # In particular, a failed switch must not resume one engine locally.
        return
    # A single-device route has no group coordinator.  Resume it only after
    # the new channel was actually verified; failure/cancel leaves it parked.
    if not success:
        return
    engine = app_state.simulation_engines.get(udid)
    if engine is None:
        engine = next(
            (
                value
                for key, value in app_state.simulation_engines.items()
                if _normalize_udid(key) == _normalize_udid(udid)
            ),
            None,
        )
    if engine is None:
        return
    state = getattr(getattr(engine, "state", None), "value", getattr(engine, "state", None))
    # A freshly-created engine has no active task to resume. Do not call
    # ``resume_from_snapshot`` here: that method runs a full route and would
    # replay movement without an explicit user action. Existing paused
    # engines can safely continue through their own pause event.
    if state not in {"paused", "PAUSED"}:
        _tunnel_logger.info(
            "WiFi handoff succeeded but no paused route task exists for %s; manual resume remains available",
            udid,
        )
        if session is not None and isinstance(snapshot, dict) and snapshot.get("route_snapshot"):
            session.code = "route_resume_required"
            session.message = "Wi-Fi 已連線；請在保留的路線進度卡確認後繼續，尚未自動恢復走路。"
        return
    resume = getattr(engine, "resume", None)
    if callable(resume):
        value = resume()
        if hasattr(value, "__await__"):
            await value


async def _default_wifi_session_usb_repair(udid, session=None, error=None):
    del session, error
    return await wifi_repair(WifiRepairRequest(udid=str(udid)))


async def _default_wifi_session_ddi_mount(udid, session=None, error=None):
    del session, error
    result = await _dm().mount_personalized_ddi(str(udid))
    return result


async def _default_wifi_session_reveal_developer_mode(udid, session=None, error=None):
    del session, error
    return await amfi_reveal_developer_mode(str(udid))


async def shutdown_wifi_sessions() -> None:
    manager = _wifi_session_manager_if_present()
    if manager is not None:
        await manager.shutdown()


@router.get("/list", response_model=list[DeviceInfo])
async def list_devices():
    dm = _dm()
    devices = await dm.discover_devices()
    manager = _wifi_session_manager_if_present()
    if manager is not None:
        manager.observe_devices(devices)
    return devices


# /wifi/connect (legacy direct-IP WiFi for iOS <17) removed in v0.1.49.


@router.get("/wifi/scan")
async def wifi_scan():
    """Scan the local network for iOS devices."""
    dm = _dm()
    try:
        results = await dm.scan_wifi_devices()
        return results
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class WifiSessionConnectRequest(BaseModel):
    udid: str
    name: str | None = None
    ip: str | None = None
    port: int | None = None
    ports: list[int] | None = None
    network_signature: str | None = None
    pause_route: bool = False
    # The HTTP action is an explicit user-requested Wi-Fi switch.  The route
    # sets this marker even for older renderers that do not send it.
    manual: bool = False


class WifiSessionCancelRequest(BaseModel):
    udid: str
    operation_id: str | None = None


class WifiSessionEndpointHint(BaseModel):
    ip: str
    port: int | None = None
    ports: list[int] | None = None


class WifiSessionPreferencesRequest(BaseModel):
    udid: str
    name: str | None = None
    # Omitted means "leave the persisted intent unchanged".  This matters
    # when an older renderer sends only an auto_reconnect patch after the user
    # explicitly put a phone to sleep.
    enabled: bool | None = None
    auto_reconnect: bool | None = None
    preferred_transport: Literal["auto", "wifi", "usb"] | None = None
    endpoint_hint: WifiSessionEndpointHint | list[WifiSessionEndpointHint] | None = None
    # Flat fields remain accepted for the first renderer migration and for
    # simple clients that do not need more than one saved endpoint.
    ip: str | None = None
    port: int | None = None
    # Migration callers use this as a server-side compare-and-set. User
    # edits leave it false so they can intentionally replace old hints.
    only_if_unconfigured: bool = False


class WifiSessionNetworkRequest(BaseModel):
    signature: str | None = None
    ipv4: str | None = None
    subnet: str | None = None
    cidr: int | str | None = None
    interface: str | None = None
    interfaceName: str | None = None
    # Electron's NetworkContext uses changedAt (Date.now()). Optional source
    # and client epoch fields make the ordering robust across a renderer
    # restart while older clients can continue using changedAt alone.
    changedAt: int | float | str | None = None
    client_epoch: int | None = None
    source: str | None = None
    client_id: str | None = None


@router.get("/wifi/sessions")
async def wifi_sessions():
    """Return the owned per-UDID Wi-Fi session view.

    Device presence is merged by the explicit inventory/background refresh.
    A listed Network/Bonjour device remains ``idle`` until the manager has a
    successful UDID-verified channel; this endpoint never touches hardware.
    """

    # This endpoint is polled frequently by the renderer. Keep it cache-only:
    # ``/list`` remains the explicit inventory/USB scan entrypoint, while
    # startup/background inventory refreshes call ``observe_devices``.
    manager = get_wifi_session_manager()
    # The instance id lets a renderer discard an old in-memory snapshot even
    # when a fresh server starts with an empty inventory.
    return {
        "server_instance_id": str(getattr(manager, "server_instance_id", "")),
        "sessions": manager.sessions(),
    }


@router.post("/wifi/session/connect")
async def wifi_session_connect(req: WifiSessionConnectRequest):
    """Queue one owned per-UDID connect operation and return its snapshot."""

    try:
        payload = req.model_dump(exclude_none=True)
        payload["manual"] = True
        return await get_wifi_session_manager().connect(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/wifi/session/cancel")
async def wifi_session_cancel(req: WifiSessionCancelRequest):
    session = await get_wifi_session_manager().cancel(req.udid, req.operation_id)
    if session is None:
        raise HTTPException(status_code=404, detail={"code": "session_not_found", "udid": req.udid})
    return session


@router.post("/wifi/session/preferences")
async def wifi_session_preferences(req: WifiSessionPreferencesRequest):
    try:
        payload = req.model_dump(exclude_none=True)
        hint = payload.pop("endpoint_hint", None)
        payload.pop("interfaceName", None)
        return await get_wifi_session_manager().set_preferences(
            payload.pop("udid"),
            endpoint_hint=hint,
            **payload,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except WifiSessionError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": str(exc), "udid": req.udid},
        ) from exc


@router.post("/wifi/session/network")
async def wifi_session_network(req: WifiSessionNetworkRequest):
    payload = req.model_dump(exclude_none=True)
    if payload.get("interface") is None and payload.get("interfaceName") is not None:
        payload["interface"] = payload["interfaceName"]
    payload.pop("interfaceName", None)
    return await get_wifi_session_manager().set_network(payload)


@router.post("/{udid}/ddi/mount")
async def mount_personalized_ddi(udid: str):
    from core.device_manager import DDIMountError

    dm = _dm()
    try:
        result = await dm.mount_personalized_ddi(udid)
        return {
            "status": "mounted",
            **result,
        }
    except DDIMountError as e:
        status = 404 if e.code == "device_not_connected" else 400
        raise HTTPException(
            status_code=status,
            detail={
                "code": e.code,
                "message": str(e),
                "udid": udid,
            },
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class WifiTunnelConnectRequest(BaseModel):
    rsd_address: str
    rsd_port: int


@router.post("/wifi/tunnel")
async def wifi_tunnel_connect(req: WifiTunnelConnectRequest):
    """Connect to a device via an existing WiFi tunnel (RSD address/port)."""
    from main import app_state
    from core.device_manager import UnsupportedIosVersionError
    dm = _dm()
    # Max 3 devices (group mode). connect_wifi_tunnel may reconnect an existing udid;
    # we can only cheaply check the pre-state here.
    if len(dm._connections) >= MAX_DEVICES:
        raise HTTPException(
            status_code=409,
            detail={"code": "max_devices_reached", "message": f"已連接最多 {MAX_DEVICES} 台裝置"},
        )
    try:
        runner = next(
            (
                item
                for item in _tunnels.values()
                if item.is_running()
                and item.info
                and item.info.get("rsd_address") == req.rsd_address
                and item.info.get("rsd_port") == req.rsd_port
            ),
            None,
        )
        info = await dm.connect_wifi_tunnel(
            req.rsd_address,
            req.rsd_port,
            existing_rsd=getattr(runner, "rsd", None),
            worker=_worker_for_runner(runner),
        )
        await app_state.create_engine_for_device(info.udid)
        try:
            from api.websocket import broadcast
            await broadcast("device_connected", {
                "udid": info.udid,
                "name": info.name,
                "ios_version": info.ios_version,
                "connection_type": "Network",
            })
        except Exception:
            pass
        return {
            "status": "connected",
            "udid": info.udid,
            "name": info.name,
            "ios_version": info.ios_version,
            "connection_type": "Network",
        }
    except UnsupportedIosVersionError as e:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "ios_unsupported",
                "message": (
                    f"偵測到 iOS {e.version},LocWarp 自 v0.1.49 起僅支援 "
                    f"iOS {UnsupportedIosVersionError.MIN_VERSION} 以上。"
                    f"請將裝置升級至 iOS {UnsupportedIosVersionError.MIN_VERSION} 或更新版本後再連線。"
                ),
                "ios_version": e.version,
                "min_version": UnsupportedIosVersionError.MIN_VERSION,
            },
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── WiFi Tunnel lifecycle (start / status / stop) ───────

import asyncio
import ipaddress
import logging
import socket
import sys

from core.platform_support import uses_userspace_tunnel
from core.wifi_tunnel import TunnelRunner

_tunnel_logger = logging.getLogger("wifi_tunnel")

# Group-mode device cap. Same value gates USB auto-connect, /wifi/tunnel,
# /wifi/tunnel/start, /wifi/tunnel/start-and-connect, and /{udid}/connect.
MAX_DEVICES = 3

# Per-device tunnel registry. Each connected iOS 17+ device that uses
# WiFi (instead of USB) gets its own TunnelRunner. v0.2.83 lifted the
# previous singleton design so multiple iPhones can run on WiFi at once.
# Registry mutations go through _tunnels_lock; individual TunnelRunners
# also keep their own .lock for their own lifecycle (start/stop/wait).
_tunnels: dict[str, TunnelRunner] = {}
_tunnel_watchdogs: dict[str, asyncio.Task] = {}
_tunnels_lock = asyncio.Lock()
# A target lock serializes only requests for the same device/endpoint.  It is
# deliberately separate from _tunnels_lock so an expensive RemotePairing
# handshake or port scan never blocks another phone's start/stop operation.
_tunnel_target_locks: dict[str, asyncio.Lock] = {}
_tunnel_start_cancellations: dict[str, asyncio.Event] = {}
_tunnel_start_runners: dict[str, TunnelRunner] = {}
_tunnel_shutting_down = False


def _normalize_udid(value: object | None) -> str:
    """Return the stable registry form of a device identity.

    UDIDs are case-insensitive for pairing, but callers can receive different
    casing from usbmuxd, RSD, and the worker.  Registry/watchdog keys use this
    form; user-visible responses continue to carry the worker's canonical
    spelling from ``info``.
    """
    return str(value or "").strip().lower()


def _short_udid(value: object | None) -> str:
    text = str(value or "")
    return text if len(text) <= 10 else f"{text[:4]}…{text[-4:]}"


def _has_active_simulation() -> bool:
    """Return whether any engine is currently driving or holding a route.

    Background Wi-Fi recovery runs on the same asyncio loop as simulation
    position pushes. A full 16k-port sweep at that point can starve the
    location path and make the other phone look disconnected. Do not import
    ``main`` here: importing it from unit tests (or during module bootstrap)
    constructs the whole FastAPI application. The live backend has already
    loaded ``main`` before it serves this router.
    """
    main_module = sys.modules.get("main") or sys.modules.get("__main__")
    app_state = getattr(main_module, "app_state", None) if main_module else None
    engines = getattr(app_state, "simulation_engines", None)
    if not isinstance(engines, dict):
        return False
    for engine in engines.values():
        state = getattr(engine, "state", None)
        state_value = getattr(state, "value", state)
        if state_value not in (None, "idle", "disconnected"):
            return True
        # The Wi-Fi watchdog parks a route engine as DISCONNECTED while its
        # resumable checkpoint is being recovered. Keep that window under
        # the same no-full-scan policy; otherwise the parked target would
        # look idle precisely when the reconnect storm starts.
        if (
            state_value == "disconnected"
            and getattr(engine, "_route_session_id", None)
            and getattr(engine, "_last_sim_kind", None)
        ):
            return True
    return False


def _registry_key(value: object | None) -> str:
    return _normalize_udid(value)


def _runner_identity(runner: object | None, fallback: str | None = None) -> str:
    info = getattr(runner, "info", None) or {}
    return str(
        info.get("udid")
        or getattr(runner, "udid", None)
        or fallback
        or ""
    ).strip()


def _registered_tunnel(value: object | None) -> TunnelRunner | None:
    """Find a tunnel by canonical key while tolerating old raw aliases."""
    if value is None:
        return None
    direct = _tunnels.get(str(value))
    if direct is not None:
        return direct
    canonical = _registry_key(value)
    direct = _tunnels.get(canonical)
    if direct is not None:
        return direct
    return next(
        (
            runner
            for key, runner in _tunnels.items()
            if _registry_key(key) == canonical
        ),
        None,
    )


def _endpoint_key(ip: object | None, port: object | None) -> tuple[str, int] | None:
    """Normalize the original LAN endpoint recorded by a tunnel runner."""
    raw_ip = str(ip or "").strip()
    if not raw_ip:
        return None
    try:
        normalized_ip = ipaddress.ip_address(raw_ip).compressed
    except ValueError:
        normalized_ip = raw_ip.casefold()
    try:
        normalized_port = int(port)
    except (TypeError, ValueError):
        return None
    if not 0 < normalized_port <= 65535:
        return None
    return normalized_ip, normalized_port


def _runner_endpoint(runner: object | None) -> tuple[str, int] | None:
    """Read a runner's live target or its pre-start reservation metadata."""
    if runner is None:
        return None
    return _endpoint_key(
        getattr(runner, "target_ip", None)
        or getattr(runner, "_reservation_ip", None),
        getattr(runner, "target_port", None)
        or getattr(runner, "_reservation_port", None),
    )


def _known_endpoint_owner(
    udid: str,
    ip: object | None,
    port: object | None,
) -> str | None:
    """Return a different UDID that currently reserves an exact endpoint.

    A Bonjour/TCP candidate is intentionally only rejected when another
    identity has an explicit owner: a live runner, an in-flight start, or a
    DeviceManager Network row backed by a live worker.  A dead registry row
    without a watchdog/start reservation is stale and must not hide an
    otherwise unknown candidate.  This is a local registry check; it never
    probes the endpoint and never guesses ownership from an IP alone.
    """
    target = _endpoint_key(ip, port)
    requested_key = _registry_key(udid)
    if target is None or not requested_key:
        return None

    # A worker recovery keeps the old runner registered until the replacement
    # handshake succeeds.  Its live watchdog is therefore an endpoint
    # reservation even while the old child has already exited.
    try:
        tunnel_items = list(_tunnels.items())
    except RuntimeError:
        tunnel_items = []
    for registry_key, runner in tunnel_items:
        owner = _runner_identity(runner, registry_key)
        owner_key = _registry_key(owner)
        if not owner_key or owner_key == requested_key:
            continue
        if _runner_endpoint(runner) != target:
            continue
        try:
            reserved = bool(runner.is_running())
        except Exception:
            reserved = False
        if not reserved:
            watchdog = _tunnel_watchdogs.get(owner_key) or _tunnel_watchdogs.get(
                _registry_key(registry_key)
            )
            try:
                reserved = bool(watchdog is not None and not watchdog.done())
            except Exception:
                reserved = False
        if reserved:
            return owner

    # start-and-connect tracks a runner before its handshake publishes into
    # _tunnels.  Keep this reservation visible to a different UDID's fallback
    # discovery, but do not treat an IP-only reservation as known ownership.
    try:
        start_items = list(_tunnel_start_runners.items())
    except RuntimeError:
        start_items = []
    for reservation_key, runner in start_items:
        owner = _runner_identity(
            runner,
            getattr(runner, "_reservation_udid", None),
        )
        if not owner and str(reservation_key).startswith("udid:"):
            owner = str(reservation_key).split(":", 1)[1]
        owner_key = _registry_key(owner)
        if not owner_key or owner_key == requested_key:
            continue
        if _runner_endpoint(runner) == target:
            return owner

    # A worker-backed DeviceManager row can briefly outlive the API tunnel
    # registry during adoption/re-keying.  It is an explicit owner only when
    # its worker still reports a live process; legacy rows without endpoint
    # metadata remain untouched.
    # Avoid importing ``main`` from a hardware-free import/test context just
    # to answer a negative ownership query.  The live backend has already
    # loaded main before serving this router, so its manager is still checked.
    main_module = sys.modules.get("main") or sys.modules.get("__main__")
    app_state = getattr(main_module, "app_state", None) if main_module else None
    manager = getattr(app_state, "device_manager", None)
    try:
        connections = list(getattr(manager, "_connections", {}).items())
    except Exception:
        connections = []
    for stored_udid, connection in connections:
        owner_key = _registry_key(stored_udid)
        if not owner_key or owner_key == requested_key:
            continue
        if str(getattr(connection, "connection_type", "")).casefold() != "network":
            continue
        worker = getattr(connection, "worker", None)
        source = worker or connection
        if _runner_endpoint(source) != target:
            continue
        if worker is None:
            # An injected/legacy row is still an explicit connected Network
            # owner when it carries its own target endpoint.
            return str(stored_udid)
        try:
            if getattr(worker, "is_running")():
                return str(stored_udid)
        except Exception:
            continue
    return None


def _target_key(req: "WifiTunnelStartRequest") -> str:
    """Key concurrent starts by identity when available, otherwise IP."""
    ip = str(req.ip).strip().lower()
    try:
        import ipaddress

        ip = ipaddress.ip_address(ip).compressed
    except ValueError:
        pass
    requested_udid = _registry_key(req.udid)
    # A known identity is the reservation key regardless of DHCP address;
    # stale-IP and newly-discovered-IP attempts for the same phone must never
    # build competing workers. Unknown identities fall back to endpoint keying.
    return f"udid:{requested_udid}" if requested_udid else f"ip:{ip}"


async def _target_lock_for(req: "WifiTunnelStartRequest") -> tuple[str, asyncio.Lock]:
    key = _target_key(req)
    async with _tunnels_lock:
        lock = _tunnel_target_locks.setdefault(key, asyncio.Lock())
    return key, lock


async def _identity_lock_for(udid: str) -> tuple[str, asyncio.Lock]:
    """Return the same transaction lock used by explicit-UDID starts.

    A watchdog may be retiring a dead worker while a new start for the same
    phone is racing in on a different (post-DHCP) IP.  Serializing that small
    identity-specific teardown prevents the old cleanup from disconnecting a
    replacement worker, without taking the global tunnel registry lock over
    network/process awaits.
    """
    key = f"udid:{_registry_key(udid)}"
    async with _tunnels_lock:
        lock = _tunnel_target_locks.setdefault(key, asyncio.Lock())
    return key, lock


from contextlib import asynccontextmanager


@asynccontextmanager
async def _target_lock_context(
    req: "WifiTunnelStartRequest",
    *,
    held: bool = False,
    key: str | None = None,
):
    """Acquire the per-target lock unless the caller already owns it.

    ``start-and-connect`` needs one transaction spanning both tunnel start and
    DeviceManager adoption.  The private ``held`` path lets it reuse the
    exact same lock without deadlocking the public ``wifi_tunnel_start``
    endpoint.
    """
    if held:
        yield key or _target_key(req)
        return
    target_key, target_lock = await _target_lock_for(req)
    async with target_lock:
        yield target_key


async def _start_cancelled(target_key: str) -> bool:
    async with _tunnels_lock:
        event = _tunnel_start_cancellations.get(target_key)
        return bool(event is not None and event.is_set())


async def _clear_start_marker(target_key: str, event: asyncio.Event) -> None:
    async with _tunnels_lock:
        if _tunnel_start_cancellations.get(target_key) is event:
            _tunnel_start_cancellations.pop(target_key, None)


async def _drop_start_marker(target_key: str) -> None:
    """Remove a start marker after an HTTP task is cancelled or fails.

    Normal paths use the event-aware helper above so a stale cleanup cannot
    delete a newer transaction's cancellation token. The wrapper-level
    finally path runs while the per-target lock is still held, so it is safe
    to remove whichever marker belongs to that completed transaction.
    """
    async with _tunnels_lock:
        _tunnel_start_cancellations.pop(target_key, None)


async def _track_start_runner(
    target_key: str,
    runner: TunnelRunner,
    *,
    udid: str | None = None,
    ip: str | None = None,
    port: int | None = None,
) -> tuple[bool, str | None]:
    """Claim a not-yet-published runner and its exact LAN endpoint.

    Different UDIDs have different transaction locks, so the endpoint claim
    must be arbitrated under the shared registry lock.  Reservation metadata
    is attached before entering that lock because concrete runners normally
    populate ``target_*`` only inside ``start()``.
    """
    if udid:
        setattr(runner, "_reservation_udid", str(udid))
    if ip:
        setattr(runner, "_reservation_ip", str(ip))
    if port is not None:
        setattr(runner, "_reservation_port", int(port))
    async with _tunnels_lock:
        if _tunnel_shutting_down:
            return False, None
        endpoint_owner = _known_endpoint_owner(
            str(udid or getattr(runner, "_reservation_udid", "")),
            ip or getattr(runner, "_reservation_ip", None),
            port if port is not None else getattr(runner, "_reservation_port", None),
        )
        if endpoint_owner is not None:
            return False, endpoint_owner
        _tunnel_start_runners[target_key] = runner
    # If the HTTP task is cancelled after the worker has started but before
    # the runner is published, no normal return/exception branch is reached.
    # A done callback provides a last-resort cleanup path; normal successful
    # publication removes the map entry first, so this is a no-op then.
    task = asyncio.current_task()
    if task is not None:
        def _schedule_unpublished_cleanup(completed: asyncio.Task) -> None:
            if _tunnel_start_runners.get(target_key) is not runner:
                return
            try:
                loop = completed.get_loop()
                if not loop.is_closed():
                    loop.create_task(
                        _cleanup_unpublished_start_runner(target_key, runner)
                    )
            except RuntimeError:
                # The loop may be closing during lifespan shutdown. The
                # shutdown snapshot has its own runner registry and will
                # collect this worker when it is still reachable.
                return

        task.add_done_callback(_schedule_unpublished_cleanup)
    return True, None


async def _untrack_start_runner(target_key: str, runner: TunnelRunner) -> None:
    async with _tunnels_lock:
        if _tunnel_start_runners.get(target_key) is runner:
            _tunnel_start_runners.pop(target_key, None)


async def _cleanup_unpublished_start_runner(target_key: str, runner: TunnelRunner) -> None:
    """Stop a worker whose owning start task ended before publication."""
    async with _tunnels_lock:
        if _tunnel_start_runners.get(target_key) is not runner:
            return
        _tunnel_start_runners.pop(target_key, None)
        # Publication and the tracking-map removal are intentionally separate
        # operations so shutdown can see the runner during the handoff. If the
        # cancellation landed just after publication, the registry now owns
        # the runner and its watchdog; never stop that live worker here.
        if any(active is runner for active in _tunnels.values()):
            return
    with suppress(BaseException):
        await asyncio.wait_for(runner.stop(), timeout=6.0)


async def _cleanup_owned_start_runner(target_key: str, owner: dict) -> None:
    """Release a runner created by one start-and-connect transaction.

    The ownership record is populated before worker startup and gains a
    canonical registry key in the same critical section that publishes it.
    This closes the cancellation window between registry publication and the
    private start helper returning to the adoption step.
    """
    runner = owner.get("runner")
    published_udid = owner.get("published_udid")
    owner.clear()
    if runner is None:
        return
    if published_udid and _registered_tunnel(published_udid) is runner:
        with suppress(BaseException):
            await _tear_down_tunnel(
                published_udid,
                caller="start_and_connect_cancelled",
            )
        await _untrack_start_runner(target_key, runner)
        return
    await _untrack_start_runner(target_key, runner)
    with suppress(BaseException):
        await asyncio.wait_for(runner.stop(), timeout=6.0)


def _new_tunnel_runner() -> TunnelRunner:
    """Create the transport owner for one WiFi device.

    Root-free PyTCP (macOS and Windows) is process-global, so the facade is switched to its
    same-executable worker before any tunnel handshake starts.  Keeping the
    selection here lets old non-macOS and injected test runners retain the
    established in-process API.
    """
    runner = TunnelRunner()
    if uses_userspace_tunnel():
        enable_worker = getattr(runner, "enable_worker", None)
        if callable(enable_worker):
            enable_worker()
    return runner


def _worker_for_runner(runner: object | None) -> object | None:
    """Return a process-isolated runner for DeviceManager adoption.

    A worker deliberately exposes no in-process RSD object. Passing the
    controller itself is therefore the only safe way for DeviceManager to
    bind the location proxy without dialing the child's private IPv6 address.
    Legacy in-process runners continue to pass their existing RSD unchanged.
    """
    if runner is None:
        return None
    if getattr(runner, "rsd", None) is None and callable(getattr(runner, "request", None)):
        return runner
    return None


async def _network_connection_is_healthy(
    udid: str,
    conn: object | None = None,
    *,
    timeout: float = 1.5,
) -> bool:
    """Check a Network connection before reusing it for a new operation.

    A stale ``DeviceManager`` row can survive after its child worker or RSD
    has died.  ``start-and-connect`` must not tear down a freshly validated
    worker merely because that stale row happens to use the same UDID.  A
    worker health round-trip is authoritative when available; an in-process
    runner must at least still be running.  The final RSD presence check is a
    conservative compatibility fallback for older injected transports.
    """

    if conn is None:
        try:
            conn = _dm()._connection_for(udid)
        except Exception:
            conn = None
    if conn is None:
        return False
    if getattr(conn, "connection_type", "") != "Network":
        # USB lockdown/RSD presence is the best non-invasive transport
        # evidence available here.  GPS readiness remains independent and is
        # only reported when connection_health has a fresh location ACK.
        return getattr(conn, "lockdown", None) is not None or getattr(conn, "location_service", None) is not None

    # Native macOS Wi-Fi uses UserspaceRsdTunnel.  Its ``conn.rsd`` object
    # can remain non-None after ``aclose()``; checking that stale handle made
    # dead connections look reusable.  Require the tunnel's live RSD/TUN and
    # transport watcher evidence before considering this row healthy.
    userspace_tunnel = getattr(conn, "userspace_tunnel", None)
    if userspace_tunnel is not None:
        tunnel_rsd = getattr(userspace_tunnel, "rsd", None)
        tunnel_tun = getattr(userspace_tunnel, "tun", None)
        if tunnel_rsd is None or tunnel_tun is None:
            return False
        if bool(getattr(tunnel_tun, "_closed", False)):
            return False
        watcher = getattr(tunnel_tun, "_transport_watcher", None)
        if watcher is not None:
            try:
                if watcher.done():
                    return False
            except Exception:
                return False

    worker = getattr(conn, "worker", None)
    if worker is not None:
        running = getattr(worker, "is_running", None)
        if callable(running) and not running():
            return False
        health = getattr(worker, "health", None)
        request_health = False
        if not callable(health):
            health = getattr(worker, "request", None)
            request_health = True
        if callable(health):
            try:
                if request_health:
                    result = await asyncio.wait_for(health("health", {}), timeout=timeout)
                else:
                    result = await asyncio.wait_for(health(), timeout=timeout)
                if isinstance(result, dict):
                    if result.get("ok") is False:
                        return False
                    if result.get("heartbeat_transport_alive") is False:
                        return False
                    state = str(result.get("state") or "").casefold()
                    if state and state not in {"ready", "healthy", "connected", "running", "busy"}:
                        return False
                return True
            except Exception:
                return False
        return True

    runner = _registered_tunnel(udid)
    if runner is not None:
        try:
            if not runner.is_running():
                return False
        except Exception:
            return False
        health = getattr(runner, "health", None)
        if callable(health):
            try:
                result = await asyncio.wait_for(health(), timeout=timeout)
                if isinstance(result, dict) and result.get("ok") is False:
                    return False
            except Exception:
                return False
        return True

    # Legacy in-process DeviceManager rows expose the live RSD object but no
    # command-level health endpoint.  Do not claim GPS readiness here; this
    # check only decides whether reuse is safer than tearing down the row.
    return getattr(conn, "rsd", None) is not None or getattr(conn, "lockdown", None) is not None


async def _open_repair_rsd(dm, udid, lockdown, proxy_cls, rsd_cls):
    """Return an RSD connection suitable for rebuilding RemotePairing.

    The normal macOS USB connection already owns pymobiledevice3's single
    userspace tunnel. Starting a second CoreDeviceTunnelProxy in the same
    process trips pmd-pytcp's singleton ARP worker, so reuse the live USB RSD
    whenever one is available. The caller only owns/cleans up the fallback
    tunnel returned when no live RSD exists.
    """
    active = dm._connections.get(udid)
    active_rsd = getattr(active, "rsd", None) if active is not None else None
    if active_rsd is not None:
        # usbmuxd can report a physically attached phone as "Network" when
        # both transports are visible. The process-wide userspace tunnel is
        # what matters here, not that presentation label.
        _tunnel_logger.info("Re-pair: reusing active RSD for %s", udid)
        return active_rsd, None, None, False

    proxy = await proxy_cls.create(lockdown)
    tunnel_ctx = proxy.start_tcp_tunnel()
    rsd = None
    try:
        tunnel_result = await tunnel_ctx.__aenter__()
        rsd = rsd_cls((tunnel_result.address, tunnel_result.port))
        await rsd.connect()
    except Exception:
        try:
            if rsd is not None:
                rsd.close()
        except Exception:
            _tunnel_logger.debug("Re-pair: failed to close fallback RSD", exc_info=True)
        try:
            await tunnel_ctx.__aexit__(None, None, None)
        except Exception:
            _tunnel_logger.debug("Re-pair: failed to close fallback tunnel", exc_info=True)
        raise
    return rsd, proxy, tunnel_ctx, True


async def _close_repair_tunnel_service(tunnel_svc, *, borrowed_rsd: bool) -> None:
    """Close a temporary repair service without killing a borrowed live RSD.

    pymobiledevice3's CoreDeviceTunnelService.close() also closes its parent
    RSD. During repair that parent is usually DeviceManager's active USB RSD,
    so calling the public close method would silently sever the working USB
    connection. The dependency is pinned to 10.3.0; close only its owned
    RemoteXPC service in the borrowed case.
    """
    if tunnel_svc is None:
        return
    if not borrowed_rsd:
        await tunnel_svc.close()
        return
    inner_service = getattr(tunnel_svc, "_service", None)
    if inner_service is not None:
        await inner_service.close()
        tunnel_svc._service = None


async def _refresh_repaired_usb_connection(dm, udid: str) -> bool:
    """Replace the RSD session invalidated by a new RemotePairing record."""
    if dm._connection_for(udid) is None:
        return False
    try:
        return bool(await dm.full_reconnect(udid))
    except Exception:
        _tunnel_logger.warning(
            "Re-pair succeeded but USB RSD refresh failed for %s",
            udid,
            exc_info=True,
        )
        return False


class WifiRepairRequest(BaseModel):
    udid: str | None = None


def _select_repair_usb_device(raw_devices: list, requested_udid: str = ""):
    """Return only the requested physical USB device in multi-phone mode."""
    usb_devices = [
        device for device in raw_devices
        if getattr(device, "connection_type", "USB") == "USB"
    ]
    if not requested_udid:
        return usb_devices[0] if usb_devices else None
    target = _registry_key(requested_udid)
    return next(
        (device for device in usb_devices if _registry_key(device.serial) == target),
        None,
    )


@router.post("/wifi/repair")
async def wifi_repair(req: WifiRepairRequest | None = None):
    """Regenerate the RemotePairing pair record (~/.pymobiledevice3/) using a
    currently-attached USB device. The iPhone will show a 'Trust This Computer'
    prompt the first time; after the user taps 信任, a fresh RemotePairing
    record is written and WiFi Tunnel will work again.

    Flow:
      1. List USB devices (must have at least one plugged in).
      2. Open a USB lockdown session with autopair=True — this triggers the
         Trust prompt if the Apple Lockdown USB record is missing.
      3. For iOS 17+: open CoreDeviceTunnelProxy.start_tcp_tunnel() briefly.
         pymobiledevice3 persists the RemotePairing record to
         ~/.pymobiledevice3/ as a side effect of the RSD handshake.
    """
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.usbmux import list_devices as mux_list_devices
    from pymobiledevice3.remote.tunnel_service import (
        CoreDeviceTunnelProxy,
        create_core_device_tunnel_service_using_rsd,
    )
    from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService

    try:
        raw_devices = await mux_list_devices()
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail={"code": "usbmux_unavailable", "message": f"無法列出 USB 裝置:{e}"},
        )

    # Prefer a USB-attached device (Network entries won't help us regenerate
    # the RemotePairing record).  In group mode the target MUST be selected
    # by UDID; choosing the first attached phone can silently repair the
    # sibling while the UI says it is preparing a different device.
    requested_udid = str(req.udid or "").strip() if req is not None else ""
    usb_dev = _select_repair_usb_device(raw_devices, requested_udid)
    if usb_dev is None:
        if requested_udid and any(
            _registry_key(d.serial) == _registry_key(requested_udid)
            for d in raw_devices
        ):
            message = "指定的 iPhone 目前只有 WiFi 連線；重新配對時請先接上 USB。"
        elif requested_udid:
            message = "找不到指定的 iPhone；請接上 USB、解鎖並確認已信任這台 Mac。"
        else:
            message = "請先用 USB 線連接 iPhone。重新配對需要 USB 觸發『信任這台電腦』提示。"
        raise HTTPException(
            status_code=400,
            detail={
                "code": "repair_needs_usb",
                "message": message,
                "udid": requested_udid or None,
            },
        )

    udid = usb_dev.serial
    _tunnel_logger.info("Re-pair requested for USB device %s", udid)

    # Step 1: USB lockdown autopair — pops Trust prompt if USB record missing.
    try:
        lockdown = await create_using_usbmux(serial=udid, autopair=True)
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "trust_failed",
                "message": f"USB 信任失敗 — 請在 iPhone 解鎖畫面上點「信任」後再試:{e}",
                "udid": udid,
            },
        )

    ios_version = lockdown.all_values.get("ProductVersion", "0.0")
    name = lockdown.all_values.get("DeviceName", "iPhone")

    # Step 2: iOS 17+ — briefly open a CoreDeviceTunnelProxy. The RSD handshake
    # re-generates the ~/.pymobiledevice3/ RemotePairing record.
    try:
        major = int(ios_version.split(".")[0])
    except (ValueError, IndexError):
        major = 0

    remote_record_regenerated = False
    connection_refreshed = False
    if major >= 17:
        # Delete any stale remote pair record for this udid so the
        # RemotePairingProtocol.connect() path can't short-circuit through
        # the cached (possibly-corrupt) record and actually runs _pair().
        try:
            from pymobiledevice3.common import get_home_folder
            from pymobiledevice3.pair_records import (
                PAIRING_RECORD_EXT,
                get_remote_pairing_record_filename,
            )
            stale = get_home_folder() / f"{get_remote_pairing_record_filename(udid)}.{PAIRING_RECORD_EXT}"
            if stale.exists():
                stale.unlink()
                _tunnel_logger.info("Re-pair: removed stale remote pair record %s", stale)
        except Exception:
            _tunnel_logger.debug("Re-pair: could not check/remove stale pair record", exc_info=True)

        dm = _dm()
        proxy = None
        tunnel_ctx = None
        rsd = None
        owns_rsd = False
        tunnel_svc = None
        try:
            # 1. Reuse the active USB RSD on macOS. pmd-pytcp permits one
            # userspace tunnel per process, so opening another here fails with
            # "ARP Cache.start() called while a worker is still running".
            # Fall back to a temporary tunnel only when the USB connection has
            # not yet created an RSD.
            rsd, proxy, tunnel_ctx, owns_rsd = await _open_repair_rsd(
                dm,
                udid,
                lockdown,
                CoreDeviceTunnelProxy,
                RemoteServiceDiscoveryService,
            )

            # 3. This is the step that actually triggers the Trust dialog
            #    (when no cached record) and persists the RemotePairing file
            #    to ~/.pymobiledevice3/. RemotePairingProtocol.connect()
            #    calls _pair() which runs _request_pair_consent() — Trust
            #    prompt — then save_pair_record().
            _tunnel_logger.info(
                "Re-pair: opening CoreDeviceTunnelService over RSD %s:%s — "
                "Trust prompt should appear on iPhone...",
                rsd.service.address[0], rsd.service.address[1],
            )
            tunnel_svc = await create_core_device_tunnel_service_using_rsd(rsd, autopair=True)
            _tunnel_logger.info(
                "Re-pair: CoreDeviceTunnelService connected for %s — RemotePairing record written",
                udid,
            )
            remote_record_regenerated = True
        except Exception as e:
            _tunnel_logger.exception("Re-pair: RemotePairing handshake failed")
            msg = str(e)
            if "PairingDialogResponsePending" in msg or "consent" in msg.lower():
                friendly = "請在 iPhone 解鎖螢幕上按「信任」後重試(timeout 只有幾秒)。"
            elif "not paired" in msg.lower() or "pairingerror" in msg.lower():
                friendly = "USB 配對失效,請拔 USB 重插一次並按信任。"
            else:
                friendly = f"RemotePairing 握手失敗:{msg}"
            raise HTTPException(
                status_code=500,
                detail={
                    "code": "remote_pair_failed",
                    "message": friendly,
                    "udid": udid,
                    "ios_version": ios_version,
                },
            )
        finally:
            # Close everything in reverse order; ignore errors.
            for closer in (
                lambda: _close_repair_tunnel_service(
                    tunnel_svc,
                    borrowed_rsd=not owns_rsd,
                ),
                lambda: owns_rsd and tunnel_svc is None and rsd and rsd.close(),
                lambda: tunnel_ctx and tunnel_ctx.__aexit__(None, None, None),
                lambda: lockdown.close(),
            ):
                try:
                    r = closer()
                    if hasattr(r, "__await__"):
                        await r
                except Exception:
                    pass
            try:
                if proxy is not None:
                    proxy.close()
            except Exception:
                pass

        # Re-pairing replaces the RemotePairing record underneath the active
        # RSD session.  Even when the temporary tunnel service is closed
        # carefully, iOS may terminate that old RemoteXPC lockdown.  Refresh
        # only this USB device now so the next DDI/GPS action cannot inherit a
        # stale RSD handle; sibling Wi-Fi workers remain untouched.
        if remote_record_regenerated and dm._connection_for(udid) is not None:
            connection_refreshed = await _refresh_repaired_usb_connection(dm, udid)
    else:
        with suppress(Exception):
            await lockdown.close()

    return {
        "status": "paired",
        "udid": udid,
        "name": name,
        "ios_version": ios_version,
        "remote_record_regenerated": remote_record_regenerated,
        "connection_refreshed": connection_refreshed,
    }


class WifiTunnelStartRequest(BaseModel):
    ip: str
    port: int = 49152
    udid: str | None = None
    # Discovery already scanned this IP and supplied its open ports.  When
    # false, an identity/pair failure should return immediately so the client
    # can try the next discovered phone instead of re-scanning the wrong one.
    rescan: bool = True
    # Extra RemotePairing port candidates, in fallback order. iOS re-picks
    # its RemotePairing port on every boot / network rebind, so a single
    # remembered port goes stale constantly; /discover and /find_port now
    # hand back the whole open-port list and the start loop walks it.
    ports: list[int] | None = None


# Ports that sit inside the 49152-65535 dynamic range the scanner sweeps
# but are never RemotePairing. 62078 is lockdownd: TCP connects fine, so
# "lowest open port" used to pick it, and the handshake then burned a
# whole attempt budget on a guaranteed ConnectionTerminatedError.
NON_REMOTEPAIRING_PORTS = frozenset({62078})

# Ceiling on how long one /wifi/tunnel/start may spend walking candidate
# ports. Wrong ports normally fail in milliseconds (RST), so this only
# bites when several candidates are silently dropped by the network.
TUNNEL_START_BUDGET = 45.0
WIFI_DISCOVERY_BUDGET = 20.0
MAX_DISCOVERY_SUBNET_ADDRESSES = 1024
# Keep port discovery cooperative with FastAPI's single asyncio event loop.
# A 1,024-socket batch was fast on a quiet LAN but could monopolise the loop
# while a second phone was reconnecting. Manual find-port still sweeps the
# complete range; it just does so in smaller, cancellable batches.
PORT_SCAN_CONCURRENCY = 128
PORT_SCAN_YIELD_SECONDS = 0.002
SUBNET_SCAN_YIELD_SECONDS = 0.002
# A scan may complete just after the normal start budget. Give a freshly
# discovered candidate one short handshake grace window so its result is not
# thrown away and the next caller does not fall back to stale 49152.
TUNNEL_FRESH_PORT_GRACE = 8.0
_wifi_discovery_task: asyncio.Task[dict] | None = None


def _filter_remotepairing_ports(ports: list[int]) -> list[int]:
    """Drop ports we know can't be RemotePairing, preserving order."""
    return [p for p in ports if p not in NON_REMOTEPAIRING_PORTS]


def _get_primary_local_ip() -> str | None:
    """Return this machine's primary IPv4 (the one used to reach the internet)."""
    import socket as _s
    try:
        s = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def _get_local_ipv4_addresses() -> set[str]:
    """Return IPv4 addresses currently owned by this Mac.

    The session manager's network notification can be empty during a DHCP or
    renderer restart, so discovery must not rely on ``network["ipv4"]`` to
    reject a saved endpoint that has become the Mac's own address.  Prefer the
    primary route address, then add addresses reported by the local interface
    table without doing a blocking hostname/DNS lookup.
    """
    addresses: set[str] = set()

    def _add(value: object) -> None:
        try:
            address = ipaddress.ip_address(str(value or "").strip())
        except ValueError:
            return
        if isinstance(address, ipaddress.IPv4Address) and not address.is_unspecified:
            addresses.add(address.compressed)

    _add(_get_primary_local_ip())
    try:
        import psutil  # type: ignore[import-not-found]

        for interface_addresses in psutil.net_if_addrs().values():
            for address in interface_addresses:
                if address.family == socket.AF_INET:
                    _add(address.address)
    except Exception as exc:
        _tunnel_logger.debug("Unable to enumerate local IPv4 interfaces: %s", exc)

    return addresses


def _is_local_ipv4(value: object, *, local_ips: set[str] | None = None) -> bool:
    """Return whether an endpoint is one of this Mac's IPv4 addresses."""
    try:
        address = ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return False
    if not isinstance(address, ipaddress.IPv4Address):
        return False
    return address.compressed in (local_ips if local_ips is not None else _get_local_ipv4_addresses())


def _get_primary_local_network() -> tuple[str, ipaddress.IPv4Network] | None:
    """Return the primary IPv4 and its real LAN network, bounded to /22.

    Home and mobile hotspots are commonly /24, but managed Wi-Fi networks
    often use /23 or /22.  The old fixed /24 fallback could therefore miss a
    paired iPhone that was genuinely on the same Wi-Fi.  Conversely, sweeping
    a whole /16 would schedule too many probes, so larger networks are limited
    to the /22 block containing the Mac and Bonjour remains the primary path.
    """
    my_ip = _get_primary_local_ip()
    if not my_ip:
        return None

    netmask = "255.255.255.0"
    try:
        import psutil  # type: ignore[import-not-found]

        for addresses in psutil.net_if_addrs().values():
            match = next(
                (
                    address
                    for address in addresses
                    if address.family == socket.AF_INET and address.address == my_ip
                ),
                None,
            )
            if match is not None:
                netmask = match.netmask or netmask
                break
    except Exception as exc:
        _tunnel_logger.debug(
            "Unable to resolve netmask for %s; using /24 discovery fallback: %s",
            my_ip,
            exc,
        )

    try:
        network = ipaddress.ip_network(f"{my_ip}/{netmask}", strict=False)
    except ValueError:
        network = ipaddress.ip_network(f"{my_ip}/24", strict=False)

    if network.num_addresses > MAX_DISCOVERY_SUBNET_ADDRESSES:
        network = ipaddress.ip_network(f"{my_ip}/22", strict=False)
    return my_ip, network


async def _tcp_probe(ip: str, port: int, timeout: float = 0.4) -> bool:
    # Own the socket explicitly. ``asyncio.open_connection`` can leave its
    # internally-created socket in SYN_SENT after the surrounding request is
    # cancelled; enough of those leaked probes make the single backend event
    # loop appear frozen during DHCP/Bonjour recovery.  An explicit finally
    # closes every probe on success, timeout and cancellation.
    import socket as _s

    sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sock.setblocking(False)
    try:
        await asyncio.wait_for(
            asyncio.get_running_loop().sock_connect(sock, (ip, port)),
            timeout=timeout,
        )
        return True
    except (OSError, ConnectionError, asyncio.TimeoutError):
        return False
    finally:
        sock.close()


async def _scan_subnet_for_port(
    port: int = 49152,
    concurrency: int = 128,
) -> list[str]:
    """Scan the bounded primary LAN for hosts responding on one TCP port."""
    primary = _get_primary_local_network()
    if primary is None:
        return []
    my_ip, network = primary

    local_ips = _get_local_ipv4_addresses()
    local_ips.add(my_ip)
    candidates = [
        str(ip)
        for ip in network.hosts()
        if str(ip) not in local_ips
    ]
    batch_size = max(1, int(concurrency))
    hits: list[str] = []
    for batch_start in range(0, len(candidates), batch_size):
        batch = candidates[batch_start:batch_start + batch_size]
        results = await asyncio.gather(
            *(_tcp_probe(ip, port, 0.4) for ip in batch),
            return_exceptions=True,
        )
        hits.extend(ip for ip, ok in zip(batch, results) if ok is True)
        # Give FastAPI health/status calls a scheduling point between batches.
        # A /22 contains roughly 1,000 addresses; scheduling every socket at
        # once made the renderer look frozen even though discovery succeeded.
        await asyncio.sleep(SUBNET_SCAN_YIELD_SECONDS)
    return hits


async def _scan_ports_for_ip(
    ip: str,
    start: int = 49152,
    end: int = 65535,
    concurrency: int = PORT_SCAN_CONCURRENCY,
    timeout: float = 0.35,
    stop_after_hits: int | None = None,
) -> list[int]:
    """Scan the IANA dynamic / ephemeral range on a single IP for open TCP ports.

    iOS picks the RemotePairing port from this range at boot / network rebind,
    so the actual port on a given iPhone is rarely the legacy 49152 default.
    Scanning one host across 16k ports finishes in a few seconds because most
    closed ports return RST immediately on a same-LAN probe.
    """
    # Keep both live sockets *and scheduled asyncio Tasks* bounded. Creating
    # all 16,384 tasks up front was tolerable for one phone, but two DHCP
    # recovery scans could briefly allocate 32k tasks and make the UI/backend
    # sluggish at exactly the moment reconnect needs to be responsive.
    batch_size = max(1, int(concurrency))
    hits: list[int] = []
    for batch_start in range(start, end + 1, batch_size):
        ports = list(range(batch_start, min(end + 1, batch_start + batch_size)))
        results = await asyncio.gather(
            *(_tcp_probe(ip, port, timeout) for port in ports),
            return_exceptions=True,
        )
        hits.extend(
            port
            for port, result in zip(ports, results)
            if result is True
        )
        # Discovery only needs a small first batch of open ports so the
        # identity-verified RemotePairing handshake can decide which iPhone
        # owns the address.  The manual/full recovery path leaves this unset
        # and still returns every listener in the range.
        if stop_after_hits is not None and hits:
            break
        # A bounded batch alone is not enough when probes complete
        # immediately (for example, a firewall sends RSTs). Yield briefly so
        # health/status requests and simulation position pushes can run
        # between batches, and so cancellation is observed promptly.
        await asyncio.sleep(PORT_SCAN_YIELD_SECONDS)
    hits.sort()
    if stop_after_hits is not None:
        return hits[:max(1, stop_after_hits)]
    return hits


class WifiTunnelFindPortRequest(BaseModel):
    ip: str


@router.post("/wifi/tunnel/find_port")
async def wifi_tunnel_find_port(req: WifiTunnelFindPortRequest):
    """Scan an iPhone IP across the IANA dynamic range (49152-65535) and return
    every open TCP port. Used as the manual fallback when mDNS / Bonjour fails
    because the user's router blocks multicast or the PC has VPN / virtual NICs
    that hijack the broadcast path."""
    ip = (req.ip or "").strip()
    if not ip:
        raise HTTPException(status_code=400, detail="ip required")
    try:
        ports = _filter_remotepairing_ports(await _scan_ports_for_ip(ip))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"ip": ip, "ports": ports}


async def _wifi_tunnel_discover_impl(
    *,
    allow_full_range: bool | None = None,
    include_mdns: bool = True,
    include_fallback: bool = True,
    fallback_deadline: float | None = None,
) -> dict:
    """Find iPhones on the local network. First tries mDNS (Bonjour RemotePairing
    broadcast); when fewer devices than capacity are visible, augments it with a
    bounded scan of the primary LAN's real subnet.

    Managed Wi-Fi sessions use a two-stage call: the first stage sets
    ``include_fallback=False`` so a fresh Bonjour candidate reaches identity
    verification immediately; the optional fallback callback invokes this
    helper again with ``include_mdns=False`` after those candidates fail.
    The public discovery endpoint keeps the historical combined pass.

    ``allow_full_range`` is intentionally internal. API discovery remains
    available while a route is running, but its fallback must not launch a
    16k-port sweep on the shared event loop. When omitted, the policy is
    derived from live simulation state; callers such as the explicit
    ``find_port`` endpoint never use this helper and retain the manual full
    range operation.
    """
    if allow_full_range is None:
        allow_full_range = not _has_active_simulation()
    results: list[dict] = []
    local_ips = _get_local_ipv4_addresses()

    # --- 1) mDNS / Bonjour broadcast ---
    if include_mdns:
        try:
            from pymobiledevice3.bonjour import browse_remotepairing
            instances = await browse_remotepairing(timeout=3.0)
            for inst in instances:
                # Newer pymobiledevice3 returns Address objects with .ip and
                # .iface attributes; older releases returned plain string IPs.
                # Pull the bare IP either way so the UI shows e.g.
                # "192.168.0.185" not "Address(ip='192.168.0.185',
                # iface='Intel(R) Ethernet Controller (3) I225-V')".
                raw_addrs = inst.addresses or []
                str_addrs: list[str] = []
                for a in raw_addrs:
                    if hasattr(a, "ip"):
                        str_addrs.append(str(a.ip))
                    else:
                        str_addrs.append(str(a))
                ipv4s = [s for s in str_addrs if ":" not in s]
                addrs = ipv4s if ipv4s else str_addrs
                for addr in addrs:
                    if _is_local_ipv4(addr, local_ips=local_ips):
                        _tunnel_logger.info(
                            "Skipping mDNS endpoint for this Mac: %s:%s",
                            addr,
                            inst.port,
                        )
                        continue
                    results.append({
                        "ip": addr,
                        "port": inst.port,
                        "host": inst.host,
                        "name": inst.instance or inst.host,
                        "method": "mdns",
                    })
        except Exception as e:
            _tunnel_logger.warning("mDNS browse failed: %s", e)

    # --- 2) Fallback: smart bounded-subnet scan ---
    # Old behavior tested only port 49152 across a fixed /24, which missed any iPhone
    # that bound RemotePairing higher in the 49152-65535 dynamic range (most
    # of them, after the first reboot). Two-phase replacement:
    #   a) probe every host in the bounded real subnet against a small set of
    #      "iPhone tells"
    #      (49152 legacy port + 62078 lockdown) to find live candidates
    #   b) full-range scan (49152-65535) on each candidate to find the
    #      port iOS actually picked this boot
    # Bonjour can expose only the currently awake phone.  Treating any mDNS
    # hit as a complete result made a sleeping/quiet second iPhone impossible
    # to rediscover after DHCP changed its address.  Augment partial results
    # until the product capacity is represented; the final de-dupe removes
    # the already-advertised phone.
    discovered_ips = {str(item.get("ip") or "") for item in results}
    if include_fallback and len(discovered_ips) < MAX_DEVICES:
        _tunnel_logger.info(
            "mDNS found %d/%d address(es); augmenting with smart subnet scan",
            len(discovered_ips),
            MAX_DEVICES,
        )
        try:
            my_ip = _get_primary_local_ip()
            candidates: set[str] = set()
            if my_ip:
                # Phase a: probe a few likely ports across the bounded LAN in
                # parallel. ANY hit means "host is alive and probably
                # interesting" — we'll full-range scan it next.
                probe_ports = (49152, 62078)
                for p in probe_ports:
                    try:
                        if fallback_deadline is None:
                            hits = await _scan_subnet_for_port(p)
                        else:
                            remaining = fallback_deadline - asyncio.get_running_loop().time()
                            if remaining <= 0:
                                break
                            hits = await asyncio.wait_for(
                                _scan_subnet_for_port(p), timeout=remaining,
                            )
                        candidates.update(
                            ip for ip in hits if not _is_local_ipv4(ip, local_ips=local_ips)
                        )
                    except asyncio.TimeoutError:
                        _tunnel_logger.info("WiFi fallback subnet probe reached its deadline")
                        break
                    except Exception as e:
                        _tunnel_logger.warning("probe scan port %d failed: %s", p, e)

            if candidates and allow_full_range:
                _tunnel_logger.info(
                    "Smart scan found %d live host(s); full-range scanning each",
                    len(candidates),
                )
                # Phase b: full 49152-65535 scan in parallel across all
                # candidate IPs. RemotePairing answers immediately on the
                # right port, so the first hit per IP is what we want.
                scan_slots = asyncio.Semaphore(2)

                async def _scan_one(ip: str) -> tuple[str, list[int]]:
                    try:
                        # A noisy LAN can expose many 62078 listeners. Bound
                        # host-level scans as well as each scan's task batches
                        # so discovery never multiplies socket pressure by the
                        # number of unrelated candidate devices.
                        async with scan_slots:
                            ports = await _scan_ports_for_ip(ip, stop_after_hits=8)
                    except Exception as e:
                        _tunnel_logger.warning("port scan for %s failed: %s", ip, e)
                        return ip, []
                    return ip, ports

                scan_tasks = [asyncio.create_task(_scan_one(ip)) for ip in candidates]
                try:
                    if fallback_deadline is None:
                        scan_results = await asyncio.gather(*scan_tasks)
                    else:
                        remaining = max(
                            0.0,
                            fallback_deadline - asyncio.get_running_loop().time(),
                        )
                        done, pending = await asyncio.wait(
                            scan_tasks,
                            timeout=remaining,
                        )
                        scan_results = []
                        for task in done:
                            try:
                                scan_results.append(task.result())
                            except asyncio.CancelledError:
                                continue
                            except Exception:
                                _tunnel_logger.debug(
                                    "bounded WiFi fallback scan task failed",
                                    exc_info=True,
                                )
                        if pending:
                            for task in pending:
                                task.cancel()
                            await asyncio.gather(*pending, return_exceptions=True)
                except asyncio.CancelledError:
                    pending = [task for task in scan_tasks if not task.done()]
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    raise
                for ip, ports in scan_results:
                    if _is_local_ipv4(ip, local_ips=local_ips):
                        continue
                    ports = _filter_remotepairing_ports(ports)
                    if not ports:
                        continue
                    # One entry per IP; `port` is the primary guess and
                    # `ports` carries the rest as fallbacks. A scan can't
                    # tell RemotePairing apart from any other listener in
                    # the dynamic range, so the lowest open port is only a
                    # guess — the tunnel start loop is what actually
                    # decides, by trying the handshake on each.
                    results.append({
                        "ip": ip,
                        "port": ports[0],
                        "ports": ports[:8],
                        "host": ip,
                        "name": ip,
                        "method": "tcp_scan",
                    })
            elif candidates:
                _tunnel_logger.info(
                    "Active simulation detected; skipping full-range scan for %d "
                    "discovered host(s)",
                    len(candidates),
                )
        except Exception as e:
            _tunnel_logger.warning("Smart fallback scan failed: %s", e)

    # De-dupe on (ip, port)
    seen = set()
    unique = []
    for r in results:
        key = (r["ip"], r["port"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(r)

    return {"devices": unique}


@router.get("/wifi/tunnel/discover")
async def wifi_tunnel_discover():
    """Return one shared, bounded discovery pass.

    Renderer aborts do not reliably cancel an ASGI handler.  Without a
    server-side budget, repeated 15-second reconnect retries could stack
    multiple subnet scans and starve health/device requests.  Concurrent
    callers now share one pass, and the pass is cancelled after the product's
    ten-second discovery budget.
    """
    global _wifi_discovery_task
    if _wifi_discovery_task is None or _wifi_discovery_task.done():
        _wifi_discovery_task = asyncio.create_task(
            asyncio.wait_for(_wifi_tunnel_discover_impl(), timeout=WIFI_DISCOVERY_BUDGET),
        )
    task = _wifi_discovery_task
    try:
        return await asyncio.shield(task)
    except asyncio.TimeoutError:
        _tunnel_logger.warning(
            "WiFi discovery exceeded %.1fs budget; returning no candidates",
            WIFI_DISCOVERY_BUDGET,
        )
        return {"devices": []}


async def _cleanup_wifi_connection_for(udid: str, *, caller: str) -> bool:
    """Disconnect a single WiFi-connected device + drop its sim engine.
    Broadcasts device_disconnected for that udid so the frontend chip
    flips to disconnected. Returns True iff a Network connection was found
    and torn down.

    The engine MUST be stopped before the dm.disconnect closes the RSD —
    otherwise its in-flight task (random_walk / loop / multi_stop /
    navigate / _move_along_route) keeps trying to push positions through
    the now-dead RSD, hits DeviceLostError, retries, fails again, and
    floods the log with `Giving up on this route after repeated push
    failures` every ~2 seconds for as long as LocWarp stays open.
    Mirrors the USB watchdog teardown sequence in main.py:387-418."""
    from main import app_state
    dm = _dm()
    connection_udid = udid if udid in dm._connections else next(
        (
            stored_udid
            for stored_udid in dm._connections
            if _normalize_udid(stored_udid) == _normalize_udid(udid)
        ),
        None,
    )
    conn = dm._connections.get(connection_udid) if connection_udid is not None else None
    if conn is None or getattr(conn, "connection_type", "") != "Network":
        return False

    # Stop the running simulation BEFORE we close the underlying lockdown,
    # so its retry loop doesn't get a chance to log a dozen DeviceLostError
    # rounds against the dying RSD.
    engine_udid = connection_udid
    old_eng = app_state.simulation_engines.get(engine_udid)
    if old_eng is None:
        engine_udid = next(
            (
                stored_udid
                for stored_udid in app_state.simulation_engines
                if _normalize_udid(stored_udid) == _normalize_udid(udid)
            ),
            connection_udid,
        )
        old_eng = app_state.simulation_engines.get(engine_udid)
    if old_eng is not None:
        try:
            from models.schemas import SimulationState as _SS
            old_eng.state = _SS.DISCONNECTED
            try:
                await old_eng._emit("state_change", {"state": old_eng.state.value})
            except Exception:
                _tunnel_logger.debug(
                    "[%s] disconnected state_change emit failed", caller, exc_info=True,
                )
            old_eng._stop_event.set()
            old_eng._pause_event.set()  # unstick anyone awaiting pause_event
            active = getattr(old_eng, "_active_task", None)
            if active is not None and not active.done():
                active.cancel()
        except Exception:
            _tunnel_logger.debug(
                "[%s] failed to stop old engine for %s", caller, udid, exc_info=True,
            )

    try:
        await dm.disconnect(connection_udid, clear_location=False)
        _tunnel_logger.info("[%s] Disconnected WiFi device %s", caller, udid)
    except (OSError, RuntimeError):
        _tunnel_logger.exception("[%s] Failed to disconnect %s", caller, udid)
    app_state.simulation_engines.pop(engine_udid, None)
    if app_state._primary_udid in {udid, connection_udid, engine_udid}:
        remaining = next(iter(app_state.simulation_engines.keys()), None)
        app_state._primary_udid = remaining
    try:
        from api.websocket import broadcast
        await broadcast("device_disconnected", {
            "udid": connection_udid,
            "udids": [connection_udid],
            "reason": "wifi_tunnel_stopped",
            "remaining_count": len(dm._connections),
        })
    except Exception:
        _tunnel_logger.exception("[%s] WiFi cleanup broadcast failed", caller)
    return True


async def _cleanup_all_wifi_connections(caller: str = "unknown") -> list[str]:
    """Disconnect every Network device + drop their sim engines. Used by
    the legacy stop-all flow and shutdown paths."""
    import traceback
    dm = _dm()
    stack = traceback.extract_stack(limit=8)[:-1]
    stack_str = " <- ".join(f"{fr.name}@{fr.filename.split(chr(92))[-1]}:{fr.lineno}" for fr in reversed(stack))
    _tunnel_logger.warning(
        "_cleanup_all_wifi_connections called (caller=%s); stack: %s",
        caller, stack_str,
    )
    udids = [
        udid for udid, conn in list(dm._connections.items())
        if getattr(conn, "connection_type", "") == "Network"
    ]
    for udid in udids:
        await _cleanup_wifi_connection_for(udid, caller=caller)
    return udids


async def _tear_down_tunnel(udid: str, *, caller: str, expected_runner: object | None = None) -> None:
    """Cancel this udid's watchdog (if any) and stop the runner. Caller
    decides whether to also clean up the DM connection."""
    registry_key = _registry_key(udid)
    # Detach registry state atomically, then await external tasks/processes
    # without holding the global registry lock. This keeps another device's
    # start or stop request responsive while one worker takes its bounded
    # shutdown path.
    async with _tunnels_lock:
        if expected_runner is not None and _registered_tunnel(udid) is not expected_runner:
            return
        wd = _tunnel_watchdogs.pop(registry_key, None)
        if wd is None and udid != registry_key:
            wd = _tunnel_watchdogs.pop(udid, None)
        runner = _tunnels.pop(registry_key, None)
        if runner is None and udid != registry_key:
            runner = _tunnels.pop(udid, None)
    if wd is not None and not wd.done():
        wd.cancel()
        try:
            await wd
        except (asyncio.CancelledError, Exception):
            pass
    if runner is not None:
        try:
            await asyncio.wait_for(runner.stop(), timeout=6.0)
        except Exception:
            _tunnel_logger.exception("[%s] runner.stop failed for %s", caller, udid)


async def shutdown_wifi_tunnels() -> None:
    """Stop every WiFi worker without allowing watchdog resurrection.

    Shutdown first marks the subsystem closed and detaches all registry
    entries, then cancels/awaits watchdogs, and only then waits a bounded
    interval for each runner.  Detaching before awaits prevents a dying child
    or an in-flight start from re-registering itself during application exit.
    """
    global _tunnel_shutting_down
    _tunnel_shutting_down = True

    # Stop the newer owned-session tasks before detaching legacy tunnel
    # registries.  This invalidates operation generations first, so a late
    # managed callback cannot re-register a worker while shutdown is closing
    # the old watchdogs.
    manager = _wifi_session_manager_if_present()
    if manager is not None:
        with suppress(Exception):
            await manager.shutdown()

    async with _tunnels_lock:
        for event in _tunnel_start_cancellations.values():
            event.set()
        _tunnel_start_cancellations.clear()
        runners = list({
            id(runner): runner
            for runner in [*_tunnels.values(), *_tunnel_start_runners.values()]
        }.values())
        _tunnel_start_runners.clear()
        watchdogs = list(_tunnel_watchdogs.values())
        _tunnels.clear()
        _tunnel_watchdogs.clear()

    for watchdog in watchdogs:
        if watchdog.done():
            continue
        watchdog.cancel()
    for watchdog in watchdogs:
        with suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(watchdog, timeout=2.0)

    for runner in runners:
        try:
            await asyncio.wait_for(runner.stop(), timeout=6.0)
        except asyncio.TimeoutError:
            _tunnel_logger.error(
                "WiFi runner %s did not stop during backend shutdown",
                _short_udid(_runner_identity(runner)),
            )
        except Exception:
            _tunnel_logger.exception("WiFi runner shutdown failed")


def begin_wifi_tunnel_lifecycle() -> None:
    """Allow a fresh FastAPI lifespan to accept WiFi starts again."""
    global _tunnel_shutting_down
    _tunnel_shutting_down = False


# Restart backoff sequence (seconds). Three attempts cover most WiFi blips
# (transient packet loss, brief screen-lock pause) without sitting on a dead
# tunnel for an unbounded time. Total worst-case wait ~21s before final
# teardown — within the user's tolerance for "auto-recovers" before they'd
# look at the UI and notice.
_TUNNEL_RESTART_BACKOFF: tuple[float, ...] = (3.0, 6.0, 12.0)
_TUNNEL_RESTART_BUDGET = 30.0


async def _broadcast_tunnel_recovery_attempt(
    udid: str,
    *,
    phase: str,
    attempt: int,
    max_attempts: int,
    reason: str | None = None,
    retry_in_seconds: float | None = None,
    endpoint: str | None = None,
) -> None:
    """Publish per-device recovery evidence on a best-effort basis.

    Recovery must never fail merely because a websocket client or an older
    AppState has no health tracker.  The tracker remains the source of truth;
    the websocket event is only its live projection for the UI.
    """
    try:
        from main import app_state
        tracker = getattr(app_state, "connection_health", None)
        if tracker is None:
            return
        health = tracker.record_recovery_attempt(
            udid,
            transport="wifi",
            phase=phase,
            attempt=attempt,
            max_attempts=max_attempts,
            reason=reason,
            retry_in_seconds=retry_in_seconds,
            endpoint=endpoint,
        )
        from api.websocket import broadcast
        await broadcast("connection_health", health)
    except Exception:
        _tunnel_logger.debug(
            "Failed to publish WiFi recovery attempt for %s",
            _short_udid(udid),
            exc_info=True,
        )


async def _broadcast_tunnel_recovery_success(
    udid: str,
    *,
    attempt: int | None = None,
) -> None:
    """Publish a verified post-adoption WiFi recovery, not mere worker start."""
    try:
        from main import app_state
        tracker = getattr(app_state, "connection_health", None)
        if tracker is None:
            return
        health = tracker.record_recovery_success(
            udid,
            transport="wifi",
            attempt=attempt,
        )
        from api.websocket import broadcast
        await broadcast("connection_health", health)
    except Exception:
        _tunnel_logger.debug(
            "Failed to publish WiFi recovery success for %s",
            _short_udid(udid),
            exc_info=True,
        )


async def _broadcast_tunnel_recovery_terminal(
    udid: str,
    *,
    reason: str,
    attempt: int,
    max_attempts: int,
    requires_usb_repair: bool = False,
) -> None:
    """Publish a bounded terminal state with an explicit repair requirement."""
    try:
        from main import app_state
        tracker = getattr(app_state, "connection_health", None)
        if tracker is None:
            return
        health = tracker.record_recovery_terminal(
            udid,
            transport="wifi",
            reason=reason,
            attempt=attempt,
            max_attempts=max_attempts,
            requires_usb_repair=requires_usb_repair,
        )
        from api.websocket import broadcast
        await broadcast("connection_health", health)
    except Exception:
        _tunnel_logger.debug(
            "Failed to publish WiFi recovery terminal state for %s",
            _short_udid(udid),
            exc_info=True,
        )


def _usable_reconnect_ip(
    value: object,
    *,
    exclude: str | None = None,
    local_ips: set[str] | None = None,
) -> str | None:
    """Return a safe IPv4 candidate for automatic Wi-Fi recovery.

    Bonjour may advertise a link-local address from a stale interface after a
    DHCP change. Recovery may move to a new LAN address, but never to
    loopback, multicast, unspecified, reserved, or 169.254/16. The worker
    still performs the authoritative UDID handshake after this filter.
    """
    raw = str(value or "").strip()
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if not isinstance(address, ipaddress.IPv4Address):
        return None
    if (
        address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
        or address.is_reserved
    ):
        return None
    if exclude and address.compressed == str(exclude).strip():
        return None
    if local_ips is not None and address.compressed in local_ips:
        return None
    return str(address)


async def _discover_tunnel_reconnect_endpoints(
    udid: str,
    *,
    exclude_ip: str | None,
    exclude_port: int | None,
    deadline: float,
) -> list[tuple[str, list[int]]]:
    """Find bounded, identity-safe endpoints after a DHCP/network change.

    The tunnel watchdog normally rescans ports on the old address. Once a
    phone receives a new DHCP lease that cannot work, so this performs one
    Bonjour/smart discovery pass. The worker verifies the requested UDID
    before the endpoint is adopted.
    """
    del exclude_port  # retained in the signature for explicit call-site intent
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0 or _tunnel_shutting_down:
        return []
    try:
        payload = await asyncio.wait_for(
            _wifi_tunnel_discover_impl(),
            timeout=min(8.0, max(0.5, remaining)),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _tunnel_logger.warning(
            "WiFi network recovery discovery failed for %s: %s",
            _short_udid(udid), exc,
        )
        return []

    candidates: list[tuple[str, list[int]]] = []
    seen_ips: set[str] = set()
    local_ips = _get_local_ipv4_addresses()
    raw_devices = payload.get("devices", []) if isinstance(payload, dict) else []
    for item in raw_devices:
        if not isinstance(item, dict):
            continue
        if item.get("reachable") is False or item.get("unreachable") is True:
            continue
        candidate_udid = str(item.get("udid") or "").strip()
        if candidate_udid and _registry_key(candidate_udid) != _registry_key(udid):
            continue
        candidate_ip = _usable_reconnect_ip(
            item.get("ip"),
            exclude=exclude_ip,
            local_ips=local_ips,
        )
        if candidate_ip is None or candidate_ip in seen_ips:
            continue
        ports: list[int] = []
        for raw_port in [item.get("port"), *(item.get("ports") or [])]:
            try:
                candidate_port = int(raw_port)
            except (TypeError, ValueError):
                continue
            if (
                0 < candidate_port <= 65535
                and candidate_port not in ports
                and candidate_port not in NON_REMOTEPAIRING_PORTS
            ):
                ports.append(candidate_port)
        if not ports:
            continue
        seen_ips.add(candidate_ip)
        candidates.append((candidate_ip, ports[:8]))
    _tunnel_logger.info(
        "WiFi network recovery discovered %d candidate endpoint(s) for %s",
        len(candidates), _short_udid(udid),
    )
    return candidates


async def _attempt_tunnel_restart(
    udid: str,
    ip: str,
    port: int,
    snapshot: dict | None,
    original_runner: TunnelRunner,
    *,
    _allow_network_discovery: bool = True,
    _deadline: float | None = None,
    _recovery_attempt: int | None = None,
    _identity_lock: asyncio.Lock | None = None,
) -> bool:
    """Try one restart of the tunnel. On success, swaps in the new runner,
    rebuilds dm._connections + sim engine (since the new RSD interface gets
    a fresh address), and resumes any captured snapshot. Returns True on
    success, False otherwise. Caller decides whether to retry."""
    # Both the legacy watchdog and DeviceManager.full_reconnect can enter
    # this function for the same dead worker.  Hold the same per-UDID lock
    # used by start-and-connect across the complete worker/adoption transaction
    # so a successful replacement cannot be followed by a stale sibling
    # restart.  Recursive discovery retries pass the lock through rather than
    # deadlocking on the non-reentrant asyncio.Lock.
    if _identity_lock is None:
        _, identity_lock = await _identity_lock_for(udid)
        async with identity_lock:
            current = _registered_tunnel(udid)
            if current is not None and current is not original_runner:
                # Another owner completed the transaction while this caller
                # was waiting.  Reuse it only after a live channel check;
                # never tear down a replacement merely because our endpoint
                # was stale.
                return await _network_connection_is_healthy(udid)
            return await _attempt_tunnel_restart(
                udid,
                ip,
                port,
                snapshot,
                original_runner,
                _allow_network_discovery=_allow_network_discovery,
                _deadline=_deadline,
                _recovery_attempt=_recovery_attempt,
                _identity_lock=identity_lock,
            )

    # iOS commonly picks a new RemotePairing port after a WiFi rebind. Try
    # the last known port first, then do one bounded full-range scan on the
    # same IP if that port is stale. The worker still validates the returned
    # UDID, so an unrelated open listener can never be adopted silently.
    restart_ports = [int(port)]
    scanned_ports = False
    fresh_port_deadline: float | None = None
    restart_deadline = _deadline or (
        asyncio.get_running_loop().time() + _TUNNEL_RESTART_BUDGET
    )
    new_runner = None
    info: dict | None = None
    restart_port: int | None = None
    last_exc: Exception | None = None

    async def _restart_port_scan(
        target_udid: str,
        target_ip: str,
        deadline: float,
    ) -> list[int]:
        """Do one bounded recovery scan, unless a route is active.

        The watchdog is a background operation. During a live simulation the
        explicit manual ``find_port`` endpoint remains the escape hatch, but
        recovery must not launch a 16k-port sweep that competes with position
        pushes on the shared event loop.
        """
        if _has_active_simulation():
            _tunnel_logger.info(
                "Active simulation detected; skipping background port re-scan for %s",
                _short_udid(target_udid),
            )
            return []
        try:
            remaining = deadline - asyncio.get_running_loop().time()
            fresh = await asyncio.wait_for(
                _scan_ports_for_ip(target_ip, stop_after_hits=8),
                timeout=min(12.0, max(0.5, remaining)),
            )
            return _filter_remotepairing_ports(fresh)
        except asyncio.CancelledError:
            raise
        except Exception as scan_exc:
            _tunnel_logger.warning(
                "Tunnel restart port re-scan failed for %s: %s",
                target_udid, scan_exc,
            )
            return []

    while restart_ports:
        if _tunnel_shutting_down:
            return False
        now = asyncio.get_running_loop().time()
        effective_deadline = restart_deadline
        if fresh_port_deadline is not None:
            effective_deadline = max(effective_deadline, fresh_port_deadline)
        if now >= effective_deadline:
            break
        restart_port = restart_ports.pop(0)
        new_runner = _new_tunnel_runner()
        try:
            remaining = effective_deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            info = await new_runner.start(udid, ip, restart_port, timeout=min(10.0, remaining))
        except Exception as exc:
            last_exc = exc
            # A custom/in-process runner may not clean up after a failed
            # startup itself. Stop every failed candidate before trying a
            # different port so one UDID never accumulates orphan transports.
            with suppress(Exception):
                await asyncio.wait_for(new_runner.stop(), timeout=2.0)
            new_runner = None
            info = None
            _tunnel_logger.warning(
                "Tunnel restart failed for %s at port %s: %s: %s",
                udid, restart_port, type(exc).__name__, exc,
            )
            if not scanned_ports:
                scanned_ports = True
                fresh_ports = await _restart_port_scan(
                    udid,
                    ip,
                    restart_deadline,
                )
                scan_finished_at = asyncio.get_running_loop().time()
                if scan_finished_at >= restart_deadline and fresh_ports:
                    fresh_port_deadline = scan_finished_at + TUNNEL_FRESH_PORT_GRACE
                restart_ports.extend(
                    p for p in fresh_ports
                    if p != restart_port
                )
            continue

        new_rsd_address = info.get("rsd_address") if info else None
        new_rsd_port = info.get("rsd_port") if info else None
        if new_rsd_address and new_rsd_port:
            break
        _tunnel_logger.warning(
            "Tunnel restart for %s at port %s returned no RSD info; trying next candidate",
            udid,
            restart_port,
        )
        try:
            await new_runner.stop()
        except Exception:
            pass
        new_runner = None
        info = None
        if not scanned_ports:
            scanned_ports = True
            fresh_ports = await _restart_port_scan(
                udid,
                ip,
                restart_deadline,
            )
            scan_finished_at = asyncio.get_running_loop().time()
            if scan_finished_at >= restart_deadline and fresh_ports:
                fresh_port_deadline = scan_finished_at + TUNNEL_FRESH_PORT_GRACE
            restart_ports.extend(p for p in fresh_ports if p != restart_port)

    if new_runner is None or info is None:
        if last_exc is not None:
            _tunnel_logger.warning(
                "Tunnel restart exhausted candidates for %s: %s: %s",
                udid, type(last_exc).__name__, last_exc,
            )
            await _broadcast_tunnel_recovery_attempt(
                udid,
                phase="tunnel_restart",
                attempt=_recovery_attempt or 0,
                max_attempts=len(_TUNNEL_RESTART_BACKOFF),
                reason=_wifi_start_failure_code(last_exc),
                endpoint=f"{ip}:{port}",
            )
        # A DHCP/network transition changes the phone's address, not its
        # pairing identity. After the old address (and its bounded port scan)
        # is exhausted, perform one discovery pass and retry only candidates
        # that remain identity-safe. Share the same deadline so recovery
        # cannot become unbounded through recursive fallback.
        if _allow_network_discovery and not _tunnel_shutting_down:
            await _broadcast_tunnel_recovery_attempt(
                udid,
                phase="network_discovery",
                attempt=_recovery_attempt or 0,
                max_attempts=len(_TUNNEL_RESTART_BACKOFF),
                reason="saved_endpoint_unreachable",
                endpoint=ip,
            )
            endpoints = await _discover_tunnel_reconnect_endpoints(
                udid,
                exclude_ip=ip,
                exclude_port=port,
                deadline=restart_deadline,
            )
            for candidate_ip, candidate_ports in endpoints:
                if asyncio.get_running_loop().time() >= restart_deadline:
                    break
                result = await _attempt_tunnel_restart(
                    udid,
                    candidate_ip,
                    candidate_ports[0],
                    snapshot,
                    original_runner,
                    _allow_network_discovery=False,
                    _deadline=restart_deadline,
                    _recovery_attempt=_recovery_attempt,
                    _identity_lock=_identity_lock,
                )
                if result:
                    return True
        return False

    new_rsd_address = info.get("rsd_address")
    new_rsd_port = info.get("rsd_port")

    from main import app_state
    try:
        discard_new_runner = False
        async with _tunnels_lock:
            # User may have stopped this tunnel during our async window.
            if _registered_tunnel(udid) is not original_runner:
                _tunnel_logger.info(
                    "Tunnel restart for %s racing user stop; discarding new runner",
                    udid,
                )
                discard_new_runner = True
            else:
                _tunnels[_registry_key(udid)] = new_runner
        if discard_new_runner:
            # Runner shutdown can wait on a child process; never hold the
            # cross-device registry lock across that await.
            with suppress(Exception):
                await asyncio.wait_for(new_runner.stop(), timeout=6.0)
            return True  # not really success, but caller should NOT retry

        # connect_wifi_tunnel internally calls disconnect(udid) if udid
        # already exists, so the old (now-dead) RSD lockdown gets torn
        # down correctly.
        dm = _dm()
        dev_info = await dm.connect_wifi_tunnel(
            new_rsd_address,
            new_rsd_port,
            existing_rsd=getattr(new_runner, "rsd", None),
            worker=_worker_for_runner(new_runner),
        )

        # Rebuild the sim engine bound to the new location service. The
        # old engine pointed at the dead RSD and would throw
        # ConnectionTerminatedError on the next teleport / position push.
        app_state.simulation_engines.pop(dev_info.udid, None)
        if app_state._primary_udid == dev_info.udid:
            # Keep this udid as primary; create_engine_for_device only
            # promotes when _primary_udid is None.
            pass
        await app_state.create_engine_for_device(dev_info.udid)

        # Re-arm the watchdog on the new runner so subsequent blips get
        # the same recovery treatment.
        watchdog_key = _registry_key(udid)
        old_wd = _tunnel_watchdogs.pop(watchdog_key, None)
        if old_wd is not None and old_wd is not asyncio.current_task() and not old_wd.done():
            old_wd.cancel()
        ensure_tunnel_watchdog(dev_info.udid, new_runner)

        # Resume any in-flight simulation (navigate / loop / multi-stop /
        # random_walk) so the iPhone keeps moving instead of stopping at
        # the blip point. Snapshot only exists when this device was the
        # one driving the sim — followers don't capture one.
        if snapshot is not None:
            new_eng = app_state.simulation_engines.get(dev_info.udid)
            if new_eng is not None:
                _tunnel_logger.info(
                    "Resuming sim from snapshot after tunnel restart for %s (kind=%s)",
                    dev_info.udid, snapshot.get("kind"),
                )
                asyncio.create_task(new_eng.resume_from_snapshot(snapshot))
        else:
            # Group-mode: if this WiFi device was a follower of some other
            # primary (USB or WiFi), restart broke the follower task. Re-
            # arm the same teleport-to-primary + attach-as-follower flow
            # the USB watchdog uses for re-plugged USB devices, so dual /
            # triple-device groups stay locked together across a blip.
            try:
                from main import _auto_sync_new_device_to_primary
                asyncio.create_task(_auto_sync_new_device_to_primary(dev_info.udid))
            except Exception:
                _tunnel_logger.exception(
                    "Auto-sync after tunnel restart failed for %s", dev_info.udid,
                )

        # The worker and DVT adoption both succeeded, so this is a verified
        # recovery rather than merely a spawned child process.
        await _broadcast_tunnel_recovery_success(
            dev_info.udid,
            attempt=_recovery_attempt,
        )

        try:
            from api.websocket import broadcast
            await broadcast("tunnel_recovered", {
                "udid": dev_info.udid,
                "rsd_address": new_rsd_address,
                "rsd_port": new_rsd_port,
            })
            await broadcast("device_connected", {
                "udid": dev_info.udid,
                "name": dev_info.name,
                "ios_version": dev_info.ios_version,
                "connection_type": "Network",
            })
        except Exception:
            _tunnel_logger.exception("Failed to broadcast tunnel_recovered for %s", udid)

        _tunnel_logger.info(
            "Tunnel restart succeeded for %s (rsd %s:%d)",
            udid, new_rsd_address, new_rsd_port,
        )
        return True
    except Exception:
        _tunnel_logger.exception(
            "Tunnel restart for %s started but post-setup failed; rolling back",
            udid,
        )
        # Roll back any DM connection that already adopted the new RSD,
        # then the new runner. Leave the registry empty so the outer retry
        # loop can try a fresh owner.
        try:
            await _cleanup_wifi_connection_for(udid, caller="tunnel_restart_failed")
        except Exception:
            pass
        async with _tunnels_lock:
            if _registered_tunnel(udid) is new_runner:
                _tunnels.pop(_registry_key(udid), None)
        try:
            await new_runner.stop()
        except Exception:
            pass
        return False


def ensure_tunnel_watchdog(udid: str, runner: TunnelRunner) -> asyncio.Task:
    """Return the live watchdog for one registered runner.

    ``WifiWorkerRunner.request`` intentionally stops a wedged child after a
    command timeout.  That can clear ``runner.task`` before the original
    watchdog starts (or cancel the task it is awaiting).  Re-arm a completed
    or missing watchdog idempotently so a dead registry owner can never stay
    falsely connected without a recovery owner.
    """
    key = _registry_key(udid)
    existing = _tunnel_watchdogs.get(key)
    if existing is not None and not existing.done():
        return existing
    watchdog = asyncio.create_task(_per_tunnel_watchdog(udid, runner))
    _tunnel_watchdogs[key] = watchdog
    return watchdog


async def _per_tunnel_watchdog(udid: str, runner: TunnelRunner) -> None:
    """Watch a single device's tunnel. If the runner's task dies (WiFi
    blip, iPhone locked, admin revoked), capture the sim state, then try
    up to len(_TUNNEL_RESTART_BACKOFF) restarts with backoff. Each restart
    rebuilds the device manager connection (the new TUN interface gets a
    fresh RSD address) and resumes the sim from snapshot so the iPhone
    keeps moving across the blip. Other tunnels stay isolated."""
    try:
        task = runner.task
        failure_reason = "task_missing" if task is None else "task_exited"
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                # Explicit stop detaches the registry before cancelling the
                # watchdog. If this runner is still the registered owner and
                # is no longer running, the child died underneath us and the
                # existing recovery path must take over.
                if (
                    _tunnel_shutting_down
                    or _registered_tunnel(udid) is not runner
                    or runner.is_running()
                ):
                    return
                failure_reason = "task_cancelled"
            except BaseException:
                pass

        # If the registry was already updated (explicit stop, re-key on
        # reconnect, etc.) this watchdog is stale.
        if _registered_tunnel(udid) is not runner:
            return
        if _tunnel_shutting_down:
            return

        # When the managed session API owns this UDID, its operation/generation
        # is the single recovery owner.  Hand the loss to it before entering
        # the historical retry loop; otherwise the watchdog and the managed
        # connector can both start workers from the same stale endpoint.
        if await request_managed_wifi_recovery(udid, reason=failure_reason):
            _tunnel_logger.info(
                "Managed WiFi recovery accepted transport loss for %s; legacy watchdog exits",
                _short_udid(udid),
            )
            return

        # The historical watchdog remains for unmigrated sessions, but must
        # not race a managed connect or revive a session the user cancelled.
        managed_sessions = _wifi_session_manager_if_present()
        if managed_sessions is not None and not managed_sessions.allows_legacy_recovery(udid):
            _tunnel_logger.info(
                "Managed WiFi session owns or disabled recovery for %s; legacy watchdog exits",
                _short_udid(udid),
            )
            return

        ip = runner.target_ip
        port = runner.target_port

        _tunnel_logger.warning(
            "Tunnel for %s exited unexpectedly (reason=%s, target=%s:%s); will attempt %d restart(s)",
            udid, failure_reason, ip, port, len(_TUNNEL_RESTART_BACKOFF),
        )
        try:
            from api.websocket import broadcast
            await broadcast("tunnel_degraded", {"udid": udid, "reason": failure_reason})
        except Exception:
            _tunnel_logger.exception("Failed to emit tunnel_degraded event")
        await _broadcast_tunnel_recovery_attempt(
            udid,
            phase="tunnel_restart",
            attempt=0,
            max_attempts=len(_TUNNEL_RESTART_BACKOFF),
            reason=failure_reason,
            endpoint=(f"{ip}:{port}" if ip is not None and port is not None else None),
        )

        if ip is None or port is None:
            # No target captured; we have nothing to retry against. Fall
            # through to teardown.
            _tunnel_logger.warning(
                "Tunnel for %s has no captured target ip/port; skipping retries",
                udid,
            )
        else:
            from main import app_state
            restart_deadline = (
                asyncio.get_running_loop().time() + _TUNNEL_RESTART_BUDGET
            )
            attempts_started = 0
            snapshot: dict | None = None
            old_eng = app_state.simulation_engines.get(udid)
            if old_eng is not None:
                try:
                    snapshot = old_eng.capture_resumable_snapshot()
                    if snapshot:
                        _tunnel_logger.info(
                            "Captured resumable snapshot for %s before tunnel restart (kind=%s)",
                            udid, snapshot.get("kind"),
                        )
                except Exception:
                    _tunnel_logger.exception("capture_resumable_snapshot failed for %s", udid)

                # Park the engine while we restart. Without this, multi-stop /
                # loop / random-walk keep iterating to the next leg, each call
                # burning ~3s in DvtLocationService._reconnect retries against
                # the dead RSD before raising DeviceLostError, then the handler
                # immediately tries the next leg. The log fills with "Giving up
                # on this route after repeated push failures" every ~6s for as
                # long as the watchdog is mid-restart. Cancelling the active
                # task here halts the thrash; on a successful restart, the
                # snapshot we just captured drives resume_from_snapshot back to
                # the same leg / segment.
                try:
                    from models.schemas import SimulationState as _SS
                    old_eng.state = _SS.DISCONNECTED
                    try:
                        await old_eng._emit("state_change", {"state": old_eng.state.value})
                    except Exception:
                        _tunnel_logger.debug(
                            "Disconnected state_change emit failed during watchdog pause",
                            exc_info=True,
                        )
                    old_eng._stop_event.set()
                    old_eng._pause_event.set()  # unstick anyone awaiting pause_event
                    active = getattr(old_eng, "_active_task", None)
                    if active is not None and not active.done():
                        active.cancel()
                except Exception:
                    _tunnel_logger.exception(
                        "Failed to park engine for %s before tunnel restart", udid,
                    )

            for attempt, delay in enumerate(_TUNNEL_RESTART_BACKOFF, start=1):
                remaining = restart_deadline - asyncio.get_running_loop().time()
                if remaining <= 0 or delay > remaining:
                    _tunnel_logger.info(
                        "Tunnel recovery budget exhausted for %s before attempt %d",
                        udid,
                        attempt,
                    )
                    break
                await _broadcast_tunnel_recovery_attempt(
                    udid,
                    phase="tunnel_restart",
                    attempt=attempt,
                    max_attempts=len(_TUNNEL_RESTART_BACKOFF),
                    reason=failure_reason,
                    retry_in_seconds=delay,
                    endpoint=f"{ip}:{port}",
                )
                attempts_started = attempt
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    return

                # User may have explicitly stopped or replaced this tunnel
                # during the sleep; if so, abort the retry loop.
                if _tunnel_shutting_down or _registered_tunnel(udid) is not runner:
                    _tunnel_logger.info(
                        "Tunnel for %s no longer registered (user stop?); aborting retries",
                        udid,
                    )
                    return
                if await request_managed_wifi_recovery(udid, reason=failure_reason):
                    _tunnel_logger.info(
                        "Managed WiFi recovery accepted transport loss for %s; aborting legacy retries",
                        _short_udid(udid),
                    )
                    return
                managed_sessions = _wifi_session_manager_if_present()
                if managed_sessions is not None and not managed_sessions.allows_legacy_recovery(udid):
                    _tunnel_logger.info(
                        "Managed WiFi session now owns or disabled recovery for %s; aborting legacy retries",
                        _short_udid(udid),
                    )
                    return

                _tunnel_logger.info(
                    "Tunnel restart attempt %d/%d for %s (after %.0fs backoff)",
                    attempt, len(_TUNNEL_RESTART_BACKOFF), udid, delay,
                )
                ok = await _attempt_tunnel_restart(
                    udid,
                    ip,
                    port,
                    snapshot,
                    runner,
                    _deadline=restart_deadline,
                    _recovery_attempt=attempt,
                )
                if ok:
                    # On success the new watchdog has been armed and this
                    # one's job is done.
                    return

        # All retries exhausted (or no target to retry against).
        if _tunnel_shutting_down:
            return
        _tunnel_logger.warning(
            "Tunnel for %s could not be restarted; tearing down WiFi connection",
            udid,
        )
        # Keep the identity transaction serialized while detaching this
        # runner, but never hold the global registry lock across worker/DM or
        # websocket awaits.  A concurrent explicit-UDID start therefore waits
        # for this one phone only; another phone remains responsive.
        _, identity_lock = await _identity_lock_for(udid)
        async with identity_lock:
            async with _tunnels_lock:
                current = _registered_tunnel(udid)
                if current is not runner:
                    # A replacement won the race while the retries were
                    # running.  Never clean up its connection.
                    return
                _tunnels.pop(_registry_key(udid), None)
                wd = _tunnel_watchdogs.pop(_registry_key(udid), None)

            if wd is not None and wd is not asyncio.current_task() and not wd.done():
                wd.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(wd, timeout=2.0)

            requires_usb_repair = False
            try:
                from main import app_state
                health = getattr(app_state, "connection_health", None)
                latest = health.get_device(udid) if health is not None else None
                requires_usb_repair = bool(
                    latest and latest.get("recovery_reason") == "pairing_invalid"
                )
            except Exception:
                _tunnel_logger.debug(
                    "Could not inspect final WiFi recovery reason for %s",
                    _short_udid(udid),
                    exc_info=True,
                )
            await _broadcast_tunnel_recovery_terminal(
                udid,
                reason=(
                    "pairing_invalid"
                    if requires_usb_repair
                    else ("reconnect_exhausted" if ip is not None else "missing_endpoint")
                ),
                attempt=(attempts_started if ip is not None else 0),
                max_attempts=len(_TUNNEL_RESTART_BACKOFF),
                requires_usb_repair=requires_usb_repair,
            )
            await _cleanup_wifi_connection_for(udid, caller="watchdog_tunnel_died")
            try:
                from api.websocket import broadcast
                await broadcast("tunnel_lost", {"udid": udid, "reason": failure_reason})
            except Exception:
                _tunnel_logger.exception("Failed to emit tunnel_lost event")
    except asyncio.CancelledError:
        raise


def _build_tunnel_udid_candidates(req: WifiTunnelStartRequest) -> list[str]:
    """Return udids to try for an incoming /wifi/tunnel/start request,
    in priority order:

    1. The udid the caller explicitly passed (always trusted)
    2. Currently USB-tracked udids (most likely correct in single-device
       use, and for the dual-device USB+WiFi flow)
    3. Cached pair records under ~/.pymobiledevice3/, sorted by mtime
       (most recently used first) — needed when the user opens LocWarp
       without USB and just types an IP

    The list is de-duped while preserving order. Caller iterates them;
    pair-verify fails fast (~200-400ms) on a wrong identifier so trying
    several is cheap. Bug history: v0.2.92 only used the first candidate,
    which broke multi-iPhone users whose target's pair record happened
    to not be the most-recently-used one."""
    candidates: list[str] = []

    def _add(c: str | None) -> None:
        if c and c not in candidates:
            candidates.append(c)

    _add(req.udid)
    # An explicit UDID is an identity assertion, not merely a hint. Never
    # fall through to another cached pair record when that phone is absent at
    # the requested IP; doing so could connect a different iPhone and make a
    # stale-IP reconnect look successful for the wrong device.
    if req.udid:
        return candidates
    try:
        dm = _dm()
        for u in dm._connections.keys():
            _add(u)
    except (RuntimeError, AttributeError):
        pass
    try:
        from pymobiledevice3.pair_records import iter_remote_pair_records
        records = sorted(
            iter_remote_pair_records(),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for rec in records:
            stem = rec.name
            if stem.startswith("remote_"):
                stem = stem.split("remote_", 1)[1]
            ident = stem.split(".", 1)[0]
            _add(ident)
    except Exception:
        _tunnel_logger.debug("Could not enumerate cached pair records", exc_info=True)

    if not candidates:
        candidates.append(f"pending:{req.ip}:{req.port}")
    return candidates


def _build_tunnel_port_candidates(req: WifiTunnelStartRequest) -> list[int]:
    """Return RemotePairing ports to try, in priority order: the port the
    caller asked for, then any extra candidates it passed along.

    Known-wrong ports are dropped up front so they never consume an attempt.
    The list may come back empty (e.g. the caller only had 62078); the start
    loop handles that by falling through to its live re-scan."""
    ports: list[int] = []
    for raw in [req.port, *(req.ports or [])]:
        try:
            p = int(raw)
        except (TypeError, ValueError):
            continue
        if p <= 0 or p > 65535 or p in ports or p in NON_REMOTEPAIRING_PORTS:
            continue
        ports.append(p)
    return ports


def _is_host_unreachable_error(error: BaseException) -> bool:
    """True only for transport failures proving the saved IP is gone.

    Pairing/authentication failures must continue through the normal port and
    repair logic.  These messages come from the child worker's underlying
    socket and mean that a full 16k-port scan of the same address cannot
    possibly help.
    """
    text = str(error).lower()
    return any(fragment in text for fragment in (
        "host is down",
        "no route to host",
        "network is unreachable",
        "errno 64",
        "errno 65",
        "errno 51",
    ))


def _wifi_start_failure_code(error: BaseException | None) -> str:
    """Classify a failed Wi-Fi start without turning every timeout into USB.

    A RemotePairing transport timeout, DHCP miss, and Developer Mode prompt
    are recoverable network/device-state failures. Only explicit trust/pair
    record evidence should reach the frontend's ``needs_usb_repair`` branch.
    Keep this classifier intentionally narrow: the word "RemotePairing" by
    itself is not proof that pairing is invalid.
    """
    if error is None:
        return "tunnel_spawn_failed"
    error_type = type(error).__name__.casefold()
    message = str(error).casefold()
    explicit_pairing_markers = (
        "not paired",
        "pair record",
        "pairing record",
        "invalid pair",
        "trust this computer",
        "trust failed",
    )
    if any(marker in message for marker in explicit_pairing_markers):
        return "pairing_invalid"
    # ``RemotePairingError`` is also used by the transport for ordinary
    # socket/handshake failures.  Its class name alone is not proof that the
    # persisted trust record is invalid; a plain PairingError class is the
    # narrow exception, while a RemotePairingError needs an explicit message.
    if (
        ("pairingerror" in error_type or "pairing error" in error_type)
        and "remotepairing" not in error_type
    ):
        return "pairing_invalid"
    if (
        ("pairingerror" in message or "pairing error" in message)
        and "remotepairingerror" not in message
    ):
        return "pairing_invalid"
    developer_markers = (
        "developer mode",
        "developer_mode",
        "dev mode required",
        "amfi",
    )
    text = f"{error_type} {message}"
    ddi_markers = (
        "ddi_not_mounted",
        "developer disk image",
        "personalized ddi",
        "personalizeddiskimage",
    )
    if any(marker in text for marker in ddi_markers):
        return "ddi_not_mounted"
    if any(marker in text for marker in developer_markers):
        return "developer_mode_required"
    if _is_host_unreachable_error(error):
        return "network_unreachable"
    return "tunnel_spawn_failed"


@router.post("/wifi/tunnel/start")
async def wifi_tunnel_start(req: WifiTunnelStartRequest):
    """Start one WiFi tunnel under its per-target transaction lock."""
    target_key, target_lock = await _target_lock_for(req)
    async with target_lock:
        try:
            return await _wifi_tunnel_start_impl(req, target_key)
        finally:
            # A cancelled HTTP task can exit before the start loop reaches
            # one of its normal marker-clearing branches. Do not leave the
            # target permanently marked as in-flight.
            await _drop_start_marker(target_key)


async def _wifi_tunnel_start_impl(
    req: WifiTunnelStartRequest,
    target_key: str,
    owner: dict | None = None,
):
    """Start a WiFi tunnel for one device.

    On macOS the runner is a same-executable child process so every iPhone
    owns an independent root-free PyTCP stack.  The parent registry still
    exposes the historical response shape and per-UDID watchdog.

    The runner is keyed in _tunnels by the actual udid once we resolve
    which paired iPhone is at the requested IP/port. Resolution iterates
    candidate udids (req.udid > USB-tracked > cached pair records) and
    keeps the one whose pair-verify handshake actually succeeds. The
    tunnel cap is enforced separately from the device cap so we don't
    accidentally start a 4th tunnel while only 3 devices are visible to
    dm._connections."""
    async with _target_lock_context(req, held=True, key=target_key):
        # A stale saved phone address can become this Mac's address after a
        # DHCP rebind.  Reject it before pair-record enumeration or any TCP
        # attempt, even when the manager has not received a network update.
        if _is_local_ipv4(req.ip):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "local_ip_rejected",
                    "message": "WiFi endpoint is this Mac's local IP",
                },
            )
        if _tunnel_shutting_down or await _start_cancelled(target_key):
            raise HTTPException(
                status_code=503,
                detail={"code": "backend_stopping", "message": "LocWarp 正在停止 WiFi 通道"},
            )
        cancel_event = asyncio.Event()
        async with _tunnels_lock:
            _tunnel_start_cancellations[target_key] = cancel_event
        candidates = _build_tunnel_udid_candidates(req)
        port_candidates = _build_tunnel_port_candidates(req)
        _tunnel_logger.info(
            "WiFi tunnel start: ip=%s ports=%s candidates=%s",
            req.ip, port_candidates or [req.port], candidates,
        )

        # If any candidate already has a running tunnel for the same
        # (ip, port) target, that one wins immediately — idempotent
        # re-click. We compare target_ip/port (not just udid) so a
        # tunnel for a DIFFERENT iPhone doesn't get returned when the
        # user is now trying to connect a new device.
        for cand in candidates:
            existing = _registered_tunnel(cand)
            if (
                existing is not None
                and existing.is_running()
                and existing.target_ip == req.ip
                and existing.target_port in (port_candidates or [req.port])
            ):
                existing_udid = _runner_identity(existing, cand) or cand
                await _clear_start_marker(target_key, cancel_event)
                return {
                    **(existing.info or {}),
                    "status": "already_running",
                    "udid": existing_udid,
                    "port": existing.target_port,
                    "max_devices": MAX_DEVICES,
                }

        # Idempotent re-clicks are resolved above before capacity is checked.
        # Different phones use different target locks and may handshake in
        # parallel; the publish block below performs the authoritative cap
        # check again under the short-lived registry lock.
        live_count = sum(1 for r in _tunnels.values() if r.is_running())
        tunnel_limit = MAX_DEVICES
        if live_count >= tunnel_limit:
            await _clear_start_marker(target_key, cancel_event)
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "max_devices_reached",
                    "message": f"此平台同時支援最多 {tunnel_limit} 條 WiFi 通道",
                },
            )

        # Resolution walks (port × udid). Ports are the outer loop because a
        # wrong port dooms every udid on it, while a wrong udid fails
        # pair-verify in well under a second. Ports go stale constantly: iOS
        # re-picks its RemotePairing port on every boot and network rebind,
        # and a TCP scan can't tell RemotePairing apart from any other
        # listener in the dynamic range, so whatever the caller remembered
        # is only a starting guess.
        last_error: Exception | None = None
        tried_ports: set[int] = set()
        rescanned = False
        fresh_port_deadline: float | None = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TUNNEL_START_BUDGET

        while True:
            while port_candidates:
                port = port_candidates.pop(0)
                if port in tried_ports:
                    continue
                tried_ports.add(port)
                now = loop.time()
                effective_deadline = deadline
                if fresh_port_deadline is not None:
                    effective_deadline = max(effective_deadline, fresh_port_deadline)
                if now >= effective_deadline:
                    _tunnel_logger.warning(
                        "WiFi tunnel start budget exhausted for %s after ports %s",
                        req.ip, sorted(tried_ports),
                    )
                    port_candidates.clear()
                    rescanned = True
                    break

                for cand in candidates:
                    if cancel_event.is_set() or _tunnel_shutting_down:
                        await _clear_start_marker(target_key, cancel_event)
                        raise HTTPException(
                            status_code=409,
                            detail={"code": "tunnel_start_cancelled", "message": "WiFi 通道啟動已取消"},
                        )
                    endpoint_owner = _known_endpoint_owner(cand, req.ip, port)
                    if endpoint_owner is not None:
                        # The endpoint is already reserved by a different
                        # identity.  Do not make that phone's RemotePairing
                        # socket serve a second UDID handshake; a concurrent
                        # recovery may not have published its replacement
                        # runner yet, so checking only _registered_tunnel(cand)
                        # is insufficient here.
                        _tunnel_logger.info(
                            "Skipping WiFi endpoint %s:%d for %s; owned by %s",
                            req.ip,
                            port,
                            _short_udid(cand),
                            _short_udid(endpoint_owner),
                        )
                        continue
                    existing = _registered_tunnel(cand)
                    if existing is not None and existing.is_running():
                        # This udid already owns a tunnel for a DIFFERENT (ip,
                        # port). Don't tear it down — that would kill an active
                        # connection the user isn't asking us to touch. Just skip
                        # this candidate and try the next one.
                        _tunnel_logger.debug(
                            "Skipping candidate %s: already tunneling to %s:%s "
                            "(user requested %s:%s)",
                            cand, existing.target_ip, existing.target_port,
                            req.ip, port,
                        )
                        continue
                    if existing is not None:
                        # Stale entry (runner not running but slot still held);
                        # safe to clean up before reusing.
                        await _tear_down_tunnel(cand, caller="start_replace_stale")

                    _tunnel_logger.info(
                        "Trying WiFi tunnel with udid=%s ip=%s port=%d",
                        cand, req.ip, port,
                    )

                    # Per-candidate timeout is shorter than the legacy 20s
                    # budget. Pair-verify against the wrong iPhone fails in
                    # well under a second.
                    runner = _new_tunnel_runner()
                    tracked, endpoint_owner = await _track_start_runner(
                        target_key,
                        runner,
                        udid=cand,
                        ip=req.ip,
                        port=port,
                    )
                    if not tracked:
                        if endpoint_owner is not None:
                            if owner is not None:
                                owner.clear()
                            _tunnel_logger.info(
                                "Skipping WiFi endpoint %s:%d for %s; owned by %s",
                                req.ip,
                                port,
                                _short_udid(cand),
                                _short_udid(endpoint_owner),
                            )
                            continue
                        await _clear_start_marker(target_key, cancel_event)
                        raise HTTPException(
                            status_code=503,
                            detail={"code": "backend_stopping", "message": "LocWarp 正在停止 WiFi 通道"},
                        )
                    if owner is not None:
                        owner.clear()
                        owner["runner"] = runner
                    try:
                        remaining = effective_deadline - loop.time()
                        if remaining <= 0:
                            await _untrack_start_runner(target_key, runner)
                            if owner is not None:
                                owner.clear()
                            break
                        info = await runner.start(
                            cand,
                            req.ip,
                            port,
                            timeout=min(8.0, max(0.5, remaining)),
                        )
                    except asyncio.CancelledError:
                        # FastAPI may cancel the request while the worker is
                        # still in RemotePairing/startup. The concrete
                        # runner normally cleans itself up, but keep this
                        # boundary safe for injected/legacy runners too.
                        with suppress(BaseException):
                            await asyncio.wait_for(runner.stop(), timeout=6.0)
                        await _untrack_start_runner(target_key, runner)
                        raise
                    except asyncio.TimeoutError as e:
                        with suppress(BaseException):
                            await asyncio.wait_for(runner.stop(), timeout=6.0)
                        await _untrack_start_runner(target_key, runner)
                        if owner is not None:
                            owner.clear()
                        last_error = e
                        _tunnel_logger.warning(
                            "WiFi tunnel timed out for udid=%s on port %d; "
                            "nothing is answering RemotePairing there — moving "
                            "to the next port",
                            cand, port,
                        )
                        # Port-level failure: every other udid on this same
                        # port would hit the identical wall, so stop burning
                        # 8s each on them and move on.
                        break
                    except Exception as e:
                        with suppress(BaseException):
                            await asyncio.wait_for(runner.stop(), timeout=6.0)
                        await _untrack_start_runner(target_key, runner)
                        if owner is not None:
                            owner.clear()
                        last_error = e
                        if _is_host_unreachable_error(e):
                            _tunnel_logger.info(
                                "Saved WiFi endpoint %s is unreachable; skipping full port scan",
                                req.ip,
                            )
                            port_candidates.clear()
                            rescanned = True
                            break
                        _tunnel_logger.info(
                            "WiFi tunnel candidate %s on port %d failed (%s); "
                            "trying next",
                            cand, port, type(e).__name__,
                        )
                        continue
                    if cancel_event.is_set() or _tunnel_shutting_down:
                        with suppress(Exception):
                            await runner.stop()
                        await _untrack_start_runner(target_key, runner)
                        if owner is not None:
                            owner.clear()
                        await _clear_start_marker(target_key, cancel_event)
                        raise HTTPException(
                            status_code=409,
                            detail={"code": "tunnel_start_cancelled", "message": "WiFi 通道啟動已取消"},
                        )

                    # The worker has completed pair verification and returns
                    # the device identity it actually reached.  Use that
                    # canonical identity as the only registry/watchdog key;
                    # the requested candidate may differ in case or may have
                    # been a stale cached alias.  Never let a later stop or
                    # watchdog lookup depend on the pre-handshake guess.
                    actual_udid = _runner_identity(runner, cand) or cand
                    canonical_key = _registry_key(actual_udid)
                    conflicting_runner = None
                    conflict_existing = None
                    capacity_exceeded = False
                    async with _tunnels_lock:
                        if _tunnel_shutting_down:
                            conflicting_runner = runner
                        else:
                            existing_canonical = _tunnels.get(canonical_key)
                            if (
                                existing_canonical is not None
                                and existing_canonical is not runner
                                and existing_canonical.is_running()
                            ):
                                conflicting_runner = runner
                                conflict_existing = existing_canonical
                            elif (
                                existing_canonical is None
                                and sum(1 for active in _tunnels.values() if active.is_running()) >= MAX_DEVICES
                            ):
                                # Another device may have completed its
                                # parallel handshake first. Never publish a
                                # fourth worker even though both starts saw a
                                # free slot before doing network I/O.
                                conflicting_runner = runner
                                capacity_exceeded = True
                            else:
                                # A stale candidate alias should never remain
                                # beside the canonical key.  This is normally
                                # a no-op because insertion happens here, but
                                # it also repairs registries populated by an
                                # older backend during a live upgrade.
                                for alias, value in list(_tunnels.items()):
                                    if value is runner and alias != canonical_key:
                                        _tunnels.pop(alias, None)
                                        _tunnel_watchdogs.pop(alias, None)
                                _tunnels[canonical_key] = runner
                                ensure_tunnel_watchdog(actual_udid, runner)
                                if owner is not None:
                                    owner["published_udid"] = actual_udid
                    if conflicting_runner is not None:
                        with suppress(Exception):
                            await conflicting_runner.stop()
                        await _untrack_start_runner(target_key, runner)
                        if owner is not None:
                            owner.clear()
                        if _tunnel_shutting_down:
                            await _clear_start_marker(target_key, cancel_event)
                            raise RuntimeError("WiFi tunnel start cancelled during backend shutdown")
                        if conflict_existing is not None:
                            # Another request won the same canonical identity
                            # race. Reuse it instead of reporting a false
                            # failure or overwriting its live worker.
                            existing_udid = _runner_identity(conflict_existing, actual_udid) or actual_udid
                            await _clear_start_marker(target_key, cancel_event)
                            return {
                                **(conflict_existing.info or {}),
                                "status": "already_running",
                                "udid": existing_udid,
                                "port": conflict_existing.target_port,
                                "max_devices": MAX_DEVICES,
                            }
                        if capacity_exceeded:
                            await _clear_start_marker(target_key, cancel_event)
                            raise HTTPException(
                                status_code=409,
                                detail={
                                    "code": "max_devices_reached",
                                    "message": f"此平台同時支援最多 {MAX_DEVICES} 條 WiFi 通道",
                                },
                            )
                        continue
                    await _untrack_start_runner(target_key, runner)
                    _tunnel_logger.info(
                        "WiFi tunnel started for %s on port %d: %s", actual_udid, port, info,
                    )
                    await _clear_start_marker(target_key, cancel_event)
                    return {
                        **info,
                        "status": "started",
                        "udid": actual_udid,
                        "port": port,
                        "max_devices": MAX_DEVICES,
                    }

            if rescanned:
                break

            if not req.rescan:
                _tunnel_logger.info(
                    "Discovery-supplied ports exhausted for %s; trying next endpoint without full re-scan",
                    req.ip,
                )
                rescanned = True
                break

            # Every port the caller knew about is exhausted. Before giving
            # up, scan the iPhone once for what it is actually listening on
            # right now — this is the common case after a reboot, where the
            # remembered port simply no longer exists.
            rescanned = True
            if _has_active_simulation():
                _tunnel_logger.info(
                    "Active simulation detected; skipping background port re-scan for %s",
                    req.ip,
                )
                break
            _tunnel_logger.info(
                "All known ports failed for %s; re-scanning for a live "
                "RemotePairing port", req.ip,
            )
            try:
                fresh = _filter_remotepairing_ports(
                    await _scan_ports_for_ip(req.ip, stop_after_hits=8)
                )
            except Exception as e:
                _tunnel_logger.warning("Re-scan of %s failed: %s", req.ip, e)
                fresh = []
            fresh = [p for p in fresh if p not in tried_ports]
            if not fresh:
                _tunnel_logger.warning(
                    "Re-scan of %s found no untried ports", req.ip,
                )
                break
            _tunnel_logger.info("Re-scan found new port candidates: %s", fresh[:8])
            port_candidates.extend(fresh[:8])
            scan_finished_at = loop.time()
            if scan_finished_at >= deadline:
                fresh_port_deadline = scan_finished_at + TUNNEL_FRESH_PORT_GRACE

        # All (port, udid) combinations exhausted without a successful
        # handshake.
        if isinstance(last_error, asyncio.TimeoutError):
            await _clear_start_marker(target_key, cancel_event)
            raise HTTPException(
                status_code=500,
                detail={"code": "tunnel_timeout", "message": "Tunnel 啟動逾時"},
            ) from last_error
        msg = f"無法啟動 tunnel:{last_error}" if last_error else "無法啟動 tunnel"
        await _clear_start_marker(target_key, cancel_event)
        failure_code = _wifi_start_failure_code(last_error)
        if failure_code == "pairing_invalid":
            msg = f"WiFi 配對記錄無效，請以 USB 重新配對: {last_error}"
        elif failure_code == "developer_mode_required":
            msg = f"iPhone 尚未開啟 Developer Mode: {last_error}"
        raise HTTPException(
            status_code=500,
            detail={"code": failure_code, "message": msg},
        )


@router.get("/wifi/tunnel/status")
async def wifi_tunnel_status():
    """Return all active WiFi tunnels with their RSD info.

    The response shape is forward-compatible: the canonical payload is
    `{"tunnels": [{"udid", "rsd_address", "rsd_port", ...}, ...]}`. Legacy
    fields (`running`, `rsd_address`, `rsd_port`) mirror the FIRST tunnel
    so older single-tunnel callers keep working until they migrate."""
    tunnels: list[dict] = []
    for registry_udid, runner in list(_tunnels.items()):
        if not runner.is_running():
            continue
        tunnels.append({
            "udid": _runner_identity(runner, registry_udid) or registry_udid,
            **(runner.info or {}),
        })

    legacy = {"running": len(tunnels) > 0}
    if tunnels:
        legacy.update({k: v for k, v in tunnels[0].items() if k != "udid"})
    return {"tunnels": tunnels, "max_devices": MAX_DEVICES, **legacy}


def get_wifi_controller_relay(udid: str) -> dict | None:
    """Return a private same-process relay for a live per-device worker.

    This is deliberately not an API endpoint.  The socket capability lets the
    Petal worker reuse LocWarp's existing userspace tunnel instead of racing a
    second native tunnel against it.  Public tunnel status never exposes the
    private relay path.
    """

    wanted = _registry_key(udid)
    for registry_udid, runner in list(_tunnels.items()):
        if _registry_key(_runner_identity(runner, registry_udid) or registry_udid) != wanted:
            continue
        relay = getattr(runner, "controller_relay", None)
        if not runner.is_running() or not isinstance(relay, dict):
            return None
        actual = relay.get("udid")
        if not isinstance(actual, str) or _registry_key(actual) != wanted:
            return None
        return dict(relay)
    return None


class WifiTunnelStopRequest(BaseModel):
    udid: str | None = None  # None = stop ALL tunnels (legacy stop-all path)


@router.post("/wifi/tunnel/stop")
async def wifi_tunnel_stop(req: WifiTunnelStopRequest | None = None):
    """Stop a specific WiFi tunnel by udid, or all if udid is None.

    Per-udid stop tears down only the named tunnel and its DM
    connection — other tunnels keep running. The legacy stop-all path
    (no udid) preserves prior single-tunnel behaviour for callers that
    haven't migrated yet."""
    target_udid = req.udid if req else None
    dm = _dm()

    _tunnel_logger.warning(
        "/wifi/tunnel/stop endpoint hit. target_udid=%s, active_tunnels=%d, network_conns=%d",
        target_udid,
        sum(1 for r in _tunnels.values() if r.is_running()),
        sum(1 for c in dm._connections.values() if getattr(c, "connection_type", "") == "Network"),
    )

    async with _tunnels_lock:
        if target_udid is not None:
            registry_target = _registry_key(target_udid)
            for key, event in _tunnel_start_cancellations.items():
                if key == f"udid:{registry_target}":
                    event.set()
            connection_target = target_udid if target_udid in dm._connections else next(
                (
                    stored_udid
                    for stored_udid in dm._connections
                    if _registry_key(stored_udid) == registry_target
                ),
                None,
            )
            registered = _registered_tunnel(target_udid)
            if registered is None and connection_target is None:
                return {"status": "not_running", "udid": target_udid}
            udids_to_stop = [registry_target]
        else:
            for event in _tunnel_start_cancellations.values():
                event.set()
            # Stop everything: union of registered tunnels and any orphan
            # WiFi connections (defensive — shouldn't normally happen).
            udids_to_stop = list({
                *_tunnels.keys(),
                *(udid for udid, c in dm._connections.items()
                  if getattr(c, "connection_type", "") == "Network"),
            })

        if not udids_to_stop:
            return {"status": "not_running"}

        # Snapshot for the USB fallback step below: only re-attach via USB
        # the udids that just had a WiFi conn here, AND skip pending: keys
        # which were only ever placeholders.
        was_network_udids = [u for u in udids_to_stop if not u.startswith("pending:")]

    # Do not hold _tunnels_lock while stopping DVT/worker processes. The
    # detached _tear_down_tunnel path reacquires it only for a short registry
    # mutation, so unrelated devices can continue starting/recovering.
    for udid in udids_to_stop:
        await _cleanup_wifi_connection_for(udid, caller="wifi_tunnel_stop_endpoint")
        await _tear_down_tunnel(udid, caller="wifi_tunnel_stop_endpoint")

    # USB fallback: only re-attach udids that were just in WiFi AND show
    # up as USB right now (covers users plugging in a cable mid-stop).
    try:
        from main import app_state
        devices = await dm.discover_devices()
        for udid in was_network_udids:
            usb_dev = next(
                (
                    d for d in devices
                    if _registry_key(d.udid) == _registry_key(udid)
                    and d.connection_type == "USB"
                ),
                None,
            )
            if usb_dev is None:
                _tunnel_logger.info(
                    "USB fallback: skipping %s (not visible as USB after tunnel stop)",
                    udid,
                )
                continue
            try:
                await dm.connect(usb_dev.udid)
            except Exception:
                _tunnel_logger.exception("USB fallback: connect failed for %s", usb_dev.udid)
                continue
            try:
                app_state.simulation_engines.pop(usb_dev.udid, None)
                await app_state.create_engine_for_device(usb_dev.udid)
                _tunnel_logger.info("Switched back to USB connection: %s", usb_dev.udid)
            except Exception:
                _tunnel_logger.exception(
                    "USB fallback: engine creation failed for %s; rolling back",
                    usb_dev.udid,
                )
                try:
                    await dm.disconnect(usb_dev.udid)
                except Exception:
                    pass
                app_state.simulation_engines.pop(usb_dev.udid, None)
                if app_state._primary_udid == usb_dev.udid:
                    remaining = next(iter(app_state.simulation_engines.keys()), None)
                    app_state._primary_udid = remaining
                try:
                    from api.websocket import broadcast
                    await broadcast("device_error", {
                        "udid": usb_dev.udid,
                        "stage": "usb_fallback",
                        "error": "USB fallback engine creation failed",
                    })
                except Exception:
                    pass
    except Exception:
        _tunnel_logger.exception("USB fallback after tunnel stop failed")

    return {"status": "stopped", "udids": udids_to_stop}


@router.post("/wifi/tunnel/start-and-connect")
async def wifi_tunnel_start_and_connect(req: WifiTunnelStartRequest):
    """Start and adopt one tunnel as one per-target transaction."""
    target_key, target_lock = await _target_lock_for(req)
    async with target_lock:
        try:
            return await _wifi_tunnel_start_and_connect_impl(req, target_key)
        finally:
            # Keep marker cleanup paired with the transaction lock. This also
            # covers cancellation during DeviceManager adoption/engine setup.
            await _drop_start_marker(target_key)


async def _restore_usb_after_wifi_handoff(
    udid: str,
    *,
    app_state: object,
    dm: object,
) -> bool:
    """Restore the exact phone over USB after a failed Wi-Fi handoff.

    ``DeviceManager.connect_wifi_tunnel`` closes the old USB connection only
    after the new RSD/worker has proved the target identity.  Engine creation
    or the final registry step can still fail afterwards, so the caller keeps
    a rollback path that reconnects USB only when usbmuxd currently reports
    this same UDID as USB.  It never guesses from an unrelated device or
    silently converts a remaining Network row into a false USB success.
    """

    try:
        devices = await dm.discover_devices()
        usb = next(
            (
                device
                for device in devices
                if _registry_key(getattr(device, "udid", None)) == _registry_key(udid)
                and str(getattr(device, "connection_type", "USB")) == "USB"
            ),
            None,
        )
        if usb is None:
            return False
        await dm.connect(getattr(usb, "udid", udid))
        app_state.simulation_engines.pop(getattr(usb, "udid", udid), None)
        await app_state.create_engine_for_device(getattr(usb, "udid", udid))
        try:
            from api.websocket import broadcast

            await broadcast(
                "device_connected",
                {
                    "udid": getattr(usb, "udid", udid),
                    "name": getattr(usb, "name", "iPhone"),
                    "ios_version": getattr(usb, "ios_version", "0.0"),
                    "connection_type": "USB",
                },
            )
        except Exception:
            _tunnel_logger.debug("USB rollback broadcast failed for %s", udid, exc_info=True)
        _tunnel_logger.info("Restored USB connection after failed WiFi handoff for %s", udid)
        return True
    except Exception:
        _tunnel_logger.warning("USB rollback failed after WiFi handoff for %s", udid, exc_info=True)
        return False


async def _wifi_tunnel_start_and_connect_impl(
    req: WifiTunnelStartRequest,
    target_key: str,
):
    """Start a WiFi tunnel and immediately connect the device through it.

    Re-keys the runner from any temporary IP-based key to the real udid
    after dm.connect_wifi_tunnel reveals the device identity. This is the
    primary entrypoint the frontend uses; /start and /wifi/tunnel exist as
    separate primitives but are not chained from the UI today."""
    from main import app_state

    owner: dict = {}
    tunnel_result: dict = {}
    temp_key: str | None = None
    started_here = False
    connected_udid: str | None = None
    previous_usb_key: str | None = None
    previous_usb_connection: object | None = None
    usb_handoff_started = False
    try:
        try:
            dm = _dm()
        except (AttributeError, ImportError):
            # A cancellation can arrive in the tiny window before the
            # patched/start helper needs DeviceManager (and hardware-free
            # lifecycle tests intentionally use a minimal app_state).
            dm = None
        # USB is the authoritative physical transport. Refuse a background
        # Wi-Fi start before spawning a worker when this exact UDID is already
        # connected over USB; the adoption layer repeats this check for the
        # narrow race where USB appears after the start request begins.
        if dm is not None and req.udid:
            usb_connected = any(
                _registry_key(stored_udid) == _registry_key(req.udid)
                and str(getattr(connection, "connection_type", "")).casefold() == "usb"
                for stored_udid, connection in dm._connections.items()
            )
            if usb_connected:
                # Keep the scanner's established busy contract when a
                # Mushroom lease owns this same phone; USB precedence is the
                # fallback reason only when no automation lease is active.
                automation_registry.assert_available(req.udid)
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "usb_preferred",
                        "message": "這支手機目前已使用 USB；背景 Wi-Fi 不會接管 USB。",
                    },
                )
        # Preserve the pre-handoff USB identity/slot.  DeviceManager only
        # replaces it after the new tunnel's UDID handshake succeeds; this
        # snapshot lets the outer failure path restore the usable transport
        # if post-adoption engine setup fails.
        if dm is not None and req.udid:
            previous_usb_key = next(
                (
                    stored_udid
                    for stored_udid in dm._connections
                    if (
                        _registry_key(stored_udid) == _registry_key(req.udid)
                        and str(
                            getattr(dm._connections.get(stored_udid), "connection_type", "")
                        ).casefold()
                        == "usb"
                    )
                ),
                None,
            )
            if previous_usb_key is not None:
                previous_usb_connection = dm._connections.get(previous_usb_key)

        # A stale Network row can survive after a userspace tunnel/worker
        # died.  Check live channel evidence before _start_impl sees an
        # ``already_running`` runner and tears down a healthy replacement.
        # Only the exact requested UDID is eligible for this reuse check.
        if dm is not None and req.udid:
            existing_key = next(
                (
                    stored_udid
                    for stored_udid in dm._connections
                    if _registry_key(stored_udid) == _registry_key(req.udid)
                ),
                None,
            )
            existing = dm._connections.get(existing_key) if existing_key is not None else None
            if (
                existing is not None
                and str(getattr(existing, "connection_type", "")).casefold() == "network"
                and not await _network_connection_is_healthy(req.udid, existing)
            ):
                _tunnel_logger.warning(
                    "Discarding stale Network row before WiFi start-and-connect for %s",
                    req.udid,
                )
                await _cleanup_wifi_connection_for(req.udid, caller="start_and_connect_stale_network")
                await _tear_down_tunnel(req.udid, caller="start_and_connect_stale_network")

        tunnel_result = await _wifi_tunnel_start_impl(req, target_key, owner)
        if tunnel_result.get("status") not in ("started", "already_running"):
            raise HTTPException(status_code=500, detail="Tunnel failed to start")

        rsd_address = tunnel_result.get("rsd_address")
        rsd_port = tunnel_result.get("rsd_port")
        temp_key = tunnel_result.get("udid")
        if dm is None:
            dm = _dm()
        started_here = tunnel_result.get("status") == "started"
        if not rsd_address or not rsd_port:
            raise HTTPException(status_code=500, detail="Tunnel started but no RSD info available")

        existing_connection_key = next(
            (
                stored_udid
                for stored_udid in dm._connections
                if _registry_key(stored_udid) == _registry_key(temp_key)
            ),
            None,
        )
        if (
            existing_connection_key is not None
            and str(
                getattr(dm._connections[existing_connection_key], "connection_type", "")
            ).casefold()
            == "network"
        ):
            existing_conn = dm._connections[existing_connection_key]
            existing_healthy = await _network_connection_is_healthy(
                temp_key or req.udid,
                existing_conn,
            )
            if existing_healthy:
                # The target lock spans start + adoption. A second request can
                # therefore observe either ``already_running`` or the first
                # request's freshly-started result; reuse the single
                # canonical DeviceManager connection only after a live
                # channel check. If this request created a duplicate worker,
                # stop that worker rather than the existing healthy channel.
                if tunnel_result.get("status") == "started":
                    new_runner = _registered_tunnel(temp_key) if temp_key else None
                    if (
                        new_runner is not None
                        and new_runner is not getattr(existing_conn, "worker", None)
                    ):
                        await _tear_down_tunnel(
                            temp_key,
                            caller="start_and_connect_reuse_existing",
                        )
                result = {
                    "status": "connected",
                    "udid": existing_connection_key,
                    "name": getattr(existing_conn, "name", None) or tunnel_result.get("name") or "iPhone",
                    "ios_version": getattr(existing_conn, "ios_version", None) or tunnel_result.get("ios_version") or "0.0",
                    "connection_type": "Network",
                    "port": tunnel_result.get("port", req.port),
                    "rsd_address": rsd_address,
                    "rsd_port": rsd_port,
                    "max_devices": MAX_DEVICES,
                }
                owner.clear()
                return result

            # A dead DeviceManager Network row must not win merely because
            # the start helper returned ``already_running``.  Remove only the
            # stale old channel; when this transaction created a replacement,
            # retain its runner so DeviceManager can adopt it below.
            _tunnel_logger.warning(
                "Discarding unhealthy Network row after WiFi start for %s",
                existing_connection_key,
            )
            await _cleanup_wifi_connection_for(
                existing_connection_key,
                caller="start_and_connect_unhealthy_network",
            )
            stale_connection_key = existing_connection_key
            # The registry row no longer represents an adoptable connection;
            # subsequent capacity/adoption checks must treat the replacement
            # worker as a fresh channel for this target.
            existing_connection_key = None
            replacement_runner = _registered_tunnel(temp_key) if temp_key else None
            old_runner = _registered_tunnel(stale_connection_key)
            if old_runner is not None and (
                tunnel_result.get("status") == "already_running"
                or old_runner is not replacement_runner
            ):
                await _tear_down_tunnel(
                    stale_connection_key,
                    caller="start_and_connect_unhealthy_network",
                )
            if tunnel_result.get("status") == "already_running":
                # No replacement was created when the stale runner occupied
                # the canonical slot. Start once more after retiring it.
                tunnel_result = await _wifi_tunnel_start_impl(req, target_key, owner)
                if tunnel_result.get("status") not in ("started", "already_running"):
                    raise HTTPException(status_code=500, detail="Tunnel failed to restart")
                rsd_address = tunnel_result.get("rsd_address")
                rsd_port = tunnel_result.get("rsd_port")
                temp_key = tunnel_result.get("udid")
                started_here = tunnel_result.get("status") == "started"
                if not rsd_address or not rsd_port:
                    raise HTTPException(status_code=500, detail="Tunnel restarted but no RSD info available")

        if len(dm._connections) >= MAX_DEVICES and existing_connection_key is None:
            raise HTTPException(
                status_code=409,
                detail={"code": "max_devices_reached", "message": f"已連接最多 {MAX_DEVICES} 台裝置"},
            )

        runner = _registered_tunnel(temp_key) if temp_key else None
        existing_rsd = getattr(runner, "rsd", None)
        info = await dm.connect_wifi_tunnel(
            rsd_address,
            rsd_port,
            existing_rsd=existing_rsd,
            worker=_worker_for_runner(runner),
        )
        connected_udid = info.udid
        usb_handoff_started = (
            previous_usb_connection is not None
            and getattr(previous_usb_connection, "connection_type", "") == "USB"
            and dm._connection_for(info.udid) is not previous_usb_connection
        )
        if runner is None or not runner.is_running() or _registered_tunnel(temp_key) is not runner:
            raise RuntimeError("WiFi tunnel was stopped while the device connection was being prepared")
        # v0.2.60: Drop the stale engine from the prior USB conn so
        # create_engine_for_device rebuilds a fresh one bound to the new
        # WiFi RSD. v0.2.57 made create_engine_for_device idempotent (to
        # survive the watchdog loop wiping current_position), but that
        # means on a USB→WiFi conn switch it would keep the old engine —
        # whose location_service._lockdown still points at the now-closed
        # USB RSD. First teleport over WiFi would then throw
        # ConnectionTerminatedError, reconnect would fail because the
        # cached lockdown is dead, and the user would see the device get
        # kicked as device_lost within 8 seconds of the WiFi switch.
        app_state.simulation_engines.pop(info.udid, None)
        await app_state.create_engine_for_device(info.udid)

        # Re-key the runner from temp_key (often "pending:ip:port") to
        # the real udid so per-udid stop / status / watchdog keep working.
        if temp_key and _registry_key(temp_key) != _registry_key(info.udid):
            prior = None
            old_wd = None
            prior_wd = None
            async with _tunnels_lock:
                old_key = _registry_key(temp_key)
                canonical_key = _registry_key(info.udid)
                runner = _tunnels.pop(old_key, None) or _registered_tunnel(temp_key)
                old_wd = _tunnel_watchdogs.pop(old_key, None)
                if runner is not None and runner.is_running():
                    # Replace any pre-existing entry under the real udid
                    # (defensive — shouldn't happen in normal flow).
                    prior = _tunnels.pop(canonical_key, None)
                    prior_wd = _tunnel_watchdogs.pop(canonical_key, None)
                    _tunnels[canonical_key] = runner
                    ensure_tunnel_watchdog(info.udid, runner)

            # Registry re-keying stays atomic, but task/process shutdown must
            # happen outside the global lock so the second phone remains
            # responsive while a stale alias is being retired.
            for watchdog in (old_wd, prior_wd):
                if watchdog is not None and not watchdog.done():
                    watchdog.cancel()
            if prior is not None and prior is not runner:
                with suppress(Exception):
                    await asyncio.wait_for(prior.stop(), timeout=6.0)

        # The explicit WiFi start path used to update only the HTTP caller.
        # Any simulation runtime that had previously received
        # device_disconnected therefore stayed red even though the new DVT
        # engine was ready. Broadcast the same canonical event used by USB
        # auto-connect so every frontend state store returns to idle/healthy.
        try:
            from api.websocket import broadcast

            await broadcast("device_connected", {
                "udid": info.udid,
                "name": info.name,
                "ios_version": info.ios_version,
                "connection_type": "Network",
            })
        except Exception:
            _tunnel_logger.exception(
                "Failed to broadcast WiFi device_connected for %s",
                info.udid,
            )

        # A device that rejoins through the explicit WiFi button must receive
        # the same group behaviour as one recovered by the tunnel/USB
        # watchdogs.  Previously this path rebuilt a healthy engine but left
        # it idle, so the UI could show 2/2 connected while only the surviving
        # phone continued the route.  Keep the existing primary in charge and
        # attach this freshly-created engine as its position follower.
        try:
            from main import _auto_sync_new_device_to_primary

            await _auto_sync_new_device_to_primary(info.udid)
        except Exception:
            # Connection success must remain usable even when the current
            # primary has no position yet or a transient location push fails.
            _tunnel_logger.exception(
                "Auto-sync after explicit WiFi connect failed for %s",
                info.udid,
            )

        result = {
            "status": "connected",
            "udid": info.udid,
            "name": info.name,
            "ios_version": info.ios_version,
            "connection_type": "Network",
            # The port that actually worked, which is not always the one
            # asked for: the start loop falls back to a live re-scan when
            # the caller's remembered port has gone stale. Callers persist
            # this so the next launch starts from a good guess.
            "port": tunnel_result.get("port", req.port),
            "rsd_address": rsd_address,
            "rsd_port": rsd_port,
            "max_devices": MAX_DEVICES,
        }
        owner.clear()
        return result
    except BaseException as e:
        # On failure, tear down the runner we just started so we don't
        # leave a zombie tunnel + leaked watchdog. Never tear down an
        # idempotently reused worker that belonged to a prior request.
        if connected_udid:
            try:
                await _cleanup_wifi_connection_for(
                    connected_udid,
                    caller="start_and_connect_failed",
                )
            except Exception:
                pass
        if owner:
            await _cleanup_owned_start_runner(target_key, owner)
        elif temp_key and started_here:
            try:
                await _tear_down_tunnel(temp_key, caller="start_and_connect_failed")
            except Exception:
                pass
        if usb_handoff_started and connected_udid:
            # The Network channel has already been discarded above. Restore
            # USB only after that cleanup, and only if the exact device is
            # still visible over USB.  A failed rollback is reported through
            # logs/health; it must not mask the original API error.
            await _restore_usb_after_wifi_handoff(
                connected_udid,
                app_state=app_state,
                dm=dm,
            )
        if isinstance(e, (HTTPException, asyncio.CancelledError)):
            raise
        if isinstance(e, AutomationBusyError):
            code = str(e) or "device_automation_busy"
            message = (
                "這支手機目前已使用 USB；背景 Wi-Fi 不會接管 USB。"
                if code == "usb_preferred"
                else "裝置正在執行找菇；本次不切換 USB / Wi-Fi 控制通道"
            )
            raise HTTPException(
                status_code=409,
                detail={
                    "code": code,
                    "message": message,
                },
            ) from e
        if not isinstance(e, Exception):
            raise
        raise HTTPException(status_code=500, detail=f"Tunnel started but connection failed: {e}")


class WifiKeepaliveRequest(BaseModel):
    enabled: bool


@router.get("/wifi/tunnel/keepalive")
async def wifi_tunnel_keepalive_get():
    """Return whether the idle-tunnel keep-alive loop is enabled."""
    from main import app_state
    return {"enabled": bool(app_state._wifi_keepalive_enabled)}


@router.post("/wifi/tunnel/keepalive")
async def wifi_tunnel_keepalive_set(req: WifiKeepaliveRequest):
    """Enable / disable the keep-alive that re-pushes the current location
    to idle WiFi tunnels so iOS doesn't drop them when the screen is off."""
    from main import app_state
    app_state._wifi_keepalive_enabled = bool(req.enabled)
    try:
        app_state.save_settings()
    except Exception:
        pass  # best-effort persist; never fail the toggle
    return {"enabled": app_state._wifi_keepalive_enabled}


# ── Generic UDID routes (MUST be defined after all specific /wifi/* routes
#    so that /wifi/* paths do not accidentally match {udid}). ─────────────

@router.post("/{udid}/amfi/reveal-developer-mode")
async def amfi_reveal_developer_mode(udid: str):
    """Make iOS's "Developer Mode" option appear in Settings → Privacy &
    Security. Same end state as side-loading a developer-signed IPA via
    Sideloadly / Xcode, but done directly through AMFI so the user doesn't
    need a third-party side-loader. iOS 16+ only.

    This is action 0 (REVEAL) of the com.apple.amfi.lockdown service. It
    just creates the AMFIShowOverridePath marker file on the device —
    no reboot, no passcode prompt, completely safe. The user still has
    to open Settings and toggle Developer Mode on themselves (which iOS
    will then require passcode removal + reboot for, per Apple's rules).
    """
    dm = _dm()
    conn = dm._connection_for(udid)
    if conn is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "device_not_connected", "message": "裝置未連線,請先連線再試"},
        )

    if conn.connection_type != "USB":
        raise HTTPException(
            status_code=400,
            detail={
                "code": "amfi_needs_usb",
                "message": "顯示開發者模式選項需要實體 USB 直連，請插上這支 iPhone 並解鎖後再試。",
            },
        )

    # iOS 15 and below have no Developer Mode concept.
    try:
        major = int((conn.ios_version or "0.0").split(".")[0])
    except Exception:
        major = 0
    if major < 16:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "ios_too_old",
                "message": f"iOS {conn.ios_version} 沒有開發者模式,不需要此操作",
            },
        )

    try:
        from pymobiledevice3.services.amfi import AmfiService
    except ImportError as exc:
        raise HTTPException(
            status_code=500,
            detail={"code": "amfi_not_available", "message": f"AMFI 服務載入失敗: {exc}"},
        )

    # com.apple.amfi.lockdown exists only on the classic USB lockdown.  An
    # iOS 17+ LocWarp connection normally replaces conn.lockdown with RSD and
    # the userspace tunnel intentionally closes its discovery lockdown.  Do
    # not reuse either object here: create a short-lived USB lockdown for this
    # exact phone so multi-device mode cannot target the RSD/Wi-Fi transport or
    # a stale lockdown left behind by an unplug/replug cycle.
    amfi_lockdown = None
    try:
        from pymobiledevice3.lockdown import create_using_usbmux

        amfi_lockdown = await create_using_usbmux(
            serial=conn.udid,
            connection_type="USB",
            autopair=True,
            pair_timeout=10,
        )
        status_before = await amfi_lockdown.get_developer_mode_status()
        if not status_before:
            await AmfiService(amfi_lockdown).reveal_developer_mode_option_in_ui()
        status_after = await amfi_lockdown.get_developer_mode_status()
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "amfi_reveal_failed",
                "message": f"AMFI reveal 失敗: {exc.__class__.__name__}: {exc}",
            },
        ) from exc
    finally:
        if amfi_lockdown is not None:
            with suppress(Exception):
                await amfi_lockdown.close()

    return {
        "status": "already_enabled" if status_before else "revealed",
        "udid": conn.udid,
        "developer_mode_enabled": bool(status_after),
        "next_step": None if status_after else "enable_on_device",
    }


@router.post("/{udid}/connect")
async def connect_device(udid: str):
    from main import app_state
    from core.device_manager import DDIMountError, UnsupportedIosVersionError
    dm = _dm()
    # Group-mode device cap. Allow re-connect of an already-connected udid.
    if udid not in dm._connections and len(dm._connections) >= MAX_DEVICES:
        raise HTTPException(
            status_code=409,
            detail={"code": "max_devices_reached", "message": f"已連接最多 {MAX_DEVICES} 台裝置"},
        )
    try:
        # This endpoint is the explicit physical-USB action.  Make that
        # intent durable before opening USB so a previously pinned Wi-Fi
        # session cannot keep retrying or reclaim the device immediately
        # after the cable connection succeeds.
        try:
            await get_wifi_session_manager().set_preferences(
                udid,
                preferred_transport="usb",
            )
        except WifiSessionError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": exc.code,
                    "message": str(exc),
                    "udid": udid,
                },
            ) from exc
        await dm.connect(udid)
        await app_state.create_engine_for_device(udid)
        # Refresh the manager's physical inventory immediately.  Without
        # this, the UI can briefly retain the old Wi-Fi session snapshot and
        # re-arm a stale reconnect before the next watchdog poll arrives.
        with suppress(Exception):
            get_wifi_session_manager().observe_devices(await dm.discover_devices())
        try:
            from api.websocket import broadcast
            devs = await dm.discover_devices()
            info = next((d for d in devs if d.udid == udid), None)
            await broadcast("device_connected", {
                "udid": udid,
                "name": info.name if info else "",
                "ios_version": info.ios_version if info else "",
                "connection_type": info.connection_type if info else "USB",
            })
            health = app_state.connection_health.set_state(
                udid,
                "connected",
                connection_type=info.connection_type if info else "USB",
            )
            await broadcast("connection_health", health)
        except Exception:
            pass
        return {"status": "connected", "udid": udid}
    except UnsupportedIosVersionError as e:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "ios_unsupported",
                "message": (
                    f"偵測到 iOS {e.version},LocWarp 自 v0.1.49 起僅支援 "
                    f"iOS {UnsupportedIosVersionError.MIN_VERSION} 以上。"
                    f"請將裝置升級至 iOS {UnsupportedIosVersionError.MIN_VERSION} 或更新版本後再連線。"
                ),
                "ios_version": e.version,
                "min_version": UnsupportedIosVersionError.MIN_VERSION,
            },
        )
    except DDIMountError as e:
        raise HTTPException(
            status_code=409,
            detail={
                "code": e.code,
                "message": str(e),
                "udid": udid,
            },
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{udid}/connect")
async def disconnect_device(udid: str):
    from main import app_state
    dm = _dm()

    # WiFi devices: a bare dm.disconnect() closes the RSD but leaves the
    # tunnel runner + its watchdog armed. The watchdog then sees the socket
    # die, assumes a blip, and RESTARTS the tunnel — so the device the user
    # just disconnected pops back as "connected", and the restart churn
    # (engine rebuild + group auto-sync) can knock a sibling device into
    # device_lost. So for Network devices we must cancel the watchdog and
    # stop the runner, exactly like the Stop-Tunnel button (issue: right-
    # click disconnect on one device dropped all of them).
    connection_key = next(
        (
            stored_udid
            for stored_udid in dm._connections
            if _registry_key(stored_udid) == _registry_key(udid)
        ),
        None,
    )
    conn = dm._connections.get(connection_key) if connection_key is not None else None
    is_network = conn is not None and getattr(conn, "connection_type", "") == "Network"
    has_tunnel = _registered_tunnel(udid) is not None
    if is_network or has_tunnel:
        cleaned = await _cleanup_wifi_connection_for(udid, caller="user_disconnect")
        await _tear_down_tunnel(udid, caller="user_disconnect")
        if not cleaned:
            # No Network conn was found to broadcast for (e.g. a pending
            # tunnel with no DM connection yet) — emit it ourselves so the
            # frontend chip + WiFi list still flip to disconnected.
            try:
                from api.websocket import broadcast
                await broadcast("device_disconnected", {"udid": udid, "udids": [udid], "reason": "user"})
            except Exception:
                pass
        return {"status": "disconnected", "udid": udid}

    # USB device: plain teardown.
    await dm.disconnect(udid)
    # Drop the per-udid engine (if any) so _engine() won't route to a dead service.
    app_state.simulation_engines.pop(udid, None)
    if app_state._primary_udid == udid:
        app_state._primary_udid = next(iter(app_state.simulation_engines), None)
    try:
        from api.websocket import broadcast
        await broadcast("device_disconnected", {"udid": udid, "udids": [udid], "reason": "user"})
    except Exception:
        pass
    return {"status": "disconnected", "udid": udid}


@router.get("/{udid}/info", response_model=DeviceInfo | None)
async def device_info(udid: str):
    dm = _dm()
    devices = await dm.discover_devices()
    for d in devices:
        if d.udid == udid:
            return d
    raise HTTPException(status_code=404, detail="Device not found")
