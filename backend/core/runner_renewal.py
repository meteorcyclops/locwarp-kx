"""One-click renewal of the phone controller's free 7-day signing.

The WDA runner (``core.mushroom_runner_profile.RUNNER_BUNDLE_ID``) is signed
with a free Apple ID profile that SpringBoard refuses after 7 days.  Renewal
used to be a manual ``xcodebuild`` + ``devicectl`` session.  This runs the
same steps from a managed local source with fixed arguments:

1. move the Mac's cached runner profiles aside.  Xcode reuses a cached
   profile that is still valid, so renewing early changed nothing; with the
   cached profile moved aside it issued a new 7-day profile (2026-11-03);
2. ``xcodebuild build-for-testing`` with automatic signing;
3. check that the new profile expires later than the old one and lists the
   phone;
4. ``devicectl device install app`` onto the phone.

Installing replaces the runner, so a renewal never starts, and never
installs, while the petal watcher or the mushroom finder is using it.  The
only inputs are the configured team id and the managed source directory.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import plistlib
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from config import DATA_DIR
from core.mushroom_runner_profile import RUNNER_BUNDLE_ID

logger = logging.getLogger(__name__)

PRODUCT_BUNDLE_ID = RUNNER_BUNDLE_ID.removesuffix(".xctrunner")
DEFAULT_DEVELOPER_DIR = Path("/Applications/Xcode.app/Contents/Developer")
PROFILE_DIRS = (
    Path.home() / "Library" / "Developer" / "Xcode" / "UserData" / "Provisioning Profiles",
    Path.home() / "Library" / "MobileDevice" / "Provisioning Profiles",
)
PROFILE_SUFFIXES = (".mobileprovision", ".provisionprofile")
BUILD_TIMEOUT_SECONDS = 15 * 60.0
INSTALL_TIMEOUT_SECONDS = 5 * 60.0
OUTPUT_TAIL_BYTES = 16_384
TEAM_ID_PATTERN = re.compile(r"^[A-Z0-9]{10}$")
BUILT_RUNNER = Path("Build") / "Products" / "Debug-iphoneos" / "WebDriverAgentRunner-Runner.app"

# Closed vocabularies shared with the UI.
STEPS = ("preparing", "building", "installing", "verifying")
ERRORS = frozenset({
    "mac_required", "xcode_missing", "source_missing", "team_missing", "assistant_running", "mushroom_running",
    "account_signin_required", "signing_failed", "build_failed", "profile_unreadable",
    "not_extended", "device_not_in_profile", "device_unreachable", "device_locked",
    "install_failed", "timeout", "cancelled", "unknown",
})

Runner = Callable[..., Awaitable[tuple[int, str]]]


class RunnerRenewalError(RuntimeError):
    """A renewal request that cannot start; ``code`` is one of ERRORS or
    ``renewal_in_progress``."""

    def __init__(self, code: str, *, status_code: int = 409) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


class _Failure(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code if code in ERRORS else "unknown"


def read_profile(path: Path) -> dict[str, Any] | None:
    """The plist inside a provisioning profile, or None.

    The CMS envelope only signs the plist, so its XML is read in place
    without ``security cms`` or any other subprocess.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return None
    start, end = data.find(b"<?xml"), data.rfind(b"</plist>")
    if start < 0 or end < start:
        return None
    try:
        value = plistlib.loads(data[start:end + len(b"</plist>")])
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def profile_expiration(profile: Mapping[str, Any]) -> float | None:
    value = profile.get("ExpirationDate")
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)  # plist dates are UTC
        return value.timestamp()
    return None


def is_runner_profile(profile: Mapping[str, Any]) -> bool:
    entitlements = profile.get("Entitlements")
    app_id = entitlements.get("application-identifier") if isinstance(entitlements, Mapping) else None
    return isinstance(app_id, str) and "." in app_id and app_id.split(".", 1)[1] == RUNNER_BUNDLE_ID


def classify_build_output(output: str) -> str:
    text = output.lower()
    if any(marker in text for marker in ("no accounts", "no account for team", "session has expired",
                                         "please log in", "valid credentials", "requires a development team")):
        return "account_signin_required"
    if "provisioning profile" in text or "no profiles for" in text or "code signing" in text:
        return "signing_failed"
    return "build_failed"


def classify_install_output(output: str) -> str:
    text = output.lower()
    if "locked" in text:
        return "device_locked"
    if any(marker in text for marker in ("unable to locate", "no devices", "not connected", "timed out",
                                         "could not be found")):
        return "device_unreachable"
    return "install_failed"


async def run_logged(argv: list[str], *, timeout: float, env: Mapping[str, str], log: Path) -> tuple[int, str]:
    """Run one fixed command, append its output to ``log`` and return
    ``(returncode, output tail)``; kill it on timeout."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as sink:
        sink.write(("$ " + " ".join(argv) + "\n").encode())
        sink.flush()
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=sink, stderr=asyncio.subprocess.STDOUT, env=dict(env))
        try:
            code = await asyncio.wait_for(process.wait(), timeout)
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
    with log.open("rb") as source:
        source.seek(max(0, log.stat().st_size - OUTPUT_TAIL_BYTES))
        return code, source.read().decode("utf-8", "replace")


class RunnerRenewal:
    """Single-flight renewal with a status the UI can poll."""

    def __init__(self, *, root: Path | None = None, developer_dir: Path = DEFAULT_DEVELOPER_DIR,
                 profile_dirs: tuple[Path, ...] = PROFILE_DIRS, run: Runner = run_logged,
                 clock: Callable[[], float] = time.time,
                 busy: Callable[[], str | None] = lambda: None,
                 profile_refresh: Callable[[str], Awaitable[Any]] | None = None,
                 platform: str | None = None) -> None:
        self._platform = platform or sys.platform
        self._root = root if root is not None else DATA_DIR / "runner"
        self._developer_dir = developer_dir
        self._profile_dirs = profile_dirs
        self._run = run
        self._clock = clock
        self._busy = busy
        self._profile_refresh = profile_refresh
        self._task: asyncio.Task | None = None
        self._state = "idle"
        self._step: str | None = None
        self._error: str | None = None
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._expires_at: float | None = None
        self._previous_expires_at: float | None = None

    @property
    def root(self) -> Path:
        return self._root

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def _config(self) -> dict[str, Any]:
        try:
            value = json.loads((self._root / "renewal.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _team_id(self) -> str | None:
        team = self._config().get("team_id")
        return team if isinstance(team, str) and TEAM_ID_PATTERN.match(team) else None

    def readiness(self) -> str | None:
        if self._platform != "darwin":
            # The runner is built and signed with Xcode; Windows cannot renew it.
            return "mac_required"
        if not (self._developer_dir / "usr" / "bin" / "xcodebuild").exists():
            return "xcode_missing"
        if not (self._root / "source" / "WebDriverAgent.xcodeproj").is_dir():
            return "source_missing"
        if self._team_id() is None:
            return "team_missing"
        return None

    def status(self) -> dict[str, Any]:
        last = self._config().get("last")
        last = last if isinstance(last, dict) else {}
        unavailable = self.readiness()
        return {
            "state": self._state,
            "step": self._step,
            "error": self._error,
            "started_at": self._started_at,
            "finished_at": self._finished_at,
            "expires_at": self._expires_at,
            "previous_expires_at": self._previous_expires_at,
            "ready": unavailable is None,
            "unavailable_reason": unavailable,
            "last_renewed_at": last.get("renewed_at") if isinstance(last.get("renewed_at"), (int, float)) else None,
            "last_expires_at": last.get("expires_at") if isinstance(last.get("expires_at"), (int, float)) else None,
        }

    async def start(self, udid: str) -> dict[str, Any]:
        if self.busy:
            raise RunnerRenewalError("renewal_in_progress")
        unavailable = self.readiness()
        if unavailable:
            raise RunnerRenewalError(unavailable, status_code=503)
        in_use = self._busy()
        if in_use:
            raise RunnerRenewalError(in_use)
        self._state, self._step, self._error = "running", "preparing", None
        self._started_at, self._finished_at = self._clock(), None
        self._expires_at = self._previous_expires_at = None
        self._task = asyncio.create_task(self._renew(udid))
        return self.status()

    async def wait(self) -> None:
        if self._task is not None:
            await asyncio.shield(self._task)

    async def _renew(self, udid: str) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self._clock()))
        log = self._root / "logs" / f"renew-{stamp}.log"
        env = {**os.environ, "DEVELOPER_DIR": str(self._developer_dir)}
        try:
            moved = self._move_cached_profiles(stamp)
            previous = max((exp for _, _, exp in moved if exp is not None), default=None)
            self._previous_expires_at = previous
            self._step = "building"
            derived = self._root / "DerivedData"
            try:
                code, output = await self._run([
                    str(self._developer_dir / "usr" / "bin" / "xcodebuild"),
                    "-project", str(self._root / "source" / "WebDriverAgent.xcodeproj"),
                    "-scheme", "WebDriverAgentRunner", "-configuration", "Debug",
                    "-destination", "generic/platform=iOS", "-derivedDataPath", str(derived),
                    "-allowProvisioningUpdates", f"DEVELOPMENT_TEAM={self._team_id()}",
                    "CODE_SIGN_STYLE=Automatic", f"PRODUCT_BUNDLE_IDENTIFIER={PRODUCT_BUNDLE_ID}",
                    "build-for-testing",
                ], timeout=BUILD_TIMEOUT_SECONDS, env=env, log=log)
                if code != 0:
                    raise _Failure(classify_build_output(output))
            except BaseException:
                self._restore_profiles(moved)
                raise
            app = derived / BUILT_RUNNER
            profile = read_profile(app / "embedded.mobileprovision")
            expires = profile_expiration(profile) if profile else None
            if expires is None:
                raise _Failure("profile_unreadable")
            if previous is not None and expires <= previous + 60:
                raise _Failure("not_extended")
            devices = profile.get("ProvisionedDevices")
            if not isinstance(devices, list) or udid.upper() not in {str(d).upper() for d in devices}:
                raise _Failure("device_not_in_profile")
            in_use = self._busy()   # re-check right before the runner is replaced
            if in_use:
                raise _Failure(in_use)
            self._step = "installing"
            code, output = await self._run([
                "/usr/bin/xcrun", "devicectl", "device", "install", "app", "--device", udid, str(app),
            ], timeout=INSTALL_TIMEOUT_SECONDS, env=env, log=log)
            if code != 0:
                raise _Failure(classify_install_output(output))
            self._step = "verifying"
            self._save_last(expires)
            if self._profile_refresh is not None:
                try:
                    await self._profile_refresh(udid)
                except Exception:
                    logger.debug("Runner profile refresh after renewal failed", exc_info=True)
            self._expires_at = expires
            self._finish("succeeded", None)
            logger.info("Runner renewal installed; profile valid for %.1f days",
                        (expires - self._clock()) / 86400)
        except _Failure as failure:
            self._finish("failed", failure.code)
        except asyncio.TimeoutError:
            self._finish("failed", "timeout")
        except asyncio.CancelledError:
            self._finish("failed", "cancelled")
            raise
        except Exception:
            logger.exception("Runner renewal failed unexpectedly")
            self._finish("failed", "unknown")

    def _finish(self, state: str, error: str | None) -> None:
        self._state, self._error, self._step = state, error, None
        self._finished_at = self._clock()
        if error:
            logger.warning("Runner renewal failed: %s", error)

    def _move_cached_profiles(self, stamp: str) -> list[tuple[Path, Path, float | None]]:
        """Move the Mac's cached runner profiles into the managed folder."""
        moved = []
        target = self._root / "replaced-profiles" / stamp
        for folder in self._profile_dirs:
            try:
                candidates = sorted(p for p in folder.iterdir() if p.suffix in PROFILE_SUFFIXES)
            except OSError:
                continue
            for path in candidates:
                profile = read_profile(path)
                if not profile or not is_runner_profile(profile):
                    continue
                target.mkdir(parents=True, exist_ok=True)
                destination = target / path.name
                shutil.move(str(path), str(destination))
                moved.append((path, destination, profile_expiration(profile)))
        return moved

    def _restore_profiles(self, moved: list[tuple[Path, Path, float | None]]) -> None:
        for original, destination, _ in moved:
            try:
                if not original.exists() and destination.exists():
                    shutil.move(str(destination), str(original))
            except OSError:
                logger.debug("Could not restore cached profile %s", original.name, exc_info=True)

    def _save_last(self, expires: float) -> None:
        config = self._config()
        config["last"] = {"renewed_at": self._clock(), "expires_at": expires}
        path = self._root / "renewal.json"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
        temporary.replace(path)


__all__ = ["ERRORS", "PRODUCT_BUNDLE_ID", "RunnerRenewal", "RunnerRenewalError", "STEPS",
           "classify_build_output", "classify_install_output", "read_profile"]
