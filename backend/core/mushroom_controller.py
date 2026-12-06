"""Single-owner, fail-closed controller for mushroom map inspection.

The controller owns one existing ``petal_device_control.connect`` session.  It
does not write GPS, join expeditions, plant flowers, or launch an app.  Its
only allowed gestures are a candidate-map tap, a calibrated non-
participating back tap, and verified fixed map-view navigation. A calibrated
profile is required for gesture-backed verification; the radar path is
capture-only. ``prepare_frame`` and ``capture`` remain available as
capture-only readiness primitives for the in-app calibration flow.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import inspect
import logging
import math
from copy import deepcopy
from functools import lru_cache
from contextlib import asynccontextmanager
from pathlib import Path
import sys
import time
from typing import Any, Callable, Mapping

from core.mushroom_navigation import (
    ALLOWED_ELEMENT_TYPES,
    DEFAULT_BACK_REGION,
    DEFAULT_RETURN_POINT,
    MAX_FRAME_AGE_SECONDS,
    NavigationError,
    SCREEN_HEIGHT,
    SCREEN_WIDTH,
    build_draft_profile,
    bootstrap_profile,
    candidate_for_index,
    candidate_policy,
    details_anchor_evidence,
    is_calibrated,
    point_in_box,
    profile_reason,
)
from core.mushroom_observer import GAME, ObservationError, image_metadata, inspect_screen, run_image_ocr
from core.mushroom_targets import classify_four_elements
from core.mushroom_candidate_tracking import matching_candidate_index
from core.mushroom_map_view import map_view_evidence


TARGET_DEVICE = "00008000-0000000000000001"
_DEFAULT_OCR = "locwarp-petal-ocr"
EMPTY_MAP_SETTLE_SECONDS = 15
# Recording 7026f471: a capture is ~0.3 s + 0.25 s analysis, and the 2 s
# idle between polls was the largest remaining cost per point.  With 0.4 s
# idle a poll lands about every 0.95 s.
EMPTY_MAP_POLL_SECONDS = 0.25
EMPTY_MAP_MAX_POLLS = 20
# Reviewed history: element candidates were visible at the first capture
# (~5.5 s after the GPS ACK) in 80% of frames and by 10.4 s at the latest.
# Anchored map objects (regular mushrooms included) load with them, so an
# unchanged, non-empty anchor set on a refreshed map ends the wait early.
EMPTY_MAP_ANCHOR_SETTLED_SECONDS = 7.0
# Mushrooms can appear one by one; require the anchor set to stay unchanged
# this long.  Recording 1d626038: in 21 of 25 reloads the count never changed
# after the first anchors appeared; the rest changed within 1.4 s.
EMPTY_MAP_ANCHOR_STABLE_SECONDS = 2.0
# Radar only: a capture may rely on the previous capture's post-screenshot
# foreground check when it is this recent, so each screenshot is still
# bracketed by two passing checks (recording 1d626038: ~0.17 s per poll).
PRE_CAPTURE_CHECK_REUSE_SECONDS = 1.0
# Radar only: after this long past the ACK the old map is gone (anchors
# reappear 9.4-11.3 s after the ACK), so consecutive sparse frames are the
# new place, not loading.  Before GPS there is no loading to wait for.
SPARSE_DECIDE_AFTER_ACK_SECONDS = 11.0
SPARSE_DECIDE_FRAMES = 3
# Radar: the stable, clear map that ended a verified observation is the
# pre-GPS proof for the next point when it is this recent (recording
# 1886ea50: two fresh captures here cost ~6 s per point).
PRE_GPS_REUSE_SECONDS = 8.0
# Includes candidate refresh, text confirmation and verified return. A timeout
# never authorizes a gesture replay or another location write.
VERIFIED_CANDIDATE_TIMEOUT_SECONDS = 45.0
# Radar is read-only, so its controller connection/foreground preparation must
# not consume the entire scan budget when WDA never becomes ready.  Verified
# scans deliberately retain the historical outer/session-owned timeout.
RADAR_CONTROLLER_STARTUP_TIMEOUT_SECONDS = 90.0
CAPTURE_READ_RETRY_CODES = {
    "controller_check_failed", "status_not_ready", "invalid_wda_response",
    "invalid_wda_value", "wda_request_failed", "screenshot_timeout",
    "screenshot_failed", "foreground_frame_unverified",
}
# The session owner can retry these failures without replaying a gesture.  The
# radar path re-raises them so its 45-second read-only retry budget remains
# authoritative; uncertain POST results are deliberately absent.
RADAR_READ_RETRY_CODES = {
    "controller_check_failed", "status_not_ready", "invalid_wda_response",
    "invalid_wda_value", "wda_request_failed", "existing_controller_required",
    "screenshot_timeout", "screenshot_failed", "foreground_frame_unverified",
    "map_frame_not_stable",
    "screenshot_blank", "device_locked_or_unknown",
}
LOGGER = logging.getLogger(__name__)


def _blank_screenshot(data: bytes) -> bool:
    """Identify an unusable black capture, without inferring phone lock state.

    image_metadata owns decoding/size validation before this diagnostic.
    A dark map with visible controls is not an all-black screenshot.
    """
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as image:
            return all(high <= 2 for _low, high in image.convert("RGB").getextrema())
    except (OSError, ValueError):
        # Keep this diagnostic separate from the authoritative decode gate.
        return False


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _manual_patch_signature(image_bytes: Any, x: float, y: float) -> tuple[Any, ...] | None:
    """Reduce a selected map patch to a comparison signature.

    Real DVT frames are decoded and reduced to a quantized patch.  The
    deterministic byte fallback keeps hardware-free fixtures useful while
    still requiring the exact selected frame bytes to agree.
    """

    try:
        from PIL import Image, ImageStat

        with Image.open(io.BytesIO(bytes(image_bytes))) as opened:
            image = opened.convert("RGB")
            width, height = image.size
            half_width = max(2, round(width * 0.055))
            half_height = max(2, round(height * 0.045))
            cx, cy = round(float(x) * width), round(float(y) * height)
            left = max(0, min(width - 1, cx - half_width))
            top = max(0, min(height - 1, cy - half_height))
            right = min(width, max(left + 1, cx + half_width))
            bottom = min(height, max(top + 1, cy + half_height))
            patch = image.crop((left, top, right, bottom)).resize((16, 12))
            if max(ImageStat.Stat(patch).stddev) < 3:
                return None
            quantized = tuple(channel // 16 for channel in patch.tobytes())
            # A flat patch is usually a blank/loading/UI sample, not a
            # visible mushroom.  Keep this as a low-cost evidence gate.
            if len(set(quantized)) <= 1:
                return None
            return ("pixel", *quantized)
    except Exception:
        # The production screenshot path is a valid PNG/JPEG.  A fallback is
        # intentionally exact and therefore cannot hide a changed frame.
        try:
            return ("raw", hashlib.sha256(bytes(image_bytes) + f"@{x:.6f},{y:.6f}".encode()).hexdigest())
        except Exception:
            return None


def _manual_patch_distance(first: tuple[Any, ...] | None, second: tuple[Any, ...] | None) -> float | None:
    """Return a normalized local-patch distance; ``None`` means unusable."""

    if first is None or second is None or not first or not second or first[0] != second[0]:
        return None
    if first[0] == "raw":
        return 0.0 if first == second else 1.0
    if len(first) != len(second) or len(first) <= 1:
        return None
    try:
        return sum(abs(int(a) - int(b)) for a, b in zip(first[1:], second[1:])) / (15.0 * (len(first) - 1))
    except (TypeError, ValueError, OverflowError):
        return None


def _map_signature(data):
    if not isinstance(data, bytes):
        return None
    return _cached_map_signature(data)


@lru_cache(maxsize=4)
def _cached_map_signature(data):
    """Low-resolution spatial colour layout, excluding fixed phone controls.

    Compared by distance, never by exact hash: petals and mushroom sprites
    animate even when the geographic camera remains stationary.
    Four immutable images are retained in memory only. Repeated stability,
    fingerprint and refresh checks reuse the exact calculation, not a prior
    frame's capture timestamp or a different image's result.
    """
    try:
        from PIL import Image, ImageFilter
        with Image.open(io.BytesIO(data)) as opened:
            image = opened.convert("RGB")
            width, height = image.size
            image = image.crop((int(width*.06), int(height*.16), int(width*.94), int(height*.80)))
            return image.filter(ImageFilter.GaussianBlur(4)).resize((24, 32)).tobytes()
    except Exception:
        return None


def _map_distance(first, second):
    a, b = _map_signature(first.get("image_bytes", b"")), _map_signature(second.get("image_bytes", b""))
    if a is not None and b is not None and len(a) == len(b):
        return sum(abs(x-y) for x, y in zip(a, b)) / (255 * len(a))
    # Non-image unit fixtures are not accepted by production image_metadata.
    return 0.0 if ManagedMushroomController._map_fingerprint(first) == ManagedMushroomController._map_fingerprint(second) else 1.0


# Check failures whose closed cause (petal error_code) means the phone link
# itself is gone.  Radar run 93c7fc8f lost its tunnel and spent 45 s
# re-reading a dead link as a generic controller_check_failed.
CONNECTION_LOST_CAUSES = frozenset({"connection_lost", "connection_refused", "device_not_found",
                                    "relay_unavailable"})


def _controller_error_code(exc: BaseException) -> str:
    """The closed petal error code for ``exc`` (never its message)."""
    try:
        _scripts_path()
        from petal_controller_transport import error_code
        code = error_code(exc)
    except Exception:
        return "unknown"
    return code if isinstance(code, str) and len(code) <= 40 else "unknown"


def _scripts_path() -> str:
    path = str(Path(__file__).resolve().parents[2] / "scripts")
    if path not in sys.path:
        sys.path.insert(0, path)
    return path


def _connection_for(app_state: Any, udid: str) -> Any:
    manager = getattr(app_state, "device_manager", None)
    method = getattr(manager, "_connection_for", None)
    return method(udid) if callable(method) else None


def _connection_udid(connection: Any) -> str | None:
    value = getattr(connection, "udid", None)
    return value if isinstance(value, str) else None


def _same_udid(left: Any, right: Any) -> bool:
    """Treat UUID hex-letter casing as presentation, not identity."""

    return (
        isinstance(left, str)
        and isinstance(right, str)
        and bool(left)
        and bool(right)
        and left.casefold() == right.casefold()
    )


def _frame_context(*, udid: str, point: Any, epoch: Any, gps_ack_at: Any, captured_at: float) -> dict[str, Any]:
    return {
        "source": "phone",
        "device_udid": udid,
        "expected_udid": udid,
        "location_epoch": epoch,
        "expected_epoch": epoch,
        "captured_at": captured_at,
        "gps_ack_at": gps_ack_at,
        "app_verified": True,
        "scan_point": deepcopy(point),
    }


def validate_navigation_profile(profile: Any, udid: str) -> dict[str, Any]:
    """Return a copied calibrated profile or raise a closed profile error."""

    reason = profile_reason(
        profile,
        udid=udid,
        logical_size=(SCREEN_WIDTH, SCREEN_HEIGHT),
        require_calibrated=True,
    )
    if reason is not None:
        raise ObservationError(reason)
    return deepcopy(profile)


class MushroomControllerError(ObservationError):
    """Closed controller/navigation failure."""

    def __init__(self, code: str, *, diagnostics: Mapping[str, Any] | None = None):
        self.diagnostics = dict(diagnostics or {})
        super().__init__(code)


def _closed_controller_fault(exc: BaseException) -> MushroomControllerError:
    """Preserve only finite controller telemetry safe for the UI."""

    allowed_keys = {
        "controller_stage",
        "controller_error",
        "controller_transport",
        "controller_elapsed_seconds",
        "controller_wait_reason",
        "controller_last_error",
    }
    raw = getattr(exc, "diagnostics", None)
    diagnostics: dict[str, Any] = {}
    if isinstance(raw, Mapping):
        for key in allowed_keys:
            value = raw.get(key)
            if isinstance(value, str) and len(value) <= 80:
                diagnostics[key] = value
            elif isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                diagnostics[key] = float(value)
    known_codes = {
        "runner_exited",
        "runner_missing",
        "testmanagerd_unavailable",
        "runner_signature_invalid",
        "device_not_found",
        "connection_refused",
        "connection_lost",
        "permission_denied",
        "existing_session_do_not_replace",
        "uncalibrated_screen",
        "identity_mismatch",
        "device_locked_or_unknown",
        "active_app_mismatch",
    }
    code = str(exc) if str(exc) in known_codes else diagnostics.get("controller_error")
    if code not in known_codes:
        code = "controller_unavailable"
    return MushroomControllerError(code, diagnostics=diagnostics)


def _copy_controller_diagnostics(target: dict[str, Any], raw: Any) -> None:
    """Copy only closed controller telemetry from a failed startup/check."""

    if not isinstance(raw, Mapping):
        return
    stages = {"native_tunnel", "identity", "controller_probe", "runner_config", "runner_start",
              "runner_wait", "wda_ready", "foreground", "session", "screen", "ready", "cleanup"}
    errors = {"timeout", "device_not_found", "runner_missing", "runner_exited", "connection_refused",
              "connection_lost", "permission_denied", "invalid_response", "empty_response",
              "relay_unavailable", "testmanagerd_unavailable", "runner_signature_invalid", "unknown"}
    waits = {"waiting_for_game_foreground", "waiting_for_device_unlock", "active_app_mismatch",
             "device_locked_or_unknown", "status_not_ready", "invalid_wda_response", "invalid_wda_value",
             "runner_exited", "wda_request_failed"}
    for key, allowed in (("controller_stage", stages), ("controller_error", errors),
                         ("controller_last_error", errors), ("controller_wait_reason", waits)):
        value = raw.get(key)
        if isinstance(value, str) and value in allowed:
            target[key] = value
    transport = raw.get("controller_transport")
    if isinstance(transport, str) and transport in {"native_rsd", "wifi_worker_rsd"}:
        target["controller_transport"] = transport
    elapsed = raw.get("controller_elapsed_seconds")
    if _finite(elapsed):
        target["controller_elapsed_seconds"] = float(elapsed)


@asynccontextmanager
async def _default_connect(udid: str, ocr_path: Path, **kwargs: Any):
    _scripts_path()
    from petal_device_control import connect

    # The application supervisor owns the outer budget.  Passing ``None`` is
    # the explicit petal contract for a long-lived controller; each constituent
    # device/WDA operation remains individually bounded inside ``connect``.
    kwargs.setdefault("budget", None)
    async with connect(udid, ocr_path, **kwargs) as device:
        yield device


class ManagedMushroomController:
    """Own one iPhone WDA/DVT session and a guarded mushroom navigation flow.

    ``connect_factory`` is intentionally keyword-only and test-oriented; the
    public production constructor remains ``(udid, app_state, profile=None)``.
    A factory must return an async context manager yielding a PetalDevice-like
    object with ``check()``, ``screen.get_screenshot()``, ``client`` and
    ``session``.  No factory is needed in production.
    """

    def __init__(
        self,
        udid: str,
        app_state: Any,
        profile: Mapping[str, Any] | None = None,
        *,
        connect_factory: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.udid = udid
        self.app_state = app_state
        self.profile = deepcopy(profile) if isinstance(profile, Mapping) else profile
        self._connect_factory = connect_factory
        self._clock = clock or time.time
        self._context: Any = None
        self._device: Any = None
        self._connection: Any = None
        self._entered = False
        self._action_blocked = False
        self._view = "unknown"
        self._last_frame: dict[str, Any] | None = None
        self._last_check_ok_at: float | None = None
        self._last_map_frame: dict[str, Any] | None = None
        self._last_details_frame: dict[str, Any] | None = None
        self._before_move_fingerprint: str | None = None
        self._before_move_frame_hash: str | None = None
        self._foreground_recovered_at = 0.
        self._tap_attempts = 0
        self._stop_event = asyncio.Event()
        # The session owner sets this for a radar scan before entering the
        # controller.  It is an explicit read-only hint, not a capability to
        # bypass the frame/identity gates below.
        self.read_only_scan = False
        # Set by the session owner for a label-collection scan: the verified
        # gesture path opens every anchored object (regular ones included)
        # to read its card title.  It never widens any other gate.
        self.label_collection = False
        # Optional mushroom_flight_recorder.FlightRecorder, set by the session.
        self.recorder = None
        self._radar_clear_frame: dict[str, Any] | None = None
        self.cleanup_verified = True
        self._cleanup_failed = False
        # Keep the last bounded candidate-recovery decision available to the
        # session recorder.  It contains only finite, non-sensitive evidence
        # (never screenshots or OCR payloads) so a fail-closed stop explains
        # which gate rejected continuation instead of collapsing to one
        # generic ``candidate_map_recovery_unverified`` line.
        self._last_candidate_recovery_diagnostics: dict[str, Any] = {}
        self.diagnostics: dict[str, Any] = {}

    def _report_connection(self, values: Mapping[str, Any]) -> None:
        for key in ("controller_stage", "controller_transport", "controller_wait_reason", "controller_elapsed_seconds"):
            value = values.get(key)
            if value is None or isinstance(value, str) and len(value) <= 80 or _finite(value):
                self.diagnostics[key] = value

    @property
    def capture_only(self) -> bool:
        return profile_reason(self.profile, udid=self.udid) is not None

    @property
    def calibrated(self) -> bool:
        return is_calibrated(self.profile, udid=self.udid)

    def request_stop(self) -> None:
        self._stop_event.set()

    async def stop(self) -> None:
        self.request_stop()

    async def __aenter__(self) -> "ManagedMushroomController":
        if not _same_udid(self.udid, TARGET_DEVICE):
            from core.mushroom_device_auth import is_authorized
            if not is_authorized(self.udid):
                raise MushroomControllerError("device_not_allowed")
        self._connection = _connection_for(self.app_state, self.udid)
        if self._connection is not None and not _same_udid(_connection_udid(self._connection), self.udid):
            raise MushroomControllerError("device_identity_unverified")
        if hasattr(getattr(self.app_state, "device_manager", None), "_connection_for") and self._connection is None:
            raise MushroomControllerError("device_not_connected")

        try:
            async def enter_and_check() -> None:
                """Enter the borrowed connection and perform the first read-only check."""

                if self._connect_factory is not None:
                    value = self._connect_factory(self.udid, self.app_state, self.profile)
                    if inspect.isawaitable(value):
                        value = await value
                    self._context = value
                else:
                    from core.petal_service import resolve_ocr_path

                    ocr_path = resolve_ocr_path()
                    if ocr_path is None:
                        raise MushroomControllerError("ocr_helper_unavailable")
                    relay_kwargs: dict[str, Any] = {}
                    try:
                        from api.device import get_wifi_controller_relay

                        relay = get_wifi_controller_relay(self.udid)
                    except Exception:
                        relay = None
                    if isinstance(relay, Mapping):
                        values = (relay.get("relay_socket"), relay.get("rsd_address"), relay.get("rsd_port"))
                        if all(value is not None for value in values):
                            relay_kwargs = {
                                "relay_socket": values[0],
                                "rsd_address": values[1],
                                "rsd_port": values[2],
                            }
                    self._context = _default_connect(self.udid, ocr_path,
                        report=self._report_connection, **relay_kwargs)
                if self._context is None or not hasattr(self._context, "__aenter__"):
                    raise MushroomControllerError("controller_context_invalid")
                self._device = await self._context.__aenter__()
                self._entered = True
                self.cleanup_verified = False
                await self.check()

            if self.read_only_scan:
                try:
                    await asyncio.wait_for(
                        enter_and_check(),
                        timeout=RADAR_CONTROLLER_STARTUP_TIMEOUT_SECONDS,
                    )
                except TimeoutError as exc:
                    diagnostics = {"controller_wait_reason": "controller_startup_timeout"}
                    self.diagnostics.update(diagnostics)
                    raise MushroomControllerError(
                        "controller_startup_timeout", diagnostics=diagnostics
                    ) from exc
            else:
                await enter_and_check()
            return self
        except BaseException as exc:
            try:
                await self._close_context()
            except BaseException:
                # Preserve the startup cause and expose cleanup status on the
                # controller; never replace a runner/WDA diagnostic with a raw
                # close exception.
                self.cleanup_verified = False
            if isinstance(exc, MushroomControllerError):
                _copy_controller_diagnostics(self.diagnostics, exc.diagnostics)
                raise
            if isinstance(exc, (ObservationError, asyncio.CancelledError)):
                raise
            fault = _closed_controller_fault(exc)
            _copy_controller_diagnostics(self.diagnostics, fault.diagnostics)
            raise fault from exc

    async def _close_context(self) -> None:
        # An async-generator context can become exhausted even when its exit
        # failed. Re-entering that exit is not proof that owned resources died.
        if self._cleanup_failed:
            raise MushroomControllerError("controller_cleanup_unverified")
        context = self._context
        try:
            if context is not None and hasattr(context, "__aexit__"):
                await context.__aexit__(None, None, None)
            self._context = None
            self.cleanup_verified = True
        except BaseException:
            self.cleanup_verified = False
            self._cleanup_failed = True
            raise
        finally:
            self._device = None
            self._entered = False

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            await self._close_context()
        except BaseException as error:
            self.diagnostics["cleanup_error"] = "controller_cleanup_unverified"
            if exc is not None:
                # Let the original body exception propagate. Cleanup remains
                # independently failed and the service must keep its lease.
                return
            raise MushroomControllerError("controller_cleanup_unverified") from error

    async def check(self) -> None:
        try:
            await self._check_once()
        except MushroomControllerError as exc:
            if str(exc) != "active_app_mismatch":
                raise
            await self._recheck_foreground()

    async def _foreground_snapshot(self) -> dict[str, Any]:
        """Diagnostic GET after a mismatch, not evidence of its original value."""
        snapshot: dict[str, Any] = {"sampled_at": self._clock(), "timing": "after_mismatch"}
        client = getattr(self._device, "client", None)
        request = getattr(client, "_request_json", None)
        if not callable(request):
            return {**snapshot, "available": False}
        try:
            response = await asyncio.wait_for(request("GET", "/wda/activeAppInfo", None), 1.)
            value = response.get("value") if isinstance(response, Mapping) else None
            bundle = value.get("bundleId") if isinstance(value, Mapping) else None
            if (isinstance(bundle, str) and 0 < len(bundle) <= 160
                    and all(char.isascii() and (char.isalnum() or char in ".-_") for char in bundle)):
                return {**snapshot, "available": True, "bundle_id": bundle}
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        return {**snapshot, "available": False}

    async def _recheck_foreground(self) -> None:
        """Wait read-only for the exact game instead of ending the scan.

        ``activeAppInfo`` briefly reports SpringBoard during some otherwise
        healthy map refreshes.  Keep the owned scan alive until two new
        consecutive checks verify the game again.  The session time budget
        and explicit cancellation remain the bounds; this loop never writes
        GPS, taps, launches an app, or replays an action.
        """
        record: dict[str, Any] = {"started_at": self._clock(), "reads_only": True,
            "recovered": False, "checks": [], "attempt_count": 0}
        self.diagnostics["foreground_recheck"] = record
        self.diagnostics["controller_wait_reason"] = "checking_game_foreground"
        try:
            if self._stop_event.is_set():
                raise MushroomControllerError("action_blocked")
            record["snapshot"] = await self._foreground_snapshot()
            consecutive = 0
            while True:
                if self._stop_event.is_set():
                    raise MushroomControllerError("action_blocked")
                await asyncio.sleep(.75)
                try:
                    await self._check_once()
                except MushroomControllerError as exc:
                    check = {"checked_at": self._clock(), "result": str(exc)}
                    record["attempt_count"] += 1
                    record["checks"] = [*record["checks"], check][-12:]
                    if str(exc) != "active_app_mismatch":
                        raise
                    consecutive = 0
                else:
                    check = {"checked_at": self._clock(), "result": "game_verified"}
                    record["attempt_count"] += 1
                    record["checks"] = [*record["checks"], check][-12:]
                    consecutive += 1
                    if consecutive >= 2:
                        if self._stop_event.is_set():
                            raise MushroomControllerError("action_blocked")
                        record["recovered"] = True
                        self._foreground_recovered_at = self._clock()
                        self.diagnostics["controller_wait_reason"] = None
                        return
        finally:
            record["finished_at"] = self._clock()
            if not record["recovered"]:
                last = record["checks"][-1]["result"] if record["checks"] else "active_app_mismatch"
                self.diagnostics["controller_wait_reason"] = "active_app_mismatch" if last == "game_verified" else last

    def _assert_connection_binding(self) -> None:
        # A successful await can outlive a disconnect/reconnect. Recheck the
        # exact connection as well as UDID before trusting its response.
        if not self._entered or self._device is None:
            raise MushroomControllerError("controller_not_ready")
        if self._connection is not None:
            current = _connection_for(self.app_state, self.udid)
            if current is not self._connection:
                raise MushroomControllerError("device_connection_changed")
            if not _same_udid(_connection_udid(current), self.udid):
                raise MushroomControllerError("device_identity_unverified")

    async def _check_once(self) -> None:
        self._assert_connection_binding()
        checker = getattr(self._device, "check", None)
        if callable(checker):
            try:
                await checker()
            except (ObservationError, asyncio.CancelledError):
                raise
            except BaseException as exc:
                allowed = {"active_app_mismatch", "device_locked_or_unknown", "status_not_ready",
                    "invalid_wda_response", "invalid_wda_value", "runner_exited", "wda_request_failed"}
                code = str(exc) if str(exc) in allowed else "controller_check_failed"
                details: dict[str, Any] = {}
                if code == "controller_check_failed":
                    # Keep the closed cause: a stop must say what failed even
                    # after the backend log has rotated.
                    cause = _controller_error_code(exc)
                    details["controller_error"] = cause
                    self.diagnostics["controller_error"] = cause
                    if cause in CONNECTION_LOST_CAUSES:
                        code = "connection_lost"
                self.diagnostics["controller_wait_reason"] = code
                details["controller_wait_reason"] = code
                if code == "runner_exited":
                    details["controller_error"] = "runner_exited"
                    last_error = getattr(exc, "last_error", None)
                    if isinstance(last_error, str):
                        details["controller_last_error"] = last_error
                    _copy_controller_diagnostics(self.diagnostics, details)
                raise MushroomControllerError(code, diagnostics=details) from exc
            self._assert_connection_binding()
            return
        client = getattr(self._device, "client", None)
        if client is None or not callable(getattr(client, "_request_json", None)):
            raise MushroomControllerError("controller_check_unavailable")
        try:
            async def get(path: str) -> Any:
                result = await asyncio.wait_for(client._request_json("GET", path, None), 5)
                if not isinstance(result, Mapping) or "value" not in result:
                    raise MushroomControllerError("controller_response_invalid")
                return result["value"]

            if await get("/wda/locked") is not False:
                raise MushroomControllerError("device_locked_or_unknown")
            active = await get("/wda/activeAppInfo")
            if not isinstance(active, Mapping) or active.get("bundleId") != GAME:
                raise MushroomControllerError("active_app_mismatch")
            self._assert_connection_binding()
        except (MushroomControllerError, asyncio.CancelledError):
            raise
        except BaseException as exc:
            raise MushroomControllerError("existing_controller_required") from exc

    def _point_epoch_ack(self, frame: Mapping[str, Any], point: Any, epoch: Any, gps_ack_at: Any) -> tuple[Any, Any, Any]:
        context = frame.get("context")
        if not isinstance(context, Mapping):
            raise MushroomControllerError("frame_binding_unverified")
        if context.get("source") != "phone" or not _same_udid(context.get("device_udid"), self.udid):
            raise MushroomControllerError("frame_binding_unverified")
        if not _same_udid(context.get("expected_udid"), self.udid) or context.get("app_verified") is not True:
            raise MushroomControllerError("frame_binding_unverified")
        if epoch is not None and context.get("location_epoch") != epoch:
            raise MushroomControllerError("frame_epoch_mismatch")
        if gps_ack_at is not None and context.get("gps_ack_at") != gps_ack_at:
            raise MushroomControllerError("frame_ack_mismatch")
        return context.get("scan_point", point), context.get("location_epoch", epoch), context.get("gps_ack_at", gps_ack_at)

    async def _capture(self, *, point: Any, epoch: Any, gps_ack_at: Any, mode: str) -> dict[str, Any]:
        recovery_reason = None
        for capture_attempt in range(3):
            self._last_capture_bytes = None
            self.diagnostics["capture"] = {
                "source": "dvt", "mode": mode, "attempt": capture_attempt + 1,
                "status": "checking", "started_at": self._clock(),
            }
            try:
                last_check = self._last_check_ok_at
                self._last_check_ok_at = None
                if not (self.read_only_scan and capture_attempt == 0 and _finite(last_check)
                        and 0 <= self._clock() - float(last_check) <= PRE_CAPTURE_CHECK_REUSE_SECONDS):
                    await self.check()
                started = self._clock()
                screen = getattr(self._device, "screen", None)
                getter = getattr(screen, "get_screenshot", None)
                if not callable(getter):
                    raise MushroomControllerError("screenshot_unavailable")
                image_bytes = await asyncio.wait_for(getter(), 8)
                # Freshness is measured from the real image, never OCR end.
                captured = self._clock()
                metadata = image_metadata(image_bytes)
                blank = _blank_screenshot(image_bytes)
                self._last_capture_bytes = bytes(image_bytes)
                self.diagnostics["capture"].update({
                    "width": metadata["width"], "height": metadata["height"],
                    "source": "dvt", "blank": blank,
                    "screenshot_hash": metadata["screenshot_hash"], "captured_at": captured,
                    "gps_ack_at": gps_ack_at, "location_epoch": epoch,
                    "capture_seconds": max(0., captured - started), "status": "captured",
                })
                if blank:
                    # A successful screenshot RPC is not a usable game frame.
                    # The session can wait read-only; never classify/store it
                    # as an empty location or infer a broken WDA connection.
                    raise MushroomControllerError("screenshot_blank")
                # Radar decides nothing from the reference windows; skip them.
                inspected = (await inspect_screen(image_bytes, mode=mode, legacy=False, edge_candidates=True)
                             if self.read_only_scan
                             else await inspect_screen(image_bytes, mode=mode))
                analysis_finished = self._clock()
                await self.check()
                if started < self._foreground_recovered_at:
                    raise MushroomControllerError("foreground_frame_unverified")
                self._last_check_ok_at = self._clock()
            except asyncio.CancelledError:
                self.diagnostics["capture"].update(status="cancelled", reason="capture_cancelled")
                raise
            except ObservationError as exc:
                failure = exc
            except TimeoutError as exc:
                failure = MushroomControllerError("screenshot_timeout")
                failure.__cause__ = exc
            except BaseException as exc:
                failure = MushroomControllerError("screenshot_failed")
                failure.__cause__ = exc
            else:
                self.diagnostics["capture"].update(status="ok", analysis_finished_at=analysis_finished,
                    analysis_seconds=max(0., analysis_finished - captured))
                if recovery_reason is not None:
                    self.diagnostics["read_recovery_count"] = int(
                        self.diagnostics.get("read_recovery_count", 0)) + 1
                    self.diagnostics.update(read_recovery_state="recovered",
                        read_recovery_reason=recovery_reason,
                        read_recovery_attempts=capture_attempt, read_recovery_stage=f"capture_{mode}")
                    LOGGER.info("Mushroom read recovery succeeded reason=%s attempts=%s",
                                recovery_reason, capture_attempt)
                break
            code = str(failure)
            self.diagnostics["capture"].update(status="failed", reason=code)
            if (code not in CAPTURE_READ_RETRY_CODES or capture_attempt >= 2
                    or self._stop_event.is_set()):
                if recovery_reason is not None:
                    self.diagnostics.update(read_recovery_state="failed",
                        read_recovery_reason=code, read_recovery_attempts=capture_attempt + 1,
                        read_recovery_stage=f"capture_{mode}")
                    LOGGER.warning("Mushroom read recovery failed reason=%s attempts=%s",
                                   code, capture_attempt + 1)
                raise failure
            recovery_reason = code
            self.diagnostics.update(read_recovery_state="retrying",
                read_recovery_reason=code, read_recovery_attempts=capture_attempt + 1,
                read_recovery_stage=f"capture_{mode}")
            LOGGER.info("Mushroom read recovery started reason=%s attempt=%s",
                        code, capture_attempt + 1)
            # Screenshot/check reads are idempotent. This is deliberately not
            # an action retry: no GPS write, tap, back action or app launch is
            # dispatched here.
            await asyncio.sleep(.4 * (capture_attempt + 1))

        ocr = inspected.get("ocr") if isinstance(inspected, Mapping) else None
        if not isinstance(ocr, Mapping):
            ocr = {"width": metadata["width"], "height": metadata["height"], "lines": []}
        detection = inspected.get("icon_detection") if isinstance(inspected, Mapping) else None
        if not isinstance(detection, Mapping):
            detection = None
        if detection is not None and self.label_collection and not self.read_only_scan:
            from core.mushroom_label_collection import label_detection
            from core.mushroom_navigation import _candidate_region
            region = _candidate_region(self.profile) if isinstance(self.profile, Mapping) else None
            detection = label_detection(detection, region)
        screen_state = (
            detection.get("screen_state") if detection is not None else
            "unknown" if mode == "map" else "mushroom_details"
        )
        context = _frame_context(
            udid=self.udid,
            point=point,
            epoch=epoch,
            gps_ack_at=gps_ack_at,
            captured_at=captured,
        )
        frame = {
            **metadata,
            "image_bytes": bytes(image_bytes),
            "frame_hash": metadata["screenshot_hash"],
            "screenshot_hash": metadata["screenshot_hash"],
            "capture_started_at": started,
            "captured_at": captured,
            "analysis_finished_at": analysis_finished,
            "ocr": dict(ocr),
            "context": context,
            "point": deepcopy(point),
            "screen_state": screen_state,
            # Keep this JSON-shaped mapping even on details frames.  The live
            # UI reads ``icon_detection.get('candidates', [])`` while showing
            # details; ``None`` would turn a harmless frame into a protocol
            # exception before the OCR result is rendered.
            "icon_detection": deepcopy(dict(detection)) if detection is not None else {},
            "icon_candidates": deepcopy(detection.get("candidates", [])) if detection is not None else [],
            "capture_mode": mode,
            "title_refinement": deepcopy(inspected.get("title_refinement")) if isinstance(inspected, Mapping) else None,
            "idle_join_refinement": deepcopy(inspected.get("idle_join_refinement")) if isinstance(inspected, Mapping) else None,
            "callout_title_refinement": deepcopy(inspected.get("callout_title_refinement")) if isinstance(inspected, Mapping) else None,
        }
        try:
            from PIL import Image
            with Image.open(io.BytesIO(image_bytes)) as image:
                frame["map_view_evidence"] = map_view_evidence(image)
        except Exception:
            frame["map_view_evidence"] = {"mode": "unknown"}
        frame["details_evidence"] = details_anchor_evidence(frame["ocr"], self._probe_profile())
        if mode == "details" and not frame["details_evidence"].get("valid"):
            # A map callout is not the full challenge details page.
            frame["screen_state"] = "unknown"
        self._last_frame = frame
        self.diagnostics["capture"].update(screen_state=frame["screen_state"],
            map_view=frame["map_view_evidence"].get("mode"),
            map_reason=(detection or {}).get("reason"))
        self._view = str(frame["screen_state"])
        if mode == "map" and screen_state == "map":
            self._last_map_frame = frame
        if mode == "details":
            self._last_details_frame = frame
        if self.recorder is not None:
            try:
                self.recorder.frame(frame, mode=mode, point=point, epoch=epoch)
            except Exception:  # recording is never on the action path
                self.recorder = None
        return frame

    async def _wait_for_empty_map_poll(
        self,
        seconds: float,
        stop_requested: Callable[[], bool],
    ) -> None:
        """Wait between empty-map reads while keeping cancellation responsive.

        The poll interval limits screenshot frequency; the shorter event wait
        slices only make the externally-owned stop callback observable without
        adding another device action.  The controller event still wakes the
        wait immediately when the controller itself is stopped.
        """

        if stop_requested() or self._stop_event.is_set():
            raise MushroomControllerError("stopped_before_capture")
        remaining = max(0.0, float(seconds))
        while remaining > 0.0:
            if stop_requested() or self._stop_event.is_set():
                raise MushroomControllerError("stopped_before_capture")
            interval = min(.1, remaining)
            started = asyncio.get_running_loop().time()
            try:
                await asyncio.wait_for(self._stop_event.wait(), interval)
            except TimeoutError:
                pass
            else:
                raise MushroomControllerError("stopped_before_capture")
            elapsed = asyncio.get_running_loop().time() - started
            # A frozen/injected wall clock must not turn this into an
            # unbounded wait; loop progress is based on the event-loop clock.
            remaining -= max(elapsed, interval)
        if stop_requested() or self._stop_event.is_set():
            raise MushroomControllerError("stopped_before_capture")

    def _map_refreshed(self, before: Mapping[str, Any] | None, frame: Mapping[str, Any]) -> bool:
        """Whether ``frame`` shows a different map than the pre-GPS ``before``.

        Image distance alone fails on look-alike rural maps (recording
        1d626038).  Two more proofs of a reload: a pre-GPS screen that was not
        a readable map (sparse) followed by a verified bird's-eye map, or an
        anchor set that shares no position with the pre-GPS anchors.  Without
        a move the old map keeps its screen state and anchors.
        """
        if before is None:
            return True
        if _map_distance(before, frame) > .025:
            return True
        if not self._is_birdseye_map(frame):
            return False
        if before.get("screen_state") != "map":
            return True
        old, new = self._anchor_signature(before), self._anchor_signature(frame)
        if bool(old) != bool(new):
            # Every pre-GPS anchor gone, or anchors on a map that had none:
            # the old map does not change like that (recording 13a66105:
            # five look-alike field maps ended "unrefreshed" at 17.6 s).
            return True
        return bool(old and new and all(
            min(abs(a[0] - b[0]) + abs(a[1] - b[1]) for b in old) > .04 for a in new))

    @staticmethod
    def _anchors_match(first: tuple | None, second: tuple | None, tolerance: float = .02) -> bool:
        """Same anchored objects, allowing the last pixels of map drift."""
        if not first or not second or len(first) != len(second):
            return False
        return all(abs(a[0] - b[0]) <= tolerance and abs(a[1] - b[1]) <= tolerance
                   for a, b in zip(first, second))

    @staticmethod
    def _anchor_signature(frame: Mapping[str, Any]) -> tuple | None:
        """Positions of the anchored map objects, or None when there are none."""
        detection = frame.get("icon_detection")
        diagnostics = detection.get("diagnostics") if isinstance(detection, Mapping) else None
        clues = diagnostics.get("marked_objects") if isinstance(diagnostics, Mapping) else None
        if not isinstance(clues, list) or not clues:
            return None
        points = []
        for clue in clues:
            box = clue.get("marker_bbox") if isinstance(clue, Mapping) else None
            if not isinstance(box, Mapping):
                return None
            try:
                points.append((round(float(box["x"]) + float(box["width"]) / 2, 2),
                               round(float(box["y"]) + float(box["height"]) / 2, 2)))
            except (KeyError, TypeError, ValueError):
                return None
        return tuple(sorted(points))

    @staticmethod
    def _sparse_map_ui(frame: Mapping[str, Any]) -> bool:
        """A selected bird's-eye map whose only failing gate is the road check.

        The map gate rejects in order (size, aspect, walking view, compass,
        white panel, roads), so ``road_network_missing`` means the compass and
        map chrome are present: an empty rural view, or tiles still loading.
        Neither is ever a negative mushroom result or a tap target.
        """
        detection = frame.get("icon_detection")
        diagnostics = detection.get("diagnostics") if isinstance(detection, Mapping) else None
        gate = diagnostics.get("map_frame") if isinstance(diagnostics, Mapping) else None
        view = frame.get("map_view_evidence")
        # map_texture_missing (roads but no grass texture: desert, snow, wide
        # water) is the same "map chrome verified, content unreadable" case.
        return (isinstance(gate, Mapping) and gate.get("rejection") in {"road_network_missing", "map_texture_missing"}
                and gate.get("map_view") == "birdseye"
                and isinstance(view, Mapping) and view.get("mode") == "birdseye")

    async def _sparse_map_frame(self, *, point: Any, epoch: Any, gps_ack_at: Any) -> dict[str, Any] | None:
        """Two fresh captures that both show only a sparse map, or None."""
        first = self._last_frame or {}
        if not self._sparse_map_ui(first) or self._stop_event.is_set():
            return None
        await asyncio.sleep(.5)
        second = await self._capture(point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="map")
        if not self._sparse_map_ui(second):
            return None
        # Like _stable_map_frames: frame binding is only checkable once a GPS
        # ACK exists.  Before the move (radar run 55d37fd2 over a lake) the
        # missing ACK must not turn a verified sparse map into a stop.
        if _finite(gps_ack_at) and self._phone_frame_reason(second, epoch=epoch, gps_ack_at=gps_ack_at) is not None:
            return None
        second["sparse_map"] = True
        return second

    @staticmethod
    def _is_birdseye_map(frame: Mapping[str, Any]) -> bool:
        return (frame.get("screen_state") == "map"
                and isinstance(frame.get("map_view_evidence"), Mapping)
                and frame["map_view_evidence"].get("mode") == "birdseye")

    async def _wait_for_empty_map_candidate(
        self,
        *,
        first: dict[str, Any],
        point: Any,
        epoch: Any,
        gps_ack_at: float,
        stop_requested: Callable[[], bool],
        radar: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Poll an empty bird's-eye map until a candidate or the old deadline.

        A changed road/map image is deliberately not an early-exit signal:
        only an actual candidate leaves the grace period early.  A non-map
        frame is passed to the normal stability gates instead of being treated
        as another empty map.
        """

        deadline = float(gps_ack_at) + EMPTY_MAP_SETTLE_SECONDS
        current = first
        polls = 0
        previous_now = self._clock()
        before = getattr(self, "_before_move_frame", None)
        previous_anchors = self._anchor_signature(first)
        anchors_since = first.get("captured_at") if previous_anchors else None
        previous_frame = first
        radar_wait = radar or self.read_only_scan
        sparse_run = 1 if radar_wait and self._sparse_map_ui(first) else 0

        def wait_unverified(reason: str) -> tuple[dict[str, Any], dict[str, Any]]:
            return current, {
                "candidate_wait_mode": "wait_unverified",
                "early_candidate_at": None,
                "empty_wait_seconds": None,
                "empty_wait_polls": polls,
                "empty_wait_verified": False,
                "empty_wait_unverified_reason": reason,
            }

        if not _finite(previous_now):
            return wait_unverified("clock_nonfinite")
        while polls < EMPTY_MAP_MAX_POLLS:
            if stop_requested() or self._stop_event.is_set():
                raise MushroomControllerError("stopped_before_capture")
            now = self._clock()
            if not _finite(now):
                return wait_unverified("clock_nonfinite")
            if now < previous_now:
                return wait_unverified("clock_regressed")
            if now >= deadline:
                break
            await self._wait_for_empty_map_poll(
                min(EMPTY_MAP_POLL_SECONDS, max(0.0, deadline - now)),
                stop_requested,
            )
            if stop_requested() or self._stop_event.is_set():
                raise MushroomControllerError("stopped_before_capture")
            current = await self._capture(point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="map")
            polls += 1
            if stop_requested() or self._stop_event.is_set():
                raise MushroomControllerError("stopped_before_capture")
            completion_now = self._clock()
            if not _finite(completion_now):
                return wait_unverified("clock_nonfinite")
            if completion_now < now:
                return wait_unverified("clock_regressed")
            previous_now = completion_now

            if radar_wait and self._sparse_map_ui(current):
                # Recording 13a66105: the reload shows a road-less frame or
                # two; passing it to the stability gate skipped the anchor
                # wait and recorded maps still loading.  Keep polling, and
                # decide a genuinely sparse place once the old map is gone.
                sparse_run += 1
                anchors_since, previous_anchors, previous_frame = None, None, current
                captured = current.get("captured_at")
                if (sparse_run >= SPARSE_DECIDE_FRAMES and _finite(captured)
                        and float(captured) - float(gps_ack_at) >= SPARSE_DECIDE_AFTER_ACK_SECONDS):
                    raise MushroomControllerError("map_frame_not_stable")  # the caller confirms sparse
                if completion_now >= deadline:
                    break
                continue
            sparse_run = 0
            if not self._is_birdseye_map(current):
                return current, {
                    "candidate_wait_mode": "non_map_passthrough",
                    "early_candidate_at": None,
                    "empty_wait_seconds": None,
                    "empty_wait_polls": polls,
                    "empty_wait_verified": None,
                }
            if current.get("icon_candidates") and (not radar_wait or self._map_refreshed(before, current)):
                captured_at = current.get("captured_at")
                elapsed = max(0.0, float(completion_now) - float(gps_ack_at))
                at_deadline = completion_now >= deadline
                return current, {
                    "candidate_wait_mode": "candidate_at_deadline" if at_deadline else "early_candidate",
                    "early_candidate_at": (captured_at if _finite(captured_at) else None)
                        if not at_deadline else None,
                    "empty_wait_seconds": elapsed,
                    "empty_wait_polls": polls,
                    "empty_wait_verified": True,
                }
            anchors = self._anchor_signature(current)
            if not anchors:
                anchors_since = None
            elif not self._anchors_match(anchors, previous_anchors):
                anchors_since = current.get("captured_at")
            stable_for = (float(current.get("captured_at")) - float(anchors_since)
                          if _finite(anchors_since) and _finite(current.get("captured_at")) else 0.0)
            if (anchors and anchors_since is not None
                    and stable_for >= EMPTY_MAP_ANCHOR_STABLE_SECONDS
                    and completion_now - float(gps_ack_at) >= EMPTY_MAP_ANCHOR_SETTLED_SECONDS
                    and self._map_refreshed(before, current)):
                return current, {
                    # The last two polls already show one unchanged map; the
                    # stability gate re-checks them instead of capturing again.
                    "_stable_prior": previous_frame,
                    "candidate_wait_mode": "anchors_settled",
                    "early_candidate_at": None,
                    "empty_wait_seconds": max(0.0, float(completion_now) - float(gps_ack_at)),
                    "empty_wait_polls": polls,
                    "empty_wait_verified": True,
                }
            previous_anchors = anchors
            previous_frame = current
            if completion_now >= deadline:
                break

        now = self._clock()
        if _finite(now) and now >= deadline:
            mode = "deadline_empty"
            elapsed = max(0.0, float(now) - float(gps_ack_at))
        else:
            # A fixed poll bound is a safety valve for a frozen/injected clock;
            # it is not evidence that the normal 15-second deadline elapsed.
            mode = "poll_bound_empty"
            elapsed = (max(0.0, float(now) - float(gps_ack_at))
                       if _finite(now) else None)
        result = {
            "candidate_wait_mode": mode,
            "early_candidate_at": None,
            "empty_wait_seconds": elapsed,
            "empty_wait_polls": polls,
            "empty_wait_verified": mode == "deadline_empty",
        }
        if mode != "deadline_empty":
            result["empty_wait_unverified_reason"] = "poll_bound"
        return current, result

    async def capture(self, *, point: Any = None, epoch: Any = None, gps_ack_at: Any = None) -> dict[str, Any]:
        """Capture a phone frame; GPS ACK is carried but not required here."""

        return await self._capture(point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="auto")

    async def observe(self, point: Any, epoch: Any, ack_at: Any) -> dict[str, Any]:
        """Compatibility adapter for the existing Mushroom observer contract."""

        return await self.capture(point=point, epoch=epoch, gps_ack_at=ack_at)

    async def prepare_frame(self) -> dict[str, Any]:
        """Capture a map candidate frame without requiring GPS evidence."""

        if self._view == "mushroom_details" and self._last_details_frame is not None:
            return await self._refresh_owned_frame(self._last_details_frame["frame_hash"], mode="details")
        frame = await self._capture(point=None, epoch=None, gps_ack_at=None, mode="map")
        frame["map_fingerprint"] = self._map_fingerprint(frame)
        frame["prepare_ready"] = frame.get("screen_state") == "map" and isinstance(frame.get("icon_detection"), Mapping)
        frame["prepare_reason"] = "map_frame_ready" if frame["prepare_ready"] else "map_frame_unverified"
        return frame

    @staticmethod
    def _map_fingerprint(frame: Mapping[str, Any]) -> str | None:
        detection = frame.get("icon_detection")
        if not isinstance(detection, Mapping) or detection.get("screen_state") != "map":
            return None
        candidates = detection.get("candidates")
        if not isinstance(candidates, list):
            return None
        signature = _map_signature(frame.get("image_bytes", b""))
        if signature is not None:
            return hashlib.sha256(signature).hexdigest()
        compact = []
        for candidate in candidates:
            if not isinstance(candidate, Mapping) or candidate.get("type") not in ALLOWED_ELEMENT_TYPES:
                continue
            box = candidate.get("bbox")
            if not isinstance(box, Mapping):
                continue
            try:
                compact.append((candidate.get("type"), *(round(float(box[key]), 3) for key in ("x", "y", "width", "height"))))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        compact.sort(key=repr)
        payload = repr(("map", tuple(compact))).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    async def before_move(
        self,
        *,
        point: Any = None,
        epoch: Any = None,
        gps_ack_at: Any = None,
        allow_navigation: bool = True,
    ) -> dict[str, Any]:
        """Capture the pre-GPS map without writing GPS or (for radar) tapping.

        Verified scans retain the historical behaviour.  A radar scan forces
        ``allow_navigation=False`` through ``read_only_scan`` and requires two
        fresh, stable, clear bird's-eye frames; no view-selector gesture is
        ever used to repair an unknown/covered screen.
        """
        if self._action_blocked or self._stop_event.is_set():
            raise MushroomControllerError("action_blocked")
        if self.read_only_scan:
            allow_navigation = False
            reused, self._radar_clear_frame = self._radar_clear_frame, None
            captured_at = reused.get("captured_at") if isinstance(reused, Mapping) else None
            fresh = _finite(captured_at) and 0 <= self._clock() - float(captured_at) <= PRE_GPS_REUSE_SECONDS
            if fresh and reused.get("sparse_map") is True:
                # The two sparse frames that ended the last point prove the
                # same empty map is still on screen (recording 1d626038: ten
                # more captures here cost 14 s).
                self.diagnostics["map_refresh"] = {"state": "sparse_map_before_gps"}
                self._before_move_fingerprint = None
                self._before_move_frame_hash = reused["frame_hash"]
                self._before_move_frame = reused
                return dict(reused, prepare_ready=True, prepare_reason="sparse_map_reused", radar_map_ready=True)
            if fresh and reused.get("map_fingerprint") is not None:
                self._before_move_fingerprint = reused["map_fingerprint"]
                self._before_move_frame_hash = reused["frame_hash"]
                self._before_move_frame = reused
                ready = dict(reused, prepare_ready=True, radar_map_ready=True,
                             prepare_reason="observation_frames_reused")
                return ready
        frame = await self._capture(point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="map")
        frame["map_fingerprint"] = self._map_fingerprint(frame)
        if frame.get("screen_state") != "map" or frame["map_fingerprint"] is None:
            # A single loading/animation frame before any GPS write is not a
            # terminal failure. Only read again; never dismiss an unknown UI.
            try:
                frame, _frames = await self._stable_map_frames(
                    point=point, epoch=epoch, gps_ack_at=gps_ack_at, first=frame)
            except ObservationError as exc:
                # An empty rural map has no roads to verify, but its compass
                # and bird's-eye selector prove the game is on the map. The
                # GPS write that follows taps nothing; the post-GPS gates
                # still decide whether anything here may be inspected.
                sparse = (await self._sparse_map_frame(point=point, epoch=epoch, gps_ack_at=gps_ack_at)
                          if str(exc) == "map_frame_not_stable" else None)
                if sparse is None:
                    raise
                self.diagnostics["map_refresh"] = {"state": "sparse_map_before_gps"}
                self._before_move_fingerprint = None
                self._before_move_frame_hash = sparse["frame_hash"]
                self._before_move_frame = sparse
                sparse.update(prepare_ready=True, prepare_reason="sparse_map_ui_verified",
                              radar_map_ready=not allow_navigation)
                return sparse
        if not allow_navigation:
            from core.mushroom_clear_map import clear_map_evidence, radar_map_evidence

            # Radar must establish an unobscured, selected bird's-eye map
            # before GPS movement.  Keep this read-only even when the first
            # frame looked plausible: the two-frame gate catches transient
            # loading/card overlays without guessing a tap.
            if not self._is_birdseye_map(frame):
                raise MushroomControllerError("map_view_unverified")
            frame, stable_frames = await self._stable_map_frames(
                point=point, epoch=epoch, gps_ack_at=gps_ack_at, first=frame)
            map_proof = radar_map_evidence if self.read_only_scan else clear_map_evidence
            clear_checks = [map_proof(item) for item in stable_frames]
            self.diagnostics["clear_map"] = deepcopy(clear_checks[-1]) if clear_checks else {}
            if not all(check.get("valid") for check in clear_checks):
                reason = next((check.get("reason") for check in clear_checks
                               if not check.get("valid")), "map_overlay_unverified")
                raise MushroomControllerError(str(reason))
            frame["clear_map_evidence"] = deepcopy(clear_checks)
            frame["radar_map_ready"] = True
        self._before_move_fingerprint = frame["map_fingerprint"]
        self._before_move_frame_hash = frame["frame_hash"]
        self._before_move_frame = frame
        frame["prepare_ready"] = True
        frame["prepare_reason"] = "pre_move_map_fingerprint_saved"
        return frame

    async def _stable_map_frames(self, *, point: Any, epoch: Any, gps_ack_at: Any, first: dict[str, Any] | None = None,
                                 prior: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Require two stable loaded maps; bounded read-only loading recovery.

        ``prior`` is the capture just before ``first`` (both already taken
        for this point).  When the pair passes the same per-frame binding,
        time-order and distance checks, it is the proof and no new capture
        is taken; otherwise the normal loop runs.
        """

        if first is not None and prior is not None and _finite(gps_ack_at):
            pair = self._prior_stable_pair(prior, first, epoch=epoch, gps_ack_at=gps_ack_at)
            if pair is not None:
                return pair

        previous = first or await self._capture(point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="map")
        stability = {"attempts": 0, "valid_map_count": 0, "last_screen_state": None,
                     "last_map_reason": None, "last_distance": None, "result": "checking"}
        self.diagnostics["map_stability"] = stability
        previous["map_fingerprint"] = self._map_fingerprint(previous)
        previous_valid = previous if previous.get("screen_state") == "map" and previous["map_fingerprint"] is not None else None
        if previous_valid is not None and _finite(gps_ack_at):
            checked_at = self._clock()
            reason = self._phone_frame_reason(previous_valid, epoch=epoch, gps_ack_at=gps_ack_at, checked_at=checked_at)
            if reason is not None:
                if reason != "phone_frame_stale":
                    raise MushroomControllerError(reason)
                previous_valid = None
            else:
                previous_valid["stability_checked_at"] = checked_at
        sparse_run = 1 if self._sparse_map_ui(previous) else 0
        for _attempt in range(8):
            if self._stop_event.is_set():
                raise MushroomControllerError("action_blocked")
            await asyncio.sleep(.5)
            current = await self._capture(point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="map")
            stability["attempts"] = _attempt + 1
            # Radar: a run of sparse frames on the new place is decided now;
            # the caller's sparse check confirms it with one more frame.
            # Eight attempts used to cost ~13 s twice per sparse point.
            sparse_run = sparse_run + 1 if self._sparse_map_ui(current) else 0
            captured = current.get("captured_at")
            if (self.read_only_scan and sparse_run >= SPARSE_DECIDE_FRAMES
                    and (not _finite(gps_ack_at) or (_finite(captured) and float(captured) - float(gps_ack_at)
                                                     >= SPARSE_DECIDE_AFTER_ACK_SECONDS))):
                stability.update(result="sparse_early", last_screen_state=current.get("screen_state"))
                raise MushroomControllerError("map_frame_not_stable")
            stability["last_screen_state"] = current.get("screen_state")
            stability["last_map_reason"] = (current.get("icon_detection") or {}).get("reason")
            stability["last_map_gate"] = deepcopy((current.get("icon_detection") or {}).get("diagnostics", {}).get("map_frame"))
            current["map_fingerprint"] = self._map_fingerprint(current)
            if current.get("screen_state") == "map" and current["map_fingerprint"] is not None:
                stability["valid_map_count"] += 1
                if _finite(gps_ack_at):
                    checked_at = self._clock()
                    reason = self._phone_frame_reason(current, epoch=epoch, gps_ack_at=gps_ack_at, checked_at=checked_at)
                    if reason is not None:
                        if reason != "phone_frame_stale":
                            raise MushroomControllerError(reason)
                        previous_valid = None
                        continue
                    current["stability_checked_at"] = checked_at
                if previous_valid is not None:
                    previous_at, current_at = previous_valid.get("captured_at"), current.get("captured_at")
                    if not (_finite(previous_at) and _finite(current_at) and current_at > previous_at):
                        raise MushroomControllerError("map_capture_time_order_invalid")
                distance = _map_distance(current, previous_valid) if previous_valid is not None else None
                stability["last_distance"] = distance
                if distance is not None and distance <= .025:
                    frames = [previous_valid, current]
                    current["stability_frame_hashes"] = [item["frame_hash"] for item in frames]
                    current["stability_captures"] = [self._capture_record(item) for item in frames]
                    stability["result"] = "stable"
                    return current, frames
                # A new valid map replaces the previous comparison baseline;
                # a transient loading/unknown frame does not erase it.
                previous_valid = current
        stability["result"] = "not_stable"
        LOGGER.warning("Mushroom map not stable attempts=%s valid_maps=%s screen=%s map_reason=%s distance=%s",
                       stability["attempts"], stability["valid_map_count"],
                       stability["last_screen_state"], stability["last_map_reason"],
                       stability["last_distance"])
        raise MushroomControllerError("map_frame_not_stable")

    def _prior_stable_pair(self, prior: dict[str, Any], current: dict[str, Any], *, epoch: Any,
                           gps_ack_at: Any) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        frames = [prior, current]
        checked_at = self._clock()
        for item in frames:
            if item.get("screen_state") != "map":
                return None
            item["map_fingerprint"] = self._map_fingerprint(item)
            if item["map_fingerprint"] is None:
                return None
            reason = self._phone_frame_reason(item, epoch=epoch, gps_ack_at=gps_ack_at, checked_at=checked_at)
            if reason == "phone_frame_stale":
                return None
            if reason is not None:
                raise MushroomControllerError(reason)
        previous_at, current_at = prior.get("captured_at"), current.get("captured_at")
        if not (_finite(previous_at) and _finite(current_at) and current_at > previous_at):
            return None
        distance = _map_distance(current, prior)
        if distance > .025:
            return None
        for item in frames:
            item["stability_checked_at"] = checked_at
        current["stability_frame_hashes"] = [item["frame_hash"] for item in frames]
        current["stability_captures"] = [self._capture_record(item) for item in frames]
        self.diagnostics["map_stability"] = {"attempts": 0, "valid_map_count": 2, "last_screen_state": "map",
                                             "last_map_reason": None, "last_distance": distance,
                                             "result": "stable", "source": "settle_polls"}
        return current, frames

    async def switch_map_view(self, frame: dict[str, Any], target: str) -> dict[str, Any]:
        """One verified, non-consuming view-tile tap; never replay a POST."""
        expected = {"walking": "birdseye", "birdseye": "walking"}.get(target)
        frame = self._known_frame(frame.get("frame_hash"))
        if expected is None or frame.get("map_view_evidence", {}).get("mode") != expected:
            raise MushroomControllerError("map_view_unverified")
        if expected == "birdseye" and frame.get("screen_state") != "map":
            raise MushroomControllerError("map_frame_unverified")
        await self._post_tap(frame, {"x": .445 if target == "walking" else .55, "y": .915})
        context = frame.get("context") or {}
        for _attempt in range(6):
            await asyncio.sleep(.5)
            current = await self._capture(point=frame.get("point"), epoch=context.get("location_epoch"),
                                          gps_ack_at=context.get("gps_ack_at"), mode="map")
            if (current.get("map_view_evidence", {}).get("mode") == target
                    and (target != "birdseye" or current.get("screen_state") == "map")):
                self._action_blocked = False
                return current
        raise MushroomControllerError("map_view_transition_unverified")

    async def _refresh_map_view(self, frame: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Re-open bird's-eye once, comparing only bird's-eye maps afterward."""
        walking = await self.switch_map_view(frame, "walking")
        birdseye = await self.switch_map_view(walking, "birdseye")
        context = frame.get("context") or {}
        await asyncio.sleep(2)
        stable, frames = await self._stable_map_frames(point=frame.get("point"),
            epoch=context.get("location_epoch"), gps_ack_at=context.get("gps_ack_at"))
        stable["view_refresh_frame_hashes"] = [frame["frame_hash"], walking["frame_hash"], birdseye["frame_hash"]]
        return stable, frames

    def _known_frame(self, frame_hash: Any, *, state: str | None = None) -> dict[str, Any]:
        if self._action_blocked:
            raise MushroomControllerError("action_blocked")
        if not isinstance(frame_hash, str) or not frame_hash:
            raise MushroomControllerError("frame_hash_missing")
        frame = self._last_frame
        if frame is None or frame.get("frame_hash") != frame_hash:
            raise MushroomControllerError("frame_not_owned")
        if state is not None and frame.get("screen_state") != state:
            raise MushroomControllerError("frame_state_mismatch")
        context = frame.get("context")
        if not isinstance(context, Mapping) or not _same_udid(context.get("device_udid"), self.udid):
            raise MushroomControllerError("frame_binding_unverified")
        return frame

    def _fresh(self, frame: Mapping[str, Any]) -> bool:
        captured = frame.get("captured_at")
        started = frame.get("capture_started_at", captured)
        return (_finite(captured) and _finite(started) and started >= self._foreground_recovered_at
            and 0.0 <= self._clock() - float(captured) <= MAX_FRAME_AGE_SECONDS)

    def _probe_profile(self) -> Mapping[str, Any]:
        """Use a non-calibrated structural gate during the first wizard pass."""

        return self.profile if isinstance(self.profile, Mapping) else bootstrap_profile(self.udid)

    async def _refresh_owned_frame(self, frame_hash: str, *, mode: str) -> dict[str, Any]:
        old = self._known_frame(frame_hash)
        point, epoch, ack = self._point_epoch_ack(old, old.get("point"), None, None)
        refreshed = await self._capture(point=point, epoch=epoch, gps_ack_at=ack, mode=mode)
        if mode == "map":
            if refreshed.get("screen_state") != "map":
                raise MushroomControllerError("map_frame_unverified")
        else:
            evidence = refreshed.get("details_evidence", {})
            if not evidence.get("valid"):
                raise MushroomControllerError("details_frame_unverified")
        return refreshed

    async def _fresh_map_frame(self, frame_hash: str, candidate_index: int) -> tuple[dict[str, Any], dict[str, Any]]:
        if self._stop_event.is_set():
            raise MushroomControllerError("action_blocked")
        old = self._known_frame(frame_hash, state="map")
        old_candidates = old.get("icon_candidates")
        if not isinstance(old_candidates, list) or not 0 <= candidate_index < len(old_candidates):
            raise MushroomControllerError("candidate_not_found")
        old_candidate = old_candidates[candidate_index]
        # A human calibration pause can outlive the five-second action window,
        # and a fresh WDA gate alone cannot prove that the map geometry did not
        # change.  Always recapture once before a candidate tap, then compare
        # the typed box with the frame the user selected.
        frame = await self._refresh_owned_frame(frame_hash, mode="map")
        if frame.get("screen_state") != "map":
            raise MushroomControllerError("map_frame_unverified")
        candidates = frame.get("icon_candidates")
        refreshed_index = matching_candidate_index(old_candidate, candidates, self._candidate_types())
        if refreshed_index is None:
            raise MushroomControllerError("candidate_changed")
        current = candidates[refreshed_index]
        if not isinstance(old_candidate, Mapping) or not isinstance(current, Mapping):
            raise MushroomControllerError("candidate_changed")
        if old_candidate.get("type") != current.get("type"):
            raise MushroomControllerError("candidate_changed")
        try:
            old_box = old_candidate["bbox"]
            current_box = current["bbox"]
            # Candidate identity is retained through a human calibration pause
            # only when the same typed box overlaps materially.
            def iou(a: Mapping[str, Any], b: Mapping[str, Any]) -> float:
                ax0, ay0, aw, ah = (float(a[key]) for key in ("x", "y", "width", "height"))
                bx0, by0, bw, bh = (float(b[key]) for key in ("x", "y", "width", "height"))
                overlap = max(0.0, min(ax0 + aw, bx0 + bw) - max(ax0, bx0)) * max(0.0, min(ay0 + ah, by0 + bh) - max(ay0, by0))
                union = aw * ah + bw * bh - overlap
                return overlap / union if union > 0 else 0.0
            if iou(old_box, current_box) < 0.45:
                raise MushroomControllerError("candidate_changed")
        except MushroomControllerError:
            raise
        except (KeyError, TypeError, ValueError, OverflowError):
            raise MushroomControllerError("candidate_changed") from None
        return frame, candidate_for_index(frame.get("icon_detection", {}), refreshed_index, profile=self._probe_profile(),
                                          frame_hash=frame["frame_hash"], allowed_types=self._candidate_types())

    def _candidate_types(self) -> frozenset[str]:
        """Types a gesture may open: label collection adds regular mushrooms."""
        if self.label_collection and not self.read_only_scan:
            from core.mushroom_label_collection import LABEL_TYPES
            return LABEL_TYPES
        return ALLOWED_ELEMENT_TYPES

    async def _post_tap(self, frame: Mapping[str, Any], point: Mapping[str, Any]) -> None:
        if self._action_blocked or self._stop_event.is_set():
            raise MushroomControllerError("action_blocked")
        if not self._fresh(frame):
            raise MushroomControllerError("stale_frame")
        await self.check()
        # The foreground/device check can itself take seconds. Its success
        # never renews the image's age or overrides a concurrent stop.
        if self._action_blocked or self._stop_event.is_set():
            raise MushroomControllerError("action_blocked")
        if not self._fresh(frame):
            raise MushroomControllerError("stale_frame")
        context = frame.get("context") or {}
        if context.get("gps_ack_at") is not None:
            # Calibration has no GPS ACK. Scan gestures do, and must retain
            # that same phone/epoch/ACK binding even after a read-only retry.
            reason = self._phone_frame_reason(frame, epoch=context.get("location_epoch"),
                gps_ack_at=context.get("gps_ack_at"), checked_at=self._clock())
            if reason is not None:
                raise MushroomControllerError(reason)
        x, y = point.get("x"), point.get("y")
        if not _finite(x) or not _finite(y) or not 0.0 <= float(x) <= 1.0 or not 0.0 <= float(y) <= 1.0:
            raise MushroomControllerError("tap_point_invalid")
        tapper = getattr(self._device, "tap_normalized", None)
        # Count the attempt before crossing the I/O boundary. A pre-tap
        # candidate rejection can be skipped; an uncertain write cannot.
        self._tap_attempts += 1
        try:
            if callable(tapper):
                result = tapper(float(x), float(y))
                if inspect.isawaitable(result):
                    await asyncio.wait_for(result, 8)
            else:
                client = getattr(self._device, "client", None)
                session = getattr(self._device, "session", None)
                request = getattr(client, "_request_json", None)
                if client is None or not isinstance(session, str) or not callable(request):
                    raise MushroomControllerError("tap_unavailable")
                result = await asyncio.wait_for(
                    request(
                        "POST",
                        f"/session/{session}/wda/tap",
                        {"x": float(x) * SCREEN_WIDTH, "y": float(y) * SCREEN_HEIGHT},
                    ),
                    8,
                )
                if not isinstance(result, Mapping) or (isinstance(result.get("value"), Mapping) and result["value"].get("error")):
                    raise MushroomControllerError("tap_rejected")
        except (MushroomControllerError, asyncio.CancelledError):
            self._action_blocked = True
            raise
        except BaseException as exc:
            # A POST with an uncertain result is never replayed.
            self._action_blocked = True
            raise MushroomControllerError("tap_delivery_uncertain") from exc
        self._view = "transitioning"
        # Receipt of the tap alone does not authorize another action. Only a
        # verified resulting details/map frame may clear this replay barrier.
        self._action_blocked = True

    async def _details_after_candidate(self, frame: Mapping[str, Any], selected_point: Mapping[str, Any]) -> dict[str, Any]:
        """One icon tap may reveal a callout, requiring one distinct card tap.

        Never replay the icon tap. The intermediate card needs independent
        text, dark-background and spatial evidence before opening details.
        """
        from core.mushroom_callout import (callout_evidence,
            callout_dismissal_evidence, non_mushroom_callout_dismissal_evidence)

        context = frame.get("context") or {}
        for attempt in range(3):
            details = await self._capture(point=frame.get("point"), epoch=context.get("location_epoch"),
                                          gps_ack_at=context.get("gps_ack_at"), mode="details")
            if details.get("details_evidence", {}).get("valid"):
                return details
            if self.calibrated:
                dismiss_card = callout_dismissal_evidence(details, selected_point)
                if not dismiss_card.get("dismissal_eligible"):
                    dismiss_card = non_mushroom_callout_dismissal_evidence(
                        details, selected_point)
                if dismiss_card.get("dismissal_eligible"):
                    details["map_callout"] = {**dismiss_card,
                        "selected_point": deepcopy(dict(selected_point))}
                    return details
            callout = callout_evidence(details, selected_point=selected_point)
            if callout.get("valid"):
                break
            if attempt < 2:
                await asyncio.sleep(.25)
        else:
            raise MushroomControllerError("details_frame_unverified")
        self._action_blocked = False
        await self._post_tap(details, callout["tap"])
        card_hash = details["frame_hash"]
        # Reading through a short transition is safe; the card POST remains
        # strictly single-shot even if every subsequent read is uncertain.
        for attempt in range(3):
            details = await self._capture(point=frame.get("point"), epoch=context.get("location_epoch"),
                                          gps_ack_at=context.get("gps_ack_at"), mode="details")
            if details.get("details_evidence", {}).get("valid"):
                details["callout_evidence"] = {**callout, "frame_hash": card_hash,
                    "selected_point": deepcopy(dict(selected_point))}
                return details
            if attempt < 2:
                await asyncio.sleep(.25)
        raise MushroomControllerError("details_frame_unverified")

    async def _open_candidate(self, frame: dict[str, Any], candidate: Mapping[str, Any]) -> dict[str, Any]:
        from core.mushroom_callout import (callout_evidence,
            callout_dismissal_evidence, non_mushroom_callout_dismissal_evidence)

        # The game retains an open card when returning to a city. Tapping its
        # icon again dismisses it. Read this owned image before deciding on a
        # gesture; a card is navigation evidence, never target evidence.
        try:
            for attempt in range(2):
                if self._action_blocked or self._stop_event.is_set():
                    raise MushroomControllerError("action_blocked")
                if not self._fresh(frame):
                    raise MushroomControllerError("stale_frame")
                inspected = await run_image_ocr(frame["image_bytes"], refine_callout=True)
                frame["ocr"] = inspected["ocr"]
                frame["callout_title_refinement"] = inspected.get("callout_title_refinement")
                frame["analysis_finished_at"] = self._clock()
                if not self._fresh(frame):
                    if attempt == 0:
                        # A cold OCR helper may exhaust the image age before
                        # any gesture. One fresh, identity-matched read is
                        # allowed; no POST has been sent or is replayed here.
                        frame, candidate = await self._fresh_map_frame(frame["frame_hash"], candidate["index"])
                        continue
                    raise MushroomControllerError("stale_frame")
                existing = callout_evidence(frame, selected_point=candidate["tap"])
                existing_dismissal = (callout_dismissal_evidence(frame, candidate["tap"])
                    if self.calibrated else {})
                if self.calibrated and not existing_dismissal.get("dismissal_eligible"):
                    existing_dismissal = non_mushroom_callout_dismissal_evidence(
                        frame, candidate["tap"])
                tap_completed_at = None
                if not existing.get("valid") and not existing_dismissal.get("dismissal_eligible"):
                    try:
                        await self._post_tap(frame, candidate["tap"])
                    except MushroomControllerError as exc:
                        if (str(exc) == "stale_frame" and attempt == 0 and not self._action_blocked
                                and frame.get("capture_started_at", frame.get("captured_at", 0)) < self._foreground_recovered_at):
                            # _post_tap has not submitted anything in this
                            # branch. Re-identify on new pixels, never replay.
                            frame, candidate = await self._fresh_map_frame(frame["frame_hash"], candidate["index"])
                            continue
                        raise
                    tap_completed_at = self._clock()
                # Independently verify the card before its arrow tap.
                try:
                    details = await self._details_after_candidate(frame, candidate["tap"])
                except MushroomControllerError as exc:
                    if str(exc) != "details_frame_unverified" or tap_completed_at is None or not self.calibrated:
                        raise
                    details = await self._recover_candidate_map_noop(frame, candidate,
                        tap_completed_at=tap_completed_at)
                details["candidate"] = deepcopy(dict(candidate))
                return details
            raise MushroomControllerError("stale_frame")
        except BaseException:
            self._action_blocked = True
            raise

    async def _recover_candidate_map_callout(
        self,
        *,
        before: Mapping[str, Any],
        candidate: Mapping[str, Any],
        after: dict[str, Any],
        tap_completed_at: float,
    ) -> dict[str, Any] | None:
        """Safely close a readable map card left by an acknowledged tap.

        A candidate tap can produce the small black map card without opening
        the full challenge sheet.  That is a normal, recoverable navigation
        state, not proof that the tap was lost.  We first read/refine the
        card, then reuse the existing two-frame label confirmation and the
        existing verified card-dismissal gesture.  If any gate fails this
        method returns ``None`` and the caller keeps the original clear-map
        proof (which still fails closed).

        The candidate icon tap is never replayed.  The only possible gesture
        here is the already-supported, independently verified toggle that
        closes the visible card.
        """
        from core.mushroom_callout import (
            callout_dismissal_evidence,
            non_mushroom_callout_dismissal_evidence,
        )

        context = before.get("context") or {}
        diagnostics: dict[str, Any] = {
            "mode": "candidate_map_callout",
            "tap_replayed": False,
            "tap_completed_at": tap_completed_at,
            "status": "checking",
        }
        self._last_candidate_recovery_diagnostics = diagnostics

        # The stable-map gate has already bound ``after`` to this phone/epoch
        # and proved it was captured after the acknowledged candidate tap.
        # Re-run the inexpensive frame checks here before any callout action.
        reason = self._phone_frame_reason(
            after,
            epoch=context.get("location_epoch"),
            gps_ack_at=context.get("gps_ack_at"),
        )
        if (
            reason
            or after.get("captured_at", 0) <= tap_completed_at
            or not self._is_birdseye_map(after)
        ):
            diagnostics.update(status="rejected", reason=reason or "candidate_map_recovery_unverified")
            return None

        try:
            # The ordinary map OCR pass can omit the tiny black card arrow or
            # title.  Refine only this already-owned image; this is a read and
            # cannot authorize a gesture by itself.
            inspected = await run_image_ocr(after["image_bytes"], refine_callout=True)
            if inspected.get("screenshot_hash") != after.get("frame_hash"):
                diagnostics.update(status="rejected", reason="candidate_recovery_ocr_hash_mismatch")
                return None
            refined_ocr = inspected.get("ocr")
            if not isinstance(refined_ocr, Mapping):
                diagnostics.update(status="rejected", reason="candidate_recovery_ocr_missing")
                return None
            after["ocr"] = dict(refined_ocr)
            after["callout_title_refinement"] = deepcopy(inspected.get("callout_title_refinement"))
            after["analysis_finished_at"] = self._clock()

            dismissal = callout_dismissal_evidence(after, candidate.get("tap"))
            if not dismissal.get("dismissal_eligible"):
                dismissal = non_mushroom_callout_dismissal_evidence(after, candidate.get("tap"))
            diagnostics["callout_reason"] = dismissal.get("reason")
            diagnostics["callout_title"] = dismissal.get("title")
            diagnostics["callout_label_confidence"] = dismissal.get("label_confidence")
            if not dismissal.get("dismissal_eligible"):
                diagnostics.update(status="not_a_readable_card")
                return None

            after["candidate"] = deepcopy(dict(candidate))
            after["map_callout"] = {
                **dismissal,
                "selected_point": deepcopy(dict(candidate.get("tap") or {})),
                "recovery_observed": True,
            }

            # Read the card twice and classify only the exact, high-confidence
            # title.  Low-confidence/discordant text remains pending but is
            # still safe to dismiss and continue past.
            confirmed, result = await self._confirmed_map_callout(after)
            returned = await self._dismiss_map_callout(confirmed)
            # ``_dismiss_map_callout`` returns only after its own stable-map
            # and card-gone checks.  Reassert the invariant here as well so a
            # controller implementation/future test double cannot leave the
            # continuation latch closed after a verified return.
            if (
                returned.get("map_view_evidence", {}).get("mode") != "birdseye"
                or returned.get("callout_dismissal_verified") is not True
            ):
                raise MushroomControllerError("candidate_map_recovery_unverified")
            self._action_blocked = False
            returned["candidate"] = deepcopy(dict(candidate))
            returned["candidate_map_callout_recovery"] = {
                "verified": True,
                "tap_replayed": False,
                "card_dismissal_verified": returned.get("callout_dismissal_verified") is True,
                "card_title": dismissal.get("title"),
                "card_label_confidence": dismissal.get("label_confidence"),
                "result": deepcopy(result),
                "confirmation_frame_hashes": deepcopy(
                    confirmed.get("title_agreement", {}).get("frame_hashes", [])
                ),
                "return_frame_hash": returned.get("frame_hash"),
            }
            returned["recovery_result"] = deepcopy(result)
            diagnostics.update(
                status="recovered",
                reason="candidate_map_callout_dismissed",
                return_frame_hash=returned.get("frame_hash"),
            )
            self._last_candidate_recovery_diagnostics = deepcopy(diagnostics)
            return returned
        except (ObservationError, NavigationError) as exc:
            diagnostics.update(status="rejected", reason=str(exc) or "candidate_map_recovery_unverified")
            self._last_candidate_recovery_diagnostics = deepcopy(diagnostics)
            raise MushroomControllerError(
                str(exc) or "candidate_map_recovery_unverified",
                diagnostics=diagnostics,
            ) from exc

    async def _recover_candidate_map_noop(self, before: Mapping[str, Any], candidate: Mapping[str, Any], *, tap_completed_at: float) -> dict[str, Any]:
        """Read-only recovery after an acknowledged icon tap opened no card.

        Never replay the tap. An unchanged, clear birdseye map is navigation
        evidence only; it does not classify the candidate as absent/non-target.
        """
        from core.mushroom_clear_map import clear_map_evidence
        self._action_blocked = True
        context = before.get("context") or {}
        diagnostics: dict[str, Any] = {
            "mode": "candidate_map_recovery",
            "tap_replayed": False,
            "tap_completed_at": tap_completed_at,
            "status": "checking",
        }
        self._last_candidate_recovery_diagnostics = diagnostics
        try:
            if self._stop_event.is_set() or before.get("map_view_evidence", {}).get("mode") != "birdseye":
                diagnostics.update(status="rejected", reason="pre_tap_map_not_birdseye")
                raise MushroomControllerError("candidate_map_recovery_unverified", diagnostics=diagnostics)
            after, frames = await self._stable_map_after(before)
            # _stable_map_after clears the action barrier for ordinary returns;
            # keep it closed until this more specific recovery proof finishes.
            self._action_blocked = True
            diagnostics["stable_frame_count"] = len(frames)
            if len(frames) != 2:
                diagnostics.update(status="rejected", reason="stable_frame_count")
                raise MushroomControllerError("candidate_map_recovery_unverified", diagnostics=diagnostics)
            distances = []
            for frame in frames:
                checked_at = frame.get("stability_checked_at", self._clock())
                reason = self._phone_frame_reason(frame, epoch=context.get("location_epoch"),
                    gps_ack_at=context.get("gps_ack_at"), checked_at=checked_at)
                distance = _map_distance(before, frame)
                if reason or frame.get("captured_at", 0) <= tap_completed_at or distance > .012:
                    diagnostics.update(status="rejected", reason=reason or "candidate_map_recovery_unverified",
                        frame_distance=distance)
                    raise MushroomControllerError(reason or "candidate_map_recovery_unverified", diagnostics=diagnostics)
                distances.append(distance)
            # Check actual text on the final owned image as well as pixels.
            inspected = await run_image_ocr(after["image_bytes"], refine_callout=True)
            if inspected.get("screenshot_hash") != after.get("frame_hash"):
                diagnostics.update(status="rejected", reason="candidate_recovery_ocr_hash_mismatch")
                raise MushroomControllerError("candidate_map_recovery_unverified", diagnostics=diagnostics)
            after["ocr"] = inspected.get("ocr") if isinstance(inspected.get("ocr"), Mapping) else {"lines": []}
            after["callout_title_refinement"] = deepcopy(inspected.get("callout_title_refinement"))
            after["analysis_finished_at"] = self._clock()
            reason = self._phone_frame_reason(after, epoch=context.get("location_epoch"),
                gps_ack_at=context.get("gps_ack_at"))

            # A readable black name card is a normal intermediate map state.
            # Confirm its label twice, dismiss only the visible card, and let
            # the scan continue with the returned stable map.  This branch is
            # deliberately before ``clear_map_evidence`` because the card is
            # expected to make that absence proof fail.
            if not reason and not self._stop_event.is_set():
                recovered = await self._recover_candidate_map_callout(
                    before=before,
                    candidate=candidate,
                    after=after,
                    tap_completed_at=tap_completed_at,
                )
                if recovered is not None:
                    return recovered

            clear_checks = [clear_map_evidence(frame) for frame in frames]
            final_clear = clear_map_evidence(after)
            diagnostics["clear_map_rejections"] = [
                check.get("reason") for check in [*clear_checks, final_clear]
            ]
            if reason or self._stop_event.is_set() or not all(
                check.get("valid") for check in [*clear_checks, final_clear]
            ):
                diagnostics.update(status="rejected", reason=reason or final_clear.get("reason")
                    or "candidate_map_recovery_unverified")
                raise MushroomControllerError(
                    reason or "candidate_map_recovery_unverified",
                    diagnostics=diagnostics,
                )
            after["candidate"] = deepcopy(dict(candidate))
            after["candidate_map_noop"] = {"verified": True,
                "reason": "candidate_tap_no_callout", "tap_replayed": False,
                "tap_completed_at": tap_completed_at,
                "frame_hashes": [f["frame_hash"] for f in frames],
                "captured_at": [f["captured_at"] for f in frames],
                "before_distances": distances}
            diagnostics.update(status="recovered", reason="candidate_tap_no_callout")
            self._last_candidate_recovery_diagnostics = deepcopy(diagnostics)
            self._action_blocked = False
            return after
        except BaseException as exc:
            self._action_blocked = True
            if isinstance(exc, MushroomControllerError):
                merged = dict(getattr(exc, "diagnostics", {}) or {})
                merged.setdefault("candidate_recovery", deepcopy(self._last_candidate_recovery_diagnostics))
                exc.diagnostics = merged
            else:
                diagnostics.update(status="rejected", reason=str(exc) or "candidate_map_recovery_unverified")
                self._last_candidate_recovery_diagnostics = deepcopy(diagnostics)
            raise

    async def probe_candidate(self, *, frame_hash: str, candidate_index: int) -> dict[str, Any]:
        """Tap one fresh/reference candidate once, then capture its details."""

        if self.profile is not None and profile_reason(self.profile, udid=self.udid) is not None:
            raise MushroomControllerError(profile_reason(self.profile, udid=self.udid) or "navigation_profile_missing")
        frame, candidate = await self._fresh_map_frame(frame_hash, candidate_index)
        probe_profile = self._probe_profile()
        details = await self._open_candidate(frame, candidate)
        details.setdefault("candidate", candidate)
        details["candidate_index"] = details["candidate"]["index"]
        if details.get("map_callout") is not None or details.get("candidate_map_noop") is not None:
            # This branch deliberately has no full-details anchors. Only the
            # separate two-frame card gate may authorize its dismiss action.
            return details
        details["details_evidence"] = details_anchor_evidence(details.get("ocr"), probe_profile)
        if not details["details_evidence"].get("valid"):
            self._action_blocked = True
            raise MushroomControllerError("details_frame_unverified")
        if self.profile is None:
            # The wizard may start with no saved profile.  Build only an
            # uncalibrated draft from this controller-owned map/details pair;
            # it cannot be persisted until ``calibrate_return`` verifies the
            # trusted back point and a post-click map.
            self.profile = build_draft_profile(
                udid=self.udid,
                map_frame_hash=frame["frame_hash"],
                details_frame_hash=details["frame_hash"],
                back_region=DEFAULT_BACK_REGION,
                return_point=DEFAULT_RETURN_POINT,
            )
        details["details_result"] = classify_four_elements(
            details.get("ocr", {}),
            context=dict(details.get("context", {})),
            now=self._clock(),
        )
        self._action_blocked = False
        return details

    async def probe_manual_candidate(
        self,
        *,
        frame_hash: str,
        x: float,
        y: float,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Probe one explicitly marked ordinary mushroom for calibration only.

        This path never assigns an element type, size, target, or location
        proof.  It exists for a map containing only ordinary/grey/red icons,
        where the reference-fit four-element detector legitimately returns no
        automatic candidate.  The command leaves the verified details frame
        owned by this controller; the existing ``calibrate_return`` command
        performs the user-selected safe return and creates the profile.
        """

        if confirmed is not True:
            raise MushroomControllerError("manual_candidate_confirmation_required")
        if self._stop_event.is_set() or self._action_blocked:
            raise MushroomControllerError("action_blocked")
        if not _finite(x) or not _finite(y):
            raise MushroomControllerError("manual_candidate_point_invalid")
        point = (float(x), float(y))
        bootstrap = bootstrap_profile(self.udid)
        map_section = bootstrap.get("map", {})
        region = map_section.get("candidate_region") if isinstance(map_section, Mapping) else None
        if not point_in_box(point, region):
            raise MushroomControllerError("manual_candidate_outside_map")
        # Shared centre UI is known from the icon detector.  User-selected
        # points in that band are never allowed to become a tap target.
        if 0.43 <= point[0] <= 0.57 and point[1] >= 0.47:
            raise MushroomControllerError("manual_candidate_ui_overlap")

        old = self._known_frame(frame_hash, state="map")
        old_patch = _manual_patch_signature(old.get("image_bytes", b""), *point)
        frame = await self._refresh_owned_frame(frame_hash, mode="map")
        new_patch = _manual_patch_signature(frame.get("image_bytes", b""), *point)
        if old_patch is None or new_patch is None:
            raise MushroomControllerError("manual_candidate_patch_unverified")
        distance = _manual_patch_distance(old_patch, new_patch)
        if distance is None or distance > .075:
            raise MushroomControllerError("manual_candidate_patch_changed")
        if _map_distance(old, frame) > .025:
            raise MushroomControllerError("manual_candidate_map_changed")

        selection = {
            "manual": True,
            "confirmed": True,
            "x": point[0],
            "y": point[1],
            "frame_hash": frame["frame_hash"],
            "patch_hash": hashlib.sha256(repr(new_patch).encode()).hexdigest(),
            "patch_distance": distance,
            "type": "unknown",
            "size_verified": False,
            "target": False,
            "coordinate_verified": False,
        }
        await self._post_tap(frame, {"x": point[0], "y": point[1]})
        details = await self._details_after_candidate(frame, {"x": point[0], "y": point[1]})
        details["manual_candidate"] = selection
        details["candidate"] = selection
        details["candidate_index"] = None
        details["details_evidence"] = details_anchor_evidence(details.get("ocr"), bootstrap)
        if not details["details_evidence"].get("valid"):
            self._action_blocked = True
            raise MushroomControllerError("details_frame_unverified")
        if self.profile is None:
            self.profile = build_draft_profile(
                udid=self.udid,
                map_frame_hash=frame["frame_hash"],
                details_frame_hash=details["frame_hash"],
                back_region=DEFAULT_BACK_REGION,
                return_point=DEFAULT_RETURN_POINT,
            )
        # Explicitly expose the non-target nature of this calibration probe;
        # callers must not feed it into the four-element scan classifier.
        details["details_result"] = {
            "outcome": "unknown",
            "screen_state": "mushroom_details",
            "reason": "manual_calibration_candidate_not_target_classification",
            "items": [],
            "density_count": None,
            "model_version": "mushroom-controller-v1",
        }
        self._action_blocked = False
        return details

    async def capture_details(self, *, point: Any = None, epoch: Any = None, gps_ack_at: Any = None) -> dict[str, Any]:
        """Read through transient OCR misses, without replaying any action."""
        for attempt in range(3):
            if self._stop_event.is_set():
                self._action_blocked = True
                raise MushroomControllerError("action_blocked")
            frame = await self._capture(point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="details")
            frame["details_evidence"] = details_anchor_evidence(frame.get("ocr"), self._probe_profile())
            if frame["details_evidence"].get("valid") or self._stop_event.is_set():
                return frame
            if attempt < 2:
                await asyncio.sleep(.25)
        return frame

    async def _fresh_details_frame(self, frame_hash: str) -> dict[str, Any]:
        if self._stop_event.is_set():
            raise MushroomControllerError("action_blocked")
        frame = self._known_frame(frame_hash)
        if frame.get("capture_mode") != "details" and frame.get("screen_state") != "mushroom_details":
            raise MushroomControllerError("frame_state_mismatch")
        # Re-read even inside the age window: returning from a system dialog or
        # a human calibration action can change the details view without
        # changing the WDA app/lock gate.
        return await self._refresh_owned_frame(frame_hash, mode="details")

    async def _stable_map_after(self, details: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Capture a post-return map twice before accepting the back action."""

        context = details.get("context") if isinstance(details, Mapping) else {}
        point = details.get("point") if isinstance(details, Mapping) else None
        epoch = context.get("location_epoch") if isinstance(context, Mapping) else None
        gps_ack_at = context.get("gps_ack_at") if isinstance(context, Mapping) else None
        try:
            for attempt in range(5):
                first = await self._capture(point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="map")
                if first.get("screen_state") == "map":
                    break
                if attempt < 4:
                    await asyncio.sleep(.25)
            else:
                raise MushroomControllerError("map_frame_unverified")
            result = await self._stable_map_frames(
                point=point,
                epoch=epoch,
                gps_ack_at=gps_ack_at,
                first=first,
            )
            if self._stop_event.is_set():
                # Stop can arrive while the last map read is pending. Do not
                # publish a successful return or reopen the action barrier.
                raise MushroomControllerError("action_blocked")
            self._action_blocked = False
            return result
        except BaseException:
            # The back POST has already happened.  Do not retry it when the
            # resulting screen is loading, ambiguous, or otherwise unstable.
            self._action_blocked = True
            raise

    async def calibrate_return(self, *, frame_hash: str, x: float, y: float) -> dict[str, Any]:
        """Use a user-selected, profile-draft back point once and verify map."""

        if profile_reason(self.profile, udid=self.udid) is not None:
            raise MushroomControllerError(profile_reason(self.profile, udid=self.udid) or "navigation_profile_missing")
        raw_details = self.profile.get("details") if isinstance(self.profile, Mapping) else None
        region = raw_details.get("back_region") if isinstance(raw_details, Mapping) else None
        if not _finite(x) or not _finite(y) or not point_in_box((x, y), region):
            raise MushroomControllerError("return_point_outside_trusted_region")
        details = await self._fresh_details_frame(frame_hash)
        evidence = details.get("details_evidence") or details_anchor_evidence(details.get("ocr"), self.profile or {})
        if not evidence.get("valid"):
            raise MushroomControllerError("details_frame_unverified")
        await self._post_tap(details, {"x": float(x), "y": float(y)})
        try:
            after, after_frames = await self._stable_map_after(details)
        except ObservationError as exc:
            if str(exc) in {"map_frame_unverified", "map_frame_not_stable"}:
                raise MushroomControllerError("return_not_verified") from exc
            raise
        profile = deepcopy(self.profile)
        details_section = profile.setdefault("details", {})
        details_section["return_point"] = [float(x), float(y)]
        draft = profile.get("calibration_draft", {})
        map_frame_hash = draft.get("map_frame_hash") if isinstance(draft, Mapping) else None
        if not isinstance(map_frame_hash, str) or not map_frame_hash:
            map_frame_hash = self._last_map_frame.get("frame_hash") if self._last_map_frame else details.get("frame_hash")
        profile.pop("calibration_draft", None)
        profile["calibration"] = {
            "map_frame_hash": map_frame_hash,
            "details_frame_hash": details["frame_hash"],
            "return_frame_hash": after["frame_hash"],
            "return_point": [float(x), float(y)],
            "captured_at": after["captured_at"],
            "analysis_finished_at": after.get("analysis_finished_at"),
            "stability_frame_hashes": [item["frame_hash"] for item in after_frames],
        }
        reason = profile_reason(profile, udid=self.udid, require_calibrated=True)
        if reason is not None:
            self._action_blocked = True
            raise MushroomControllerError(reason)
        self.profile = profile
        return {"profile": deepcopy(profile), "frame": after}

    async def _return_to_map(self, details: Mapping[str, Any]) -> dict[str, Any]:
        if not is_calibrated(self.profile, udid=self.udid):
            raise MushroomControllerError("navigation_profile_not_calibrated")
        if details.get("candidate_map_callout_recovery", {}).get("verified") is True:
            # The recovery branch already dismissed the visible map card and
            # verified a fresh stable bird's-eye map.  Do not send another
            # back/icon tap here; the next candidate must use this owned map.
            current = self._known_frame(details.get("frame_hash"), state="map")
            if current.get("map_view_evidence", {}).get("mode") != "birdseye" or self._action_blocked:
                raise MushroomControllerError("candidate_map_recovery_unverified")
            return current
        if details.get("candidate_map_noop", {}).get("verified") is True:
            # Recovery already captured two clear post-tap maps. There is no
            # card to dismiss and therefore no second gesture to send.
            current = self._known_frame(details.get("frame_hash"), state="map")
            if current.get("map_view_evidence", {}).get("mode") != "birdseye" or self._action_blocked:
                raise MushroomControllerError("candidate_map_recovery_unverified")
            return current
        if details.get("map_callout") is not None:
            return await self._dismiss_map_callout(details)
        returning = self.profile.get("details", {})
        point = returning.get("return_point") if isinstance(returning, Mapping) else None
        region = returning.get("back_region") if isinstance(returning, Mapping) else None
        if not point_in_box(point, region):
            raise MushroomControllerError("return_point_outside_trusted_region")
        await self._post_tap(details, {"x": point[0], "y": point[1]})
        try:
            after, _after_frames = await self._stable_map_after(details)
        except ObservationError as exc:
            if str(exc) in {"map_frame_unverified", "map_frame_not_stable"}:
                raise MushroomControllerError("return_not_verified") from exc
            raise
        return after

    def _unknown(self, reason: str, *, frame: Mapping[str, Any] | None = None, entries: list[Any] | None = None) -> dict[str, Any]:
        frame = frame or self._last_frame or {}
        context = frame.get("context") if isinstance(frame, Mapping) else {}
        pending = []
        for entry in entries or []:
            if isinstance(entry, Mapping) and entry.get("result", {}).get("outcome") == "unknown":
                hints = entry["result"].get("pending_candidates")
                if isinstance(hints, list):
                    pending.extend(deepcopy(hints))
                elif isinstance(entry.get("candidate"), Mapping):
                    pending.append({"candidate": deepcopy(entry["candidate"]),
                        "reason": entry["result"].get("reason", "candidate_details_unverified")})
        return {
            "outcome": "unknown",
            "screen_state": frame.get("screen_state", "unknown"),
            "reason": reason,
            "items": [],
            "density_count": None,
            "model_version": "mushroom-controller-v1",
            "entries": entries or [],
            "pending_candidates": pending[:20],
            "map_detail_binding_verified": False,
            "game_location_verified": False,
            "device_udid": self.udid,
            "location_epoch": context.get("location_epoch") if isinstance(context, Mapping) else None,
        }

    def _phone_frame_reason(self, frame: Mapping[str, Any], *, epoch: Any, gps_ack_at: Any, checked_at: float | None = None) -> str | None:
        context = frame.get("context")
        if not isinstance(context, Mapping):
            return "frame_binding_unverified"
        if (
            context.get("source") != "phone"
            or not _same_udid(context.get("device_udid"), self.udid)
            or not _same_udid(context.get("expected_udid"), self.udid)
            or context.get("app_verified") is not True
            or context.get("location_epoch") != epoch
            or context.get("expected_epoch") != epoch
            or context.get("gps_ack_at") != gps_ack_at
        ):
            return "frame_binding_unverified"
        captured_at = context.get("captured_at")
        if not _finite(captured_at) or not _finite(gps_ack_at):
            return "phone_gps_ack_missing"
        now = self._clock() if checked_at is None else checked_at
        if not _finite(now) or captured_at > now or gps_ack_at > now:
            return "phone_frame_future"
        if frame.get("captured_at", captured_at) != captured_at:
            return "frame_binding_unverified"
        analysis = frame.get("analysis_finished_at")
        if analysis is not None and (not _finite(analysis) or not captured_at <= analysis <= now):
            return "phone_frame_time_order_invalid"
        if captured_at < gps_ack_at:
            return "phone_frame_before_gps_ack"
        if frame.get("capture_started_at", captured_at) < self._foreground_recovered_at:
            return "phone_frame_before_foreground_recovery"
        if now - captured_at > MAX_FRAME_AGE_SECONDS:
            return "phone_frame_stale"
        return None

    @staticmethod
    def _capture_record(frame: Mapping[str, Any]) -> dict[str, Any]:
        context = frame.get("context") or {}
        return {
            "frame_hash": frame.get("frame_hash"),
            "screenshot_hash": frame.get("screenshot_hash"),
            "captured_at": frame.get("captured_at"),
            "analysis_finished_at": frame.get("analysis_finished_at"),
            "checked_at": frame.get("verification_checked_at", frame.get("stability_checked_at")),
            "device_udid": context.get("device_udid"),
            "location_epoch": context.get("location_epoch"),
            "gps_ack_at": context.get("gps_ack_at"),
        }

    def _record_frame_evidence(self, evidence: dict[str, Any], frame: Mapping[str, Any], frame_hashes: list[str] | None = None) -> None:
        """Update the selected screenshot's metadata atomically, on every exit."""
        hashes = list(evidence.get("frame_hashes", []) if frame_hashes is None else frame_hashes)
        digest = frame.get("screenshot_hash") or frame.get("frame_hash")
        if digest and digest not in hashes:
            hashes.append(digest)
        evidence.update(
            captured_at=frame.get("captured_at"),
            analysis_finished_at=frame.get("analysis_finished_at"),
            observed_at=self._clock(),
            screenshot_hash=digest,
            frame_hashes=hashes,
            selected_capture=self._capture_record(frame),
        )

    @staticmethod
    def _evidence_base(*, udid: str, epoch: Any, gps_ack_at: Any) -> dict[str, Any]:
        return {
            "device_udid": udid,
            "location_epoch": epoch,
            "gps_ack_at": gps_ack_at,
            "captured_at": None,
            "analysis_finished_at": None,
            "observed_at": None,
            "screenshot_hash": None,
            "frame_hashes": [],
            "stability_frame_hashes": [],
            "map_before_move_fingerprint": None,
            "map_after_move_fingerprint": None,
            "map_refresh_changed": None,
            "candidate_wait_mode": "not_started",
            "early_candidate_at": None,
            "empty_wait_seconds": None,
            "empty_wait_polls": 0,
            "empty_wait_verified": None,
            "candidate_retry_after_empty": False,
            "candidate_retry_at": None,
            "radar_observation_verified": False,
            "map_navigation_verified": False,
            "navigation_roundtrip_verified": False,
            "detector_rejected_candidates": [],
            "game_location_verified": False,
            "mushroom_exact_coordinates_verified": False,
            "map_detail_binding_verified": False,
        }

    @staticmethod
    def _radar_pending_candidates(
        candidates: list[Any],
    ) -> list[dict[str, Any]]:
        """Keep detector candidates as clues without authorizing a tap."""

        pending: list[dict[str, Any]] = []
        # Radar is an observation path: do not apply the verified-mode
        # inspection budget to the evidence it returns.  The detector already
        # bounds its output, and every item remains explicitly non-tappable.
        for candidate in candidates:
            if not isinstance(candidate, Mapping):
                continue
            pending.append({
                "candidate": deepcopy(dict(candidate)),
                "reason": "radar_candidate_unverified",
                "tap_allowed": False,
            })
        return pending

    @classmethod
    def _attach_radar_candidates(
        cls,
        result: dict[str, Any],
        evidence: dict[str, Any],
        detection: Any,
    ) -> list[Any] | None:
        """Attach raw radar clues while keeping the gesture boundary closed."""

        if not isinstance(detection, Mapping):
            return None
        observed = detection.get("candidates")
        if not isinstance(observed, list):
            return None
        copied = deepcopy(observed)
        evidence["observed_icon_candidates"] = copied
        cls._attach_radar_diagnostics(evidence, detection)
        result["icon_candidates"] = copied
        result["pending_candidates"] = cls._radar_pending_candidates(observed)
        return observed

    @staticmethod
    def _attach_radar_diagnostics(
        evidence: dict[str, Any],
        detection: Any,
    ) -> None:
        """Retain detector diagnostics without treating them as target clues."""

        if not isinstance(detection, Mapping):
            return
        evidence["icon_diagnostics"] = deepcopy(detection.get("diagnostics", {}))
        evidence["detector_rejected_candidates"] = (
            ManagedMushroomController._radar_detector_rejections(detection)
        )

    @staticmethod
    def _radar_detector_rejections(detection: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Expose bounded edge/filter clues, never as tap-ready candidates.

        The detector intentionally drops clamped edge windows before emitting
        ``icon_candidates``.  Radar can retain those diagnostics for review,
        but the controller never feeds them to ``candidate_for_index`` or a
        gesture path.
        """

        diagnostics = detection.get("diagnostics")
        if not isinstance(diagnostics, Mapping):
            return []
        kept: list[dict[str, Any]] = []
        sources = ((diagnostics.get("proposal_details"), {"clipped_edge_window"}, 12),
                   (diagnostics.get("archived_candidates"), {"object_window_unanchored", "legacy_candidate_not_selected", "localized_object_unclassified"}, 20))
        for details, reasons, limit in sources:
            if not isinstance(details, list):
                continue
            count = 0
            for detail in details:
                if not isinstance(detail, Mapping) or detail.get("rejection_reason") not in reasons:
                    continue
                item = {key: deepcopy(detail[key]) for key in ("bbox", "best_type", "score", "rejection_reason") if key in detail}
                item["tap_allowed"] = False
                if item not in kept:
                    kept.append(item)
                    count += 1
                if count >= limit:
                    break
        return kept

    async def _confirmed_map_callout(self, first: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Read the visible name twice; keep label proof distinct from full details."""
        from core.mushroom_callout import (callout_evidence,
            callout_dismissal_evidence, classify_map_callout,
            non_mushroom_callout_dismissal_evidence)
        self._action_blocked = True
        context = first.get("context") or {}
        candidate = first.get("candidate") or {}
        tap = candidate.get("tap")
        callout_kind = (first.get("map_callout") or {}).get("callout_kind")
        dismissal_reader = (non_mushroom_callout_dismissal_evidence
            if callout_kind == "non_mushroom_map_object"
            else callout_dismissal_evidence)
        first_checked_at = self._clock()
        reason = self._phone_frame_reason(first, epoch=context.get("location_epoch"),
            gps_ack_at=context.get("gps_ack_at"), checked_at=first_checked_at)
        first_card = dismissal_reader(first, selected_point=tap)
        if (reason or not isinstance(tap, Mapping) or not first_card.get("dismissal_eligible")
                or first.get("map_view_evidence", {}).get("mode") != "birdseye"):
            raise MushroomControllerError(reason or "callout_confirmation_unverified")
        second = await self._capture(point=first.get("point"), epoch=context.get("location_epoch"),
            gps_ack_at=context.get("gps_ack_at"), mode="details")
        second_checked_at = self._clock()
        reason = self._phone_frame_reason(second, epoch=context.get("location_epoch"),
            gps_ack_at=context.get("gps_ack_at"), checked_at=second_checked_at)
        card = dismissal_reader(second, selected_point=tap)
        same_title = "".join(str(first_card.get("title", "")).casefold().split()) == "".join(str(card.get("title", "")).casefold().split())
        boxes = (first_card.get("box"), card.get("box"))
        same_box = all(isinstance(box, Mapping) for box in boxes) and all(
            abs(boxes[0][key] - boxes[1][key]) <= .025 for key in ("x", "y", "width", "height"))
        if (reason or self._stop_event.is_set() or not card.get("dismissal_eligible")
                or second.get("map_view_evidence", {}).get("mode") != "birdseye"
                or not same_box or second["captured_at"] <= first["captured_at"]):
            raise MushroomControllerError(reason or "callout_confirmation_unverified")
        second["verification_checked_at"] = second_checked_at
        second["candidate"] = deepcopy(candidate)
        second["map_callout"] = {**card, "selected_point": deepcopy(dict(tap)),
            "dismissal_verified": True}
        second["title_agreement"] = {"verified": same_title, "agreement_count": 2 if same_title else 0,
            "purpose": "map_card_label", "first_checked_at": first_checked_at,
            "frame_hashes": [first["frame_hash"], second["frame_hash"]],
            "captured_at": [first["captured_at"], second["captured_at"]]}
        confidence = min(first_card["label_confidence"], card["label_confidence"])
        first_item = classify_map_callout(callout_evidence(first, selected_point=tap))
        item = classify_map_callout(callout_evidence(second, selected_point=tap))
        if callout_kind == "non_mushroom_map_object" and same_title:
            # This rejects only the selected false-positive proposal. It does
            # not claim that the city contains no target mushrooms and must
            # not leave the known non-mushroom object in the review queue.
            result = self._unknown("candidate_rejected_non_mushroom_overlay", frame=second)
            result.update(map_callout_binding_verified=True,
                model_version="mushroom-map-card-v1", pending_candidates=[])
        elif same_title and first_item is not None and item is not None:
            item = {**item, "confidence": confidence}
            result = {"outcome": "found" if item.get("target") else "no_target", "screen_state": "map",
                "reason": "target_found_map_card_phone" if item.get("target") else "verified_non_target_map_card",
                "items": [item], "density_count": None, "map_callout_binding_verified": True,
                "model_version": "mushroom-map-card-v1", "map_detail_binding_verified": False,
                "game_location_verified": False}
        else:
            uncertain_reason = "callout_label_low_confidence" if same_title else "callout_title_disagreement"
            result = self._unknown(uncertain_reason, frame=second)
            result["pending_candidates"] = [{"candidate": deepcopy(candidate),
                "label": card["title"], "ocr_confidence": confidence,
                "text": None if same_title else f"前次：{first_card['title']}；本次：{card['title']}",
                "reason": uncertain_reason}]
            # Two independently fresh cards with the same geometry suffice
            # to dismiss a map overlay, not to certify disagreeing OCR text.
        second["candidate_details_type_verified"] = False
        second["candidate_callout_binding_verified"] = True
        second["candidate_binding_source"] = "map_card_label"
        self._action_blocked = False
        return second, result

    async def _dismiss_map_callout(self, frame: Mapping[str, Any]) -> dict[str, Any]:
        """Toggle the selected icon once, then require a stable map with card gone."""
        from core.mushroom_callout import (callout_dismissal_evidence,
            non_mushroom_callout_dismissal_evidence, _dark_background)
        from PIL import Image
        stored = frame.get("map_callout") or {}
        tap = (frame.get("candidate") or {}).get("tap")
        dismissal_reader = (non_mushroom_callout_dismissal_evidence
            if stored.get("callout_kind") == "non_mushroom_map_object"
            else callout_dismissal_evidence)
        card = dismissal_reader(frame, selected_point=tap)
        if (stored.get("dismissal_verified") is not True
                or stored.get("selected_point") != tap or not isinstance(tap, Mapping)
                or not card.get("dismissal_eligible")
                or not point_in_box((tap.get("x"), tap.get("y")), (.02, .08, .96, .73))):
            self._action_blocked = True
            raise MushroomControllerError("callout_dismissal_unverified")
        await self._post_tap(frame, tap)
        try:
            after, _ = await self._stable_map_after(frame)
            if after.get("map_view_evidence", {}).get("mode") != "birdseye":
                raise MushroomControllerError("callout_dismissal_unverified")
            box = tuple(card["box"][key] for key in ("x", "y", "width", "height"))
            with Image.open(io.BytesIO(after["image_bytes"])) as image:
                if _dark_background(image.convert("RGB"), box):
                    raise MushroomControllerError("callout_dismissal_unverified")
            after["callout_dismissal_verified"] = True
            return after
        except BaseException:
            self._action_blocked = True
            raise

    async def _confirmed_details(self, first: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Confirm two fresh map-card labels or two fully anchored detail titles."""
        recovery = first.get("candidate_map_callout_recovery")
        if isinstance(recovery, Mapping) and recovery.get("verified") is True:
            result = recovery.get("result")
            if not isinstance(result, Mapping):
                raise MushroomControllerError("candidate_map_recovery_unverified")
            # The map card was already read twice and dismissed by the
            # recovery routine.  Re-reading it here would be a duplicate
            # navigation path and could strand the scan on a stable map.
            return first, deepcopy(dict(result))
        if first.get("candidate_map_noop", {}).get("verified") is True:
            result = self._unknown("candidate_tap_no_callout", frame=first)
            result["pending_candidates"] = [{"candidate": deepcopy(first.get("candidate")),
                "reason": "candidate_tap_no_callout"}]
            return first, result
        if first.get("map_callout") is not None:
            return await self._confirmed_map_callout(first)
        # The phone is on details. Until the entire confirmation read finishes
        # normally, screenshot failure/cancellation must not permit another
        # location write. Reads themselves do not consult this action barrier.
        self._action_blocked = True
        context = first.get("context") or {}
        first_checked_at = self._clock()
        first_reason = self._phone_frame_reason(first, epoch=context.get("location_epoch"), gps_ack_at=context.get("gps_ack_at"))
        first_classified = classify_four_elements(first.get("ocr", {}), context=dict(context), now=first_checked_at)
        # A single changing numeric-strength OCR score must not strand the
        # phone on an otherwise readable sheet. Retry reads only; every new
        # frame must pass the same navigation gate and original freshness.
        for attempt in range(3):
            if self._stop_event.is_set():
                raise MushroomControllerError("action_blocked")
            second = await self._capture(point=first.get("point"), epoch=context.get("location_epoch"),
                                         gps_ack_at=context.get("gps_ack_at"), mode="details")
            if second.get("details_evidence", {}).get("valid") or self._stop_event.is_set():
                break
            if attempt < 2:
                await asyncio.sleep(.25)
        if not second.get("details_evidence", {}).get("valid"):
            self._action_blocked = True
            raise MushroomControllerError("details_frame_unverified")
        second_checked_at = self._clock()
        second_reason = self._phone_frame_reason(second, epoch=context.get("location_epoch"),
            gps_ack_at=context.get("gps_ack_at"), checked_at=second_checked_at)
        if second_reason is not None:
            raise MushroomControllerError(second_reason)
        second["candidate"] = deepcopy(first.get("candidate"))
        classified = [first_classified, classify_four_elements(second.get("ocr", {}),
            context=dict(second.get("context", {})), now=second_checked_at)]
        def signature(result):
            if result.get("outcome") not in {"found", "no_target"} or len(result.get("items", [])) != 1:
                return None
            item = result["items"][0]
            return item.get("size"), item.get("type"), "".join(str(item.get("label", "")).split()).casefold()
        first_signature, second_signature = map(signature, classified)
        valid = (first_signature is not None and first_signature == second_signature
                 and _finite(first.get("captured_at")) and _finite(second.get("captured_at"))
                 and second["captured_at"] > first["captured_at"]
                 and first_reason is None
                 and second_reason is None)
        second["verification_checked_at"] = second_checked_at
        second["title_agreement"] = {"verified": valid, "frame_hashes": [first["frame_hash"], second["frame_hash"]],
            "captured_at": [first.get("captured_at"), second.get("captured_at")],
            "first_checked_at": first_checked_at, "agreement_count": 2 if valid else 0}
        result = classified[1] if valid else self._unknown("title_roi_unverified", frame=second)
        candidate_type = first.get("candidate", {}).get("type") if isinstance(first.get("candidate"), Mapping) else None
        type_matches = valid and second_signature[1] == candidate_type
        callout = first.get("callout_evidence")
        if isinstance(callout, Mapping):
            from core.mushroom_probe import _compact, _parse_label
            title = callout.get("title")
            _, parsed = _parse_label(_compact(title)) if isinstance(title, str) else (None, None)
            candidate_tap = (first.get("candidate") or {}).get("tap")
            card_tap = callout.get("tap")
            card_box = callout.get("box")
            card_hash = callout.get("frame_hash")
            card_shape_valid = (isinstance(card_tap, Mapping) and isinstance(card_box, Mapping)
                and point_in_box((card_tap.get("x"), card_tap.get("y")),
                    tuple(card_box.get(key) for key in ("x", "y", "width", "height"))))
            # Template class is only a suggestion. A spatially bound card
            # plus two agreeing full details titles is the stronger identity
            # evidence when the icon's water/crystal prediction was wrong.
            type_matches = bool(valid and callout.get("valid") is True
                and callout.get("reason") == "callout_verified"
                and isinstance(card_hash, str) and len(card_hash) == 64
                and all(value in "0123456789abcdef" for value in card_hash.lower())
                and _finite(callout.get("label_confidence")) and .45 <= callout["label_confidence"] <= 1
                and card_shape_valid
                and isinstance(candidate_tap, Mapping) and callout.get("selected_point") == candidate_tap
                and isinstance(parsed, Mapping)
                and (parsed.get("size"), parsed.get("type")) == second_signature[:2])
            second["callout_evidence"] = deepcopy(callout)
        second["icon_type_agreement"] = bool(valid and second_signature[1] == candidate_type)
        second["candidate_details_type_verified"] = bool(type_matches)
        second["candidate_binding_source"] = "verified_callout" if isinstance(callout, Mapping) and type_matches else "icon_type" if type_matches else None
        if result.get("outcome") in {"found", "no_target"} and not type_matches and (result.get("outcome") == "found" or isinstance(callout, Mapping)):
            result = self._unknown("candidate_details_type_mismatch", frame=second)
        self._action_blocked = self._stop_event.is_set()
        return second, result

    @asynccontextmanager
    async def _candidate_inspection_budget(self):
        """Bound a gesture-bearing roundtrip without replaying uncertain actions.

        The timer closes action gates and publishes the reason even when a
        child suppresses cancellation. The same owner remains alive until it
        quiesces; neither the timer nor this scope releases the device lease.
        """
        expired = False
        self.diagnostics["candidate_verification"] = {
            "state": "verifying", "timeout_seconds": VERIFIED_CANDIDATE_TIMEOUT_SECONDS,
        }

        def expire():
            nonlocal expired
            expired = True
            self.request_stop()
            self._action_blocked = True
            self.diagnostics.update(controller_wait_reason="candidate_verification_timeout",
                                    controller_error="candidate_verification_timeout")
            self.diagnostics["candidate_verification"]["state"] = "timed_out_waiting_for_quiescence"

        timer = asyncio.get_running_loop().call_later(VERIFIED_CANDIDATE_TIMEOUT_SECONDS, expire)
        try:
            try:
                async with asyncio.timeout(VERIFIED_CANDIDATE_TIMEOUT_SECONDS):
                    yield
            except TimeoutError as exc:
                expire()
                raise MushroomControllerError("candidate_verification_timeout") from exc
            except Exception as exc:
                # A late read may settle normally after suppressing cancellation;
                # its next action gate then raises action_blocked. Preserve the
                # original deadline reason, not that secondary symptom.
                if expired:
                    raise MushroomControllerError("candidate_verification_timeout") from exc
                raise
            if expired:
                # A swallowed cancellation is not successful verification.
                raise MushroomControllerError("candidate_verification_timeout")
            self.diagnostics["candidate_verification"]["state"] = "finished"
        finally:
            timer.cancel()
            if expired:
                self.diagnostics["candidate_verification"]["state"] = "timed_out_quiescent"

    async def inspect_candidates(
        self,
        *,
        point: Any,
        epoch: Any,
        gps_ack_at: Any,
        stop_requested: Callable[[], bool] = lambda: False,
        inspect_details: bool = True,
    ) -> dict[str, Any]:
        """Inspect a map, optionally opening details for each candidate.

        ``inspect_details=False`` is the zero-gesture radar path.  It keeps
        all map candidates as pending clues and never calls a probe, map-view
        refresh, or return gesture.  Verified mode retains the historical
        map→details→map flow.
        """

        if type(inspect_details) is not bool:
            raise MushroomControllerError("inspection_mode_invalid")
        # A controller explicitly marked read-only must remain read-only even
        # if an older caller forgets to pass the new flag.  This fails closed:
        # it can only reduce gestures, never manufacture a verified result.
        radar = inspect_details is False or self.read_only_scan

        if stop_requested() or self._stop_event.is_set():
            result = self._unknown("stopped_before_capture")
            return {"result": result, "evidence": self._evidence_base(udid=self.udid, epoch=epoch, gps_ack_at=gps_ack_at), "image_bytes": b""}
        if not _finite(gps_ack_at):
            result = self._unknown("phone_gps_ack_missing")
            return {"result": result, "evidence": self._evidence_base(udid=self.udid, epoch=epoch, gps_ack_at=gps_ack_at), "image_bytes": b""}

        evidence_base = self._evidence_base(udid=self.udid, epoch=epoch, gps_ack_at=gps_ack_at)
        stable_prior = None
        try:
            first = await self._capture(point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="map")
            if self._is_birdseye_map(first) or (radar and self._sparse_map_ui(first)):
                # Radar: an element on the OLD map is not this point's clue;
                # wait for the reload like an empty map (recording 1d626038).
                if first.get("icon_candidates") and (
                        not radar or self._map_refreshed(getattr(self, "_before_move_frame", None), first)):
                    evidence_base.update(
                        candidate_wait_mode="initial_candidates",
                        early_candidate_at=first.get("captured_at"),
                        empty_wait_seconds=0.0,
                    )
                else:
                    elapsed = self._clock() - float(gps_ack_at)
                    if not _finite(elapsed) or elapsed < 0:
                        evidence_base.update(
                            candidate_wait_mode="wait_unverified",
                            empty_wait_verified=False,
                            empty_wait_unverified_reason="clock_nonfinite" if not _finite(elapsed)
                            else "clock_before_ack",
                        )
                        raise MushroomControllerError("map_load_wait_unverified")
                    if elapsed < EMPTY_MAP_SETTLE_SECONDS:
                        first, wait_evidence = await self._wait_for_empty_map_candidate(
                            first=first,
                            point=point,
                            epoch=epoch,
                            gps_ack_at=float(gps_ack_at),
                            stop_requested=stop_requested,
                            **({"radar": True} if radar else {}),
                        )
                        stable_prior = wait_evidence.pop("_stable_prior", None)
                        evidence_base.update(wait_evidence)
                        if wait_evidence.get("empty_wait_verified") is False:
                            raise MushroomControllerError("map_load_wait_unverified")
                    else:
                        evidence_base.update(
                            candidate_wait_mode="late_empty_no_wait" if elapsed >= EMPTY_MAP_SETTLE_SECONDS
                            else "ack_time_unusable",
                            empty_wait_seconds=None,
                        )
            else:
                # Unknown/non-map frames must go through the normal stability
                # and binding checks; they are never another empty-map sample.
                evidence_base.update(candidate_wait_mode="non_map_passthrough")
            frame, stable_frames = await self._stable_map_frames(
                point=point,
                epoch=epoch,
                gps_ack_at=gps_ack_at,
                first=first,
                **({"prior": stable_prior} if stable_prior is not None else {}),
            )
            # An early candidate can be a transient sprite while the map is
            # still settling.  Do not turn its first stable empty successor
            # into a negative result before the original +15 s boundary.
            if (evidence_base.get("candidate_wait_mode") == "early_candidate"
                    and self._is_birdseye_map(frame)
                    and not frame.get("icon_candidates")):
                retry_now = self._clock()
                deadline = float(gps_ack_at) + EMPTY_MAP_SETTLE_SECONDS
                if not _finite(retry_now):
                    evidence_base.update(
                        candidate_retry_after_empty=True,
                        candidate_retry_at=retry_now,
                        empty_wait_verified=False,
                        empty_wait_unverified_reason="clock_nonfinite_after_candidate",
                    )
                    raise MushroomControllerError("map_load_wait_unverified")
                if retry_now < deadline:
                    evidence_base.update(
                        candidate_retry_after_empty=True,
                        candidate_retry_at=retry_now,
                    )
                    await self._wait_for_empty_map_poll(
                        deadline - retry_now,
                        stop_requested,
                    )
                    if stop_requested() or self._stop_event.is_set():
                        raise MushroomControllerError("stopped_before_capture")
                    retry_first = await self._capture(
                        point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="map")
                    if stop_requested() or self._stop_event.is_set():
                        raise MushroomControllerError("stopped_before_capture")
                    frame, stable_frames = await self._stable_map_frames(
                        point=point,
                        epoch=epoch,
                        gps_ack_at=gps_ack_at,
                        first=retry_first,
                    )
                    retry_finished = self._clock()
                    if (not _finite(retry_finished)
                            or (retry_finished < deadline and not frame.get("icon_candidates"))):
                        evidence_base.update(
                            empty_wait_verified=False,
                            empty_wait_unverified_reason="candidate_retry_before_deadline",
                        )
                        raise MushroomControllerError("map_load_wait_unverified")
                    evidence_base["candidate_retry_at"] = retry_finished
            before = getattr(self, "_before_move_frame", None)
            if (radar and before is not None and _finite(gps_ack_at)
                    and not self._map_refreshed(before, frame)):
                # A visible mushroom on the OLD map must not bypass the
                # loading allowance just because it looks like a candidate.
                # One bounded, capture-only wait uses the original ACK time;
                # retries do not reset it or resend GPS/toggle the map.
                wait = max(0., float(gps_ack_at) + EMPTY_MAP_SETTLE_SECONDS - self._clock())
                self.diagnostics["map_refresh"] = {"state": "unchanged", "wait_seconds": wait}
                if wait > 0:
                    self.diagnostics["map_refresh"]["state"] = "waiting"
                    await self._wait_for_empty_map_poll(wait, stop_requested)
                    refreshed = await self._capture(point=point, epoch=epoch, gps_ack_at=gps_ack_at, mode="map")
                    frame, stable_frames = await self._stable_map_frames(
                        point=point, epoch=epoch, gps_ack_at=gps_ack_at, first=refreshed)
                    evidence_base["radar_refresh_wait_seconds"] = wait
                distance = _map_distance(before, frame)
                self.diagnostics["map_refresh"].update(
                    state="changed" if self._map_refreshed(before, frame) else "unchanged", distance=distance)
            if (before is not None
                    and (not self._map_refreshed(before, frame) if radar else _map_distance(before, frame) <= .025)
                    and frame.get("map_view_evidence", {}).get("mode") == "birdseye"):
                if radar:
                    # The old map may still be on screen after a successful
                    # GPS write.  Radar records the clear-map proof so the
                    # session may safely continue, but never toggles the view
                    # selector to manufacture a refresh.
                    from core.mushroom_clear_map import radar_map_evidence

                    clear_checks = [radar_map_evidence(item) for item in stable_frames]
                    clear_ok = bool(
                        len(stable_frames) == 2
                        and all(check.get("valid") for check in clear_checks)
                    )
                    evidence_base.update(
                        clear_map_evidence=deepcopy(clear_checks),
                        map_navigation_verified=bool(
                            clear_ok
                            and not self._action_blocked
                            and not self._stop_event.is_set()
                            and not stop_requested()
                            and self._phone_frame_reason(
                                frame, epoch=epoch, gps_ack_at=gps_ack_at
                            ) is None
                        ),
                        radar_observation_verified=False,
                    )
                    # Still a clear map on screen now: it may stand in for the
                    # next pre-GPS capture like a verified observation.
                    self._radar_clear_frame = None
                    if evidence_base.get("map_navigation_verified") is True:
                        frame.setdefault("map_fingerprint", self._map_fingerprint(frame))
                        self._radar_clear_frame = frame
                    detection = frame.get("icon_detection")
                    result = self._unknown("map_refresh_unverified", frame=frame)
                    # This frame is still bound to the prior GPS point. Keep
                    # diagnostics and edge rejection reasons, but never pass
                    # its icon list forward as candidates for the new point.
                    self._attach_radar_diagnostics(evidence_base, detection)
                    result["radar_observation_verified"] = False
                    self._record_frame_evidence(
                        evidence_base,
                        frame,
                        [item["frame_hash"] for item in stable_frames],
                    )
                    return {
                        "result": result,
                        "evidence": evidence_base,
                        "image_bytes": frame.get("image_bytes", b""),
                    }
                else:
                    frame, stable_frames = await self._refresh_map_view(frame)
        except asyncio.CancelledError:
            # Radar has not sent gestures: a per-read deadline may cancel
            # this capture and retry it. Do not permanently poison its
            # controller with request_stop. Gesture-capable cancellation
            # remains blocked against any automatic replay.
            if not radar:
                self.request_stop()
            raise
        except ObservationError as exc:
            sparse = None
            if str(exc) == "map_frame_not_stable":
                try:
                    sparse = await self._sparse_map_frame(point=point, epoch=epoch, gps_ack_at=gps_ack_at)
                except ObservationError:
                    sparse = None
            if sparse is not None:
                # Nothing on an empty map can be inspected or proven absent.
                # Record a bounded unknown and let the scan move on.
                evidence_base.update(map_navigation_verified=True, radar_observation_verified=False,
                                     sparse_map=True)
                self._record_frame_evidence(evidence_base, sparse)
                self._radar_clear_frame = sparse if radar else None
                result = self._unknown("sparse_map_no_roads", frame=sparse)
                result["radar_observation_verified"] = False
                return {"result": result, "evidence": evidence_base, "image_bytes": sparse.get("image_bytes", b"")}
            if radar and str(exc) in RADAR_READ_RETRY_CODES:
                # Let the session's bounded read-only retry policy decide
                # whether to recapture.  No action has been dispatched here.
                raise
            fallback = self._last_frame or {}
            self._record_frame_evidence(evidence_base, fallback)
            result = self._unknown(str(exc) or "map_frame_not_stable", frame=fallback)
            return {"result": result, "evidence": evidence_base, "image_bytes": fallback.get("image_bytes", b"")}

        stable_hashes = [item["frame_hash"] for item in stable_frames]
        before_fingerprint = self._before_move_fingerprint
        after_fingerprint = frame.get("map_fingerprint")
        before_frame = getattr(self, "_before_move_frame", None)
        refresh_changed = (None if before_frame is None else
                           self._map_refreshed(before_frame, frame) if radar else
                           _map_distance(before_frame, frame) > .025)
        evidence_base.update(
            stability_frame_hashes=stable_hashes,
            stability_captures=deepcopy(frame.get("stability_captures", [])),
            map_before_move_fingerprint=before_fingerprint,
            map_after_move_fingerprint=after_fingerprint,
            map_refresh_changed=refresh_changed,
            view_refresh_frame_hashes=frame.get("view_refresh_frame_hashes", []),
        )
        self._record_frame_evidence(evidence_base, frame, stable_hashes)
        if before_fingerprint is not None and refresh_changed is not True:
            # A GPS write may have succeeded while the old map remained on
            # screen.  Keep the observation closed rather than attaching it to
            # the new point; this is deliberately weaker than location proof.
            result = self._unknown("map_refresh_unverified", frame=frame)
            # Do not attach candidates to an unchanged old map. A fresh,
            # clear navigation surface may nevertheless proceed to another
            # city; geographic uncertainty is not an uncertain gesture.
            from core.mushroom_clear_map import clear_map_evidence, radar_map_evidence
            map_proof = radar_map_evidence if radar else clear_map_evidence
            clear_checks = [map_proof(item) for item in stable_frames]
            evidence_base["clear_map_evidence"] = deepcopy(clear_checks)
            evidence_base["map_navigation_verified"] = bool(
                not self._action_blocked and not self._stop_event.is_set()
                and not stop_requested()
                and self._phone_frame_reason(frame, epoch=epoch, gps_ack_at=gps_ack_at) is None
                and len(stable_frames) == 2
                and all(check.get("valid") for check in clear_checks))
            if radar:
                detection = frame.get("icon_detection")
                # The screenshot/diagnostics remain useful for audit, but
                # candidates from an unchanged old map must not be attached
                # to the new GPS point or surfaced as pending tap clues.
                self._attach_radar_diagnostics(evidence_base, detection)
                result["radar_observation_verified"] = False
                evidence_base["radar_observation_verified"] = False
            return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}

        # Each stability frame was independently checked when acquired by
        # _stable_map_frames. Waiting for the second must not retroactively
        # expire the first. Actions still use only the fresh latest frame.
        frame_reason = self._phone_frame_reason(frame, epoch=epoch, gps_ack_at=gps_ack_at)
        if frame_reason is not None:
            result = self._unknown(frame_reason, frame=frame)
            if radar:
                # Binding/freshness failure means this icon list cannot be
                # attributed to the current point. Preserve diagnostics only.
                self._attach_radar_diagnostics(evidence_base, frame.get("icon_detection"))
                # Binding/freshness failure is never radar proof, even when
                # the detector happened to return a plausible icon list.
                evidence_base["radar_observation_verified"] = False
                evidence_base["map_navigation_verified"] = False
                result["radar_observation_verified"] = False
            return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}
        if frame.get("screen_state") != "map" or not isinstance(frame.get("icon_detection"), Mapping):
            result = self._unknown("map_frame_unverified", frame=frame)
            if radar:
                self._attach_radar_diagnostics(evidence_base, frame.get("icon_detection"))
                evidence_base["radar_observation_verified"] = False
                evidence_base["map_navigation_verified"] = False
                result["radar_observation_verified"] = False
            return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}

        detection = frame["icon_detection"]
        evidence_base["icon_diagnostics"] = deepcopy(detection.get("diagnostics", {}))
        raw_candidates = detection.get("candidates")

        if radar:
            # A radar result is consumable only after the same clear, fresh,
            # two-frame gate as a verified scan.  This is evidence about the
            # map surface, not permission to tap any candidate.
            from core.mushroom_clear_map import radar_map_evidence

            clear_checks = [radar_map_evidence(item) for item in stable_frames]
            evidence_base["clear_map_evidence"] = deepcopy(clear_checks)
            stable_reasons = [
                self._phone_frame_reason(
                    item,
                    epoch=epoch,
                    gps_ack_at=gps_ack_at,
                    checked_at=(item.get("stability_checked_at")
                                if _finite(item.get("stability_checked_at")) else None),
                )
                for item in stable_frames
            ]
            stable_binding_ok = bool(
                len(stable_frames) == 2 and all(reason is None for reason in stable_reasons)
            )
            map_gate = bool(
                self._is_birdseye_map(frame)
                and stable_binding_ok
                and all(check.get("valid") for check in clear_checks)
                and not self._action_blocked
                and not self._stop_event.is_set()
                and not stop_requested()
                and (before_frame is None or refresh_changed is True)
            )
            evidence_base["map_navigation_verified"] = map_gate
            evidence_base["radar_observation_verified"] = map_gate
            # Single-use: only the observation that just passed both clear
            # frames may stand in for the next pre-GPS capture.
            self._radar_clear_frame = None
            if map_gate:
                frame.setdefault("map_fingerprint", self._map_fingerprint(frame))
                self._radar_clear_frame = frame
            # Before the proof gate passes, diagnostics are safe to retain but
            # candidate lists are deliberately withheld from the result and
            # evidence so a stale/covered map cannot leak clues forward.
            self._attach_radar_diagnostics(evidence_base, detection)

            if not isinstance(raw_candidates, list):
                # A malformed detector payload is not an empty map.  Keep the
                # observation closed and let the caller retry read-only.
                evidence_base["map_navigation_verified"] = False
                evidence_base["radar_observation_verified"] = False
                result = self._unknown("candidate_list_unverified", frame=frame)
                self._attach_radar_diagnostics(evidence_base, detection)
                result["radar_observation_verified"] = False
                return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}

            if not map_gate:
                if not self._is_birdseye_map(frame):
                    reason = "map_view_unverified"
                elif not stable_binding_ok:
                    reason = next((item for item in stable_reasons if item is not None),
                                  "frame_binding_unverified")
                elif not all(check.get("valid") for check in clear_checks):
                    reason = next((check.get("reason") for check in clear_checks
                                   if not check.get("valid")), "map_overlay_unverified")
                elif before_frame is not None and refresh_changed is not True:
                    reason = "map_refresh_unverified"
                elif self._action_blocked:
                    reason = "action_blocked"
                elif stop_requested() or self._stop_event.is_set():
                    reason = "stopped_before_candidate_tap"
                else:
                    reason = "map_navigation_unverified"
                result = self._unknown(str(reason), frame=frame)
                # A stale/covered/unchanged map must not surface its icons as
                # candidates for this point. Keep only detector diagnostics.
                self._attach_radar_diagnostics(evidence_base, detection)
                result["radar_observation_verified"] = False
                return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}

            from core.mushroom_temporal_evidence import temporal_review_clues
            review_clues = temporal_review_clues(stable_frames, observation_verified=map_gate)
            evidence_base["review_clues"] = review_clues
            if not raw_candidates and review_clues:
                result = self._unknown("radar_objects_for_review", frame=frame)
                result["radar_observation_verified"] = True
                result["map_navigation_verified"] = True
                evidence_base["observed_icon_candidates"] = []
                self._record_frame_evidence(evidence_base, frame, stable_hashes)
                return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}

            if not raw_candidates:
                # No icon on this one verified map is a scoped no-target
                # observation, not a claim that the city is empty.
                evidence_base["observed_icon_candidates"] = []
                result = {
                    "outcome": "no_target",
                    "screen_state": "map",
                    "reason": "no_reference_candidates_in_verified_map",
                    "items": [],
                    "density_count": None,
                    "model_version": detection.get("model_version", "mushroom-icons-reference-v1"),
                    "map_detail_binding_verified": False,
                    "game_location_verified": False,
                    "radar_observation_verified": True,
                }
                self._record_frame_evidence(evidence_base, frame, stable_hashes)
                return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}

            # Radar candidates remain unknown clues.  In particular, do not
            # call candidate_policy/is_calibrated/probe_candidate here: those
            # are verified-mode gesture gates and would turn observation into
            # an accidental tap path.
            result = self._unknown("radar_candidates_observed", frame=frame)
            result["radar_observation_verified"] = True
            result["map_navigation_verified"] = True
            from core.mushroom_temporal_evidence import temporal_candidates

            supported_detection = dict(detection, candidates=temporal_candidates(
                raw_candidates, stable_frames, observation_verified=map_gate))
            self._attach_radar_candidates(result, evidence_base, supported_detection)
            self._record_frame_evidence(evidence_base, frame, stable_hashes)
            return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}

        if not isinstance(raw_candidates, list):
            result = self._unknown("candidate_list_unverified", frame=frame)
            return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}
        if not raw_candidates:
            # This is only a statement about this verified map frame, not proof
            # that the city/coordinate has no mushrooms.
            result = {
                "outcome": "no_target",
                "screen_state": "map",
                "reason": "no_reference_candidates_in_verified_map",
                "items": [],
                "density_count": None,
                "model_version": detection.get("model_version", "mushroom-icons-reference-v1"),
                "map_detail_binding_verified": False,
                "game_location_verified": False,
            }
            return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}
        if not is_calibrated(self.profile, udid=self.udid):
            result = self._unknown("navigation_profile_not_calibrated", frame=frame, entries=raw_candidates)
            return {"result": result, "evidence": evidence_base, "image_bytes": frame["image_bytes"]}

        _minimum, maximum = candidate_policy(self.profile)
        labelling = self.label_collection and not radar
        if labelling:
            from core.mushroom_label_collection import LABEL_MAX_CANDIDATES
            maximum = LABEL_MAX_CANDIDATES
            evidence_base["label_collection"] = True
        found_result: dict[str, Any] | None = None
        found_details: dict[str, Any] | None = None
        entries: list[dict[str, Any]] = []
        evidence_base["candidate_inspections"] = entries
        # Retain the observed list even if the inspection budget or a later
        # candidate failure prevents reading every name. These are clues,
        # never size/target classifications.
        evidence_base["observed_icon_candidates"] = deepcopy(raw_candidates[:20])
        frame_hashes = list(stable_hashes)
        final_frame = frame
        for raw_candidate in raw_candidates[:maximum]:
            if stop_requested() or self._stop_event.is_set():
                result = self._unknown("stopped_before_candidate_tap", frame=final_frame, entries=entries)
                self._record_frame_evidence(evidence_base, final_frame, frame_hashes)
                return {"result": result, "evidence": evidence_base, "image_bytes": final_frame["image_bytes"], "entries": entries}
            stage = "candidate_identity_refresh"
            tap_attempts_before = self._tap_attempts
            try:
                async with self._candidate_inspection_budget():
                    index = matching_candidate_index(raw_candidate, final_frame.get("icon_candidates"),
                                                     self._candidate_types())
                    if index is None:
                        raise MushroomControllerError("candidate_changed")
                    stage = "candidate_open"
                    details = await self.probe_candidate(frame_hash=final_frame["frame_hash"], candidate_index=index)
                    stage = "callout_confirmation" if details.get("map_callout") is not None else "details_confirmation"
                    details, details_result = await self._confirmed_details(details)
                    details["classification"] = details_result
                    entry = {
                        "candidate": deepcopy(details.get("candidate")),
                        "details_frame_hash": details.get("frame_hash"),
                        "details_evidence": deepcopy(details.get("details_evidence")),
                        "map_callout": deepcopy(details.get("map_callout")),
                        "candidate_map_noop": deepcopy(details.get("candidate_map_noop")),
                        "candidate_map_callout_recovery": deepcopy(details.get("candidate_map_callout_recovery")),
                        "callout_title_refinement": deepcopy(details.get("callout_title_refinement")),
                        "title_agreement": deepcopy(details.get("title_agreement")),
                        "result": deepcopy(details_result),
                    }
                    if labelling:
                        # The tap gate's normalised candidate drops the anchor
                        # geometry the label needs; keep the detector's own.
                        entry["label_candidate"] = deepcopy(dict(raw_candidate))
                    entries.append(entry)
                    if details.get("candidate_map_callout_recovery", {}).get("verified") is True:
                        # This is a read-confirmed card dismissal, not a target
                        # classification.  Let the session treat a low-confidence
                        # card as a safe unknown while retaining the pending clue.
                        evidence_base["candidate_map_recovery_verified"] = True
                    refreshed_map = self._last_map_frame
                    if isinstance(refreshed_map, Mapping) and refreshed_map.get("frame_hash") not in frame_hashes:
                        frame_hashes.append(refreshed_map["frame_hash"])
                    frame_hashes.append(details["frame_hash"])
                    frame_hashes.extend(details.get("title_agreement", {}).get("frame_hashes", []))
                    if stop_requested() or self._stop_event.is_set():
                        result = self._unknown("stopped_before_return", frame=details, entries=entries)
                        self._record_frame_evidence(evidence_base, details, frame_hashes)
                        return {"result": result, "evidence": evidence_base, "image_bytes": details["image_bytes"], "entries": entries}
                    stage = "return_to_map"
                    final_frame = await self._return_to_map(details)
                    entry["navigation_roundtrip_verified"] = True
                    frame_hashes.append(final_frame["frame_hash"])
                    evidence_base["map_detail_binding_verified"] = details.get("candidate_details_type_verified") is True
                    evidence_base["map_callout_binding_verified"] = details.get("candidate_callout_binding_verified") is True
                    if details_result.get("outcome") == "found" and labelling:
                        # Keep reading the remaining objects; the positive
                        # result is published after the last safe return.
                        if found_result is None:
                            found_result, found_details = details_result, details
                    elif details_result.get("outcome") == "found":
                        evidence_base.update(navigation_roundtrip_verified=True,
                            return_frame_hash=final_frame["frame_hash"],
                            return_captured_at=final_frame.get("captured_at"),
                            classification_capture=self._capture_record(details),
                            return_capture=self._capture_record(final_frame))
                        result = details_result
                        self._record_frame_evidence(evidence_base, details, frame_hashes)
                        return {"result": result, "evidence": evidence_base, "image_bytes": details["image_bytes"], "entries": entries}
            except asyncio.CancelledError:
                self.request_stop()
                raise
            except (ObservationError, NavigationError) as exc:
                if (stage in {"candidate_identity_refresh", "candidate_open"}
                        and str(exc) in {"candidate_changed", "candidate_not_found", "stale_frame",
                            "candidate_score_unverified", "candidate_outside_calibrated_map"}
                        and self._tap_attempts == tap_attempts_before
                        and not stop_requested() and not self._stop_event.is_set()):
                    # No gesture was dispatched for this candidate. Re-establish
                    # a fresh clear map by reads, then skip it without replay.
                    try:
                        final_frame = await self._recover_pre_tap_candidate(
                            point=point, epoch=epoch, gps_ack_at=gps_ack_at,
                            tap_attempts_before=tap_attempts_before)
                    except ObservationError:
                        pass  # Fall through to the genuine unresolved-state stop.
                    else:
                        entries.append({"candidate": deepcopy(dict(raw_candidate)),
                            "navigation_roundtrip_verified": True,
                            "pre_tap_skip": {"reason": str(exc), "tap_dispatched": False,
                                "recovery_frame_hash": final_frame["frame_hash"]},
                            "result": {"outcome": "unknown", "reason": str(exc),
                                "pending_candidates": [{"candidate": deepcopy(dict(raw_candidate)),
                                    "reason": str(exc)}]}})
                        frame_hashes.append(final_frame["frame_hash"])
                        continue
                self._action_blocked = True
                final_frame = self._last_frame or final_frame
                if labelling:
                    # Cards already read and safely closed stay labels even
                    # though this later object ends the point.
                    from core.mushroom_label_collection import label_records
                    evidence_base["label_records"] = label_records(entries, overview_frame_hash=frame.get("frame_hash"))
                evidence_base["candidate_failure"] = {
                    "stage": stage, "reason": str(exc) or "candidate_inspection_failed",
                    "candidate": deepcopy(dict(raw_candidate)),
                    "frame_hash": final_frame.get("frame_hash"),
                }
                diagnostics = getattr(exc, "diagnostics", None)
                if isinstance(diagnostics, Mapping):
                    evidence_base["candidate_failure"]["diagnostics"] = deepcopy(dict(diagnostics))
                result = self._unknown(str(exc) or "candidate_inspection_failed", frame=final_frame, entries=entries)
                result["pending_candidates"] = (result.get("pending_candidates", []) + [
                    {"candidate": deepcopy(dict(raw_candidate)), "reason": str(exc) or "candidate_inspection_failed"}
                ])[:3]
                self._record_frame_evidence(evidence_base, final_frame, frame_hashes)
                report = {"result": result, "evidence": evidence_base, "image_bytes": final_frame.get("image_bytes", b""), "entries": entries}
                if labelling and evidence_base.get("label_records"):
                    report["label_overview_image"] = frame.get("image_bytes", b"")
                return report

        for candidate in raw_candidates[maximum:20]:
            entries.append({"candidate": deepcopy(dict(candidate)),
                "result": {"outcome": "unknown", "reason": "candidate_inspection_budget",
                    "pending_candidates": [{"candidate": deepcopy(dict(candidate)),
                        "reason": "candidate_inspection_budget"}]}})
        non_targets = [entry["result"] for entry in entries if entry.get("result", {}).get("outcome") == "no_target"]
        result = non_targets[-1] if entries and len(non_targets) == len(entries) else self._unknown("candidate_details_unverified", frame=final_frame, entries=entries)
        if labelling:
            from core.mushroom_label_collection import label_records
            evidence_base["label_records"] = label_records(entries, overview_frame_hash=frame.get("frame_hash"))
            if found_result is not None:
                result = found_result
                evidence_base.update(return_frame_hash=final_frame["frame_hash"],
                    return_captured_at=final_frame.get("captured_at"),
                    classification_capture=self._capture_record(found_details))
        # Reaching this line means every attempted candidate safely returned
        # to a verified stable map. Unread titles remain unknown, but they are
        # not an uncertain gesture requiring the city scan to halt.
        evidence_base["navigation_roundtrip_verified"] = bool(entries)
        evidence_base["return_capture"] = self._capture_record(final_frame)
        # For pending clues, show the overview on which the candidates were
        # actually detected, not a later return frame where they disappeared.
        # This is archival evidence only; future gestures still recapture.
        # A label scan archives the fresh returned map (its age gate is the
        # verified one) and hands the overview, which the label boxes refer
        # to, to the session as a separate label image.
        selected = frame if result.get("outcome") == "unknown" and not labelling else final_frame
        evidence_base["evidence_image_role"] = "candidate_overview" if selected is frame else "returned_map"
        self._record_frame_evidence(evidence_base, selected, frame_hashes)
        report = {"result": result, "evidence": evidence_base, "image_bytes": selected.get("image_bytes", b""), "entries": entries}
        if labelling and evidence_base.get("label_records"):
            report["label_overview_image"] = frame.get("image_bytes", b"")
        return report

    async def _recover_pre_tap_candidate(self, *, point: Any, epoch: Any,
            gps_ack_at: Any, tap_attempts_before: int) -> dict[str, Any]:
        """Recover only a pre-dispatch rejection, using fresh map reads."""
        from core.mushroom_clear_map import clear_map_evidence
        self._action_blocked = True
        if self._tap_attempts != tap_attempts_before or self._stop_event.is_set():
            raise MushroomControllerError("candidate_pre_tap_recovery_unverified")
        # Keep gestures blocked throughout recovery; captures are read-only.
        try:
            after, frames = await self._stable_map_frames(
                point=point, epoch=epoch, gps_ack_at=gps_ack_at)
            self._action_blocked = True
            if (len(frames) != 2 or self._tap_attempts != tap_attempts_before
                    or self._stop_event.is_set()):
                raise MushroomControllerError("candidate_pre_tap_recovery_unverified")
            for fresh in frames:
                reason = self._phone_frame_reason(fresh, epoch=epoch, gps_ack_at=gps_ack_at,
                    checked_at=fresh.get("stability_checked_at", self._clock()))
                if reason or not clear_map_evidence(fresh).get("valid"):
                    raise MushroomControllerError(reason or "candidate_pre_tap_recovery_unverified")
            inspected = await run_image_ocr(after["image_bytes"])
            if inspected.get("screenshot_hash") != after.get("frame_hash"):
                raise MushroomControllerError("candidate_pre_tap_recovery_unverified")
            after["ocr"] = inspected["ocr"]
            reason = self._phone_frame_reason(after, epoch=epoch, gps_ack_at=gps_ack_at)
            if (reason or self._stop_event.is_set() or self._tap_attempts != tap_attempts_before
                    or not clear_map_evidence(after).get("valid")):
                raise MushroomControllerError(reason or "candidate_pre_tap_recovery_unverified")
            self._action_blocked = False
            return after
        except BaseException:
            self._action_blocked = True
            raise


__all__ = [
    "ManagedMushroomController",
    "MushroomControllerError",
    "TARGET_DEVICE",
    "validate_navigation_profile",
]
