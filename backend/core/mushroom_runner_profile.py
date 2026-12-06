"""When does the phone controller's free 7-day signing profile expire?

The WDA runner (``com.example.locwarp.PetalAssistant.xctrunner``) is signed
with a free Apple ID profile.  After 7 days SpringBoard refuses to launch it
and a scan dies at startup with ``runner_signature_invalid`` -- which looked
like an app bug every week.  This reads the profiles installed on the phone
(read-only ``misagent`` CopyAll) so a scan can say so before it starts.

Read-only by construction: only ``copy_all`` is ever called.  The misagent
service can also install and remove profiles; this module never does, and
``tests/test_mushroom_runner_profile.py`` pins that.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import time
from typing import Any, Iterable, Mapping

RUNNER_BUNDLE_ID = "com.example.locwarp.PetalAssistant.xctrunner"
EXPIRING_SOON_SECONDS = 24 * 3600.0
READ_TIMEOUT_SECONDS = 5.0
CACHE_SECONDS = 600.0


def _expiration(profile: Mapping[str, Any]) -> float | None:
    value = profile.get("ExpirationDate")
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)  # plist dates are UTC
        return value.timestamp()
    return None


def _is_runner_profile(profile: Mapping[str, Any]) -> bool:
    entitlements = profile.get("Entitlements")
    app_id = entitlements.get("application-identifier") if isinstance(entitlements, Mapping) else None
    if not isinstance(app_id, str) or "." not in app_id:
        return False
    return app_id.split(".", 1)[1] == RUNNER_BUNDLE_ID


def summarize(profiles: Iterable[Mapping[str, Any]], *, now: float) -> dict[str, Any]:
    """``{status, expires_at, seconds_left}`` for the runner's newest profile.

    ``status`` is ``ok``, ``expiring`` (under a day left), ``expired`` or
    ``unknown`` (no runner profile found).  Old profiles stay installed after
    a renewal, so the latest expiration wins.
    """
    expirations = [e for p in profiles if isinstance(p, Mapping) and _is_runner_profile(p)
                   for e in [_expiration(p)] if e is not None]
    if not expirations:
        return {"status": "unknown", "reason": "runner_profile_not_found"}
    return _at(max(expirations), now)


def _at(expires_at: float, now: float) -> dict[str, Any]:
    left = expires_at - now
    status = "expired" if left <= 0 else "expiring" if left < EXPIRING_SOON_SECONDS else "ok"
    return {"status": status, "expires_at": expires_at, "seconds_left": round(left, 1)}


async def read_installed_profiles(lockdown: Any) -> list[Mapping[str, Any]]:
    """The installed provisioning profiles' plists (CopyAll only)."""
    from pymobiledevice3.services.misagent import MisagentService

    async with MisagentService(lockdown) as misagent:
        profiles = await misagent.copy_all()
    return [profile.plist for profile in profiles if isinstance(getattr(profile, "plist", None), Mapping)]


class RunnerProfileCheck:
    """Cached, bounded, never-raising runner profile status per device."""

    def __init__(self, lockdown_for, *, clock=time.time, reader=read_installed_profiles):
        self._lockdown_for = lockdown_for
        self._clock = clock
        self._reader = reader
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    async def __call__(self, udid: str, *, refresh: bool = False) -> dict[str, Any]:
        now = self._clock()
        cached = self._cache.get(udid)
        if cached is not None and not refresh and now - cached[0] < CACHE_SECONDS:
            result = cached[1]
            return _at(result["expires_at"], now) if "expires_at" in result else dict(result)
        lockdown = self._lockdown_for(udid)
        if lockdown is None:
            return {"status": "unknown", "reason": "device_not_connected"}
        try:
            profiles = await asyncio.wait_for(self._reader(lockdown), READ_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A failed read never blocks a scan; it only hides the reminder.
            return {"status": "unknown", "reason": "runner_profile_unreadable"}
        result = summarize(profiles, now=now)
        self._cache[udid] = (now, result)
        return dict(result)


__all__ = ["EXPIRING_SOON_SECONDS", "RUNNER_BUNDLE_ID", "RunnerProfileCheck", "read_installed_profiles", "summarize"]
