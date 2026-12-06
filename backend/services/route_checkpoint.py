"""Crash-safe route checkpoint persistence.

The in-memory :class:`~core.simulation_engine.SimulationEngine` snapshot is
already useful when a Wi-Fi worker is replaced, but it disappears when the
backend or Electron process is restarted.  This module keeps the last
resumable route in a small atomic JSON file under ``~/.locwarp``.

Checkpoints are deliberately *candidates*, never commands: loading one does
not connect a phone, write a location, or start a route.  The API layer must
ask the user for an explicit confirmation before calling
``SimulationEngine.resume_from_checkpoint``.

The store is intentionally independent of FastAPI and the device manager so
it can be used by a simulation engine, recovery coordinator, and tests
without introducing an import cycle.  It accepts the existing in-memory
snapshot shape and stores a JSON-safe copy with a compact evidence trail for
the UI (route, loop/point, speed, pause, member and write sequence).
"""

from __future__ import annotations

import copy
import logging
import math
import threading
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from config import DATA_DIR
from services.json_safe import safe_load_json, safe_write_json

logger = logging.getLogger(__name__)


CHECKPOINT_SCHEMA_VERSION = 1
CHECKPOINT_FILE = DATA_DIR / "route_checkpoint.json"
_VALID_KINDS = frozenset({"navigate", "start_loop", "multi_stop", "random_walk"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _json_safe(value: Any) -> Any:
    """Convert the existing Pydantic/Enum/tuple snapshot to JSON data.

    We do not call ``model_dump`` directly because this helper also handles
    light-weight test doubles and older snapshots that contain plain tuples.
    Non-finite floats are represented as ``None`` rather than producing JSON
    that a later strict parser cannot read.
    """

    if isinstance(value, Enum):
        return _json_safe(value.value)
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _json_safe(model_dump(mode="json"))
        except TypeError:
            return _json_safe(model_dump())
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    # The snapshot should contain no arbitrary objects.  Returning a string
    # keeps persistence safe if an older caller adds a harmless scalar-like
    # value instead of making the whole route candidate unwritable.
    return str(value)


def _coordinate(value: Any) -> dict[str, float] | None:
    """Normalise a tuple/list/dict/Pydantic coordinate for display."""

    if isinstance(value, dict):
        lat, lng = value.get("lat"), value.get("lng")
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        lat, lng = value[0], value[1]
    else:
        lat = getattr(value, "lat", None)
        lng = getattr(value, "lng", None)
    try:
        lat_f, lng_f = float(lat), float(lng)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat_f) and math.isfinite(lng_f)):
        return None
    if not (-90 <= lat_f <= 90 and -180 <= lng_f <= 180):
        return None
    return {"lat": lat_f, "lng": lng_f}


def _safe_int(value: Any, default: int = 0, minimum: int | None = None) -> int:
    try:
        result = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    return result


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value or 0.0)
    except (TypeError, ValueError, OverflowError):
        result = default
    return result if math.isfinite(result) else default


def _args_summary(args: dict[str, Any]) -> dict[str, Any]:
    """Build the human-readable route/loop/speed/pause evidence fields."""

    kind = str(args.get("kind") or "")
    waypoints = args.get("waypoints")
    normalised_waypoints = []
    if isinstance(waypoints, (list, tuple)):
        for waypoint in waypoints:
            point = _coordinate(waypoint)
            if point is not None:
                normalised_waypoints.append(point)

    destination = _coordinate(args.get("dest"))
    center = _coordinate(args.get("center"))
    route = {
        "kind": kind,
        "waypoints": normalised_waypoints,
        "destination": destination,
        "center": center,
        "radius_m": args.get("radius_m"),
        "route_engine": args.get("route_engine"),
        "straight_line": bool(args.get("straight_line", False)),
    }
    # Keep the display payload small and omit empty optional values.  The
    # original args remain in ``snapshot`` for an explicit resume.
    route = {key: value for key, value in route.items() if value not in (None, [], "")}

    loop = {
        "loop": bool(args.get("loop", kind == "start_loop")),
        "lap_limit": args.get("lap_count"),
        "jump_mode": bool(args.get("jump_mode", False)),
    }
    speed = {
        "speed_kmh": args.get("speed_kmh"),
        "speed_min_kmh": args.get("speed_min_kmh"),
        "speed_max_kmh": args.get("speed_max_kmh"),
    }
    speed = {key: value for key, value in speed.items() if value is not None}
    pause = {
        "enabled": bool(args.get("pause_enabled", False)),
        "min_seconds": args.get("pause_min"),
        "max_seconds": args.get("pause_max"),
        "stop_duration": args.get("stop_duration"),
    }
    pause = {key: value for key, value in pause.items() if value is not None}
    return {"route": route, "loop": loop, "speed": speed, "pause": pause}


def make_checkpoint(
    udid: str,
    snapshot: dict[str, Any],
    *,
    state: str | None = None,
    paused_from: str | None = None,
    members: list[str] | None = None,
    reason: str | None = None,
) -> dict[str, Any] | None:
    """Create the persisted checkpoint payload from an engine snapshot."""

    if not isinstance(snapshot, dict):
        return None
    kind = str(snapshot.get("kind") or "")
    if kind not in _VALID_KINDS:
        return None
    safe_snapshot = _json_safe(copy.deepcopy(snapshot))
    if not isinstance(safe_snapshot, dict):
        return None

    raw_args = safe_snapshot.get("args")
    args = raw_args if isinstance(raw_args, dict) else {}
    session_id = str(snapshot.get("session_id") or uuid.uuid4().hex)
    revision = snapshot.get("checkpoint_revision", 0)
    revision = _safe_int(revision, minimum=0)

    current_position = _coordinate(snapshot.get("current_pos"))
    member_list = []
    for item in members or snapshot.get("members") or [udid]:
        value = str(item or "").strip()
        if value and value.lower() not in {x.lower() for x in member_list}:
            member_list.append(value)
    if not member_list:
        member_list = [str(udid)]

    summary = _args_summary({**args, "kind": kind})
    summary["point"] = {
        "segment_index": _safe_int(snapshot.get("segment_index", 0), minimum=0),
        "total_segments": _safe_int(snapshot.get("total_segments", 0), minimum=0),
        "user_waypoint_next": _safe_int(snapshot.get("user_waypoint_next", 0), minimum=0),
        "distance_traveled": _safe_float(snapshot.get("distance_traveled", 0.0)),
        "lap_count": _safe_int(snapshot.get("lap_count", 0), minimum=0),
        "random_walk_count": _safe_int(snapshot.get("random_walk_count", 0), minimum=0),
    }
    summary["pause"] = {
        **summary.get("pause", {}),
        "paused": bool(snapshot.get("paused", False) or state == "paused"),
        "paused_from": paused_from or snapshot.get("paused_from"),
    }

    return {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "checkpoint_id": str(snapshot.get("checkpoint_id") or uuid.uuid4().hex),
        "session_id": session_id,
        "revision": revision,
        "udid": str(udid),
        "created_at": str(snapshot.get("checkpoint_created_at") or _now_iso()),
        "updated_at": _now_iso(),
        "status": "candidate",
        "state": state or str(snapshot.get("state") or "navigating"),
        "reason": reason,
        "current_position": current_position,
        "position_sequence": _safe_int(snapshot.get("position_sequence", 0), minimum=0),
        "members": member_list,
        **summary,
        # The source snapshot is kept for explicit resume.  It is already
        # JSON-safe and includes all route options not shown in the summary.
        "snapshot": safe_snapshot,
    }


class RouteCheckpointStore:
    """Small atomic store of one latest candidate per UDID.

    A session id plus monotonic revision prevents a delayed write from an
    old task from overwriting a newer route.  The lock only protects this
    process; ``safe_write_json`` provides the crash-safe temp-and-replace
    boundary on disk.
    """

    def __init__(self, path: Path | str = CHECKPOINT_FILE) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._checkpoints: dict[str, dict[str, Any]] = {}
        self._load()

    @staticmethod
    def _key(udid: str) -> str:
        return str(udid or "").strip().lower()

    def _load(self) -> None:
        data = safe_load_json(self.path)
        if not isinstance(data, dict):
            return
        raw = data.get("checkpoints", data)
        if not isinstance(raw, dict):
            return
        loaded: dict[str, dict[str, Any]] = {}
        for key, value in raw.items():
            if not isinstance(value, dict):
                continue
            try:
                schema_version = int(value.get("schema_version", 0) or 0)
            except (TypeError, ValueError):
                continue
            if schema_version != CHECKPOINT_SCHEMA_VERSION:
                continue
            raw_snapshot = value.get("snapshot")
            if not isinstance(raw_snapshot, dict):
                continue
            kind = str(raw_snapshot.get("kind", ""))
            if kind not in _VALID_KINDS:
                continue
            udid = str(value.get("udid") or key).strip()
            if udid:
                loaded[self._key(udid)] = copy.deepcopy(value)
        self._checkpoints = loaded

    def _write_locked(self) -> bool:
        return safe_write_json(
            self.path,
            {"schema_version": CHECKPOINT_SCHEMA_VERSION, "checkpoints": self._checkpoints},
        )

    def save(self, checkpoint: dict[str, Any]) -> bool:
        """Persist a checkpoint unless it is older than the stored one."""

        if not isinstance(checkpoint, dict):
            return False
        udid = str(checkpoint.get("udid") or "").strip()
        key = self._key(udid)
        if not key:
            return False
        try:
            revision = int(checkpoint.get("revision", 0) or 0)
        except (TypeError, ValueError):
            revision = 0
        with self._lock:
            previous = self._checkpoints.get(key)
            if previous:
                same_session = str(previous.get("session_id")) == str(checkpoint.get("session_id"))
                try:
                    previous_revision = int(previous.get("revision", 0) or 0)
                except (TypeError, ValueError):
                    previous_revision = 0
                if same_session and revision < previous_revision:
                    return False
            self._checkpoints[key] = copy.deepcopy(_json_safe(checkpoint))
            return self._write_locked()

    def get(self, udid: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._checkpoints.get(self._key(udid))
            return copy.deepcopy(value) if value is not None else None

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [copy.deepcopy(item) for item in self._checkpoints.values()]

    def delete(self, udid: str, *, session_id: str | None = None) -> bool:
        key = self._key(udid)
        with self._lock:
            current = self._checkpoints.get(key)
            if current is None:
                return False
            if session_id is not None and str(current.get("session_id")) != str(session_id):
                return False
            del self._checkpoints[key]
            self._write_locked()
            return True

    def delete_many(self, udids: list[str]) -> list[str]:
        """Delete a set of candidates with one atomic file replacement.

        Group discard must not leave half of a strict route candidate behind
        when the JSON replacement fails.  Keep the in-memory map unchanged on
        write failure and return the stored UDIDs that were actually removed.
        """
        keys = []
        seen: set[str] = set()
        for udid in udids:
            key = self._key(udid)
            if key and key not in seen:
                seen.add(key)
                keys.append(key)
        if not keys:
            return []
        with self._lock:
            existing = {
                key: self._checkpoints[key]
                for key in keys
                if key in self._checkpoints
            }
            if not existing:
                return []
            removed = {key: self._checkpoints.pop(key) for key in existing}
            if self._write_locked():
                return [str(item.get("udid") or key) for key, item in removed.items()]
            self._checkpoints.update(removed)
            return []

    def replace_many(self, checkpoints: list[dict[str, Any]]) -> bool:
        """Atomically restore a checkpoint set after a failed group launch."""
        replacements: dict[str, dict[str, Any]] = {}
        for checkpoint in checkpoints:
            if not isinstance(checkpoint, dict):
                return False
            udid = str(checkpoint.get("udid") or "").strip()
            key = self._key(udid)
            if not key:
                return False
            replacements[key] = copy.deepcopy(_json_safe(checkpoint))
        if not replacements:
            return False
        with self._lock:
            previous = {
                key: copy.deepcopy(self._checkpoints.get(key))
                for key in replacements
            }
            self._checkpoints.update(replacements)
            if self._write_locked():
                return True
            for key, value in previous.items():
                if value is None:
                    self._checkpoints.pop(key, None)
                else:
                    self._checkpoints[key] = value
            return False

    def clear(self) -> int:
        with self._lock:
            count = len(self._checkpoints)
            if count:
                self._checkpoints.clear()
                self._write_locked()
            return count


_default_store: RouteCheckpointStore | None = None
_default_store_lock = threading.Lock()


def get_route_checkpoint_store() -> RouteCheckpointStore:
    """Return the process-wide store used by engines and API endpoints."""

    global _default_store
    if _default_store is None:
        with _default_store_lock:
            if _default_store is None:
                _default_store = RouteCheckpointStore()
    return _default_store


def reset_default_store_for_tests() -> None:
    """Clear the singleton reference; intended for isolated test patches."""

    global _default_store
    with _default_store_lock:
        _default_store = None
