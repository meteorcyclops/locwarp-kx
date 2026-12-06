"""Small, local-only persistence for Mushroom Finder observations.

The store deliberately has no FastAPI, device, GPS, WDA, network, or process
dependencies.  It keeps observation metadata in SQLite and optional evidence
bytes in a directory owned by the store.  Loading a checkpoint is data access
only: this module never starts a route or resumes a scan.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from typing import Any


MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_METADATA_BYTES = 512 * 1024
MAX_LIST_LIMIT = 200
MAX_CHECKPOINT_VISITED = 1_000
MAX_JSON_DEPTH = 10
MAX_JSON_ITEMS = 5_000
MAX_STRING_LENGTH = 100_000

_REVIEW_STATUSES = frozenset({"confirmed", "dismissed", "unreviewed"})
_REVIEW_ELEMENTS = frozenset({"fire", "crystal", "water", "poison", "electric"})

_RECORD_ID = re.compile(r"^[0-9a-f]{32}$")
_PATH_KEY_PARTS = frozenset({
    "path", "filepath", "file_path", "filename", "file_name",
    "image_path", "screenshot_path", "local_path", "raw_path",
})


class MushroomStoreError(ValueError):
    """A caller supplied value cannot be stored safely."""


class MushroomStoreCorruptError(MushroomStoreError):
    """The store exists but its SQLite/JSON payload is not readable."""


def _finite_number(value: Any, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise MushroomStoreError(f"{label}_invalid")
    return float(value)


def _json_copy(value: Any, *, depth: int = 0, label: str = "entry") -> Any:
    """Copy only bounded JSON values and reject path-shaped metadata.

    The input comes from a classifier/session and is not allowed to smuggle a
    local filename into a durable record.  The store intentionally rejects a
    path-like key rather than attempting to redact arbitrary nested text.
    """

    if depth > MAX_JSON_DEPTH:
        raise MushroomStoreError("metadata_too_deep")
    if value is None or isinstance(value, (str, bool, int)):
        if isinstance(value, str):
            if len(value) > MAX_STRING_LENGTH:
                raise MushroomStoreError("metadata_string_too_large")
            if value.startswith(("/", "~/", "\\\\")):
                raise MushroomStoreError("local_path_not_allowed")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise MushroomStoreError("metadata_number_invalid")
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise MushroomStoreError("binary_metadata_not_allowed")
    if isinstance(value, dict):
        if len(value) > MAX_JSON_ITEMS:
            raise MushroomStoreError("metadata_items_too_many")
        result: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            if not isinstance(raw_key, str) or not raw_key or len(raw_key) > 200:
                raise MushroomStoreError("metadata_key_invalid")
            key = raw_key.casefold()
            if key in _PATH_KEY_PARTS or key.endswith("_path") or key.endswith("_filename"):
                raise MushroomStoreError("local_path_not_allowed")
            result[raw_key] = _json_copy(raw_value, depth=depth + 1, label=f"{label}.{raw_key}")
        return result
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_JSON_ITEMS:
            raise MushroomStoreError("metadata_items_too_many")
        return [_json_copy(item, depth=depth + 1, label=label) for item in value]
    raise MushroomStoreError("metadata_type_invalid")


def _json_bytes(value: Any) -> bytes:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise MushroomStoreError("metadata_not_json") from exc
    if len(encoded) > MAX_METADATA_BYTES:
        raise MushroomStoreError("metadata_too_large")
    return encoded


def _validate_record_id(record_id: Any) -> str:
    if not isinstance(record_id, str) or not _RECORD_ID.fullmatch(record_id):
        raise MushroomStoreError("record_id_invalid")
    return record_id


def _validate_coordinate(value: Any) -> dict[str, float] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"lat", "lng"}:
        raise MushroomStoreError("coordinate_invalid")
    lat = _finite_number(value["lat"], "coordinate_lat")
    lng = _finite_number(value["lng"], "coordinate_lng")
    if not -90 <= lat <= 90 or not -180 <= lng <= 180:
        raise MushroomStoreError("coordinate_invalid")
    return {"lat": lat, "lng": lng}


def _validate_entry(entry: dict[str, Any], image_bytes: bytes | None) -> tuple[dict[str, Any], bytes | None]:
    if not isinstance(entry, dict):
        raise MushroomStoreError("entry_invalid")
    # ``user_review`` is a derived layer owned by ``review``.  Never allow a
    # caller to smuggle it into the observation payload or fingerprint.
    if any(isinstance(key, str) and key.casefold() == "user_review" for key in entry):
        raise MushroomStoreError("user_review_not_allowed")
    clean = _json_copy(copy.deepcopy(entry))
    if not isinstance(clean, dict):  # defensive; _json_copy preserves dicts
        raise MushroomStoreError("entry_invalid")

    observed_at = clean.get("observed_at", time.time())
    observed_at = _finite_number(observed_at, "observed_at")
    clean["observed_at"] = observed_at

    simulated = clean.get("simulated", False)
    if type(simulated) is not bool:
        raise MushroomStoreError("simulated_invalid")
    clean["simulated"] = simulated

    game_verified = clean.get("game_location_verified", False)
    exact_verified = clean.get("mushroom_exact_coordinates_verified", False)
    if type(game_verified) is not bool or type(exact_verified) is not bool:
        raise MushroomStoreError("verification_invalid")
    # Synthetic data may be useful for a state-machine replay, but it can
    # never carry real-world verification flags into durable history.
    clean["game_location_verified"] = bool(game_verified and not simulated)
    clean["mushroom_exact_coordinates_verified"] = bool(exact_verified and not simulated)

    if "coordinate" in clean:
        clean["coordinate"] = _validate_coordinate(clean["coordinate"])

    density_count = clean.get("density_count")
    if density_count is not None and (type(density_count) is not int or density_count < 0):
        raise MushroomStoreError("density_count_invalid")

    for key in ("outcome", "evidence_source"):
        value = clean.get(key)
        if value is None:
            clean[key] = "unknown"
        elif not isinstance(value, str) or not value.strip():
            raise MushroomStoreError(f"{key}_invalid")
        else:
            clean[key] = value.strip().casefold()

    if image_bytes is not None:
        if not isinstance(image_bytes, bytes) or not 0 < len(image_bytes) <= MAX_IMAGE_BYTES:
            raise MushroomStoreError("image_size_invalid")
    return clean, image_bytes


class MushroomObservationStore:
    """Atomic, bounded, process-safe local observation store."""

    def __init__(self, root: Path | str):
        if not isinstance(root, (Path, str)):
            raise MushroomStoreError("storage_root_invalid")
        self.root = Path(root).expanduser().resolve()
        if self.root.exists() and not self.root.is_dir():
            raise MushroomStoreError("storage_root_invalid")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.evidence_dir = self.root / "evidence"
        self.evidence_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.evidence_dir, 0o700)
        self.db_path = self.root / "observations.sqlite3"
        self._lock = threading.RLock()
        self._diagnostic_log = None
        self._initialise()

    def log_diagnostic(self, event: dict[str, Any], *, image_bytes=None) -> dict[str, Any]:
        """Local bounded trace; independent from observation history."""
        try:
            with self._lock:
                if self._diagnostic_log is None:
                    from core.mushroom_diagnostics import MushroomDiagnosticLog
                    self._diagnostic_log = MushroomDiagnosticLog(self.root / "diagnostics")
                return self._diagnostic_log.record(event, image_bytes=image_bytes)
        except Exception:
            return {"saved": False, "image_saved": False, "error": "diagnostic_write_failed"}

    def _connect(self) -> sqlite3.Connection:
        try:
            connection = sqlite3.connect(self.db_path, timeout=5.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            return connection
        except sqlite3.DatabaseError as exc:
            raise MushroomStoreCorruptError("store_corrupt") from exc

    def _initialise(self) -> None:
        existed = self.db_path.exists()
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect()
            if existed:
                check = connection.execute("PRAGMA quick_check").fetchone()
                if not check or check[0] != "ok":
                    raise MushroomStoreCorruptError("store_corrupt")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS observations (
                    record_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    repeat_index INTEGER NOT NULL,
                    repeat_of TEXT,
                    observed_at REAL NOT NULL,
                    stored_at REAL NOT NULL,
                    simulated INTEGER NOT NULL,
                    city_id TEXT,
                    outcome TEXT NOT NULL,
                    density_count INTEGER,
                    evidence_source TEXT NOT NULL,
                    game_location_verified INTEGER NOT NULL,
                    mushroom_exact_coordinates_verified INTEGER NOT NULL,
                    evidence_name TEXT,
                    evidence_sha256 TEXT,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS observations_time_idx
                    ON observations(observed_at DESC, record_id ASC);
                CREATE INDEX IF NOT EXISTS observations_fingerprint_idx
                    ON observations(fingerprint, repeat_index);
                CREATE TABLE IF NOT EXISTS observation_reviews (
                    record_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK(status IN ('confirmed', 'dismissed')),
                    element TEXT,
                    reviewed_at REAL NOT NULL,
                    source TEXT NOT NULL CHECK(source = 'user'),
                    CHECK(
                        (status = 'confirmed' AND element IN ('fire', 'crystal', 'water', 'poison', 'electric'))
                        OR (status = 'dismissed' AND element IS NULL)
                    ),
                    FOREIGN KEY(record_id) REFERENCES observations(record_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS observation_reviews_reviewed_at_idx
                    ON observation_reviews(reviewed_at DESC, record_id ASC);
                CREATE TABLE IF NOT EXISTS checkpoints (
                    slot INTEGER PRIMARY KEY CHECK(slot = 1),
                    saved_at REAL NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )
            connection.commit()
            os.chmod(self.db_path, 0o600)
        except MushroomStoreCorruptError:
            if connection is not None:
                connection.close()
            raise
        except sqlite3.DatabaseError as exc:
            if connection is not None:
                connection.close()
            raise MushroomStoreCorruptError("store_corrupt") from exc
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _record_from_row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            value = json.loads(row["payload_json"])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise MushroomStoreCorruptError("record_corrupt") from exc
        if not isinstance(value, dict):
            raise MushroomStoreCorruptError("record_corrupt")
        return value

    @staticmethod
    def _review_from_row(row: sqlite3.Row) -> dict[str, Any] | None:
        """Decode the review columns returned by an observation LEFT JOIN."""

        status = row["review_status"]
        if status is None:
            return None
        element = row["review_element"]
        reviewed_at = row["reviewed_at"]
        source = row["review_source"]
        if (
            type(status) is not str
            or status not in {"confirmed", "dismissed"}
            or source != "user"
            or type(reviewed_at) not in (int, float)
            or not math.isfinite(float(reviewed_at))
            or (
                status == "confirmed"
                and (type(element) is not str or element not in _REVIEW_ELEMENTS)
            )
            or (status == "dismissed" and element is not None)
        ):
            raise MushroomStoreCorruptError("review_corrupt")
        return {
            "status": status,
            "element": element,
            "reviewed_at": float(reviewed_at),
            "source": "user",
        }

    @staticmethod
    def _with_review(row: sqlite3.Row) -> dict[str, Any]:
        value = MushroomObservationStore._record_from_row(row)
        # The review is deliberately derived from its own table.  This also
        # prevents any legacy or externally edited payload key from becoming
        # an authoritative user annotation.
        value["user_review"] = MushroomObservationStore._review_from_row(row)
        return value

    @staticmethod
    def _validate_review_request(record_id: Any, status: Any, element: Any) -> tuple[str, str, str | None]:
        if not isinstance(record_id, str) or not _RECORD_ID.fullmatch(record_id):
            raise MushroomStoreError("review_invalid")
        if type(status) is not str or status not in _REVIEW_STATUSES:
            raise MushroomStoreError("review_invalid")
        if status == "confirmed":
            if type(element) is not str or element not in _REVIEW_ELEMENTS:
                raise MushroomStoreError("review_invalid")
        elif element is not None:
            raise MushroomStoreError("review_invalid")
        return record_id, status, element

    @staticmethod
    def _observation_is_reviewable(row: sqlite3.Row, record: dict[str, Any]) -> bool:
        """Only real phone screenshots with a valid observation point qualify."""

        if row["simulated"] != 0 or row["evidence_source"] != "phone_screenshot":
            return False
        if record.get("simulated") is not False or record.get("evidence_source") != "phone_screenshot":
            return False
        if "coordinate" not in record:
            return False
        try:
            coordinate = _validate_coordinate(record.get("coordinate"))
        except MushroomStoreError:
            return False
        return coordinate is not None

    def _write_evidence(self, record_id: str, image_bytes: bytes) -> str:
        filename = f"{record_id}.bin"
        target = self.evidence_dir / filename
        if target.exists():
            raise MushroomStoreCorruptError("evidence_collision")
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self.evidence_dir, prefix=".pending-", delete=False
            ) as stream:
                temporary = stream.name
                stream.write(image_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
            return filename
        finally:
            if temporary and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def write_label_image(self, frame_hash: str, image_bytes: bytes) -> str:
        """Keep the overview frame that label-collection boxes refer to.

        Content addressed: the name is the frame hash, which must match the
        bytes, so a record can never point at a different screenshot.
        """

        if (not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes
                or not isinstance(frame_hash, str)
                or hashlib.sha256(image_bytes).hexdigest() != frame_hash):
            raise MushroomStoreCorruptError("label_image_hash_mismatch")
        label_dir = self.root / "labels"
        label_dir.mkdir(mode=0o700, exist_ok=True)
        target = label_dir / f"{frame_hash}.bin"
        if target.exists():
            return target.name
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=label_dir, prefix=".pending-", delete=False) as stream:
                temporary = stream.name
                stream.write(bytes(image_bytes))
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
            return target.name
        finally:
            if temporary and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def append(self, entry: dict[str, Any], image_bytes: bytes | None = None) -> dict[str, Any]:
        """Append one observation and return metadata without a local path."""

        clean, image_bytes = _validate_entry(entry, image_bytes)
        image_hash = hashlib.sha256(image_bytes).hexdigest() if image_bytes is not None else None
        identity = {
            key: value
            for key, value in clean.items()
            if key not in {"observed_at", "record_id", "stored_at", "repeated_observation", "repeat_of"}
        }
        identity["evidence_sha256"] = image_hash
        fingerprint = hashlib.sha256(_json_bytes(identity)).hexdigest()
        stored_at = time.time()

        with self._lock:
            connection = self._connect()
            evidence_name: str | None = None
            created_evidence: Path | None = None
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT record_id, repeat_index FROM observations "
                    "WHERE fingerprint = ? ORDER BY repeat_index ASC LIMIT 1",
                    (fingerprint,),
                ).fetchone()
                if row is None:
                    repeat_index, repeat_of = 0, None
                else:
                    first_id = str(row["record_id"])
                    count_row = connection.execute(
                        "SELECT COALESCE(MAX(repeat_index), -1) + 1 FROM observations WHERE fingerprint = ?",
                        (fingerprint,),
                    ).fetchone()
                    repeat_index = int(count_row[0])
                    repeat_of = first_id
                base_id = fingerprint[:32]
                record_id = (
                    base_id
                    if repeat_index == 0
                    else hashlib.sha256(
                        f"{fingerprint}:repeat:{repeat_index}".encode("ascii")
                    ).hexdigest()[:32]
                )
                if image_bytes is not None:
                    evidence_name = self._write_evidence(record_id, image_bytes)
                    created_evidence = self.evidence_dir / evidence_name

                record = copy.deepcopy(clean)
                record.update({
                    "record_id": record_id,
                    "stored_at": stored_at,
                    "repeated_observation": repeat_index > 0,
                    "repeat_of": repeat_of,
                    "evidence_available": image_bytes is not None,
                    "evidence_sha256": image_hash,
                })
                payload = _json_bytes(record).decode("utf-8")
                connection.execute(
                    """INSERT INTO observations(
                        record_id, fingerprint, repeat_index, repeat_of,
                        observed_at, stored_at, simulated, city_id, outcome,
                        density_count, evidence_source, game_location_verified,
                        mushroom_exact_coordinates_verified, evidence_name,
                        evidence_sha256, payload_json
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        record_id, fingerprint, repeat_index, repeat_of,
                        record["observed_at"], stored_at, int(record["simulated"]),
                        record.get("city_id"), record["outcome"], record.get("density_count"),
                        record["evidence_source"], int(record["game_location_verified"]),
                        int(record["mushroom_exact_coordinates_verified"]), evidence_name,
                        image_hash, payload,
                    ),
                )
                connection.commit()
                result = copy.deepcopy(record)
                # Keep this derived field in the public append result so it
                # compares exactly with an immediate get/list result, while
                # leaving the observation payload itself unchanged.
                result["user_review"] = None
                return result
            except MushroomStoreError:
                connection.rollback()
                if created_evidence is not None:
                    created_evidence.unlink(missing_ok=True)
                raise
            except sqlite3.DatabaseError as exc:
                connection.rollback()
                if created_evidence is not None:
                    created_evidence.unlink(missing_ok=True)
                raise MushroomStoreCorruptError("store_write_failed") from exc
            finally:
                connection.close()

    @staticmethod
    def _validate_limit(limit: Any) -> int:
        if type(limit) is not int or not 1 <= limit <= MAX_LIST_LIMIT:
            raise MushroomStoreError("limit_invalid")
        return limit

    def list_records(
        self,
        limit: int = MAX_LIST_LIMIT,
        *,
        city_id: str | None = None,
        outcome: str | None = None,
        simulated: bool | None = None,
        since: float | None = None,
        until: float | None = None,
    ) -> list[dict[str, Any]]:
        limit = self._validate_limit(limit)
        if city_id is not None and (not isinstance(city_id, str) or not city_id.strip()):
            raise MushroomStoreError("city_id_invalid")
        if outcome is not None and (not isinstance(outcome, str) or not outcome.strip()):
            raise MushroomStoreError("outcome_invalid")
        if simulated is not None and type(simulated) is not bool:
            raise MushroomStoreError("simulated_invalid")
        since_value = _finite_number(since, "since") if since is not None else None
        until_value = _finite_number(until, "until") if until is not None else None
        if since_value is not None and until_value is not None and since_value > until_value:
            raise MushroomStoreError("time_range_invalid")

        clauses: list[str] = []
        params: list[Any] = []
        if city_id is not None:
            clauses.append("city_id = ?")
            params.append(city_id.strip())
        if outcome is not None:
            clauses.append("outcome = ?")
            params.append(outcome.strip().casefold())
        if simulated is not None:
            clauses.append("simulated = ?")
            params.append(int(simulated))
        if since_value is not None:
            clauses.append("observed_at >= ?")
            params.append(since_value)
        if until_value is not None:
            clauses.append("observed_at <= ?")
            params.append(until_value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            connection = self._connect()
            try:
                rows = connection.execute(
                    f"SELECT o.payload_json, r.status AS review_status, "
                    "r.element AS review_element, r.reviewed_at AS reviewed_at, "
                    "r.source AS review_source "
                    f"FROM observations AS o LEFT JOIN observation_reviews AS r "
                    f"ON r.record_id = o.record_id {where} "
                    "ORDER BY o.observed_at DESC, o.record_id ASC LIMIT ?",
                    (*params, limit),
                ).fetchall()
                result = []
                for row in rows:
                    result.append(self._with_review(row))
                return result
            finally:
                connection.close()

    def get(self, record_id: str) -> dict[str, Any] | None:
        record_id = _validate_record_id(record_id)
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT o.payload_json, r.status AS review_status, "
                    "r.element AS review_element, r.reviewed_at AS reviewed_at, "
                    "r.source AS review_source "
                    "FROM observations AS o LEFT JOIN observation_reviews AS r "
                    "ON r.record_id = o.record_id WHERE o.record_id = ?",
                    (record_id,),
                ).fetchone()
                return None if row is None else self._with_review(row)
            finally:
                connection.close()

    def review(self, record_id: str, *, status: str, element: str | None = None) -> dict[str, Any]:
        """Set or clear the user review layer for one real observation.

        Review metadata is intentionally kept in a separate table.  Updating
        it therefore cannot alter the original observation payload,
        fingerprint, evidence metadata, or verification flags.
        """

        record_id, status, element = self._validate_review_request(record_id, status, element)
        reviewed_at = time.time()
        with self._lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT o.payload_json, o.simulated, o.evidence_source "
                    "FROM observations AS o WHERE o.record_id = ?",
                    (record_id,),
                ).fetchone()
                if row is None:
                    raise MushroomStoreError("observation_not_found")
                record = self._record_from_row(row)
                if not self._observation_is_reviewable(row, record):
                    raise MushroomStoreError("observation_not_reviewable")

                if status == "unreviewed":
                    connection.execute(
                        "DELETE FROM observation_reviews WHERE record_id = ?",
                        (record_id,),
                    )
                    review_value = None
                else:
                    connection.execute(
                        "INSERT INTO observation_reviews(record_id, status, element, reviewed_at, source) "
                        "VALUES(?,?,?,?,?) "
                        "ON CONFLICT(record_id) DO UPDATE SET status=excluded.status, "
                        "element=excluded.element, reviewed_at=excluded.reviewed_at, source=excluded.source",
                        (record_id, status, element, reviewed_at, "user"),
                    )
                    review_value = {
                        "status": status,
                        "element": element,
                        "reviewed_at": float(reviewed_at),
                        "source": "user",
                    }
                connection.commit()
                record["user_review"] = review_value
                return copy.deepcopy(record)
            except MushroomStoreError:
                connection.rollback()
                raise
            except sqlite3.DatabaseError as exc:
                connection.rollback()
                raise MushroomStoreCorruptError("review_write_failed") from exc
            finally:
                connection.close()

    def evidence_path(self, record_id: str) -> Path | None:
        """Return a path only for evidence generated inside this store."""

        record_id = _validate_record_id(record_id)
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT evidence_name FROM observations WHERE record_id = ?",
                    (record_id,),
                ).fetchone()
            finally:
                connection.close()
        if row is None or row["evidence_name"] is None:
            return None
        name = row["evidence_name"]
        if not isinstance(name, str) or Path(name).name != name:
            raise MushroomStoreCorruptError("evidence_path_corrupt")
        candidate = (self.evidence_dir / name).resolve()
        evidence_root = self.evidence_dir.resolve()
        if candidate.parent != evidence_root:
            raise MushroomStoreCorruptError("evidence_path_corrupt")
        return candidate if candidate.is_file() else None

    def save_checkpoint(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        """Persist a stopped session candidate; never turn it into a command.

        The session owns the checkpoint schema.  The store adds a stable slot
        id and enforces ``automatic_resume=False`` so a restart can only show
        a candidate for an explicit user decision.
        """

        if not isinstance(checkpoint, dict):
            raise MushroomStoreError("checkpoint_invalid")
        payload = _json_copy(copy.deepcopy(checkpoint), label="checkpoint")
        if not isinstance(payload, dict):
            raise MushroomStoreError("checkpoint_invalid")
        automatic_resume = payload.get("automatic_resume", False)
        if type(automatic_resume) is not bool or automatic_resume is True:
            raise MushroomStoreError("automatic_resume_not_allowed")
        payload["automatic_resume"] = False
        if "visited_point_ids" in payload:
            visited_values = payload["visited_point_ids"]
            if not isinstance(visited_values, list) or len(visited_values) > MAX_CHECKPOINT_VISITED:
                raise MushroomStoreError("checkpoint_visited_invalid")
            if any(not isinstance(value, str) or not value or len(value) > 200 for value in visited_values):
                raise MushroomStoreError("checkpoint_visited_invalid")
        payload.setdefault("updated_at", time.time())
        payload["saved_at"] = time.time()
        payload["checkpoint_id"] = "mushroom-checkpoint-v1"
        encoded = _json_bytes(payload).decode("utf-8")
        with self._lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "INSERT INTO checkpoints(slot, saved_at, payload_json) VALUES(1,?,?) "
                    "ON CONFLICT(slot) DO UPDATE SET saved_at=excluded.saved_at, payload_json=excluded.payload_json",
                    (payload["saved_at"], encoded),
                )
                connection.commit()
                return copy.deepcopy(payload)
            except sqlite3.DatabaseError as exc:
                connection.rollback()
                raise MushroomStoreCorruptError("checkpoint_write_failed") from exc
            finally:
                connection.close()

    def load_checkpoint(self) -> dict[str, Any] | None:
        with self._lock:
            connection = self._connect()
            try:
                row = connection.execute(
                    "SELECT payload_json FROM checkpoints WHERE slot = 1"
                ).fetchone()
                if row is None:
                    return None
                try:
                    payload = json.loads(row["payload_json"])
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise MushroomStoreCorruptError("checkpoint_corrupt") from exc
                if (not isinstance(payload, dict)
                        or payload.get("checkpoint_id") != "mushroom-checkpoint-v1"
                        or payload.get("automatic_resume") is not False):
                    raise MushroomStoreCorruptError("checkpoint_corrupt")
                return copy.deepcopy(payload)
            finally:
                connection.close()


MushroomStore = MushroomObservationStore


__all__ = [
    "MAX_IMAGE_BYTES",
    "MAX_LIST_LIMIT",
    "MushroomObservationStore",
    "MushroomStore",
    "MushroomStoreCorruptError",
    "MushroomStoreError",
]
