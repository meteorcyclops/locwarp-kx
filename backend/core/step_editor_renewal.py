"""One-click renewal of the StepEditor app's free 7-day signing.

StepEditor is a separate HealthKit app on the same iPhone.  Its renewal
already lives in an external script (``refresh_step_editor_v2.py``) that a
scheduled job also runs.  LocWarp does not re-implement it: it shows the
cached app's profile expiry and, on request, runs that same script with
``--force``.  Sharing the script keeps one renewal procedure and one lock,
so the button and the schedule can never renew at the same time.

Configuration is ``<DATA_DIR>/step_editor/renewal.json``::

    {"script": "/abs/refresh_step_editor_v2.py",
     "python": "/abs/python3.13",
     "app": "/abs/StepEditorResigned.app"}

The script's own output decides the result; only closed codes reach the UI.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

try:  # The renewal script and its lock exist only on macOS.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

from config import DATA_DIR
from core.runner_renewal import Runner, classify_build_output, profile_expiration, read_profile, run_logged

logger = logging.getLogger(__name__)

RENEW_TIMEOUT_SECONDS = 20 * 60.0
LOCK_NAME = "refresh-v2.lock"
FORCE_FLAG = "--force"
_FORCE_PATTERN = re.compile(r"""['"]--force['"]""")

ERRORS = frozenset({
    "not_configured", "script_missing", "python_missing", "force_unsupported",
    "renewal_running_elsewhere", "device_not_connected", "account_signin_required",
    "signing_failed", "build_failed", "not_extended", "entitlement_missing",
    "device_not_in_profile", "install_failed", "app_missing", "timeout",
    "cancelled", "unknown",
})


class StepEditorRenewalError(RuntimeError):
    """A renewal request that cannot start; ``code`` is one of ERRORS or
    ``renewal_in_progress``."""

    def __init__(self, code: str, *, status_code: int = 409) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


def classify_script_output(output: str) -> str:
    """Map the script's ``ERROR:``/``SKIPPED:`` text to a closed code."""
    text = output.lower()
    if "another renewal is already running" in text:
        return "renewal_running_elsewhere"
    if "not connected over usb" in text:
        return "device_not_connected"
    if "timed out" in text:
        return "timeout"
    if "healthkit" in text:
        return "entitlement_missing"
    if "does not include the expected iphone" in text:
        return "device_not_in_profile"
    if any(marker in text for marker in ("did not produce a newer", "less than five days",
                                         "profile has more than")):
        return "not_extended"
    if "cached app is missing" in text:
        return "app_missing"
    if any(marker in text for marker in ("installer exited", "not in the device app list",
                                         "apps install")):
        return "install_failed"
    if "xcodebuild" in text:
        return classify_build_output(output)
    return "unknown"


def lock_held(lock: Path) -> bool:
    """True while another process (the scheduled job) holds the script lock."""
    if fcntl is None:
        return False
    try:
        handle = lock.open("rb")
    except OSError:
        return False
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


class StepEditorRenewal:
    """Single-flight forced renewal through the external script."""

    def __init__(self, *, root: Path | None = None, run: Runner = run_logged,
                 clock: Callable[[], float] = time.time) -> None:
        self._root = root if root is not None else DATA_DIR / "step_editor"
        self._run = run
        self._clock = clock
        self._task: asyncio.Task | None = None
        self._state = "idle"
        self._error: str | None = None
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._previous_expires_at: float | None = None

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def _config(self) -> dict[str, Any]:
        try:
            value = json.loads((self._root / "renewal.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _path(self, key: str) -> Path | None:
        value = self._config().get(key)
        return Path(value) if isinstance(value, str) and os.path.isabs(value) else None

    def readiness(self) -> str | None:
        script, python = self._path("script"), self._path("python")
        if script is None or python is None or self._path("app") is None:
            return "not_configured"
        if not script.is_file():
            return "script_missing"
        if not os.access(python, os.X_OK):
            return "python_missing"
        return None

    def supports_force(self) -> bool:
        script = self._path("script")
        try:
            return script is not None and bool(_FORCE_PATTERN.search(script.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            return False

    def expires_at(self) -> float | None:
        app = self._path("app")
        profile = read_profile(app / "embedded.mobileprovision") if app is not None else None
        return profile_expiration(profile) if profile else None

    def running_elsewhere(self) -> bool:
        script = self._path("script")
        return not self.busy and script is not None and lock_held(script.parent / LOCK_NAME)

    def status(self) -> dict[str, Any]:
        unavailable = self.readiness()
        last = self._config().get("last")
        last = last if isinstance(last, dict) else {}
        return {
            "state": self._state,
            "error": self._error,
            "started_at": self._started_at,
            "finished_at": self._finished_at,
            "previous_expires_at": self._previous_expires_at,
            "expires_at": self.expires_at() if unavailable != "not_configured" else None,
            "ready": unavailable is None,
            "unavailable_reason": unavailable,
            "supports_force": unavailable is None and self.supports_force(),
            "running_elsewhere": unavailable is None and self.running_elsewhere(),
            "last_renewed_at": last.get("renewed_at") if isinstance(last.get("renewed_at"), (int, float)) else None,
        }

    async def start(self) -> dict[str, Any]:
        if self.busy:
            raise StepEditorRenewalError("renewal_in_progress")
        unavailable = self.readiness()
        if unavailable:
            raise StepEditorRenewalError(unavailable, status_code=503)
        if not self.supports_force():
            raise StepEditorRenewalError("force_unsupported", status_code=503)
        if self.running_elsewhere():
            raise StepEditorRenewalError("renewal_running_elsewhere")
        self._state, self._error = "running", None
        self._started_at, self._finished_at = self._clock(), None
        self._previous_expires_at = self.expires_at()
        self._task = asyncio.create_task(self._renew())
        return self.status()

    async def wait(self) -> None:
        if self._task is not None:
            await asyncio.shield(self._task)

    async def _renew(self) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self._clock()))
        log = self._root / "logs" / f"renew-{stamp}.log"
        try:
            code, output = await self._run(
                [str(self._path("python")), str(self._path("script")), FORCE_FLAG],
                timeout=RENEW_TIMEOUT_SECONDS, env=dict(os.environ), log=log)
            if code == 0 and "SUCCESS:" in output:
                expires = self.expires_at()
                previous = self._previous_expires_at
                if expires is None or (previous is not None and expires <= previous + 60):
                    self._finish("failed", "not_extended")
                    return
                self._save_last()
                self._finish("succeeded", None)
                logger.info("StepEditor renewal installed; profile valid for %.1f days",
                            (expires - self._clock()) / 86400)
                return
            self._finish("failed", classify_script_output(output))
        except asyncio.TimeoutError:
            self._finish("failed", "timeout")
        except asyncio.CancelledError:
            self._finish("failed", "cancelled")
            raise
        except Exception:
            logger.exception("StepEditor renewal failed unexpectedly")
            self._finish("failed", "unknown")

    def _finish(self, state: str, error: str | None) -> None:
        self._state, self._error = state, error
        self._finished_at = self._clock()
        if error:
            logger.warning("StepEditor renewal failed: %s", error)

    def _save_last(self) -> None:
        config = self._config()
        config["last"] = {"renewed_at": self._clock()}
        path = self._root / "renewal.json"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
        temporary.replace(path)


__all__ = ["ERRORS", "StepEditorRenewal", "StepEditorRenewalError", "classify_script_output", "lock_held"]
