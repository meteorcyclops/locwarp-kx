import asyncio
import json
import logging
import os
import sys
import time
from contextlib import asynccontextmanager, suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path

# The parent reads every worker's JSON lines and the backend log pipe as
# UTF-8.  Windows defaults a piped stdio to the ANSI code page (cp1252 on an
# English runner), which cannot encode the Chinese flower names, so pin UTF-8
# before any output.  macOS already uses UTF-8; this is a no-op there.
for _stream in (sys.stdout, sys.stderr):
    with suppress(AttributeError, ValueError):
        _stream.reconfigure(encoding="utf-8", errors="backslashreplace")

# Windows' Apple device process ignores usbmux Connect requests named
# "pymobiledevice3"; rename them before any mode (backend or worker) opens USB.
from core.usbmux_client_name import apply_usbmux_client_name

apply_usbmux_client_name()

# WiFi tunnels (macOS and Windows) run in one child process per iPhone.  The child uses the
# same source entrypoint in development and the same frozen executable in a
# packaged build, but must dispatch before importing/starting the FastAPI app
# so it never starts a second backend listener or watchdog.
if "--wifi-worker" in sys.argv:
    from core.wifi_worker import worker_main

    raise SystemExit(worker_main(sys.argv[1:]))

if "--petal-watch-worker" in sys.argv:
    if not getattr(sys, "frozen", False):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    from petal_watch_worker import worker_main

    raise SystemExit(worker_main(sys.argv[1:]))

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from config import API_HOST, API_PORT, SETTINGS_FILE, DEFAULT_LOCATION
from security import DesktopApiSecurityMiddleware
from core.device_manager import DeviceManager
from core.group_sync import GroupSyncCoordinator
from services.cooldown import CooldownTimer
from services.bookmarks import BookmarkManager
from services.route_store import RouteManager
from services.coord_format import CoordinateFormatter
from services.reconnect import ReconnectManager
from services.connection_health import ConnectionHealthTracker

# Configure logging — console + rotating file in ~/.locwarp/logs/
_log_fmt = "%(asctime)s [%(name)s] %(levelname)s: %(message)s"
_log_dir = Path(
    os.environ.get("LOCWARP_LOG_DIR", str(Path.home() / ".locwarp" / "logs"))
).expanduser()
_legacy_log_moved: Path | None = None
try:
    _log_dir.mkdir(parents=True, exist_ok=True)
    _active_log = _log_dir / "backend.log"
    # Releases before the non-root migration created backend.log as root.
    # The user owns the containing directory, so preserve the old file under a
    # timestamped name and create a fresh writable log without another admin
    # prompt.  Never delete the diagnostic history.
    if _active_log.exists() and not os.access(_active_log, os.W_OK):
        _legacy_log_moved = _log_dir / (
            f"backend.root-owned-{time.strftime('%Y%m%d-%H%M%S')}.log"
        )
        _active_log.rename(_legacy_log_moved)
    _file_handler = RotatingFileHandler(
        _active_log,
        maxBytes=2 * 1024 * 1024,  # 2 MB
        backupCount=3,
        encoding="utf-8",
    )
    _file_handler.setFormatter(logging.Formatter(_log_fmt))
    _file_handler.setLevel(logging.INFO)
    _handlers = [logging.StreamHandler(), _file_handler]
except Exception:
    _handlers = [logging.StreamHandler()]
logging.basicConfig(level=logging.INFO, format=_log_fmt, handlers=_handlers, force=True)
# Request URLs can contain third-party API keys. Keep transport failures,
# but do not persist HTTPX's routine full-URL request lines in diagnostics.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("locwarp")
if _legacy_log_moved is not None:
    logger.warning("Preserved legacy root-owned log as %s", _legacy_log_moved)


class AppState:
    """Central application state — shared across API endpoints."""

    def __init__(self):
        self.device_manager = DeviceManager()
        # Per-udid simulation engines (group mode, max 3). The legacy
        # `simulation_engine` attribute still returns the most-recently-
        # created engine for single-device call sites that have not yet
        # been refactored.
        self.simulation_engines: dict = {}
        self._engine_locks: dict[str, asyncio.Lock] = {}
        self._primary_udid: str | None = None
        # Resilient group mode is the production default for kx.24: a
        # missing peer no longer pauses healthy members. Core/library callers
        # retain strict mode by default unless they opt into ``mode``.
        self._group_mode: str = "continue"
        self.cooldown_timer = CooldownTimer()
        self.bookmark_manager = BookmarkManager()
        self.route_manager = RouteManager()
        self.coord_formatter = CoordinateFormatter()
        self.reconnect_manager = None
        self.connection_health = ConnectionHealthTracker()
        # Cross-device strict synchronization policy.  The coordinator is
        # intentionally separate from DeviceManager: transport recovery is
        # per-UDID, while a live group must pause/resume as one unit.
        self.group_sync = GroupSyncCoordinator(self, mode=self._group_mode)
        self._last_position = None
        # User-chosen initial map center (persisted between launches). When
        # None, the frontend falls back to a hardcoded default.
        self._initial_map_position: dict | None = None
        # Which bookmark category ids the user has expanded in the panel.
        # None = never set (first-time install); frontend applies the
        # "auto-collapse when total bookmarks > 30" rule. Empty list means
        # explicitly all-collapsed.
        self._bookmark_expanded_categories: list[str] | None = None
        # Geocode provider preference. Mirrors what the desktop UI saves to
        # its own localStorage, so /api/phone/geocode (which runs against
        # the backend, not the renderer) can honour the same choice.
        self._geocode_provider: str = "arcgis"
        self._google_geocode_key: str = ""
        self._arcgis_geocode_key: str = ""
        # WiFi tunnel keep-alive: re-push the current simulated location to
        # idle Network tunnels so iOS doesn't drop the RSD socket when the
        # phone screen turns off. Default ON; user can toggle in the panel.
        self._wifi_keepalive_enabled: bool = True
        self._load_settings()

    def _load_settings(self):
        from services.json_safe import safe_load_json
        data = safe_load_json(SETTINGS_FILE)
        if not isinstance(data, dict):
            return
        try:
            pos = data.get("last_position")
            if pos:
                self._last_position = pos
            fmt = data.get("coord_format")
            if fmt:
                from models.schemas import CoordinateFormat
                self.coord_formatter.format = CoordinateFormat(fmt)
            imp = data.get("initial_map_position")
            if isinstance(imp, dict) and "lat" in imp and "lng" in imp:
                self._initial_map_position = {"lat": float(imp["lat"]), "lng": float(imp["lng"])}
            bmExp = data.get("bookmark_expanded_categories")
            if isinstance(bmExp, list):
                self._bookmark_expanded_categories = [str(x) for x in bmExp]
            gp = data.get("geocode_provider")
            if isinstance(gp, str) and gp in ("arcgis", "nominatim", "photon", "google"):
                self._geocode_provider = gp
            gk = data.get("google_geocode_key")
            if isinstance(gk, str):
                self._google_geocode_key = gk
            ak = data.get("arcgis_geocode_key")
            if isinstance(ak, str):
                self._arcgis_geocode_key = ak
            ka = data.get("wifi_keepalive_enabled")
            if isinstance(ka, bool):
                self._wifi_keepalive_enabled = ka
            group_mode = data.get("group_policy", data.get("group_mode"))
            if isinstance(group_mode, str) and group_mode.casefold() in {"continue", "strict"}:
                self._group_mode = group_mode.casefold()
                # The coordinator is constructed before settings are loaded
                # so it can be referenced by callbacks during startup.
                self.group_sync.set_policy(self._group_mode, persist=False)
        except (ValueError, KeyError):
            logger.warning("Settings payload field malformed; keeping defaults", exc_info=True)

    def save_settings(self):
        from services.json_safe import safe_write_json
        data = {
            "last_position": self._last_position,
            "coord_format": self.coord_formatter.format.value,
            "initial_map_position": self._initial_map_position,
            "bookmark_expanded_categories": self._bookmark_expanded_categories,
            "geocode_provider": self._geocode_provider,
            "google_geocode_key": self._google_geocode_key,
            "arcgis_geocode_key": self._arcgis_geocode_key,
            "wifi_keepalive_enabled": self._wifi_keepalive_enabled,
            "group_policy": getattr(self.group_sync, "mode", self._group_mode),
        }
        safe_write_json(SETTINGS_FILE, data)

    def get_initial_position(self) -> dict:
        if self._last_position:
            return self._last_position
        # Could try IP geolocation here; fallback to default
        return DEFAULT_LOCATION

    def update_last_position(self, lat: float, lng: float):
        self._last_position = {"lat": lat, "lng": lng}

    @property
    def simulation_engine(self):
        """Legacy accessor: the most-recently-created engine.
        Prefer get_engine(udid) in new code."""
        if self._primary_udid and self._primary_udid in self.simulation_engines:
            return self.simulation_engines[self._primary_udid]
        return None

    @simulation_engine.setter
    def simulation_engine(self, value):
        """Legacy setter. Only `= None` (clear all) is meaningful."""
        if value is None:
            self.simulation_engines.clear()
            self._primary_udid = None
        else:
            # Best-effort: stash under a synthetic key if udid unknown
            self.simulation_engines["__legacy__"] = value
            self._primary_udid = "__legacy__"

    def get_engine(self, udid: str | None):
        """Return the engine for *udid*, or the primary engine if udid is None."""
        if udid is None:
            return self.simulation_engine
        return self.simulation_engines.get(udid)

    async def create_engine_for_device(self, udid: str):
        """Serialize engine creation per device."""
        key = udid.lower()
        engine_lock = self._engine_locks.setdefault(key, asyncio.Lock())
        async with engine_lock:
            if udid in self.simulation_engines:
                return
            await self._create_engine_once(udid)
            # A rebuilt engine is marked as rejoined here, but reconciliation
            # is deferred until the reconnect path has supplied its fresh
            # tunnel (or its resume state).  This avoids racing the existing
            # WiFi watchdog's resume_from_snapshot task.
            try:
                await self.group_sync.engine_created(udid)
            except Exception:
                logger.debug("group sync: engine-created hook failed", exc_info=True)

    async def _create_engine_once(self, udid: str):
        """Create a SimulationEngine for the connected device.

        Idempotent: if an engine already exists for this udid, we
        reuse it instead of overwriting. The watchdog sometimes calls
        this every second (e.g. when list_devices()'s udid string
        doesn't byte-match our _connections key due to case / separator
        differences in certain pymobiledevice3 versions). Without this
        guard the re-created engine would wipe current_position back to
        None, so the user teleports successfully but any subsequent
        navigate / loop / multi-stop / random-walk raises "Cannot
        navigate: no current position" because the engine they're
        aiming at is a fresh one that never saw the teleport.
        """
        if udid in self.simulation_engines:
            logger.debug("Simulation engine already exists for %s; preserving current_position", udid)
            return
        from core.simulation_engine import SimulationEngine
        from api.websocket import broadcast

        loc_service = await self.device_manager.get_location_service(udid)
        # Callbacks belong to this concrete engine instance. A superseded
        # Wi-Fi/USB service can finish an old health or state event after a
        # rebuilt engine has been installed under the same UDID; those late
        # events must not reopen/pause a fresh group session.
        engine_ref = None

        async def location_health_callback(channel_state: str, details: dict):
            if engine_ref is not None and self.simulation_engines.get(udid) is not engine_ref:
                logger.debug("Ignoring health callback from superseded engine %s", udid)
                return
            previous = self.connection_health.get_device(udid) or {}
            if channel_state == "recovering":
                health = self.connection_health.record_location_recovering(
                    udid,
                    reason=details.get("reason"),
                    phase=details.get("phase"),
                )
                await broadcast("connection_health", health)
                try:
                    await self.group_sync.handle_location_health(
                        udid,
                        channel_state,
                        reason=details.get("reason"),
                    )
                except Exception:
                    logger.debug("group sync: recovering hook failed", exc_info=True)
                return
            health = self.connection_health.record_location_success(
                udid,
                recovered=bool(details.get("recovered")),
            )
            if previous.get("location_channel_state") == "recovering":
                await broadcast("connection_health", health)
            try:
                await self.group_sync.handle_location_health(
                    udid,
                    channel_state,
                    reason=details.get("reason"),
                )
            except Exception:
                logger.debug("group sync: healthy hook failed", exc_info=True)

        set_health_callback = getattr(loc_service, "set_health_callback", None)
        if callable(set_health_callback):
            set_health_callback(location_health_callback)

        async def event_callback(event_type: str, data: dict):
            if engine_ref is not None and self.simulation_engines.get(udid) is not engine_ref:
                logger.debug("Ignoring event from superseded engine %s (%s)", udid, event_type)
                return
            # Always tag emissions with udid so the frontend can route per-device.
            if isinstance(data, dict) and "udid" not in data:
                data = {**data, "udid": udid}
            if event_type == "state_change":
                try:
                    await self.group_sync.handle_engine_event(udid, event_type, data)
                except Exception:
                    logger.debug("group sync: state hook failed", exc_info=True)
            if event_type == "position_update" and "lat" in data:
                self.update_last_position(data["lat"], data["lng"])
                self.connection_health.record_location_success(udid)
                try:
                    data = {**data, **self.group_sync.position_event_metadata(udid)}
                    activity = getattr(self.group_sync, "member_activity", None)
                    if callable(activity):
                        effective_activity = activity(udid)
                        data["effective_activity"] = effective_activity
                        data["group_activity"] = effective_activity
                except Exception:
                    logger.debug("group sync: ACK metadata failed", exc_info=True)
            await broadcast(event_type, data)
            if event_type == "state_change":
                state = data.get("state")
                active = state not in (None, "idle", "disconnected")
                previous = self.connection_health.get_device(udid) or {}
                health = self.connection_health.set_location_active(udid, active)
                if previous.get("location_active") != active:
                    await broadcast("connection_health", health)

        engine = SimulationEngine(loc_service, event_callback, udid=udid)
        engine_ref = engine
        # The callback is synchronous telemetry; SimulationEngine protects
        # the write path if a future implementation makes it awaitable.
        def record_position_ack(sequence, lat, lng, requested_at, acknowledged_at):
            # A disconnected/rebuilt device can finish an old write after a
            # replacement engine has been installed under the same UDID. Do
            # not let that old callback seed ACK state for the replacement's
            # local sequence counter.
            if self.simulation_engines.get(udid) is not engine:
                logger.debug(
                    "Ignoring position ACK from superseded engine %s (sequence=%s)",
                    udid,
                    sequence,
                )
                return {"accepted": False, "stale": True}
            return self.group_sync.record_position_ack(
                udid, sequence, lat, lng, requested_at, acknowledged_at,
            )

        engine.position_ack_callback = record_position_ack
        self.simulation_engines[udid] = engine
        # Keep the existing primary on additional device connects. If no
        # primary is set (e.g. fresh install, first device), this udid
        # becomes primary. Second device plugging in no longer hijacks
        # the map view away from the first device.
        if self._primary_udid is None:
            self._primary_udid = udid

        # DO NOT push any initial location to the device on connect. The
        # engine's current_position stays None until the user explicitly
        # teleports / navigates / picks a bookmark. iPhone's real GPS is
        # left untouched by merely plugging the phone into LocWarp.
        #
        # The map UI still shows a default center (Taipei or the user's
        # `initial_map_position` setting) — that's purely a visual default
        # for the Leaflet view, not a virtual GPS coordinate.

        # Setup reconnect manager
        self.reconnect_manager = ReconnectManager(self.device_manager)

        logger.info("Simulation engine created for device %s (no initial location pushed)", udid)


app_state = AppState()


# ── Lifespan ─────────────────────────────────────────────

async def _auto_sync_new_device_to_primary(new_udid: str) -> None:
    """Align a freshly-connected second device to whatever the primary
    device is doing, so dual-device mode behaves as one unit without the
    user having to explicitly restart actions.

    Behaviour:
      * No primary yet, or primary is the same as *new_udid* → noop
      * Primary has a ``current_position`` → teleport new device there
      * Primary is running navigate / loop / multi_stop / random_walk →
        replay the same action (with the same args) on the new engine so
        both devices share the target / waypoints / seed
      * Primary is idle / paused / teleport-only → only the position
        sync happens; the user's next action will fan-out to both
    """
    import asyncio
    # During a strict group recovery the coordinator owns the rejoin order:
    # wait for the complete membership, align the returning engine to the
    # surviving primary, then resume the route for everyone together.  Do not
    # let the legacy one-device auto-sync path resume a route early.
    group_sync = getattr(app_state, "group_sync", None)
    if group_sync is not None:
        try:
            if (
                hasattr(group_sync, "is_member_enabled")
                and not group_sync.is_member_enabled(new_udid)
            ):
                logger.info(
                    "Auto-sync: %s is explicitly resting/disabled; leaving it idle",
                    new_udid,
                )
                return
            if await group_sync.member_reconnected(new_udid):
                return
            # ``is_recovering`` is false after retry/deadline exhaustion and
            # after explicit cancellation.  Those sessions still retain a
            # snapshot and must not fall through to this historical
            # one-device auto-sync path, which would teleport/replay a late
            # reconnect behind the operator's back.
            if getattr(group_sync, "blocks_auto_resume", False):
                group_status = group_sync.status_payload()
                # A live frozen group may legitimately be attaching a device
                # after an explicit transport handoff.  Terminal/cancelled
                # recovery sessions, however, must stay behind their retry /
                # cancel gate and never fall through to the legacy teleport.
                if (
                    getattr(group_sync, "recovery_group_id", None)
                    or group_status.get("status") in {"exhausted", "cancelled"}
                ):
                    logger.info(
                        "Auto-sync: %s held by strict recovery boundary; waiting for explicit retry/cancel",
                        new_udid,
                    )
                    return
            # A route/follower group freezes its intended member set at start.
            # A phone connected after that boundary remains an independent
            # idle device until the operator explicitly includes it in a new
            # group; do not teleport or replay the live route onto it.
            if getattr(group_sync, "has_frozen_group", False) and not group_sync.is_member_expected(new_udid):
                logger.info(
                    "Auto-sync: %s connected after group membership freeze; leaving idle",
                    new_udid,
                )
                return
        except Exception:
            logger.exception("Group sync rejoin hook failed for %s", new_udid)
            # A coordinator error is a safety boundary violation.  Do not
            # fall through to the legacy single-device teleport/replay path,
            # which could resume a held route without strict membership/ACK
            # protection.
            return
    primary_udid = app_state._primary_udid
    if primary_udid is None or primary_udid == new_udid:
        return
    primary_eng = app_state.simulation_engines.get(primary_udid)
    new_eng = app_state.simulation_engines.get(new_udid)
    if primary_eng is None or new_eng is None:
        return

    pos = primary_eng.current_position
    if pos is None:
        # Primary hasn't been given a position yet — nothing to sync.
        logger.info("Auto-sync: primary %s has no position, skipping %s", primary_udid, new_udid)
        return

    # 1) Teleport the new device to match the primary's current virtual
    #    position (keeps the 'one marker' invariant in dual mode).
    try:
        await new_eng.teleport(pos.lat, pos.lng)
        logger.info("Auto-sync: %s teleported to primary %s position", new_udid, primary_udid)
    except Exception:
        logger.exception("Auto-sync: teleport failed for %s", new_udid)
        return

    # 2) If the primary is running a dynamic sim, attach the new device
    #    as a position-follower instead of replaying the sim from scratch.
    #    Why not replay: each sim mode restarts at its own "beginning"
    #      * loop:      _move_along_route emits coords[0] first → iPhone
    #                   teleports back to waypoint[0] before walking
    #      * multi_stop: routes from current pos back to waypoint[0]
    #                   first if >50m away → iPhone walks back to start
    #      * random_walk: rng resets at walk_count=0 → iPhone walks the
    #                   first random destination from scratch
    #    All three desync the rejoining iPhone from the surviving one and
    #    show up on Google Maps as the rejoining phone going back to the
    #    route's beginning. Following primary's positions instead keeps
    #    both iPhones perfectly in sync.
    from models.schemas import SimulationState
    dynamic = {
        SimulationState.NAVIGATING,
        SimulationState.LOOPING,
        SimulationState.MULTI_STOP,
        SimulationState.RANDOM_WALK,
    }
    if primary_eng.state not in dynamic:
        return

    # A dynamic route that was started before the second phone connected still
    # needs the same strict ACK/recovery contract as an explicit group API
    # fan-out.  Freeze the currently connected enabled set at this follower
    # start boundary; later idle phones cannot join this route implicitly.
    group_id = None
    if group_sync is not None and not getattr(group_sync, "has_frozen_group", False):
        try:
            group_sync.freeze_membership(
                requested_udid=new_udid,
                allow_implicit_group=True,
                route_kind="auto_sync",
            )
        except Exception:
            logger.debug("Auto-sync: group membership freeze failed", exc_info=True)
            # Membership must be frozen before attaching a follower.  If the
            # coordinator cannot establish that boundary, leave the device
            # idle rather than implicitly joining a live route.
            return
    if group_sync is not None:
        group_id = getattr(group_sync, "recovery_group_id", None)

    logger.info("Auto-sync: attaching %s as position-follower of primary %s", new_udid, primary_udid)
    starter = getattr(app_state, "_start_group_follower", None)
    if not callable(starter):
        logger.warning("Auto-sync: follower starter unavailable for %s", new_udid)
        return
    try:
        handle = starter(new_udid, primary_udid, group_id=group_id)
    except Exception as exc:
        logger.exception("Auto-sync: failed to start follower %s", new_udid)
        if group_sync is not None:
            try:
                await group_sync.report_follower_failure(
                    new_udid,
                    str(exc) or type(exc).__name__,
                    consecutive=getattr(group_sync, "follower_failure_threshold", 3),
                    group_id=group_id,
                )
            except Exception:
                logger.debug("Auto-sync: follower-start failure report failed", exc_info=True)
        return

    # The route task itself lives for the entire simulation and is never
    # awaited here.  Production starters expose a separate Future/Event for
    # the first successful _set_position ACK; bound only that readiness wait.
    readiness = None
    route_task = handle if isinstance(handle, asyncio.Future) else None
    if isinstance(handle, dict):
        route_task = handle.get("task") or handle.get("route_task") or route_task
        for name in ("ready", "first_ack", "first_ack_ready", "readiness", "startup"):
            if name in handle:
                readiness = handle[name]
                break
    else:
        for name in ("ready", "first_ack", "first_ack_ready", "readiness", "startup"):
            candidate = getattr(handle, name, None)
            if candidate is not None:
                readiness = candidate
                break
    if readiness is None:
        return
    if isinstance(readiness, bool):
        if readiness:
            return
        if group_sync is not None:
            await group_sync.report_follower_failure(
                new_udid,
                "follower_first_ack_rejected",
                consecutive=getattr(group_sync, "follower_failure_threshold", 3),
                group_id=group_id,
            )
        return
    waiter = readiness.wait() if callable(getattr(readiness, "wait", None)) else readiness
    try:
        ready_value = await asyncio.wait_for(asyncio.shield(waiter), timeout=getattr(
            group_sync, "follower_ack_timeout", 5.0
        ))
        if ready_value is False or (
            isinstance(ready_value, dict)
            and (ready_value.get("accepted") is False or ready_value.get("ready") is False)
        ):
            raise RuntimeError("follower first ACK was rejected")
    except Exception as exc:
        if route_task is not None and not route_task.done():
            route_task.cancel()
            await asyncio.gather(route_task, return_exceptions=True)
        if group_sync is not None:
            try:
                await group_sync.report_follower_failure(
                    new_udid,
                    str(exc) or "follower_first_ack_timeout",
                    consecutive=getattr(group_sync, "follower_failure_threshold", 3),
                    group_id=group_id,
                )
            except Exception:
                logger.debug("Auto-sync: follower-readiness failure report failed", exc_info=True)
        logger.warning("Auto-sync: follower %s did not produce first ACK", new_udid)


async def _follow_primary_positions(
    follower_udid: str,
    primary_udid: str,
    *,
    ready_future: asyncio.Future | None = None,
    group_id: str | None = None,
    generation: int | None = None,
) -> None:
    """Mirror the primary engine's current_position onto the follower
    device. Runs until the primary changes, the follower disconnects,
    the follower starts its own simulation (which sets _stop_event via
    _ensure_stopped), or the primary engine is gone."""
    import asyncio
    from models.schemas import SimulationState
    poll_interval = 0.5  # 500ms — primary's own updates run ~1 Hz, so this oversamples slightly without thrashing
    last_pushed_lat: float | None = None
    last_pushed_lng: float | None = None
    write_failures = 0
    coordinator = getattr(app_state, "group_sync", None)
    while True:
        # Tear down conditions
        # Every follower task captures the route generation at creation. A
        # stop, recovery boundary, or leader handoff increments that fence;
        # checking it before each write prevents a stale task from reviving a
        # cancelled route even if cancellation arrives during _set_position.
        if coordinator is not None and generation is not None:
            allowed = getattr(coordinator, "follower_task_allowed", None)
            if callable(allowed) and not allowed(
                follower_udid,
                primary_udid,
                generation=generation,
                group_id=group_id,
            ):
                logger.info(
                    "Follower %s: route generation %s is no longer active, stopping follow",
                    follower_udid,
                    generation,
                )
                return
        # Normal auto-sync followers start before a recovery has a group id.
        # Once the coordinator creates that first recovery boundary, retire
        # the unscoped writer immediately; it must not write through a paused
        # or terminal strict group while waiting for a member.
        if coordinator is not None and group_id is None and getattr(
            coordinator, "strict_sync", True
        ):
            if (
                getattr(coordinator, "is_shutting_down", False)
                or getattr(coordinator, "recovery_group_id", None) is not None
            ):
                logger.info(
                    "Follower %s: strict recovery boundary opened, stopping unscoped follow",
                    follower_udid,
                )
                return
        if app_state._primary_udid != primary_udid:
            logger.info("Follower %s: primary changed (%s → %s), stopping follow",
                        follower_udid, primary_udid, app_state._primary_udid)
            return
        follower_eng = app_state.simulation_engines.get(follower_udid)
        if follower_eng is None:
            logger.info("Follower %s: engine gone, stopping follow", follower_udid)
            return
        if follower_eng._stop_event.is_set():
            logger.info("Follower %s: stop_event set (own sim started or stop pressed), stopping follow",
                        follower_udid)
            return
        primary_eng = app_state.simulation_engines.get(primary_udid)
        if primary_eng is None:
            logger.info("Follower %s: primary engine gone, stopping follow", follower_udid)
            return
        if getattr(primary_eng, "state", None) not in {
            _state for _state in (
                SimulationState.NAVIGATING,
                SimulationState.LOOPING,
                SimulationState.MULTI_STOP,
                SimulationState.RANDOM_WALK,
                SimulationState.PAUSED,
            )
        }:
            logger.info(
                "Follower %s: primary %s is no longer in a group route, stopping follow",
                follower_udid,
                primary_udid,
            )
            return

        pos = primary_eng.current_position
        if pos is not None and (pos.lat != last_pushed_lat or pos.lng != last_pushed_lng):
            try:
                group_sequence = getattr(primary_eng, "_position_sequence", None)
                if coordinator is not None:
                    if group_id is not None:
                        accepts_callback = getattr(
                            coordinator, "_accepts_group_callback_now", None
                        )
                        if callable(accepts_callback) and not accepts_callback(group_id):
                            logger.info(
                                "Follower %s: group %s no longer accepts writes, stopping follow",
                                follower_udid,
                                group_id,
                            )
                            return
                    try:
                        coordinator.note_group_position_target(
                            follower_udid,
                            pos.lat,
                            pos.lng,
                            group_sequence=group_sequence,
                            group_id=group_id,
                        )
                    except Exception:
                        logger.debug("Follower %s: group target bookkeeping failed", follower_udid, exc_info=True)
                request_started = time.monotonic()
                await follower_eng._set_position(pos.lat, pos.lng)
                acknowledged_at = time.monotonic()
                # The follower engine may have been replaced while its
                # location write was in flight. Do not let this old task's
                # wrapper bookkeeping seed ACK state for the replacement or
                # resolve its first-readiness Future.
                if app_state.simulation_engines.get(follower_udid) is not follower_eng:
                    logger.info(
                        "Follower %s: engine replaced during position write, stopping follow",
                        follower_udid,
                    )
                    return
                # _set_position increments this local counter immediately
                # before invoking the engine ACK callback. Supplying it lets
                # the coordinator recognize that callback's already-recorded
                # ACK without weakening cross-write stale detection.
                follower_sequence = getattr(follower_eng, "_position_sequence", None)
                last_pushed_lat, last_pushed_lng = pos.lat, pos.lng
                write_failures = 0
                # Record every successful follower write, not just the first
                # readiness write.  The leader's sequence is the shared
                # logical observation; comparing every update prevents a
                # delayed callback from an older coordinate/session being
                # mistaken for a current ACK.
                ack_result = None
                if coordinator is not None:
                    try:
                        ack_result = coordinator.record_follower_position_ack(
                            follower_udid,
                            primary_udid,
                            group_sequence,
                            pos.lat,
                            pos.lng,
                            request_started,
                            acknowledged_at,
                            group_id=group_id,
                            local_sequence=follower_sequence,
                        )
                    except Exception:
                        logger.debug("Follower %s: group ACK bookkeeping failed", follower_udid, exc_info=True)
                if ready_future is not None and not ready_future.done():
                    ready_future.set_result({
                        "udid": follower_udid,
                        "leader_udid": primary_udid,
                        "group_sequence": group_sequence,
                        "lat": pos.lat,
                        "lng": pos.lng,
                        "accepted": (
                            bool(ack_result.get("accepted", True))
                            if isinstance(ack_result, dict) else True
                        ),
                    })
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                write_failures += 1
                logger.debug("Follower %s: _set_position failed (%d)", follower_udid, write_failures, exc_info=True)
                if coordinator is not None and write_failures >= getattr(
                    coordinator, "follower_failure_threshold", 3
                ):
                    try:
                        await coordinator.report_follower_failure(
                            follower_udid,
                            str(exc) or type(exc).__name__,
                            consecutive=write_failures,
                            group_id=group_id,
                        )
                    except Exception:
                        logger.debug("Follower %s: failure report failed", follower_udid, exc_info=True)
                    return
        await asyncio.sleep(poll_interval)


def _start_group_follower(
    follower_udid: str,
    primary_udid: str,
    *,
    group_id: str | None = None,
):
    """Create a strongly-referenced follower task for group recovery.

    ``asyncio`` keeps only weak references to background tasks.  Retaining the
    task here also gives the coordinator a single callback that works for
    normal auto-sync and recovery re-attachment alike.
    """
    ready_future = asyncio.get_running_loop().create_future()
    coordinator = getattr(app_state, "group_sync", None)
    generation = None
    follower_generation = getattr(coordinator, "follower_generation", None)
    if callable(follower_generation):
        try:
            generation = follower_generation(follower_udid)
        except Exception:
            logger.debug("Follower %s: member generation lookup failed", follower_udid, exc_info=True)
    if generation is None:
        generation = getattr(coordinator, "membership_generation", None)
    task = asyncio.create_task(
        _follow_primary_positions(
            follower_udid,
            primary_udid,
            ready_future=ready_future,
            group_id=group_id,
            generation=generation,
        )
    )
    # The task itself is retained for the route lifetime.  Readiness is a
    # separate Future and is the only signal GroupSyncCoordinator awaits.
    task.first_ack = ready_future
    task.first_ack_ready = ready_future
    task.ready = ready_future
    task.group_id = group_id
    task.group_generation = generation
    # The coordinator uses this identity when a normal unscoped follower is
    # retired at the first strict recovery boundary.  It can then require a
    # replacement first ACK before resuming the leader.
    task.follower_udid = follower_udid
    task.primary_udid = primary_udid
    task_set = getattr(app_state, "_group_follower_tasks", None)
    if task_set is None:
        task_set = set()
        app_state._group_follower_tasks = task_set
    task_set.add(task)

    def _discard(done_task):
        task_set.discard(done_task)

    task.add_done_callback(_discard)
    register = getattr(coordinator, "register_follower_task", None)
    if callable(register):
        try:
            register(group_id, task)
        except Exception:
            # Registration is bookkeeping only; the app-state task set still
            # owns ordinary route lifetime if an embedder provides an older
            # coordinator implementation.
            logger.debug("Follower %s: coordinator task registration failed", follower_udid, exc_info=True)
    return task


app_state._start_group_follower = _start_group_follower
app_state.group_sync.set_follower_starter(_start_group_follower)


def _observe_wifi_inventory(raw_devices=()):
    """Reuse watchdog samples; session status must not start extra USB scans."""
    manager = getattr(app_state, "wifi_sessions", None)
    if manager is None:
        return
    rows = [{
        "udid": item.serial,
        "connection_type": getattr(item, "connection_type", "USB"),
        "is_connected": False,
    } for item in raw_devices]
    rows.extend({
        "udid": udid,
        "name": getattr(conn, "name", None),
        "connection_type": getattr(conn, "connection_type", "USB"),
        "is_connected": True,
    } for udid, conn in app_state.device_manager._connections.items())
    manager.observe_devices(rows)


async def _usbmux_presence_watchdog():
    """Poll usbmuxd every 1 s for both directions:

    * **Disappearance** — a UDID present in DeviceManager._connections that
      drops off the usbmux list for consecutive polls is treated as USB
      unplug: disconnect, clear simulation_engine, broadcast device_disconnected.
      The threshold is dynamic: idle devices disconnect quickly, while an
      actively moving device gets a longer grace window so short iOS 17+
      tunnel renegotiations do not immediately kill the in-flight sim.
    * **Appearance** — a USB device showing up while we have no active
      connection must remain visible for consecutive polls before it
      triggers an auto-connect + engine rebuild. Failed and short-lived
      connections use exponential backoff, so a flapping USB/NCM link does
      not get hammered by a fresh tunnel attempt every few seconds.

    WiFi (Network) devices are skipped on both sides — those are covered by
    the WiFi tunnel watchdog. Consecutive-miss debouncing protects against
    usbmuxd re-enumeration hiccups.
    """
    import asyncio
    import time
    from pymobiledevice3.usbmux import list_devices
    from api.websocket import broadcast
    from models.schemas import SimulationState as _SS

    miss_counts: dict[str, int] = {}
    idle_miss_threshold = 3
    active_sim_miss_threshold = 8
    appearance_counts: dict[str, int] = {}
    appearance_stability_threshold = 3
    # Key by lowercase UDID because usbmux / pymobiledevice3 can report
    # serial casing differently between list_devices() and connect().
    # Using the raw string here makes a perfectly good reconnect snapshot
    # look "missing" on auto-connect, which is exactly the silent failure
    # mode we want to avoid.
    reconnect_resume_snapshots: dict[str, dict] = {}
    resumable_states = {
        _SS.NAVIGATING,
        _SS.LOOPING,
        _SS.MULTI_STOP,
        _SS.RANDOM_WALK,
    }
    last_reconnect_attempt: dict[str, float] = {}
    connection_started_at: dict[str, float] = {}
    absent_since: dict[str, float] = {}
    # Per-udid consecutive failure count. Drives exponential backoff so a
    # device that consistently fails to connect (Trust pending, Windows
    # firewall blocking the RSD loopback, no admin rights, dead USB cable)
    # doesn't get hammered every 5 seconds for the rest of the session and
    # spam the log with hundreds of identical tracebacks. A connect() call
    # returning is not enough to reset this counter: the RSD tunnel can die
    # one second later. Reset only after a genuinely stable connection, or
    # after the device has remained absent long enough to indicate a real
    # unplug/replug rather than USB/NCM re-enumeration.
    reconnect_failure_count: dict[str, int] = {}
    reconnect_cooldown_base = 5.0  # seconds for first retry
    reconnect_cooldown_max = 300.0  # cap at 5 minutes per UDID
    stable_connection_window = 20.0
    reset_after_absence = 30.0

    while True:
        await asyncio.sleep(1.0)
        try:
            dm = app_state.device_manager
            # Build two views:
            #
            # * connected_usb_original: USB-tracked connections only. This
            #   drives disappearance detection because only those should be
            #   treated as "USB unplugged" when they vanish from usbmuxd.
            # * connected_any: every active connection regardless of whether
            #   it currently routes over USB or Network. This drives
            #   appearance detection so a device already connected via WiFi
            #   tunnel is NOT re-treated as a brand new USB device every
            #   second just because the cable is still plugged in.
            #
            # Everything is keyed by lowercase UDID because some
            # pymobiledevice3 versions report different serial casing
            # between list_devices() and connect().
            connected_usb_original: dict[str, str] = {}  # lowercase → original
            connected_any: set[str] = set()
            for udid, conn in dm._connections.items():
                udid_lc = udid.lower()
                connected_any.add(udid_lc)
                if getattr(conn, "connection_type", "USB") == "USB":
                    connected_usb_original[udid_lc] = udid
            connected_usb = set(connected_usb_original.keys())

            try:
                raw = await list_devices()
            except Exception:
                logger.debug("usbmux list_devices failed in watchdog", exc_info=True)
                continue
            _observe_wifi_inventory(raw)
            present_usb_original: dict[str, str] = {}  # lowercase → original
            for r in raw:
                if getattr(r, "connection_type", "USB") == "USB":
                    present_usb_original[r.serial.lower()] = r.serial
            present_usb = set(present_usb_original.keys())
            now = time.monotonic()

            # Keep failure history across brief disappear/reappear cycles.
            # iOS 17+ switches through USB/NCM states while creating a
            # developer tunnel; treating every short absence as a deliberate
            # replug used to erase the backoff and create a reconnect storm.
            tracked_reconnects = (
                set(reconnect_failure_count)
                | set(last_reconnect_attempt)
                | set(absent_since)
            )
            for udid_lc in tracked_reconnects:
                if udid_lc in present_usb:
                    absent_since.pop(udid_lc, None)
                    continue
                first_absent = absent_since.setdefault(udid_lc, now)
                if now - first_absent >= reset_after_absence:
                    reconnect_failure_count.pop(udid_lc, None)
                    last_reconnect_attempt.pop(udid_lc, None)
                    absent_since.pop(udid_lc, None)
                    appearance_counts.pop(udid_lc, None)
                    connection_started_at.pop(udid_lc, None)
                    logger.info(
                        "usbmux watchdog: reset reconnect backoff for %s "
                        "after %.0fs continuously absent",
                        udid_lc,
                        reset_after_absence,
                    )

            # --- Disappearance detection ---
            # connected / present_usb are lowercase for set math; map
            # back to original-case when touching simulation_engines /
            # _connections so whichever case was stored in those maps
            # is what we use for look-ups.
            lost_now: list[str] = []
            for udid_lc in connected_usb:
                if udid_lc in present_usb:
                    miss_counts.pop(udid_lc, None)
                    started_at = connection_started_at.setdefault(udid_lc, now)
                    if (
                        now - started_at >= stable_connection_window
                        and reconnect_failure_count.get(udid_lc, 0) > 0
                    ):
                        reconnect_failure_count.pop(udid_lc, None)
                        last_reconnect_attempt.pop(udid_lc, None)
                        logger.info(
                            "usbmux watchdog: connection %s stable for %.0fs; "
                            "reconnect backoff cleared",
                            udid_lc,
                            stable_connection_window,
                        )
                else:
                    udid = connected_usb_original[udid_lc]
                    eng = app_state.simulation_engines.get(udid)
                    miss_threshold = (
                        active_sim_miss_threshold
                        if eng is not None and eng.state in resumable_states
                        else idle_miss_threshold
                    )
                    miss_counts[udid_lc] = miss_counts.get(udid_lc, 0) + 1
                    if miss_counts[udid_lc] >= miss_threshold:
                        lost_now.append(udid)

            if lost_now:
                logger.warning("usbmux watchdog: device(s) gone → %s", lost_now)
                lost_health: list[dict] = []
                for udid in lost_now:
                    udid_lc = udid.lower()
                    started_at = connection_started_at.pop(udid_lc, now)
                    lifetime = max(0.0, now - started_at)
                    health = app_state.connection_health.record_usb_disconnect(
                        udid, lifetime=lifetime
                    )
                    lost_health.append(health)
                    if health["state"] == "usb_flapping":
                        logger.warning(
                            "connection_health: usb_flapping udid=%s disconnects_5m=%d; "
                            "cable/connector/power is now the leading cause",
                            udid,
                            health["usb_disconnects_5m"],
                        )
                    if lifetime < stable_connection_window:
                        failure_count = reconnect_failure_count.get(udid_lc, 0) + 1
                        reconnect_failure_count[udid_lc] = failure_count
                        last_reconnect_attempt[udid_lc] = now
                        logger.warning(
                            "usbmux watchdog: short-lived connection for %s "
                            "(%.1fs); reconnect failure count=%d",
                            udid,
                            lifetime,
                            failure_count,
                        )
                # If the leader is among the lost devices, capture its
                # snapshot BEFORE we cancel its task so we can hand the
                # in-flight sim off to whichever follower we promote.
                leader_lost = app_state._primary_udid in lost_now
                handoff_snapshot: dict | None = None
                if leader_lost:
                    leader_eng = app_state.simulation_engines.get(app_state._primary_udid)
                    if leader_eng is not None:
                        try:
                            handoff_snapshot = leader_eng.capture_resumable_snapshot()
                            if handoff_snapshot:
                                logger.info(
                                    "watchdog: captured handoff snapshot from leader %s (kind=%s, segment=%d)",
                                    app_state._primary_udid,
                                    handoff_snapshot.get("kind"),
                                    handoff_snapshot.get("segment_index", 0),
                                )
                        except Exception:
                            logger.exception("watchdog: capture_resumable_snapshot failed")

                for udid in lost_now:
                    miss_counts.pop(udid.lower(), None)
                    # Signal any simulation in flight (random-walk / loop /
                    # multi-stop) to exit its inner loop cleanly. Without
                    # this, the handler would keep trying to push positions
                    # through the now-dead DVT channel, silently log fake
                    # 'arrived at destination' events, and leave a zombie
                    # task running against a stale engine reference.
                    old_eng = app_state.simulation_engines.get(udid)
                    if old_eng is not None:
                        try:
                            # Same-device auto-resume: preserve a snapshot
                            # only when this disconnect leaves no surviving
                            # engine behind. If another device is still alive,
                            # that peer should keep leading and the returning
                            # device should re-attach via auto-sync instead of
                            # reviving its own stale copy of the sim.
                            surviving_engines = [
                                other for other in app_state.simulation_engines.keys()
                                if other not in lost_now and other != udid
                            ]
                            if not surviving_engines:
                                reconnect_snapshot = old_eng.capture_resumable_snapshot()
                                if reconnect_snapshot:
                                    reconnect_resume_snapshots[udid.lower()] = reconnect_snapshot
                                    logger.info(
                                        "watchdog: stored reconnect snapshot for %s (kind=%s, segment=%d)",
                                        udid,
                                        reconnect_snapshot.get("kind"),
                                        reconnect_snapshot.get("segment_index", 0),
                                    )
                        except Exception:
                            logger.exception("watchdog: capture reconnect snapshot failed for %s", udid)
                        try:
                            # Mark DISCONNECTED before cancelling the active
                            # task. Otherwise _run_handler's finally block sees
                            # a non-IDLE state and forces it to IDLE, emitting
                            # state_change=idle. In dual-device mode, if the
                            # primary is the one being unplugged, that idle
                            # event slips through the frontend filter (primary
                            # match) and wipes the global routePath / dest so
                            # the surviving device's polyline disappears.
                            old_eng.state = _SS.DISCONNECTED
                            try:
                                await old_eng._emit("state_change", {"state": old_eng.state.value})
                            except Exception:
                                logger.debug("watchdog: disconnected state_change emit failed", exc_info=True)
                            old_eng._stop_event.set()
                            old_eng._pause_event.set()  # unstick anyone awaiting pause_event
                            active = getattr(old_eng, "_active_task", None)
                            if active is not None and not active.done():
                                active.cancel()
                        except Exception:
                            logger.debug("watchdog: failed to stop old engine %s", udid, exc_info=True)
                    try:
                        await dm.disconnect(udid, clear_location=False)
                    except Exception:
                        logger.exception("watchdog: disconnect failed for %s", udid)
                    # Only remove the lost device's engine. The legacy setter
                    # `simulation_engine = None` wipes *all* engines, which
                    # destroys the surviving device's engine in dual mode.
                    app_state.simulation_engines.pop(udid, None)
                    if app_state._primary_udid == udid:
                        remaining = next(iter(app_state.simulation_engines.keys()), None)
                        app_state._primary_udid = remaining

                # Promote: if the leader was among the lost AND there's
                # a successor still connected AND we captured a usable
                # snapshot, kick off resume_from_snapshot on the new
                # leader so the simulation continues seamlessly from the
                # exact segment / lap / walk-count the old leader had
                # reached. Other surviving devices then re-attach as
                # followers of the new leader (their old follower task,
                # if any, self-terminates on _primary_udid change).
                new_leader = app_state._primary_udid
                # A strict multi-device recovery deliberately keeps every
                # survivor paused until the missing member returns.  The old
                # single-device promotion path would resume the follower
                # immediately here, violating that invariant; the group
                # coordinator performs the handoff once the group is whole.
                group_sync = getattr(app_state, "group_sync", None)
                group_recovery_blocked = bool(
                    getattr(group_sync, "blocks_auto_resume", False)
                )
                if leader_lost and new_leader and handoff_snapshot and not group_recovery_blocked:
                    new_leader_eng = app_state.simulation_engines.get(new_leader)
                    if new_leader_eng is not None:
                        # The new leader was a follower of the old leader
                        # and was constantly being teleported by that
                        # follower task. _set_position never sets
                        # _stop_event, so we don't need to clear it
                        # before resume_from_snapshot — but we DO need to
                        # ensure the snapshot's teleport-to-current-pos
                        # is the last thing the old follower task can do
                        # before it sees the primary swap and exits.
                        logger.info(
                            "watchdog: promoting %s to leader, resuming sim from snapshot",
                            new_leader,
                        )
                        asyncio.create_task(new_leader_eng.resume_from_snapshot(handoff_snapshot))
                        # Re-attach any remaining devices (besides the
                        # new leader) as followers of the new leader.
                        for other_udid in app_state.simulation_engines.keys():
                            if other_udid == new_leader:
                                continue
                            _start_group_follower(
                                other_udid,
                                new_leader,
                                group_id=getattr(group_sync, "recovery_group_id", None),
                            )

                try:
                    await broadcast("device_disconnected", {
                        "udids": lost_now,
                        "reason": "usb_unplugged",
                        # Remaining connected count AFTER cleanup. Frontend
                        # suppresses the full-screen banner when > 0 since
                        # the other device(s) are still usable; only the
                        # affected chip in the sidebar needs updating.
                        "remaining_count": len(dm._connections),
                        "connection_health": lost_health,
                    })
                    for health in lost_health:
                        await broadcast("connection_health", health)
                except Exception:
                    logger.exception("watchdog: broadcast (disconnected) failed")
                continue  # skip appearance logic this tick

            # --- Appearance (auto-connect up to 3 devices, group mode) ---
            # Auto-connect any USB device not yet connected, up to the multi-
            # device cap. The user environment is assumed to only ever have
            # their own iPhones plugged in.
            MAX_DEVICES = 3
            new_udids_lc = present_usb - connected_any
            for udid_lc in list(appearance_counts):
                if udid_lc not in new_udids_lc:
                    appearance_counts.pop(udid_lc, None)
            for udid_lc in new_udids_lc:
                appearance_counts[udid_lc] = appearance_counts.get(udid_lc, 0) + 1
                if appearance_counts[udid_lc] <= appearance_stability_threshold:
                    udid = present_usb_original.get(udid_lc, udid_lc)
                    health = app_state.connection_health.set_state(
                        udid,
                        "stabilizing",
                        stable_samples=appearance_counts[udid_lc],
                        required_samples=appearance_stability_threshold,
                    )
                    await broadcast("connection_health", health)

            stable_new_udids_lc = {
                udid_lc
                for udid_lc in new_udids_lc
                if appearance_counts.get(udid_lc, 0) >= appearance_stability_threshold
            }
            if not stable_new_udids_lc or len(dm._connections) >= MAX_DEVICES:
                continue
            # Map back to the original-case serials from list_devices so
            # downstream dm.connect() sees the format pymobiledevice3
            # itself expects.
            new_udids = [present_usb_original[lc] for lc in stable_new_udids_lc]

            for udid in new_udids:
                if len(dm._connections) >= MAX_DEVICES:
                    break
                sessions = getattr(app_state, "wifi_sessions", None)
                preference = sessions.session(udid) if sessions is not None else None
                if preference and not preference.get("enabled", True):
                    # A resting phone stays resting even with its cable in.
                    continue
                if sessions is not None:
                    # Physical USB presence is the strongest transport
                    # signal.  An older preference may still say Wi-Fi and a
                    # worker may even be in-flight; persist the USB intent
                    # first so that cancellation fences the worker before
                    # DeviceManager opens the lockdown session.  This keeps
                    # the watchdog from retrying Wi-Fi forever while a cable
                    # is connected, and makes USB win deterministically.
                    try:
                        preference = await sessions.set_preferences(
                            udid,
                            preferred_transport="usb",
                        )
                    except Exception:
                        logger.exception(
                            "usbmux watchdog: could not fence Wi-Fi for USB device %s",
                            udid,
                        )
                        continue
                udid_lc = udid.lower()
                fail_count = reconnect_failure_count.get(udid_lc, 0)
                # 5s, 10s, 20s, 40s, 80s, 160s, 300s, 300s ...
                cooldown = min(
                    reconnect_cooldown_base * (2 ** fail_count),
                    reconnect_cooldown_max,
                )
                last = last_reconnect_attempt.get(udid_lc, 0.0)
                if now - last < cooldown:
                    continue
                last_reconnect_attempt[udid_lc] = now
                health = app_state.connection_health.set_state(
                    udid, "connecting", attempt=fail_count + 1
                )
                await broadcast("connection_health", health)
                logger.info(
                    "usbmux watchdog: new USB device %s detected, auto-connecting (fail_count=%d, cooldown=%.0fs)",
                    udid, fail_count, cooldown,
                )
                try:
                    await dm.connect(udid)
                    await app_state.create_engine_for_device(udid)
                    # The connection was opened through usbmux, so update
                    # the session inventory immediately instead of waiting
                    # for the next watchdog sample to clear a stale Network
                    # snapshot.
                    if sessions is not None:
                        with suppress(Exception):
                            sessions.observe_devices([
                                {
                                    "udid": udid,
                                    "name": getattr(dm._connections.get(udid), "name", ""),
                                    "connection_type": "USB",
                                    "is_connected": True,
                                }
                            ])
                    connection_started_at[udid_lc] = time.monotonic()
                    appearance_counts.pop(udid_lc, None)
                    # Broadcast from the connection metadata we just created.
                    # Calling discover_devices() here opened a second lockdown
                    # session during the most fragile part of tunnel startup.
                    try:
                        conn = dm._connections.get(udid)
                        await broadcast("device_connected", {
                            "udid": udid,
                            "name": getattr(conn, "name", ""),
                            "ios_version": getattr(conn, "ios_version", ""),
                            "connection_type": getattr(conn, "connection_type", "USB"),
                        })
                        await broadcast(
                            "connection_health",
                            app_state.connection_health.set_state(
                                udid, "connected", connection_type="USB"
                            ),
                        )
                    except Exception:
                        logger.exception("watchdog: broadcast (connected) failed")
                    logger.info("Auto-connect succeeded for %s", udid)

                    reconnect_snapshot = reconnect_resume_snapshots.pop(udid.lower(), None)
                    if reconnect_snapshot is not None:
                        try:
                            new_eng = app_state.simulation_engines.get(udid)
                            group_sync = getattr(app_state, "group_sync", None)
                            if (
                                new_eng is not None
                                and len(app_state.simulation_engines) == 1
                                and not getattr(group_sync, "blocks_auto_resume", False)
                            ):
                                logger.info(
                                    "Auto-resuming %s from reconnect snapshot (kind=%s)",
                                    udid,
                                    reconnect_snapshot.get("kind"),
                                )
                                asyncio.create_task(new_eng.resume_from_snapshot(reconnect_snapshot))
                            elif new_eng is not None:
                                logger.info(
                                    "Skipping reconnect snapshot resume for %s because another engine is still active",
                                    udid,
                                )
                        except Exception:
                            logger.exception("Auto-resume after reconnect failed for %s", udid)

                    # Auto-sync the new device to the primary device: if the
                    # primary has a virtual position set, teleport the new
                    # device there; if the primary is running a dynamic
                    # simulation (navigate / loop / multi_stop / random_walk),
                    # also replay that action on the new device so both move
                    # together. Dual-device group mode semantics: one marker,
                    # two phones in lockstep.
                    try:
                        await _auto_sync_new_device_to_primary(udid)
                    except Exception:
                        logger.exception("Auto-sync of new device %s to primary failed", udid)
                except Exception:
                    reconnect_failure_count[udid_lc] = fail_count + 1
                    appearance_counts[udid_lc] = 0
                    # connect() stores the transport before engine creation.
                    # If the latter fails, do not leave a half-connected entry
                    # that prevents the watchdog from ever retrying.
                    if (
                        udid in dm._connections
                        and udid not in app_state.simulation_engines
                    ):
                        try:
                            await dm.disconnect(udid, clear_location=False)
                        except Exception:
                            logger.debug(
                                "Failed to clean up partial connection for %s",
                                udid,
                                exc_info=True,
                            )
                    next_cooldown = min(
                        reconnect_cooldown_base * (2 ** (fail_count + 1)),
                        reconnect_cooldown_max,
                    )
                    health = app_state.connection_health.set_state(
                        udid,
                        "reconnect_backoff",
                        attempt=fail_count + 1,
                        retry_in_seconds=round(next_cooldown, 1),
                        retry_at_unix=round(time.time() + next_cooldown, 3),
                    )
                    await broadcast("connection_health", health)
                    # Drop full traceback after the first 3 failures so the
                    # log doesn't fill with identical stacks. Cause is always
                    # the same: Trust pending, no admin rights, or firewall
                    # blocking the RSD loopback handshake.
                    log_with_trace = fail_count < 3
                    logger.warning(
                        "Auto-connect for %s failed (attempt %d, will retry in %.0fs): likely Trust pending / no admin / firewall",
                        udid, fail_count + 1, next_cooldown,
                        exc_info=log_with_trace,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("usbmux watchdog iteration crashed; continuing")


async def _wifi_tunnel_keepalive():
    """Keep idle WiFi tunnels alive across phone screen-off.

    During active navigation the engine pushes coordinates every cycle,
    which is exactly why a moving WiFi tunnel survives the screen turning
    off while an idle one drops within seconds. This loop mirrors that
    traffic: every KEEPALIVE_INTERVAL it re-pushes the current simulated
    location for each Network-connected device whose engine is idle. The
    re-push doubles as keeping the fake location pinned. Active sims are
    skipped (they already generate traffic). Toggleable via settings —
    issue #33."""
    import asyncio
    from models.schemas import SimulationState
    KEEPALIVE_INTERVAL = 1.0
    # States where the engine is NOT actively pushing on its own, so the
    # socket would otherwise go quiet and iOS could reap it.
    IDLE_STATES = {SimulationState.IDLE, SimulationState.PAUSED}
    while True:
        try:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            if not app_state._wifi_keepalive_enabled:
                continue
            dm = app_state.device_manager
            for udid, conn in list(dm._connections.items()):
                if getattr(conn, "connection_type", "USB") != "Network":
                    continue
                eng = app_state.simulation_engines.get(udid)
                if eng is None or eng.state not in IDLE_STATES:
                    continue
                pos = eng.current_position
                if pos is None:
                    continue
                try:
                    await eng.location_service.set(pos.lat, pos.lng)
                except Exception:
                    logger.debug(
                        "WiFi keepalive re-push failed for %s", udid, exc_info=True,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("WiFi keepalive loop iteration error", exc_info=True)


@asynccontextmanager
async def lifespan(application: FastAPI):
    import asyncio
    # ── Startup ──
    # Restore durable device barriers before any automatic connection or API
    # handling. A corrupt journal / still-running prior owner fails closed.
    from api.mushrooms import initialize_revisit_recovery
    initialize_revisit_recovery()
    from api.device import begin_wifi_tunnel_lifecycle, get_wifi_session_manager

    begin_wifi_tunnel_lifecycle()
    app_state.wifi_sessions = get_wifi_session_manager()
    try:
        from pymobiledevice3.usbmux import list_devices as list_initial_devices
        _observe_wifi_inventory(await asyncio.wait_for(list_initial_devices(), timeout=2.0))
    except Exception:
        _observe_wifi_inventory()
    await app_state.wifi_sessions.startup()
    # The USB watchdog is the single owner of automatic connections. It
    # requires several consecutive presence samples before connecting, which
    # prevents an app launch during a USB/NCM re-enumeration from immediately
    # starting another tunnel and extending the reconnect storm.
    logger.info("LocWarp starting — waiting for stable USB device presence…")
    watchdog_task = asyncio.create_task(_usbmux_presence_watchdog())
    keepalive_task = asyncio.create_task(_wifi_tunnel_keepalive())

    yield

    # ── Shutdown ──
    from api.mushrooms import service as mushroom_service
    from core.mushroom_session import FinderError
    try:
        await mushroom_service.shutdown()
    except FinderError as exc:
        # Still run existing child/tunnel shutdown; do not strand its owners
        # because an isolated screenshot channel could not prove cleanup.
        logger.warning("Mushroom Finder shutdown: %s", exc.code)
    from api.petals import service as petal_service
    await petal_service.shutdown()
    await app_state.group_sync.shutdown()
    await app_state.wifi_sessions.shutdown()
    watchdog_task.cancel()
    keepalive_task.cancel()
    for _t in (watchdog_task, keepalive_task):
        try:
            await _t
        except (asyncio.CancelledError, Exception):
            pass

    app_state.save_settings()
    # WiFi workers are child processes and may exist before their
    # DeviceManager connection is adopted.  Detach/cancel their registry and
    # watchdogs before the normal device cleanup so shutdown cannot respawn a
    # tunnel or leave a standalone /wifi/tunnel/start worker orphaned.
    try:
        from api.device import shutdown_wifi_tunnels

        await shutdown_wifi_tunnels()
    except Exception:
        logger.exception("WiFi tunnel shutdown cleanup failed")
    await app_state.device_manager.disconnect_all()
    logger.info("LocWarp shut down")


# ── FastAPI app ───────────────────────────────────────────

APP_VERSION = "0.2.196-kx.26.41"

app = FastAPI(title="LocWarp", version=APP_VERSION, description="iOS Virtual Location Simulator", lifespan=lifespan)

app.add_middleware(DesktopApiSecurityMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["null", "http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["Content-Type", "X-LocWarp-Desktop-Token"],
)

# Register routers
from api.device import router as device_router
from api.location import router as location_router
from api.route import router as route_router
from api.geocode import router as geocode_router
from api.bookmarks import router as bookmarks_router
from api.recent import router as recent_router
from api.websocket import router as ws_router
from api.system import router as system_router
from api.phone_control import router as phone_router
from api.diagnostics import router as diagnostics_router
from api.step_editor import router as step_editor_router

app.include_router(device_router)
app.include_router(location_router)
app.include_router(route_router)
app.include_router(geocode_router)
app.include_router(system_router)
app.include_router(bookmarks_router)
app.include_router(recent_router)
app.include_router(ws_router)
app.include_router(phone_router)
app.include_router(diagnostics_router)
app.include_router(step_editor_router)
from api.petals import router as petals_router
app.include_router(petals_router)
from api.mushrooms import router as mushrooms_router
app.include_router(mushrooms_router)


@app.get("/")
async def root():
    return {
        "name": "LocWarp",
        "version": APP_VERSION,
        "status": "running",
        "initial_position": app_state.get_initial_position(),
    }


@app.get("/healthz", include_in_schema=False)
async def healthz():
    """Minimal unauthenticated probe used by the Electron parent process."""
    return {"status": "ok", "version": APP_VERSION}



if __name__ == "__main__":
    # v0.2.59: enable uvicorn access logging so we can see which HTTP
    # endpoints the frontend is hitting (needed to debug the "WiFi tunnel
    # drops on USB unplug" report — we need to confirm whether the UI is
    # POSTing /wifi/tunnel/stop or something else is triggering the
    # cleanup).
    uvicorn_access = logging.getLogger("uvicorn.access")
    uvicorn_access.setLevel(logging.INFO)
    uvicorn_access.propagate = True  # route through our basicConfig handlers
    uvicorn.run("main:app", host=API_HOST, port=API_PORT, reload=False, access_log=True)
