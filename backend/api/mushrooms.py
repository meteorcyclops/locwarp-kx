"""Desktop-authenticated Mushroom Finder; no raw paths, commands or taps."""
from __future__ import annotations

import asyncio
import math
import time
import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from core.device_automation import automation_registry
from core.mushroom_observer import (PhoneMushroomObserver, ObservationError,
                                    inspect_screen, map_candidate_result, MAX_IMAGE_BYTES)
from core.mushroom_targets import classify_four_elements
from core.mushroom_session import MushroomFinderService, FinderError
from core.mushroom_cities import CitySeedProvider, CityDiscoveryError
from core.mushroom_planner import MAX_CITY_INPUT
from models.schemas import Coordinate, SimulationState
from config import DATA_DIR
from core.mushroom_calibration_store import MushroomCalibrationStore

router = APIRouter(prefix="/api/mushrooms", tags=["mushrooms"])
_image_lock = asyncio.Lock()
city_provider = CitySeedProvider()
MAX_CACHED_POSITION_ACK_AGE_SECONDS = 60


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    @field_validator("confirmed", check_fields=False, mode="before")
    @classmethod
    def actual_confirmation(cls, value):
        if value is not True:
            raise ValueError("confirmation_required")
        return value


class CitySeed(StrictModel):
    id: str | None = Field(default=None, max_length=80)
    name: str = Field(min_length=1, max_length=100)
    lat: float = Field(ge=-90, le=90, strict=True)
    lng: float = Field(ge=-180, le=180, strict=True)


class PlanOptions(StrictModel):
    max_cities: StrictInt = Field(default=10, ge=1, le=MAX_CITY_INPUT)
    max_points: StrictInt = Field(default=30, ge=1, le=100)
    points_per_city: StrictInt = Field(default=5, ge=1, le=5)
    offset_meters: float = Field(default=250, ge=0, le=1000, strict=True)
    offset_north_meters: float | None = Field(default=None, ge=0, le=1500, strict=True)
    max_duration_seconds: StrictInt = Field(default=600, ge=30, le=3600)


class PreviewRequest(StrictModel):
    cities: list[CitySeed] = Field(min_length=1, max_length=MAX_CITY_INPUT)
    options: PlanOptions = Field(default_factory=PlanOptions)


class StartRequest(StrictModel):
    plan_id: str = Field(min_length=1, max_length=80)
    udid: str | None = Field(default=None, min_length=1, max_length=128)
    dry_run: StrictBool = True
    confirmed: Literal[True]
    acknowledge_gps_risk: StrictBool = False
    settle_seconds: float = Field(default=5, ge=2, le=60, strict=True)
    max_unknown_streak: StrictInt = Field(default=8, ge=1, le=10)
    search_mode: Literal['radar', 'verified', 'label'] = 'verified'


class SessionRequest(StrictModel):
    session_id: str = Field(min_length=1, max_length=80)


class PhoneInspectionRequest(StrictModel):
    udid: str = Field(min_length=1, max_length=128)
    confirmed: Literal[True]


class CalibrationRefreshRequest(SessionRequest):
    confirmed: Literal[True]


class ConfirmationRequest(StrictModel):
    confirmed: Literal[True]


class CalibrationProbeRequest(CalibrationRefreshRequest):
    frame_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    candidate_index: StrictInt = Field(ge=0, le=30)


class CalibrationReturnRequest(CalibrationRefreshRequest):
    frame_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    x: float = Field(strict=True, ge=0, le=1)
    y: float = Field(strict=True, ge=0, le=1)


class RevisitRequest(PhoneInspectionRequest):
    request_id: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}$")
    record_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    acknowledge_gps_risk: StrictBool = False


class RevisitReconcileRequest(StrictModel):
    udid: str = Field(min_length=1, max_length=128)
    request_id: str = Field(pattern=r"^[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}$")


class ReviewRequest(StrictModel):
    record_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    status: Literal['confirmed', 'dismissed', 'unreviewed']
    element: Literal['fire', 'crystal', 'water', 'poison', 'electric'] | None = None
    confirmed: Literal[True]


class CityDiscoveryRequest(StrictModel):
    bounds: list[float] = Field(min_length=4, max_length=4, strict=True)
    max_cities: StrictInt = Field(default=20, ge=1, le=100)
    confirmed: Literal[True]

    @field_validator('bounds', mode='before')
    @classmethod
    def strict_bounds(cls, values):
        if type(values) is not list or any(type(x) not in (int, float) for x in values):
            raise ValueError('city_bounds_invalid')
        return values


def _state():
    from main import app_state
    return app_state


def _cached_engine(udid):
    wanted = automation_registry.key(udid)
    state = _state()
    engine = next((engine for key, engine in state.simulation_engines.items()
                   if key.casefold() == wanted), None)
    if engine is None:
        raise FinderError("device_not_connected", 409)
    return engine


async def _preflight(udid, *, for_write=True):
    from api.petals import get_petal_service
    from api.location import _assert_device_enabled
    state, engine = _state(), _cached_engine(udid)
    # This checks resting preferences, not discovery/reconnect.
    with automation_registry.write_context(udid, service._lease):
        _assert_device_enabled(udid)
    if engine.state != SimulationState.IDLE:
        raise FinderError("simulation_not_idle", 409)
    if state.device_manager._connection_for(udid) is None:
        raise FinderError("device_not_connected", 409)
    coordinator = getattr(state, "group_sync", None)
    if coordinator is not None and (getattr(coordinator, "holds_route", False)
            or getattr(coordinator, "recovery_group_id", None)
            or getattr(coordinator, "is_recovering", False)
            or getattr(coordinator, "_route_start_pending", False)):
        raise FinderError("group_recovery_or_route_held", 409)
    # A spawned handler may not have entered its non-IDLE state yet.
    if getattr(engine, "_active_task", None) is not None:
        task = engine._active_task
        if not task.done():
            raise FinderError("route_start_pending", 409)
    if engine.get_route_checkpoint() is not None:
        raise FinderError("saved_route_checkpoint_present", 409)
    petals = get_petal_service().snapshot()
    if (str(petals.get("device_udid", "")).casefold() == udid.casefold()
            and (petals.get("enabled") or petals.get("worker_running")
                 or petals.get("state") in {"starting", "stopping"})):
        raise FinderError("petal_automation_busy", 409)
    cooldown = getattr(state, "cooldown_timer", None)
    from core.mushroom_device_auth import is_authorized
    if for_write and not is_authorized(udid):
        raise FinderError("device_not_allowed", 409)
    if for_write and cooldown is not None and cooldown.enabled and cooldown.is_active and cooldown.remaining > 0:
        raise FinderError("cooldown_active", 429)


_revisit_dispatch_evidence = {}


def _cooldown_policy_signature():
    from config import COOLDOWN_TABLE
    return tuple(tuple(row) for row in COOLDOWN_TABLE)


def _revisit_cooldown_seconds(cooldown, old, point):
    """Pure pre-dispatch calculation; missing evidence is never zero."""
    if cooldown is None or not cooldown.enabled or old is None:
        return None
    from services.interpolator import RouteInterpolator
    try:
        if any(type(value) not in (int, float) or not math.isfinite(value)
               for value in (old.lat, old.lng, point['lat'], point['lng'])):
            return None
        if abs(old.lat) > 90 or abs(old.lng) > 180:
            return None
        distance = RouteInterpolator.haversine(old.lat, old.lng, point['lat'], point['lng']) / 1000.
        seconds = cooldown.calculate_cooldown(distance)
        return seconds if type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0 else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


async def _write_point(udid, point):
    """Exactly one cached-engine write. Never lazy-recover or retry GPS."""
    from api.location import _assert_device_enabled
    _assert_device_enabled(udid)
    state, engine = _state(), _cached_engine(udid)
    if engine.state != SimulationState.IDLE:
        raise FinderError("simulation_not_idle", 409)
    before, requested = engine._position_sequence, time.monotonic()
    old = engine.current_position
    cooldown = getattr(state, "cooldown_timer", None)
    request_id = point.get("revisit_request_id")
    evidence = None
    if request_id:
        evidence = {"engine": engine, "device_udid": udid, "sequence_before": before,
                    "requested": requested, "lat": point["lat"], "lng": point["lng"],
                    "cooldown_enabled": bool(cooldown is not None and cooldown.enabled),
                    "cooldown_completed": False, "cooldown_timer": cooldown,
                    "cooldown_policy": _cooldown_policy_signature(),
                    "cooldown_seconds": _revisit_cooldown_seconds(cooldown, old, point)}
        _revisit_dispatch_evidence[request_id] = evidence
    try:
        await asyncio.wait_for(engine.teleport(point["lat"], point["lng"]), 8)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise FinderError("gps_delivery_uncertain", 503) from exc
    if (_cached_engine(udid) is not engine or engine._position_sequence != before + 1
            or engine._last_position_ack_monotonic is None
            or engine._last_position_ack_monotonic < requested):
        raise FinderError("gps_ack_unverified", 503)
    ack_at = time.time() - (time.monotonic() - engine._last_position_ack_monotonic)
    cooldown = getattr(state, "cooldown_timer", None)
    if old and cooldown is not None and cooldown.enabled:
        await cooldown.start(old.lat, old.lng, point["lat"], point["lng"])
    if evidence is not None:
        evidence["cooldown_completed"] = True
    return {"gps_ack_at": ack_at, "position_sequence": engine._position_sequence}


def _revisit_ack(operation):
    evidence = _revisit_dispatch_evidence.get(operation["request_id"])
    if evidence is None:
        raise FinderError("revisit_restart_evidence_unavailable", 409)
    udid = operation["device_udid"]
    engine = _cached_engine(udid)
    position = engine.current_position
    ack, requested = engine._last_position_ack_monotonic, engine._last_position_request_monotonic
    coordinate = operation["coordinate"]
    cooldown = getattr(_state(), "cooldown_timer", None)
    same_timer = cooldown is evidence.get("cooldown_timer")
    cooldown_safe = same_timer and (evidence["cooldown_completed"] or
                     (not evidence["cooldown_enabled"] and not bool(cooldown is not None and cooldown.enabled)))
    required = evidence.get("cooldown_seconds")
    elapsed_proof_available = (same_timer and evidence["cooldown_enabled"]
        and getattr(cooldown, "enabled", False) is True
        and evidence.get("cooldown_policy") == _cooldown_policy_signature()
        and type(required) in (float, int) and math.isfinite(required) and required >= 0)
    now = time.monotonic()
    if (engine is not evidence["engine"] or evidence["device_udid"].casefold() != udid.casefold()
            or engine.state != SimulationState.IDLE
            or getattr(engine, "_active_task", None) is not None and not engine._active_task.done()
            or engine._position_sequence != evidence["sequence_before"] + 1
            or any(type(value) not in (float, int) or not math.isfinite(value) for value in (ack, requested))
            or not evidence["requested"] <= requested <= ack <= now
            or position is None or position.lat != coordinate["lat"] or position.lng != coordinate["lng"]
            or evidence["lat"] != coordinate["lat"] or evidence["lng"] != coordinate["lng"]
            or getattr(engine.location_service, "_active", None) is not True):
        raise FinderError("revisit_ack_evidence_unverified", 409)
    if not cooldown_safe:
        if not elapsed_proof_available:
            raise FinderError("revisit_ack_evidence_unverified", 409)
        if now - ack < required:
            raise FinderError("revisit_cooldown_wait_required", 409)
        # This proves only elapsed cooldown since the matched ACK. It does
        # not dismiss or replace the existing timer, nor send another GPS.
    return {"gps_ack_at": time.time() - (now - ack), "position_sequence": engine._position_sequence}


def _current_point(udid):
    engine = _cached_engine(udid)
    ack = engine._last_position_ack_monotonic
    position = engine.current_position
    now = time.monotonic()
    sequence = engine._position_sequence
    try:
        ack_valid = (type(ack) in (int, float) and math.isfinite(ack)
                     and 0 <= now - ack <= MAX_CACHED_POSITION_ACK_AGE_SECONDS)
    except (OverflowError, TypeError, ValueError):
        ack_valid = False
    if (not ack_valid or position is None
            or type(sequence) is not int or sequence < 1
            or not math.isfinite(position.lat) or not math.isfinite(position.lng)
            or abs(position.lat) > 90 or abs(position.lng) > 180
            or getattr(engine.location_service, "_active", None) is not True):
        raise FinderError("gps_position_unverified", 409)
    point = {"id": uuid.uuid4().hex, "city_id": "current", "city_name": "目前位置",
             "lat": position.lat, "lng": position.lng, "kind": "seed"}
    return point, {"gps_ack_at": time.time() - (now - ack),
                   "gps_ack_age_seconds": now - ack, "position_sequence": sequence}


def _controller(udid, profile=None):
    from core.mushroom_controller import ManagedMushroomController
    return ManagedMushroomController(udid, _state(), profile=profile)


def _validate_profile(profile, udid):
    from core.mushroom_controller import validate_navigation_profile
    return validate_navigation_profile(profile, udid)


def _observation_store():
    from core.mushroom_store import MushroomObservationStore
    return MushroomObservationStore(DATA_DIR / "mushrooms")


service = MushroomFinderService(preflight=_preflight,
    inspection_preflight=lambda udid: _preflight(udid, for_write=False),
    observer_factory=lambda udid: _controller(udid), write_point=_write_point,
    controller_factory=_controller, revisit_ack_reader=_revisit_ack,
    calibration_store=MushroomCalibrationStore(DATA_DIR / "mushrooms" / "calibration.json", validator=_validate_profile))


def _runner_lockdown(udid):
    connection = _state().device_manager._connection_for(udid)
    return getattr(connection, "lockdown", None) if connection is not None else None


from core.mushroom_runner_profile import RunnerProfileCheck  # noqa: E402

runner_profile_check = RunnerProfileCheck(_runner_lockdown)
service.runner_check = runner_profile_check


def initialize_revisit_recovery():
    from core.mushroom_revisit_journal import RevisitJournal
    if getattr(service, "_revisit_journal", None) is None:
        journal = RevisitJournal(DATA_DIR / "mushrooms")
        try:
            service.initialize_revisit_journal(journal)
        except BaseException:
            journal.close()
            raise


def _store():
    if service.store is None:
        try:
            service.store = _observation_store()
        except (ValueError, OSError) as exc:
            raise HTTPException(409, detail={"code": "mushroom_history_unavailable"}) from exc
    return service.store


async def _call(operation):
    try:
        return await operation
    except FinderError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code}) from exc
    except ObservationError as exc:
        raise HTTPException(409, detail={"code": str(exc)}) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(409, detail={"code": "mushroom_storage_or_profile_invalid"}) from exc


@router.get("/status")
async def status():
    return service.status()


@router.post("/preview")
async def preview(request: PreviewRequest):
    _store()
    return await _call(service.preview([x.model_dump(exclude_none=True) for x in request.cities],
                                      request.options.model_dump()))


@router.post('/cities')
async def discover_cities(request: CityDiscoveryRequest):
    # No query on mount, no arbitrary provider URL or raw Overpass query.
    try:
        return await city_provider.discover(request.bounds, request.max_cities)
    except CityDiscoveryError as exc:
        raise HTTPException(exc.status, detail={'code': exc.code}) from exc


class DeviceAuthorizationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    udid: str = Field(min_length=8, max_length=64, pattern=r"^[0-9A-Za-z-]+$")


@router.get("/runner-profile")
async def runner_profile(udid: str = Query(min_length=8, max_length=64, pattern=r"^[0-9A-Za-z-]+$"),
                         refresh: bool = False):
    """Read-only: when the phone controller's 7-day signature expires."""
    return await runner_profile_check(udid, refresh=refresh)


@router.get("/devices/authorized")
async def list_authorized_devices():
    from core.mushroom_device_auth import authorized_udids
    return {"udids": authorized_udids()}


@router.post("/devices/authorize")
async def authorize_device(request: DeviceAuthorizationRequest):
    """Explicit user action: allow this connected phone to run the finder."""
    from core.mushroom_device_auth import authorize
    if _state().device_manager._connection_for(request.udid) is None:
        raise HTTPException(409, detail={"code": "device_not_connected"})
    try:
        return {"udids": authorize(request.udid)}
    except ValueError as exc:
        raise HTTPException(400, detail={"code": str(exc)}) from exc
    except OSError as exc:
        raise HTTPException(503, detail={"code": "authorized_devices_write_failed"}) from exc


@router.delete("/devices/authorize")
async def revoke_device(request: DeviceAuthorizationRequest):
    from core.mushroom_device_auth import revoke
    try:
        return {"udids": revoke(request.udid)}
    except OSError as exc:
        raise HTTPException(503, detail={"code": "authorized_devices_write_failed"}) from exc


@router.post("/start")
async def start(request: StartRequest):
    # Only gesture-backed verification requires navigation calibration. Radar
    # proves fresh clear maps without taps; service.start owns its other gates.
    if (not request.dry_run and request.search_mode in ("verified", "label")
            and not service.has_calibration(request.udid)):
        raise HTTPException(409, detail={"code": "map_navigation_not_calibrated"})
    if not request.dry_run:
        _store()
    return await _call(service.start(**request.model_dump()))


@router.post("/inspect-phone")
async def inspect_phone(request: PhoneInspectionRequest):
    _store()
    return await _call(service.inspect_phone(**request.model_dump(), read_position=_current_point))


@router.post("/prepare")
async def prepare_phone(request: PhoneInspectionRequest):
    return await _call(service.prepare(**request.model_dump()))


@router.get("/frame/{session_id}")
async def calibration_frame(session_id: str):
    if session_id != service._session_id or not service._frame_bytes:
        raise HTTPException(404, detail={"code": "calibration_frame_unavailable"})
    data = service._frame_bytes
    return Response(data, media_type="image/png" if data.startswith(b"\x89PNG") else "image/jpeg",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/calibration/refresh")
async def calibration_refresh(request: CalibrationRefreshRequest):
    return await _call(service.calibration_command(request.session_id, "refresh"))


@router.post("/calibration/probe")
async def calibration_probe(request: CalibrationProbeRequest):
    return await _call(service.calibration_command(request.session_id, "probe",
        frame_hash=request.frame_hash, candidate_index=request.candidate_index))


@router.post("/calibration/return")
async def calibration_return(request: CalibrationReturnRequest):
    return await _call(service.calibration_command(request.session_id, "return",
        frame_hash=request.frame_hash, x=request.x, y=request.y))


@router.post("/calibration/manual-probe")
async def calibration_manual_probe(request: CalibrationReturnRequest):
    return await _call(service.calibration_command(request.session_id, "manual-probe",
        frame_hash=request.frame_hash, x=request.x, y=request.y))


@router.get("/history")
async def history(limit: int = Query(default=200, ge=1, le=200)):
    try:
        return {"records": _store().list_records(limit=limit), "checkpoint": _store().load_checkpoint(),
                "mushroom_exact_coordinates_verified": False}
    except (ValueError, OSError) as exc:
        raise HTTPException(409, detail={"code": "mushroom_history_unavailable"}) from exc


@router.post("/restore-plan")
async def restore_plan(request: ConfirmationRequest):
    _store()
    return await _call(service.restore_checkpoint())


@router.get("/evidence/{record_id}")
async def evidence(record_id: str):
    try:
        path = _store().evidence_path(record_id)
        if path is None:
            raise ValueError()
    except (ValueError, OSError) as exc:
        raise HTTPException(404, detail={"code": "mushroom_evidence_unavailable"}) from exc
    return FileResponse(path, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/revisit")
async def revisit(request: RevisitRequest):
    _store()
    return await _call(service.revisit(**request.model_dump(exclude_none=True)))


@router.post("/revisit/reconcile")
async def reconcile_revisit(request: RevisitReconcileRequest):
    return await _call(service.reconcile_revisit(**request.model_dump()))


@router.post('/review')
async def review(request: ReviewRequest):
    # A user report annotates one saved observation; it never changes the
    # classifier verdict, density, coordinates, notifications, or a device.
    from core.mushroom_store import MushroomStoreError
    try:
        return _store().review(request.record_id, status=request.status, element=request.element)
    except MushroomStoreError as exc:
        code = str(exc)
        allowed = {'observation_not_found', 'review_invalid', 'observation_not_reviewable'}
        raise HTTPException(404 if code == 'observation_not_found' else 409,
                            detail={'code': code if code in allowed else 'mushroom_history_unavailable'}) from exc


@router.post("/pause")
async def pause(request: SessionRequest):
    return await _call(service.pause(request.session_id))


@router.post("/resume")
async def resume(request: SessionRequest):
    return await _call(service.resume(request.session_id))


@router.post("/stop")
async def stop(request: SessionRequest):
    return await _call(service.stop(request.session_id))


@router.get("/results")
async def results():
    return {"session_id": service.status()["session_id"], "results": service.status()["results"],
            "mushroom_exact_coordinates_verified": False}


@router.post("/inspect")
async def inspect_image(request: Request, lat: float | None = None, lng: float | None = None,
                        mode: Literal['auto', 'map', 'details'] = 'auto'):
    # Raw bounded PNG/JPEG upload; never accept a local path or helper command.
    if request.headers.get("content-type", "").split(";")[0] not in {"image/png", "image/jpeg"}:
        raise HTTPException(415, detail={"code": "image_format_invalid"})
    coordinate = None
    if lat is not None or lng is not None:
        try:
            if lat is None or lng is None or not math.isfinite(lat) or not math.isfinite(lng):
                raise ValueError("coordinate_invalid")
            coordinate = Coordinate(lat=lat, lng=lng).model_dump()
        except (ValueError, TypeError):
            raise HTTPException(422, detail={"code": "coordinate_invalid"})
    if _image_lock.locked():
        raise HTTPException(409, detail={"code": "image_inspection_busy"})
    async with _image_lock:
        data = bytearray()
        try:
            async with asyncio.timeout(20):
                async for chunk in request.stream():
                    if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                        raise HTTPException(413, detail={"code": "image_size_invalid"})
                    data.extend(chunk)
        except TimeoutError as exc:
            raise HTTPException(408, detail={"code": "image_upload_timeout"}) from exc
        try:
            observation = await inspect_screen(bytes(data), mode=mode)
            result = (map_candidate_result(observation['icon_detection']) if 'icon_detection' in observation
                      else classify_four_elements(observation["ocr"], context={"source": "offline"}))
            return {**result, "simulated": False, "evidence_source": "offline_upload",
                    "coordinate": coordinate, "coordinate_basis": "user_supplied_unverified",
                    "device_udid": None, "observed_at": time.time(),
                    "screenshot_hash": observation["screenshot_hash"],
                    "image_dimensions": {"width": observation["width"], "height": observation["height"]}}
        except ObservationError as exc:
            raise HTTPException(503 if str(exc) in {"ocr_helper_unavailable", "icon_profiles_unavailable"} else 422,
                                detail={"code": str(exc)}) from exc
