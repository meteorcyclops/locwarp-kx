"""Small, bounded, local-only Mushroom Finder diagnostics storage.

The caller supplies an already-filtered JSON event and, optionally, the exact
failure screenshot bytes for that event.  This module has no device, GPS,
WDA, network, logger, or application dependencies.  Every public write
failure is returned as a fixed code; raw exception text is never persisted.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import stat
import tempfile
import threading
from typing import Any


MAX_EVENT_BYTES = 32 * 1024
MAX_EVENTS_FILE_BYTES = 1 * 1024 * 1024
MAX_EVENT_BACKUPS = 3
MAX_IMAGE_BYTES = 12 * 1024 * 1024

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_MAX_DEPTH = 32
_EVENTS = "events.jsonl"
_FIRST_BIN = "first-failure.bin"
_FIRST_META = "first-failure.json"
_LATEST_BIN = "latest-failure.bin"
_LATEST_META = "latest-failure.json"
_SLOTS = (_FIRST_BIN, _FIRST_META, _LATEST_BIN, _LATEST_META)

# These codes are the only values that record() can return in ``error``.
EVENT_INVALID = "event_invalid"
EVENT_BINARY = "event_binary_not_allowed"
EVENT_NUMBER = "event_number_invalid"
EVENT_TYPE = "event_type_invalid"
EVENT_LARGE = "event_too_large"
EVENT_JSON = "event_json_invalid"
EVENT_FILE = "events_file_invalid"
EVENT_WRITE = "events_write_failed"
STORAGE = "storage_error"
SYMLINK = "symlink_skipped"
IMAGE_TYPE = "image_type_invalid"
IMAGE_EMPTY = "image_empty"
IMAGE_LARGE = "image_too_large"
HASH_MISSING = "screenshot_hash_missing"
HASH_INVALID = "screenshot_hash_invalid"
HASH_MISMATCH = "screenshot_hash_mismatch"
SESSION_INVALID = "session_id_invalid"
CAPTURED_INVALID = "captured_at_invalid"
IMAGE_WRITE = "image_write_failed"
_ERRORS = frozenset(
    {
        EVENT_INVALID,
        EVENT_BINARY,
        EVENT_NUMBER,
        EVENT_TYPE,
        EVENT_LARGE,
        EVENT_JSON,
        EVENT_FILE,
        EVENT_WRITE,
        STORAGE,
        SYMLINK,
        IMAGE_TYPE,
        IMAGE_EMPTY,
        IMAGE_LARGE,
        HASH_MISSING,
        HASH_INVALID,
        HASH_MISMATCH,
        SESSION_INVALID,
        CAPTURED_INVALID,
        IMAGE_WRITE,
    }
)


class _DiagnosticError(Exception):
    def __init__(self, code: str):
        self.code = code if code in _ERRORS else STORAGE
        super().__init__(self.code)


def _copy_json(value: Any, depth: int = 0, active: set[int] | None = None) -> Any:
    """Copy only finite, JSON-shaped values; never copy binary objects."""

    if depth > _MAX_DEPTH:
        raise _DiagnosticError(EVENT_TYPE)
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise _DiagnosticError(EVENT_NUMBER)
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise _DiagnosticError(EVENT_BINARY)
    if active is None:
        active = set()
    identity = id(value)
    if identity in active:
        raise _DiagnosticError(EVENT_TYPE)
    if isinstance(value, dict):
        active.add(identity)
        try:
            copied: dict[str, Any] = {}
            for key, item in value.items():
                if isinstance(key, (bytes, bytearray, memoryview)):
                    raise _DiagnosticError(EVENT_BINARY)
                if not isinstance(key, str):
                    raise _DiagnosticError(EVENT_TYPE)
                copied[key] = _copy_json(item, depth + 1, active)
            return copied
        finally:
            active.discard(identity)
    if isinstance(value, (list, tuple)):
        active.add(identity)
        try:
            return [_copy_json(item, depth + 1, active) for item in value]
        finally:
            active.discard(identity)
    raise _DiagnosticError(EVENT_TYPE)


def _event_line(event: Any) -> tuple[dict[str, Any], bytes]:
    if not isinstance(event, dict):
        raise _DiagnosticError(EVENT_INVALID)
    try:
        copied = _copy_json(event)
        payload = json.dumps(
            copied,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except _DiagnosticError:
        raise
    except (OverflowError, RecursionError, TypeError, UnicodeError, ValueError):
        raise _DiagnosticError(EVENT_JSON)
    if len(payload) > MAX_EVENT_BYTES:
        raise _DiagnosticError(EVENT_LARGE)
    return copied, payload + b"\n"


def _sha256_hash(event: dict[str, Any]) -> str:
    capture = event.get("capture")
    if not isinstance(capture, dict) or "screenshot_hash" not in capture:
        raise _DiagnosticError(HASH_MISSING)
    supplied = capture.get("screenshot_hash")
    if supplied is None:
        raise _DiagnosticError(HASH_MISSING)
    if not isinstance(supplied, str) or len(supplied) != 64:
        raise _DiagnosticError(HASH_INVALID)
    try:
        int(supplied, 16)
    except (TypeError, ValueError):
        raise _DiagnosticError(HASH_INVALID)
    return supplied.casefold()


def _image_metadata(event: dict[str, Any]) -> tuple[str, int | float]:
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise _DiagnosticError(SESSION_INVALID)
    capture = event.get("capture")
    captured_at = capture.get("captured_at") if isinstance(capture, dict) else None
    # Never substitute log time for capture time: that would make an old or
    # unbound image appear to be fresh device evidence.
    if type(captured_at) not in (int, float) or not math.isfinite(captured_at):
        raise _DiagnosticError(CAPTURED_INVALID)
    return session_id, captured_at


class MushroomDiagnosticLog:
    """Bounded local JSONL history plus first/latest failure screenshots."""

    def __init__(self, root: Path):
        self._lock = threading.RLock()
        self._init_error: str | None = None
        self._invalid_root = False
        try:
            self.root = Path(root)
            self._ensure_root()
        except _DiagnosticError as exc:
            self._init_error = exc.code
        except (TypeError, ValueError, OSError):
            self.root = Path(".")
            self._init_error = STORAGE
            self._invalid_root = True

    @property
    def events_path(self) -> Path:
        return self.root / _EVENTS

    @property
    def first_failure_path(self) -> Path:
        return self.root / _FIRST_BIN

    @property
    def latest_failure_path(self) -> Path:
        return self.root / _LATEST_BIN

    def record(self, event: dict, *, image_bytes: bytes | None = None) -> dict:
        with self._lock:
            if self._invalid_root:
                return self._result(False, False, STORAGE)
            try:
                clean_event, line = _event_line(event)
            except _DiagnosticError as exc:
                return self._result(False, False, exc.code)
            except Exception:
                return self._result(False, False, EVENT_JSON)

            image_error: str | None = None
            image_hash: str | None = None
            session_id: str | None = None
            captured_at: int | float | None = None
            if image_bytes is not None:
                try:
                    if not isinstance(image_bytes, bytes):
                        raise _DiagnosticError(IMAGE_TYPE)
                    if not image_bytes:
                        raise _DiagnosticError(IMAGE_EMPTY)
                    if len(image_bytes) > MAX_IMAGE_BYTES:
                        raise _DiagnosticError(IMAGE_LARGE)
                    expected = _sha256_hash(clean_event)
                    image_hash = hashlib.sha256(image_bytes).hexdigest()
                    if expected != image_hash:
                        raise _DiagnosticError(HASH_MISMATCH)
                    session_id, captured_at = _image_metadata(clean_event)
                except _DiagnosticError as exc:
                    image_error = exc.code
                except Exception:
                    image_error = STORAGE

            try:
                self._ensure_root()
                self._append_event(line)
            except _DiagnosticError as exc:
                return self._result(False, False, exc.code)
            except Exception:
                return self._result(False, False, STORAGE)

            if image_bytes is None or image_error is not None:
                return self._result(True, False, image_error)
            try:
                assert image_hash is not None and session_id is not None and captured_at is not None
                metadata = {
                    "session_id": session_id,
                    "captured_at": captured_at,
                    "hash": image_hash,
                    "event": clean_event,
                }
                self._save_image(image_bytes, metadata, session_id)
            except _DiagnosticError as exc:
                return self._result(True, False, exc.code)
            except Exception:
                return self._result(True, False, IMAGE_WRITE)
            return self._result(True, True, None)

    @staticmethod
    def _result(saved: bool, image_saved: bool, error: str | None) -> dict:
        return {
            "saved": bool(saved),
            "image_saved": bool(image_saved),
            "error": error if error in _ERRORS else (None if error is None else STORAGE),
        }

    # ---- fixed directory/files ---------------------------------------

    def _ensure_root(self) -> None:
        try:
            if os.path.lexists(self.root):
                info = os.lstat(self.root)
                if stat.S_ISLNK(info.st_mode):
                    raise _DiagnosticError(SYMLINK)
                if not stat.S_ISDIR(info.st_mode):
                    raise _DiagnosticError(STORAGE)
            else:
                self.root.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
            info = os.lstat(self.root)
            if stat.S_ISLNK(info.st_mode):
                raise _DiagnosticError(SYMLINK)
            if not stat.S_ISDIR(info.st_mode):
                raise _DiagnosticError(STORAGE)
            os.chmod(self.root, _DIR_MODE)
        except _DiagnosticError:
            raise
        except (OSError, ValueError):
            raise _DiagnosticError(STORAGE)

    def _fixed(self, path: Path) -> os.stat_result | None:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise _DiagnosticError(STORAGE)
        if stat.S_ISLNK(info.st_mode):
            raise _DiagnosticError(SYMLINK)
        if not stat.S_ISREG(info.st_mode):
            raise _DiagnosticError(STORAGE)
        if info.st_size > MAX_EVENTS_FILE_BYTES and path.name.startswith(_EVENTS):
            raise _DiagnosticError(EVENT_FILE)
        try:
            os.chmod(path, _FILE_MODE)
        except OSError:
            raise _DiagnosticError(STORAGE)
        return info

    def _read_json(self, path: Path) -> dict[str, Any] | None:
        if self._fixed(path) is None:
            return None
        fd = -1
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                raw = stream.read(MAX_EVENT_BYTES * 2 + 1)
            if len(raw) > MAX_EVENT_BYTES * 2:
                return None
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError):
            raise _DiagnosticError(STORAGE)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _atomic_write(self, path: Path, data: bytes) -> None:
        self._fixed(path)
        fd = -1
        temporary: str | None = None
        try:
            fd, temporary = tempfile.mkstemp(dir=str(self.root), prefix=".mushroom-diagnostic-")
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, _FILE_MODE)
            self._fixed(path)
            os.replace(temporary, path)
            temporary = None
            self._fixed(path)
            self._fsync_dir()
        except _DiagnosticError:
            raise
        except (OSError, ValueError, TypeError):
            raise _DiagnosticError(STORAGE)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def _fsync_dir(self) -> None:
        try:
            fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(fd)
            except OSError:
                pass
            os.close(fd)
        except OSError:
            pass

    # ---- JSONL ring ---------------------------------------------------

    def _append_event(self, line: bytes) -> None:
        active = self.events_path
        info = self._fixed(active)
        size = 0 if info is None else info.st_size
        if size + len(line) > MAX_EVENTS_FILE_BYTES:
            self._rotate_events()
            size = 0
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = -1
        start = size
        try:
            fd = os.open(active, flags, _FILE_MODE)
            descriptor_info = os.fstat(fd)
            if not stat.S_ISREG(descriptor_info.st_mode):
                raise _DiagnosticError(STORAGE)
            os.fchmod(fd, _FILE_MODE)
            start = descriptor_info.st_size
            if start > MAX_EVENTS_FILE_BYTES or start + len(line) > MAX_EVENTS_FILE_BYTES:
                raise _DiagnosticError(EVENT_FILE)
            if start:
                previous = os.pread(fd, 1, start - 1)
                if previous != b"\n":
                    raise _DiagnosticError(EVENT_FILE)
            written = os.write(fd, line)
            if written != len(line):
                os.ftruncate(fd, start)
                raise _DiagnosticError(EVENT_WRITE)
            os.fsync(fd)
        except _DiagnosticError:
            raise
        except (OSError, ValueError):
            if fd >= 0:
                try:
                    os.ftruncate(fd, start)
                except OSError:
                    pass
            raise _DiagnosticError(EVENT_WRITE)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _rotate_events(self) -> None:
        paths = {0: self.root / _EVENTS}
        paths.update({i: self.root / f"{_EVENTS}.{i}" for i in range(1, MAX_EVENT_BACKUPS + 1)})
        infos = {index: self._fixed(path) for index, path in paths.items()}
        for info in infos.values():
            if info is not None and info.st_size > MAX_EVENTS_FILE_BYTES:
                raise _DiagnosticError(EVENT_FILE)
        try:
            for index in range(MAX_EVENT_BACKUPS, 0, -1):
                source = paths[index - 1]
                destination = paths[index]
                if infos[index - 1] is not None:
                    os.replace(source, destination)
                elif infos[index] is not None:
                    os.unlink(destination)
            self._fsync_dir()
        except (OSError, ValueError):
            raise _DiagnosticError(EVENT_WRITE)

    # ---- screenshot slots --------------------------------------------

    def _slot_session(self, metadata_path: Path) -> str | None:
        payload = self._read_json(metadata_path)
        if payload is None:
            return None
        session_id = payload.get("session_id")
        digest = payload.get("hash")
        if not isinstance(session_id, str) or not session_id:
            return None
        if not isinstance(digest, str) or len(digest) != 64:
            return None
        return session_id

    def _save_image(self, image: bytes, metadata: dict[str, Any], session_id: str) -> None:
        fixed = {name: self._fixed(self.root / name) for name in _SLOTS}
        first_bin = self.root / _FIRST_BIN
        first_meta = self.root / _FIRST_META
        latest_bin = self.root / _LATEST_BIN
        latest_meta = self.root / _LATEST_META
        first_session = self._slot_session(first_meta)
        latest_session = self._slot_session(latest_meta)
        same_session = (
            first_session == session_id
            and latest_session == session_id
            and all(fixed[name] is not None for name in _SLOTS)
        )

        if not same_session:
            self._write_pair(first_bin, first_meta, image, metadata)
        self._write_pair(latest_bin, latest_meta, image, metadata)

    def _write_pair(self, binary: Path, metadata_path: Path, image: bytes, metadata: dict[str, Any]) -> None:
        try:
            encoded = json.dumps(
                metadata,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, UnicodeError, ValueError, OverflowError):
            raise _DiagnosticError(IMAGE_WRITE)
        if len(encoded) > MAX_EVENT_BYTES * 2:
            raise _DiagnosticError(IMAGE_WRITE)
        self._atomic_write(binary, image)
        self._atomic_write(metadata_path, encoded)


__all__ = [
    "MAX_EVENT_BYTES",
    "MAX_EVENTS_FILE_BYTES",
    "MAX_EVENT_BACKUPS",
    "MAX_IMAGE_BYTES",
    "MushroomDiagnosticLog",
]
