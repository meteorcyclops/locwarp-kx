"""Devices the user explicitly authorized for the Mushroom Finder.

The finder used to accept exactly one hard-coded phone.  Authorization is now
an explicit, persisted user action per UDID (the original phone stays allowed
for compatibility).  Nothing here talks to a phone.
"""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path

from services.json_safe import safe_load_json, safe_write_json

_UDID_PATTERN = re.compile(r"[0-9A-Za-z-]{8,64}")
_MAX_DEVICES = 16
_LOCK = threading.Lock()


def _default_path() -> Path:
    from config import DATA_DIR
    return DATA_DIR / "mushrooms" / "authorized_devices.json"


def valid_udid(udid: object) -> bool:
    return isinstance(udid, str) and bool(_UDID_PATTERN.fullmatch(udid))


def _load(path: Path) -> list[dict]:
    data = safe_load_json(path) if path.exists() else None
    devices = data.get("devices") if isinstance(data, dict) else None
    if not isinstance(devices, list):
        return []
    return [item for item in devices
            if isinstance(item, dict) and valid_udid(item.get("udid"))][:_MAX_DEVICES]


def _legacy_udids() -> tuple[str, ...]:
    # The phone the finder originally shipped for stays allowed.
    from core.mushroom_controller import TARGET_DEVICE
    return (TARGET_DEVICE,)


def authorized_udids(path: Path | None = None) -> list[str]:
    path = path or _default_path()
    with _LOCK:
        stored = [item["udid"] for item in _load(path)]
    seen, result = set(), []
    for udid in (*_legacy_udids(), *stored):
        if udid.casefold() not in seen:
            seen.add(udid.casefold())
            result.append(udid)
    return result


def is_authorized(udid: object, path: Path | None = None) -> bool:
    if not valid_udid(udid):
        return False
    return udid.casefold() in {item.casefold() for item in authorized_udids(path)}


def authorize(udid: str, path: Path | None = None) -> list[str]:
    if not valid_udid(udid):
        raise ValueError("udid_invalid")
    path = path or _default_path()
    with _LOCK:
        devices = _load(path)
        if not any(item["udid"].casefold() == udid.casefold() for item in devices):
            if len(devices) >= _MAX_DEVICES:
                raise ValueError("too_many_devices")
            devices.append({"udid": udid, "authorized_at": time.time()})
            path.parent.mkdir(parents=True, exist_ok=True)
            if not safe_write_json(path, {"devices": devices}):
                raise OSError("authorized_devices_write_failed")
    return authorized_udids(path)


def revoke(udid: str, path: Path | None = None) -> list[str]:
    path = path or _default_path()
    with _LOCK:
        devices = [item for item in _load(path)
                   if not (isinstance(udid, str) and item["udid"].casefold() == udid.casefold())]
        path.parent.mkdir(parents=True, exist_ok=True)
        if not safe_write_json(path, {"devices": devices}):
            raise OSError("authorized_devices_write_failed")
    return authorized_udids(path)
