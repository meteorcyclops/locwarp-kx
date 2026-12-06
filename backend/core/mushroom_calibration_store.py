"""Private, generated navigation profiles. Loading never starts a phone.

Only the controller's completed map -> details -> map calibration may create
a profile. No HTTP endpoint accepts a profile supplied by a client.
"""
from copy import deepcopy
import json
from pathlib import Path
import time

from services.json_safe import safe_write_json


class MushroomCalibrationStore:
    def __init__(self, path, *, validator=None):
        self.path = Path(path)
        self.validator = validator

    def _load(self):
        if not self.path.exists():
            return {}
        if self.path.is_symlink() or self.path.stat().st_size > 1024 * 1024:
            raise ValueError("calibration_store_invalid")
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if payload.get("schema_version") != 1 or not isinstance(payload.get("profiles"), dict):
                raise ValueError()
            return payload["profiles"]
        except (OSError, ValueError, AttributeError) as exc:
            # Preserve an unreadable file; never replace it with empty data.
            raise ValueError("calibration_store_invalid") from exc

    def get(self, udid):
        if not isinstance(udid, str) or not udid.strip():
            return None
        profile = self._load().get(udid.strip().casefold())
        if profile is not None and self.validator is not None:
            try:
                self.validator(profile, udid)
            except (ValueError, RuntimeError, TypeError, KeyError):
                return None
        return deepcopy(profile)

    def save(self, udid, profile):
        if not isinstance(udid, str) or not udid.strip() or len(udid) > 128:
            raise ValueError("device_target_required")
        if not isinstance(profile, dict) or not profile:
            raise ValueError("calibration_profile_invalid")
        if self.validator is not None:
            self.validator(profile, udid)
        payload = self._load()
        payload[udid.strip().casefold()] = deepcopy(profile)
        if len(payload) > 20:
            raise ValueError("calibration_device_limit")
        if not safe_write_json(self.path, {"schema_version": 1, "profiles": payload,
                                          "updated_at": time.time()}):
            raise OSError("calibration_save_failed")

    def devices(self):
        return [key for key in self._load() if self.get(key) is not None]
