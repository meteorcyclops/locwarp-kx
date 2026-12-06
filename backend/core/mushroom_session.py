"""Bounded, single-device Mushroom Finder orchestration.

Adapters are injectable. Dry runs use explicitly synthetic text fixtures and
never initialize a phone, location engine or WDA. Positive results describe
observations near a scan point, not a mushroom's exact GPS coordinates.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import inspect
import json
import logging
import math
from pathlib import Path
import re
import time
import uuid

from core.device_automation import automation_registry, AutomationBusyError
from core.mushroom_planner import _coordinate_key, _destination, _distance_meters, next_point, preview_plan
from core.mushroom_targets import TARGET_SCOPE, classify_four_elements
from core.mushroom_observer import ObservationError, map_candidate_result
from core.mushroom_probe import MAX_PHONE_FRAME_AGE_SECONDS
from core.mushroom_live import MushroomLiveOperations
from core.mushroom_revisit_recovery import MushroomRevisitRecovery
from core.mushroom_startup import MushroomStartup
from core.mushroom_read_wait import bounded_passive_read


# Proof metadata is owned by the controller evidence envelope. Missing proof
# must remain missing, rather than falling back to a classifier's same-name key.
EVIDENCE_ONLY_RECORD_FIELDS = frozenset({
    "navigation_roundtrip_verified", "map_navigation_verified", "radar_observation_verified",
    "map_detail_binding_verified", "map_callout_binding_verified", "candidate_map_recovery_verified",
    "classification_capture", "return_capture", "selected_capture", "candidate_inspections",
    "return_frame_hash", "return_captured_at", "frame_hashes", "stability_frame_hashes",
    "stability_captures", "title_agreement", "map_refresh_changed", "empty_wait_verified",
    "clear_map_evidence", "map_view_evidence", "candidate_binding_source", "review_clues",
})


def _classification_record_fields(result):
    return {key: value for key, value in result.items() if key not in EVIDENCE_ONLY_RECORD_FIELDS}


LOGGER = logging.getLogger(__name__)
READ_ONLY_RETRY_CODES = {
    "controller_check_failed", "status_not_ready", "invalid_wda_response",
    "invalid_wda_value", "wda_request_failed", "existing_controller_required",
    "screenshot_timeout", "screenshot_failed", "foreground_frame_unverified",
}
# A map that is still animating/loading is recoverable only while radar is
# doing a known capture-only stage. Never extend this to gesture-backed
# verification or arbitrary operations merely because their error matches.
RADAR_MAP_READ_RETRY_STAGES = {"map_check_before_gps", "radar_observation"}
RADAR_PASSIVE_READ_STAGES = RADAR_MAP_READ_RETRY_STAGES | {"controller_check_before_gps"}
RADAR_READ_ATTEMPT_SECONDS = 30.0
SCAN_STOP_WAIT_SECONDS = 15.0
OBSERVER_CLEANUP_WAIT_SECONDS = 12.0
REVISIT_BEARINGS_DEGREES = (45.0, 135.0, 225.0, 315.0, 0.0, 90.0, 180.0, 270.0)
REVISIT_MIN_DISTANCE_METERS = 250.0
REVISIT_MAX_DISTANCE_METERS = 5_000.0
COOLDOWN_POLL_SECONDS = 5.0
# Radar scans are read-only after the single GPS write, so a bad frame at one
# point is skipped instead of ending the whole run. Several consecutive
# failures still stop the run so a phone that left the map is not ignored.
MAX_CONSECUTIVE_SKIPPED_POINTS = 5
# Codes that must always end the run: uncertain GPS delivery, identity/
# ownership failures, unresolved taps, budget, and unconfirmed cancellation.
NEVER_SKIP_POINT_CODES = frozenset({
    "scan_time_budget_complete", "checkpoint_save_failed", "gps_delivery_uncertain",
    "gps_ack_unverified", "device_not_allowed", "device_identity_unverified",
    "device_not_connected", "action_blocked", "radar_cannot_confirm_target",
    "found_action_blocked", "found_roundtrip_unverified", "read_operation_unresponsive",
    "simulation_not_idle", "route_start_pending", "group_recovery_or_route_held",
    "saved_route_checkpoint_present", "petal_automation_busy", "device_automation_busy",
    "device_resting", "cooldown_active",
    # Foreign/stale frames are evidence pollution, not a bad read.
    "frame_binding_unverified",
    # The phone is not showing the game: moving on would only waste points.
    "screenshot_blank", "device_locked_or_unknown", "device_locked", "active_app_mismatch",
    "foreground_frame_unverified",
})
# Transport/controller failures: the controller is rebuilt instead (see _run).
MAX_CONTROLLER_RECONNECTS = 3
CONTROLLER_RECONNECT_DELAY_SECONDS = 5.0
CONTROLLER_RECONNECT_CODES = frozenset({
    "device_connection_changed", "runner_exited", "controller_check_failed",
    "connection_lost", "controller_unavailable", "managed_controller_unavailable",
    "existing_controller_required", "wda_request_failed", "invalid_wda_response",
    "status_not_ready",
})
# The phone<->Mac link died (radar run 93c7fc8f, 21.6 min into 30): the old
# controller could not DELETE its WDA session through the dead tunnel, so its
# cleanup stays unverified.  Its local tasks are done (no orphan reads) and a
# new controller's startup probe refuses to replace a runner still listening
# on the phone, so radar may rebuild for these codes despite that.
CONNECTION_DROP_CODES = frozenset({"connection_lost", "controller_check_failed", "wda_request_failed"})
# While re-establishing a dropped controller, startup may fail until LocWarp's
# own USB/Wi-Fi reconnect restores the link or the old runner has exited.
RECONNECT_STARTUP_RETRY_CODES = frozenset({
    "device_not_connected", "existing_session_do_not_replace", "connection_lost", "connection_refused",
    "device_not_found", "controller_unavailable", "controller_startup_timeout", "testmanagerd_unavailable",
    "runner_exited", "device_connection_changed", "controller_check_failed", "wda_request_failed",
    "status_not_ready", "invalid_wda_response",
})
RECONNECT_WINDOW_SECONDS = 180.0
RECONNECT_RETRY_DELAYS_SECONDS = (5.0, 10.0, 20.0, 30.0)


class FinderError(RuntimeError):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


class _OwnedObserverContext:
    """Keep a controller context open while a cancelled read is still live.

    ``async with`` would normally close the controller as soon as the scan
    reports its bounded failure.  A cancellation-swallowing passive read may
    still be using that controller, so the service transfers cleanup to its
    orphan fence instead of closing it underneath the child task.
    """

    def __init__(self, service, observer):
        self._service = service
        self._observer = observer

    async def __aenter__(self):
        return await self._observer.__aenter__()

    async def __aexit__(self, exc_type, exc, tb):
        self._service._prune_orphan_reads(schedule=False)
        if self._service._orphan_read_tasks:
            self._service._defer_observer_cleanup()
            return None
        return await self._observer.__aexit__(exc_type, exc, tb)


async def _await(value):
    return await value if inspect.isawaitable(value) else value


def demo_ocr(index):
    """Contract fixtures, NOT captured game screens or model accuracy data."""
    titles = ("大型火焰蘑菇", "大型水晶蘑菇", "大型水蘑菇", "大型毒蘑菇", "普通藍色蘑菇", None)
    title = titles[index % len(titles)]
    texts = [title, "總工作量", "參加"] if title else ["載入中"]
    return {"width": 1179, "height": 2556,
            "lines": [{"text": label, "confidence": 1.0, "x": .15,
                       "y": .10 + i * .15, "width": .5, "height": .05}
                      for i, label in enumerate(texts)]}


def _signature(result):
    return (result.get("screen_state"), result.get("outcome"),
            tuple(sorted((str(item.get("size")), str(item.get("type")))
                         for item in result.get("items", []))),
            tuple(sorted((str(item.get('type')), tuple(round(item['bbox'][key], 2)
                for key in ('x', 'y', 'width', 'height')))
                for item in result.get('icon_candidates', []))))


class MushroomFinderService(MushroomStartup, MushroomLiveOperations, MushroomRevisitRecovery):
    def __init__(self, *, preflight=None, inspection_preflight=None, observer_factory=None, write_point=None,
                 registry=None, classifier=None, clock=time.time, monotonic=time.monotonic,
                 controller_factory=None, calibration_store=None, store=None, revisit_ack_reader=None):
        self.revisit_ack_reader = revisit_ack_reader
        # Optional async ``udid -> {status, ...}`` (core.mushroom_runner_profile).
        self.runner_check = None
        self.preflight = preflight
        self.inspection_preflight = inspection_preflight
        self.observer_factory = observer_factory
        self.write_point = write_point
        self.registry = registry or automation_registry
        self.classifier = classifier or classify_four_elements
        self.clock, self.monotonic = clock, monotonic
        self._lock = asyncio.Lock()
        self._task = None
        self._preflight_task = None
        self._plan = None
        self._results = []
        self._state, self._reason = "idle", "idle"
        self._session_id = self._udid = self._lease = self._current = None
        self._dry_run = True
        self._stop = asyncio.Event()
        self._pause = asyncio.Event()
        self._resume = asyncio.Event()
        self._epoch = 0
        self._updated_at = self.clock()
        self._operation_busy = False
        self._observer = None
        self._orphan_read_tasks = set()
        self._observer_cleanup_deferred = False
        self._cleanup_task = None
        self.controller_factory, self.calibration_store, self.store = controller_factory, calibration_store, store
        self._readiness = self._frame_bytes = None
        self._calibration_command_busy = False
        self._commands = asyncio.Queue(maxsize=1)
        self._resume_records = []
        self._scan_deadline = None
        self._started_at = self._started_monotonic = None
        self._finished_at = self._finished_monotonic = None
        self._read_recovery_count = 0
        self._skipped_point_count = 0
        self._label_record_count = 0
        self._skipped_point_ids = []
        self._controller_reconnect_count = 0
        self._reconnect_until = None
        self._reconnect_startup_failures = 0
        self._last_recovery_reason = None
        self._read_recovery_state = self._read_recovery_stage = None
        self._read_recovery_attempt = 0
        self._search_mode = "verified"
        self._state_changed_monotonic = self.monotonic()
        self._last_progress_at = self._last_observation_at = None
        self._failure_reason = self._cleanup_reason = None
        self._current_point_phase = None
        self._gps_write_attempts = 0
        self._diagnostic_sequence = 0
        self._diagnostic_error = None
        self._last_valid_observation = None
        self._last_read_stage = None
        self._checkpoint_error = None

    def _record(self, entry, image_bytes=None):
        if not entry.get("simulated") and self.store is not None:
            entry = self.store.append(entry, image_bytes=image_bytes)
        self._results.append(entry)
        recorder = getattr(self, "_recorder", None)
        if recorder is not None:
            # The store already keeps the observation image (evidence/); a
            # second copy here filled the 400 MB budget in run 1d626038 and
            # cost the replay its later frames.  Replay finds it by record_id.
            if entry.get("evidence_available") is not True:
                recorder.keep_image(entry.get("screenshot_hash"), image_bytes)
            recorder.event("observation", **{key: entry.get(key) for key in (
                "record_id", "evidence_sha256", "point_id", "city_id", "outcome", "reason", "search_mode", "coordinate", "gps_ack_at",
                "captured_at", "observed_at", "screenshot_hash", "candidate_wait_mode", "empty_wait_seconds",
                "empty_wait_polls", "radar_observation_verified", "map_navigation_verified", "sparse_map",
                "observed_icon_candidates", "review_clues", "candidate_failure", "label_records")})
        if self._current and entry.get("point_id") == self._current.get("id"):
            self._current_point_phase = "observation_recorded"
        if (entry.get("search_mode") != "radar"
                or (entry.get("radar_observation_verified") is True
                    and entry.get("map_navigation_verified") is True)):
            self._last_observation_at = entry.get("observed_at")
            self._last_valid_observation = {key: entry.get(key) for key in (
                "point_id", "observed_at", "screenshot_hash", "location_epoch", "gps_ack_at")}
        self._last_progress_at = self.clock()
        self._trace("observation", reason=entry.get("reason"))
        self._checkpoint()

    def _diagnostic_snapshot(self):
        """Allowlisted scalar telemetry; never raw OCR, transport or secrets."""
        def scalars(value, keys):
            if not isinstance(value, dict):
                return {}
            result = {}
            for key in keys:
                item = value.get(key)
                if item is None or type(item) is bool:
                    result[key] = item
                elif type(item) in (int, float) and math.isfinite(item):
                    result[key] = item
                elif isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", item):
                    result[key] = item
            return result
        diagnostics = getattr(self._observer, "diagnostics", {}) or {}
        capture = scalars(diagnostics.get("capture"), (
            "source", "mode", "attempt", "status", "reason", "width", "height", "blank",
            "screenshot_hash", "started_at", "captured_at", "analysis_finished_at",
            "capture_seconds", "analysis_seconds", "gps_ack_at", "location_epoch",
            "screen_state", "map_view", "map_reason"))
        if type(capture.get("captured_at")) in (int, float):
            capture["age_seconds"] = max(0., self.clock() - capture["captured_at"])
        stability = diagnostics.get("map_stability", {}) or {}
        gate = stability.get("last_map_gate", {}) or {}
        clear = diagnostics.get("clear_map", {}) or {}
        point = self._current or {}
        return {
            "session_id": self._session_id, "sequence": self._diagnostic_sequence,
            "at": self.clock(), "state": self._state, "reason": self._reason,
            "search_mode": self._search_mode, "elapsed_seconds": self._elapsed_seconds(),
            "point": scalars(point, ("id", "city_id", "lat", "lng")),
            "point_phase": self._current_point_phase, "location_epoch": self._epoch,
            "gps_write_attempts": self._gps_write_attempts,
            "attempted_observations": len(self._results),
            "valid_observations": sum(self._entry_is_valid(x) for x in self._results),
            "last_valid_observation": self._last_valid_observation,
            "last_observation_at": self._last_observation_at,
            "failure_reason": self._failure_reason, "cleanup_reason": self._cleanup_reason,
            "checkpoint_error": self._checkpoint_error,
            "last_recovery_reason": self._last_recovery_reason,
            "recovery_stage": self._read_recovery_stage, "recovery_attempt": self._read_recovery_attempt,
            "read_stage": self._last_read_stage,
            "controller": scalars(diagnostics, ("controller_stage", "controller_error",
                "controller_last_error", "controller_transport", "controller_wait_reason", "cleanup_error")),
            "capture": capture,
            "map_stability": scalars(stability, ("attempts", "valid_map_count", "last_screen_state",
                "last_map_reason", "last_distance", "result")),
            "map_gate": scalars(gate, ("rejection", "road_style", "map_view", "width", "height",
                "compass_red_fraction", "compass_white_fraction", "white_panel_fraction", "pale_road_fraction",
                "purple_road_fraction", "purple_road_cells", "green_fraction", "colour_bins")),
            "clear_map": scalars(clear, ("valid", "reason", "radar_dark_terrain")),
            "dark_component": scalars(clear.get("dark_component"), ("x", "y", "width", "height",
                "area", "fill", "threshold", "terrain_fraction")),
            "map_refresh": scalars(diagnostics.get("map_refresh"), ("state", "wait_seconds", "distance")),
        }

    @staticmethod
    def _entry_is_valid(entry):
        return (entry.get("search_mode") != "radar" or (
            entry.get("radar_observation_verified") is True and entry.get("map_navigation_verified") is True))

    @staticmethod
    def _normalise_observation_result(result):
        """Never count an explicitly unreadable capture as a clean no-target."""
        if not isinstance(result, dict):
            raise ObservationError("observation_result_invalid")
        if result.get("outcome") != "no_target":
            return result
        unreadable_reasons = {
            "ambiguous_labels", "candidate_list_unverified", "incomplete_mushroom_list",
            "low_confidence_mushroom_label", "malformed_ocr", "map_load_wait_unverified",
            "no_mushroom_text", "screen_not_stable", "screen_unverified",
            "unread_mushroom_label",
        }
        if result.get("screen_state") in {"unknown", "blocked"} or result.get("reason") in unreadable_reasons:
            # Keep the original reason and any evidence for review; only the
            # aggregate outcome changes so the UI cannot call it a verified
            # empty map or suppress it from the unknown count.
            result["outcome"] = "unknown"
        return result

    def _trace(self, event, *, reason=None, save_frame=False):
        if not self._session_id or self._dry_run:
            return
        try:
            self._diagnostic_sequence += 1
            payload = self._diagnostic_snapshot()
            payload["event"] = event
            if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,96}", reason):
                payload["event_reason"] = reason
            LOGGER.info("Mushroom trace %s", json.dumps(payload, separators=(",", ":"), allow_nan=False))
            recorder = getattr(self, "_recorder", None)
            if recorder is not None:
                recorder.event("trace", trace=payload)
            writer = getattr(self.store, "log_diagnostic", None)
            if callable(writer):
                image = getattr(self._observer, "_last_capture_bytes", None) if save_frame else None
                result = writer(payload, image_bytes=image)
                self._diagnostic_error = result.get("error")
        except Exception:
            # A full/read-only disk must not turn telemetry into a new scan
            # failure. Surface the logging issue without raw exception text.
            self._diagnostic_error = "diagnostic_write_failed"
            LOGGER.warning("Mushroom diagnostic_write_failed")

    def _total_read_recovery_count(self):
        diagnostics = getattr(self._observer, "diagnostics", {})
        controller_count = diagnostics.get("read_recovery_count", 0) if isinstance(diagnostics, dict) else 0
        return self._read_recovery_count + (controller_count if type(controller_count) is int else 0)

    def _checkpoint(self):
        if self.store is not None and not self._dry_run and self._plan is not None:
            checkpoint = {"plan": deepcopy(self._plan), "session_id": self._session_id,
                "device_udid": self._udid, "state": self._state, "reason": self._reason,
                "visited_point_ids": [x["point_id"] for x in self._results if x.get("point_id")],
                "started_at": self._started_at, "finished_at": self._finished_at,
                "elapsed_seconds": self._elapsed_seconds(),
                "read_recovery_count": self._total_read_recovery_count(),
                "search_mode": self._search_mode,
                "current_point": deepcopy(self._current),
                "current_point_phase": self._current_point_phase,
                "gps_write_attempts": self._gps_write_attempts,
                "failure_reason": self._failure_reason, "cleanup_reason": self._cleanup_reason,
                "last_observation_at": self._last_observation_at,
                "terminal_diagnostics": self._diagnostic_snapshot(),
                "updated_at": self.clock(), "automatic_resume": False}
            try:
                self.store.save_checkpoint(checkpoint)
            except (OSError, ValueError) as exc:
                self._checkpoint_error = "checkpoint_save_failed"
                raise FinderError("checkpoint_save_failed", 503) from exc

    def _emit(self, state, reason):
        changed = state != self._state or reason != self._reason
        if state != self._state:
            self._state_changed_monotonic = self.monotonic()
        self._state, self._reason, self._updated_at = state, reason, self.clock()
        if state in {"completed", "stopped", "needs_attention"} and self._finished_at is None:
            self._finished_at = self._updated_at
            self._finished_monotonic = self.monotonic()
        if changed and self._session_id:
            LOGGER.info(
                "Mushroom session state session=%s state=%s reason=%s visited=%s recoveries=%s",
                self._session_id[:12], state, reason, len(self._results), self._total_read_recovery_count(),
            )
            self._trace("state_changed", save_frame=state == "needs_attention")

    @staticmethod
    def _consume_task_exception(task):
        """Retrieve a detached task's exception without exposing transport data."""
        if task.cancelled():
            return
        try:
            task.exception()
        except BaseException:
            # The task is already fenced; its raw exception is not part of the
            # user-facing state and must not become an unhandled warning.
            return

    def _prune_orphan_reads(self, *, schedule=True):
        for task in tuple(self._orphan_read_tasks):
            if task.done():
                self._orphan_read_tasks.discard(task)
                self._consume_task_exception(task)
        if schedule:
            self._schedule_deferred_cleanup()

    def _retain_orphan_read(self, task):
        """Fence a cancellation-swallowing read without waiting forever."""
        self._orphan_read_tasks.add(task)
        task.add_done_callback(self._orphan_read_done)
        self._cleanup_reason = "scan_cleanup_unverified"

    def _orphan_read_done(self, task):
        self._orphan_read_tasks.discard(task)
        self._consume_task_exception(task)
        self._schedule_deferred_cleanup()

    def _defer_observer_cleanup(self):
        self._observer_cleanup_deferred = True
        self._cleanup_reason = self._cleanup_reason or "scan_cleanup_unverified"
        self._emit("needs_attention", self._failure_reason or "scan_cleanup_unverified")
        self._schedule_deferred_cleanup()

    def _schedule_deferred_cleanup(self):
        self._prune_orphan_reads(schedule=False)
        if not self._observer_cleanup_deferred or self._orphan_read_tasks:
            return
        cleanup = self._cleanup_task
        if cleanup is not None and not cleanup.done():
            return
        if self._observer is None:
            # A direct unit-test read has no controller context to close.  The
            # parent stop path remains the explicit owner-release point.
            return
        self._cleanup_task = asyncio.create_task(self._finish_deferred_cleanup())

    async def _finish_deferred_cleanup(self):
        observer = self._observer
        if observer is None:
            return
        try:
            await observer.__aexit__(None, None, None)
            if getattr(observer, "cleanup_verified", True) is False:
                raise RuntimeError("observer_cleanup_unverified")
        except BaseException:
            self._cleanup_reason = "observer_cleanup_unverified"
            self._emit("needs_attention", "observer_cleanup_unverified")
            return
        self._observer_cleanup_deferred = False
        self._cleanup_reason = None
        self._cleanup_retry_required = False
        if self._lease and (self._task is None or self._task.done()):
            self.registry.release(self._udid, self._lease)
            self._lease = None
        self._trace("observer_cleanup_verified")

    def _elapsed_seconds(self):
        if self._started_monotonic is None:
            return 0.
        end = self._finished_monotonic if self._finished_monotonic is not None else self.monotonic()
        return max(0., float(end - self._started_monotonic))

    def _scan_phase(self):
        point = self._current if isinstance(self._current, dict) else {}
        if not point:
            return "preparing"
        if point.get("base_point_id") or point.get("scan_pass"):
            return "revisit"
        return "city_center" if point.get("kind") == "seed" else "city_surrounding"

    async def _read_only_retry(self, stage, operation, *, attempts=3, recovery_seconds=0):
        """Retry only named idempotent reads; never wrap GPS or gesture calls."""
        self._last_read_stage = stage
        last = None
        deadline = self.monotonic() + recovery_seconds if recovery_seconds > 0 else None
        # A transient map/capture failure gets a local recovery window, never
        # the entire scan budget. Otherwise one unreadable point can consume
        # a 30-minute scan with zero observations and appear to complete.
        radar_passive_read = (deadline is not None and self._search_mode == "radar"
                              and stage in RADAR_PASSIVE_READ_STAGES)
        if deadline is not None and self._scan_deadline is not None:
            deadline = min(deadline, self._scan_deadline)
        attempt = 0
        wait_started = None
        previous_state, previous_reason = self._state, self._reason
        while True:
            attempt += 1
            if self._stop.is_set():
                raise asyncio.CancelledError()
            if deadline is not None and self.monotonic() >= deadline:
                if wait_started is not None and last is not None:
                    # The user never fixed the screen: report what blocked
                    # the scan, not a normal end of its time budget.
                    self._read_recovery_state = "failed"
                    raise last
                if self._scan_deadline is not None and self.monotonic() >= self._scan_deadline:
                    raise FinderError("scan_time_budget_complete")
                self._read_recovery_state = "failed"
                raise last or FinderError("read_recovery_timeout")
            try:
                if deadline is None:
                    value = await _await(operation())
                else:
                    # Reads may be cancelled safely. A write/tap must never
                    # enter this helper, including a verified inspection.
                    timeout = max(.01, deadline - self.monotonic())
                    if radar_passive_read:
                        timeout = min(timeout, RADAR_READ_ATTEMPT_SECONDS)
                    if radar_passive_read:
                        value = await bounded_passive_read(self, operation, timeout)
                    else:
                        async with asyncio.timeout(timeout):
                            value = await _await(operation())
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                code = exc.code if isinstance(exc, FinderError) else str(exc)
                if isinstance(exc, TimeoutError):
                    if self._scan_deadline is not None and self.monotonic() >= self._scan_deadline:
                        self._last_recovery_reason = "read_operation_timeout"
                        self._read_recovery_stage, self._read_recovery_attempt = stage, attempt
                        self._read_recovery_state = "failed"
                        self._trace("read_failed", reason="read_operation_timeout", save_frame=True)
                        raise FinderError("scan_time_budget_complete") from exc
                    code = "read_operation_timeout" if radar_passive_read else "read_recovery_timeout"
                    exc = FinderError(code, 503)
                last = exc
                exhausted = (attempt >= attempts if deadline is None
                             else self.monotonic() >= deadline)
                from core.mushroom_stop_policy import WAIT, WAIT_FOR_USER_SECONDS, action
                # Before the move nothing is pending: a map that never settles
                # (walking view, a panel) is the user's to fix, so it waits
                # like a popup instead of ending the scan after 45 s.
                needs_user = deadline is not None and (
                    (action(code) == WAIT and (self._search_mode == "radar" and stage in RADAR_PASSIVE_READ_STAGES
                                               or stage == "map_check_before_gps"))
                    or (code == "map_frame_not_stable" and stage == "map_check_before_gps"))
                if needs_user:
                    # A popup, a lock or another app: wait for the user, read
                    # only, then continue by itself.  The scan deadline still
                    # bounds the wait.
                    if wait_started is None:
                        wait_started = self.monotonic()
                    deadline = max(deadline, wait_started + WAIT_FOR_USER_SECONDS)
                    if self._scan_deadline is not None:
                        deadline = min(deadline, self._scan_deadline)
                    exhausted = self.monotonic() >= deadline
                retryable = needs_user or (code in READ_ONLY_RETRY_CODES or (
                    code == "map_frame_not_stable" and stage in RADAR_MAP_READ_RETRY_STAGES
                    and (self._search_mode == "radar" or stage == "map_check_before_gps")) or (
                    code in {"screenshot_blank", "device_locked_or_unknown", "read_operation_timeout"}
                    and self._search_mode == "radar" and stage in RADAR_PASSIVE_READ_STAGES))
                if retryable and radar_passive_read and self._scan_deadline is not None and self.monotonic() >= self._scan_deadline:
                    raise FinderError("scan_time_budget_complete") from exc
                if not retryable or exhausted:
                    self._read_recovery_state = "failed"
                    self._read_recovery_stage, self._read_recovery_attempt = stage, attempt
                    self._last_recovery_reason = code
                    self._trace("read_failed", reason=code, save_frame=True)
                    if attempt > 1:
                        self._read_recovery_state = "failed"
                        LOGGER.warning(
                            "Mushroom read recovery failed session=%s stage=%s reason=%s attempts=%s",
                            (self._session_id or "none")[:12], stage, code or type(exc).__name__, attempt,
                        )
                    raise exc
                self._read_recovery_state, self._read_recovery_stage = "retrying", stage
                self._read_recovery_attempt = attempt
                self._last_recovery_reason = code
                self._trace("read_retry", reason=code, save_frame=attempt == 1 or attempt % 10 == 0)
                if deadline is not None:
                    self._emit("recovering", "waiting_for_read_recovery")
                LOGGER.info(
                    "Mushroom read recovery started session=%s stage=%s reason=%s attempt=%s",
                    (self._session_id or "none")[:12], stage, code, attempt,
                )
                delay = .4 * attempt if deadline is None else min(5., float(attempt))
                if deadline is not None:
                    delay = min(delay, max(0., deadline - self.monotonic()))
                await self._sleep(delay)
                continue
            if last is not None:
                self._read_recovery_count += 1
                self._read_recovery_state = "recovered"
                self._trace("read_recovered")
                if deadline is not None:
                    self._emit(previous_state, previous_reason)
                LOGGER.info(
                    "Mushroom read recovery succeeded session=%s stage=%s attempts=%s",
                    (self._session_id or "none")[:12], stage, attempt,
                )
            return value

    def status(self):
        from core.petal_service import resolve_ocr_path
        self._prune_orphan_reads(schedule=False)
        calibrated = self._calibrated_devices()
        elapsed = self._elapsed_seconds()
        duration = ((self._plan or {}).get("limits") or {}).get("max_duration_seconds")
        remaining = max(0., float(duration) - elapsed) if isinstance(duration, (int, float)) else None
        city_ids = {entry.get("city_id") for entry in self._results if entry.get("city_id")}
        plan_ids = {point.get("id") for point in ((self._plan or {}).get("points") or [])
                    if isinstance(point, dict) and point.get("id")}
        completed_plan_ids = {entry.get("base_point_id") or entry.get("point_id")
                              for entry in self._results}
        completed_plan_ids.intersection_update(plan_ids)
        candidate_count = sum(bool(entry.get("observed_icon_candidates")
                                   or entry.get("pending_candidates")
                                   or entry.get("icon_candidates")) for entry in self._results)
        review_count = sum(bool(entry.get("review_clues")) for entry in self._results)
        diagnostics = deepcopy(getattr(self._observer, "diagnostics", {}))
        controller_recovery_state = diagnostics.get("read_recovery_state") if isinstance(diagnostics, dict) else None
        recovery_state = (self._read_recovery_state if self._state == "recovering"
                          else controller_recovery_state or self._read_recovery_state)
        if self._state == "needs_attention" and self._read_recovery_state == "failed":
            # A previous controller recovery is not recovery from this later
            # terminal read failure. Keep the original failure visible.
            recovery_state = "failed"
        # A retry cancelled by stop/the scan deadline is no longer a live
        # recovery. Do not leave the UI's active-session latch stuck on it.
        if self._state in {"completed", "stopped", "needs_attention"} and recovery_state == "retrying":
            recovery_state = "failed" if self._state == "needs_attention" else None
        pending_read_count = len(self._orphan_read_tasks)
        cleanup_task_pending = bool(self._cleanup_task is not None and not self._cleanup_task.done())
        cleanup_pending = bool(self._cleanup_reason or self._observer_cleanup_deferred
                               or pending_read_count or cleanup_task_pending)
        return {"state": self._state, "reason": self._reason,
                "session_id": self._session_id, "device_udid": self._udid,
                "dry_run": self._dry_run, "updated_at": self._updated_at,
                "running": ((self._task is not None and not self._task.done())
                            or (self._preflight_task is not None and not self._preflight_task.done())),
                "operation_busy": self._operation_busy,
                "revisit_operation": deepcopy(getattr(self, "_revisit_operation", None)),
                "search_mode": self._search_mode,
                "last_observation_at": self._last_observation_at,
                "last_progress_at": self._last_progress_at,
                "stage_elapsed_seconds": max(0., self.monotonic() - self._state_changed_monotonic),
                "failure_reason": self._failure_reason, "cleanup_reason": self._cleanup_reason,
                "cleanup_pending": cleanup_pending,
                "pending_read_count": pending_read_count,
                "lease_retained": bool(self._lease),
                "valid_observation_count": sum(self._entry_is_valid(x) for x in self._results),
                "diagnostic_error": self._diagnostic_error,
                "checkpoint_error": self._checkpoint_error,
                "readiness": deepcopy(self._readiness),
                "controller_diagnostics": diagnostics,
                "calibration_action_pending": self._calibration_command_busy,
                "current_point": deepcopy(self._current), "plan": deepcopy(self._plan),
                "current_point_phase": self._current_point_phase,
                "gps_write_attempts": self._gps_write_attempts,
                "visited_count": len(self._results),
                "resume_visited_count": len(self._resume_records),
                "started_at": self._started_at, "finished_at": self._finished_at,
                "elapsed_seconds": elapsed, "remaining_seconds": remaining,
                "duration_seconds": duration, "scan_phase": self._scan_phase(),
                "cities_visited_count": len(city_ids), "candidate_count": candidate_count,
                "review_observation_count": review_count,
                "planned_point_count": len(plan_ids),
                "planned_points_visited_count": len(completed_plan_ids),
                "read_recovery_count": self._total_read_recovery_count(),
                "skipped_point_count": self._skipped_point_count,
                "label_record_count": self._label_record_count,
                "controller_reconnect_count": self._controller_reconnect_count,
                "last_recovery_reason": self._last_recovery_reason,
                "read_recovery_state": recovery_state,
                "read_recovery_stage": (self._read_recovery_stage if self._state == "recovering"
                                        else diagnostics.get("read_recovery_stage") or self._read_recovery_stage),
                "read_recovery_until_scan_end": False,
                "read_recovery_attempt": (self._read_recovery_attempt if self._state == "recovering"
                                          else diagnostics.get("read_recovery_attempts") or self._read_recovery_attempt),
                "found_count": sum(x["outcome"] == "found" for x in self._results),
                "unknown_count": sum(x["outcome"] == "unknown" for x in self._results),
                "results": deepcopy(self._results), "reservations": self.registry.status(),
                "capabilities": {"offline_ocr": resolve_ocr_path() is not None,
                                 "phone_observation": self.observer_factory is not None,
                                 "requires_existing_controller": self.controller_factory is None,
                                 "managed_controller": self.controller_factory is not None,
                                 # Adapter capability, not current phone health:
                                 # per-device preflight still gates every write.
                                 "live_channel_available": bool(self.preflight and self.write_point),
                                 "calibrated_devices": calibrated,
                                 "icon_navigation_calibrated": bool(calibrated),
                                 "live_traversal_enabled": bool(calibrated),
                                 "target_scope": list(TARGET_SCOPE),
                                 "map_icon_candidates": True,
                                 "real_target_accuracy_verified": False,
                                 "automatic_join": False}}

    async def preview(self, cities, options=None):
        async with self._lock:
            if self._task is not None and not self._task.done() or self._operation_busy or self._lease:
                raise FinderError("mushroom_busy", 409)
            try:
                available = self.store.list_records(limit=200) if self.store is not None else self._results
                history = [x for x in available if not x.get("simulated")
                           and x.get("game_location_verified") is True]
                self._plan = preview_plan(cities, options, history, now=self.clock())
                self._resume_records = []
            except (ValueError, TypeError, KeyError) as exc:
                raise FinderError("invalid_city_plan") from exc
            self._emit("preview_ready", "plan_ready")
            return deepcopy(self._plan)

    async def restore_checkpoint(self):
        if self.store is None:
            raise FinderError("checkpoint_unavailable", 404)
        saved = self.store.load_checkpoint()
        if not saved or not isinstance(saved.get("plan"), dict):
            raise FinderError("checkpoint_unavailable", 404)
        old = saved["plan"]
        cities = [{key: city[key] for key in ("id", "name", "lat", "lng")} for city in old.get("cities", [])]
        plan = await self.preview(cities, old.get("limits"))
        async with self._lock:
            if self._plan["plan_id"] != plan["plan_id"]:
                raise FinderError("plan_changed", 409)
            point_ids = {point["id"] for point in plan["points"]}
            self._resume_records = [entry for entry in self.store.list_records(limit=200)
                if entry.get("session_id") == saved.get("session_id")
                and entry.get("point_id") in point_ids and entry.get("simulated") is False]
            self._emit("preview_ready", "checkpoint_loaded_requires_explicit_start")
            return self.status()

    async def start(self, plan_id, udid, *, dry_run=True, confirmed=False,
                    acknowledge_gps_risk=False, settle_seconds=5, max_unknown_streak=8,
                    search_mode="verified"):
        async with self._lock:
            if self._task is not None and not self._task.done() or self._operation_busy or self._lease:
                raise FinderError("mushroom_busy", 409)
            if self._plan is None or self._plan["plan_id"] != plan_id:
                raise FinderError("plan_changed", 409)
            if type(dry_run) is not bool or confirmed is not True:
                raise FinderError("confirmation_required")
            if not isinstance(search_mode, str) or search_mode not in {"radar", "verified", "label"}:
                raise FinderError("invalid_search_mode")
            if (isinstance(settle_seconds, bool) or not isinstance(settle_seconds, (int, float))
                    or not 2 <= settle_seconds <= 60
                    or type(max_unknown_streak) is not int or not 1 <= max_unknown_streak <= 10):
                raise FinderError("invalid_scan_limits")
            if not dry_run:
                if acknowledge_gps_risk is not True:
                    raise FinderError("gps_risk_acknowledgment_required")
                if not self.preflight or not self.observer_factory or not self.write_point:
                    raise FinderError("phone_scanner_unavailable", 503)
                if (search_mode in {"verified", "label"} and self.controller_factory is not None
                        and not self.has_calibration(udid)):
                    raise FinderError("map_navigation_not_calibrated", 409)
                if search_mode == "radar" and self.controller_factory is None:
                    raise FinderError("radar_controller_unavailable", 503)
            if dry_run:
                return self._activate_scan(udid, dry_run, search_mode, settle_seconds, max_unknown_streak)
            startup = self._reserve_startup(udid, lambda: self._admission_preflight(udid),
                                            search_mode=search_mode)
        try:
            await self._await_startup(startup)
            async with self._lock:
                self._claim_startup(startup)
                return self._activate_scan(udid, dry_run, search_mode, settle_seconds, max_unknown_streak)
        except asyncio.CancelledError:
            await self._cancel_startup_request(startup)
            raise

    def _activate_scan(self, udid, dry_run, search_mode, settle_seconds, max_unknown_streak):
        # Caller holds the admission lock; dry runs must reserve their owner
        # atomically too, or a queued live start can slip between two locks.
        self._udid = None if dry_run else udid
        self._dry_run = dry_run
        self._search_mode = search_mode
        self._results, self._epoch, self._current = ([] if dry_run else deepcopy(self._resume_records)), 0, None
        self._current_point_phase, self._gps_write_attempts = None, 0
        self._observer = None
        self._orphan_read_tasks.clear()
        self._observer_cleanup_deferred = False
        self._cleanup_task = None
        self._readiness = self._frame_bytes = None
        if dry_run:
            self._session_id = uuid.uuid4().hex
        self._started_at = self._started_monotonic = None
        self._finished_at = self._finished_monotonic = None
        self._read_recovery_count = 0
        self._skipped_point_count = 0
        self._label_record_count = 0
        self._skipped_point_ids = []
        self._controller_reconnect_count = 0
        self._reconnect_until = None
        self._reconnect_startup_failures = 0
        self._last_recovery_reason = None
        self._read_recovery_state = self._read_recovery_stage = None
        self._read_recovery_attempt = 0
        self._last_observation_at = self._last_progress_at = None
        self._failure_reason = self._cleanup_reason = None
        if dry_run:
            self._diagnostic_sequence = 0
        self._diagnostic_error, self._last_valid_observation = None, None
        self._last_read_stage = None
        self._checkpoint_error = None
        self._stop, self._pause, self._resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
        plan = deepcopy(self._plan)
        plan["dry_run"] = dry_run
        self._emit("starting", "synthetic_dry_run" if dry_run else "phone_preparing")
        self._task = asyncio.create_task(self._run(plan, settle_seconds, max_unknown_streak))
        return self.status()

    async def _sleep(self, seconds):
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
            raise asyncio.CancelledError()
        except TimeoutError:
            pass

    async def _pause_gate(self):
        if self._pause.is_set():
            self._emit("paused", "paused_between_points")
            await self._resume.wait()
            self._resume.clear()
            self._pause.clear()
        if self._stop.is_set():
            raise asyncio.CancelledError()

    async def _observe(self, observer, point, ack_at, index):
        if self._dry_run:
            await self._sleep(.08)
            ocr = demo_ocr(index)
            result = self.classifier(ocr, context={"source": "offline"}, now=self.clock())
            digest = hashlib.sha256(json.dumps(ocr, sort_keys=True).encode()).hexdigest()
            return result, {"captured_at": self.clock(), "screenshot_hash": digest,
                            "frame_hashes": [digest, digest], "location_epoch": self._epoch}
        self._emit("capturing", "waiting_for_two_fresh_frames")
        frames, readings = [], []
        for _ in range(2):
            frame = await observer.observe(point, self._epoch, ack_at)
            if not isinstance(frame, dict) or not isinstance(frame.get("context"), dict):
                raise ObservationError("frame_binding_unverified")
            context = frame["context"]
            stamp, now = frame.get("captured_at"), self.clock()
            def finite_number(value):
                if type(value) not in (int, float):
                    return False
                try:
                    return math.isfinite(value)
                except OverflowError:
                    return False
            def same_device(value):
                return (isinstance(value, str) and isinstance(self._udid, str)
                        and bool(self._udid) and value.casefold() == self._udid.casefold())
            # Validate the adapter's evidence before passing it to classification.
            # Replacing expected IDs/timestamps here would launder a stale or
            # foreign context into apparently current phone evidence.
            if (not all(finite_number(value) for value in (
                        ack_at, stamp, now, context.get("gps_ack_at"), context.get("captured_at")))
                    or not ack_at <= stamp <= now
                    or not 0 <= now - stamp <= MAX_PHONE_FRAME_AGE_SECONDS
                    or context.get("source") != "phone"
                    or context.get("app_verified") is not True
                    or not all(same_device(value) for value in (
                        frame.get("device_udid"), context.get("device_udid"), context.get("expected_udid")))
                    or type(self._epoch) is not int
                    or not all(type(value) is int and value == self._epoch for value in (
                        frame.get("location_epoch"), context.get("location_epoch"), context.get("expected_epoch")))
                    or context["gps_ack_at"] != ack_at
                    or context["captured_at"] != stamp):
                raise ObservationError("frame_binding_unverified")
            frames.append(frame)
            if frame.get("icon_detection") is not None:
                readings.append(map_candidate_result(frame["icon_detection"]))
            else:
                readings.append(self.classifier(frame["ocr"], context=dict(context), now=now))
            if len(frames) == 1:
                await self._sleep(.5)
        self._emit("classifying", "verifying_mushroom_text")
        if frames[1]["captured_at"] <= frames[0]["captured_at"] or _signature(readings[0]) != _signature(readings[1]):
            result = {"outcome": "unknown", "screen_state": "unknown", "reason": "screen_not_stable",
                      "items": [], "density_count": None, "model_version": "text-prototype-1"}
        else:
            result = readings[-1]
        return result, {"captured_at": frames[-1]["captured_at"],
                        "screenshot_hash": frames[-1]["screenshot_hash"],
                        "frame_hashes": [x["screenshot_hash"] for x in frames],
                        "location_epoch": self._epoch}

    def _finish_scan_budget(self):
        """A deadline is completion only when this run obtained evidence."""
        if not self._dry_run and self._search_mode == "radar" and not self._run_valid_observations:
            read_failure = (self._last_recovery_reason
                if self._read_recovery_state in {"retrying", "failed"} else None)
            self._failure_reason = (read_failure or self._run_last_invalid_reason
                                    or "no_valid_observations")
            if self._read_recovery_state == "retrying":
                self._read_recovery_state = "failed"
            self._emit("needs_attention", self._failure_reason)
        else:
            self._failure_reason = None
            self._emit("completed", "scan_time_budget_complete")

    def _controller_reconnect_allowed(self, exc, reconnects):
        """Rebuild a dropped controller only when no GPS or tap is in doubt."""
        code = exc.code if isinstance(exc, FinderError) else str(exc)
        if self._dry_run or self._search_mode != "radar" or code not in CONTROLLER_RECONNECT_CODES:
            return False
        if reconnects >= MAX_CONTROLLER_RECONNECTS or self._stop.is_set():
            return False
        if self._current_point_phase in {"gps_dispatching", "gps_delivery_uncertain"}:
            return False
        if self._scan_deadline is not None and self.monotonic() >= self._scan_deadline:
            return False
        # Never start a second controller while the old one may still be
        # running a read or has not confirmed its own cleanup -- except after
        # a dropped link, where the cleanup cannot be confirmed by design (see
        # CONNECTION_DROP_CODES); local reads must still be finished.
        self._prune_orphan_reads(schedule=False)
        if (self._orphan_read_tasks or self._observer_cleanup_deferred
                or getattr(self._observer, "_action_blocked", False) is True):
            return False
        if getattr(self._observer, "cleanup_verified", True) is False and code not in CONNECTION_DROP_CODES:
            return False
        self._last_recovery_reason = code
        return True

    @staticmethod
    def _exc_code(exc):
        code = exc.code if isinstance(exc, FinderError) else str(exc)
        return code if re.fullmatch(r"[a-z_]{1,96}", code or "") else "controller_unavailable"

    def _reconnect_startup_retry_allowed(self, exc):
        """Keep re-establishing a dropped controller inside its window only.

        Read-only: no GPS is pending (the reconnect itself required that) and
        nothing here taps.  A runner whose signature expired, a foreign
        device or the user's stop always ends the scan.
        """
        code = self._exc_code(exc)
        diagnostics = getattr(self._observer, "diagnostics", None)
        if isinstance(diagnostics, dict) and diagnostics.get("controller_last_error") == "runner_signature_invalid":
            return False
        if code not in RECONNECT_STARTUP_RETRY_CODES or self._stop.is_set():
            return False
        now = self.monotonic()
        if self._reconnect_until is None or now >= self._reconnect_until:
            return False
        if self._scan_deadline is not None and now >= self._scan_deadline:
            return False
        if self._current_point_phase in {"gps_dispatching", "gps_delivery_uncertain"}:
            return False
        self._prune_orphan_reads(schedule=False)
        if self._orphan_read_tasks or self._observer_cleanup_deferred:
            return False
        self._last_recovery_reason = code
        return True

    def _point_failure_is_skippable(self, exc):
        """Only radar (read-only) scans may skip a point, never GPS doubt."""
        if self._dry_run or self._search_mode != "radar":
            return False
        # Before GPS the map must be proven ready (with its own bounded read
        # recovery); only a failed read *after* the move skips the point.
        if self._current_point_phase != "gps_sent_waiting_frame":
            return False
        if getattr(self._observer, "_action_blocked", False) is True:
            return False
        code = exc.code if isinstance(exc, FinderError) else str(exc)
        from core.mushroom_stop_policy import RETRY, SKIP, action
        return (code not in NEVER_SKIP_POINT_CODES and code not in CONTROLLER_RECONNECT_CODES
                and action(code) in {SKIP, RETRY})

    def _save_label_image(self, entry, image_bytes):
        """Keep the label overview; losing it drops labels, never the scan."""
        records = entry.get("label_records") or []
        frame_hash = records[0].get("overview_frame_hash") if records else None
        try:
            self.store.write_label_image(frame_hash, image_bytes)
            self._label_record_count += len(records)
        except Exception as exc:  # the observation itself is already durable
            LOGGER.warning("Mushroom label image not saved reason=%s", type(exc).__name__)

    def _record_skipped_point(self, point, exc, *, gps_sent, visited):
        code = exc.code if isinstance(exc, FinderError) else str(exc)
        if not re.fullmatch(r"[a-z_]{1,96}", code or ""):
            code = "point_read_failed"
        self._skipped_point_count += 1
        self._run_last_invalid_reason = code
        self._trace("point_skipped", reason=code, save_frame=True)
        LOGGER.info("Mushroom point skipped session=%s point=%s reason=%s gps_sent=%s",
                    (self._session_id or "none")[:12], str(point.get("id"))[:40], code, gps_sent)
        if gps_sent:
            # The phone did move here; never send it to this point again.
            visited.add(point["id"])
            self._skipped_point_ids.append(point["id"])
        self._current_point_phase = "awaiting_gps"
        self._emit("observing", "point_skipped")

    async def _admission_preflight(self, udid):
        # Cooldown is waited out before each GPS write, so a phone that is
        # still cooling down may start; every other write gate still applies.
        try:
            result = await _await(self.preflight(udid))
        except FinderError as exc:
            if exc.code != "cooldown_active":
                raise
            result = None
        await self._runner_profile_gate(udid)
        return result

    async def _runner_profile_gate(self, udid):
        """Refuse to start on an expired controller signature (read-only).

        Only a definite ``expired`` refuses; a failed or unknown read never
        blocks a scan.  Checked once at admission: the signature is verified
        when the runner launches, so expiry during a run does not matter.
        """
        check = getattr(self, "runner_check", None)
        if check is None:
            return
        try:
            profile = await _await(check(udid))
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        if isinstance(profile, dict) and profile.get("status") == "expired":
            raise FinderError("runner_signature_invalid", 409)

    async def _preflight_before_gps(self):
        """Run the write preflight, waiting out an active teleport cooldown.

        Cooldown is a pacing rule, not a fault: wait (read-only, cancellable)
        until it ends or the scan budget runs out instead of ending the run.
        """
        while True:
            try:
                return await self._read_only_retry(
                    "preflight_before_gps", lambda: self.preflight(self._udid), recovery_seconds=45)
            except FinderError as exc:
                if exc.code != "cooldown_active":
                    raise
            if self._stop.is_set():
                raise asyncio.CancelledError()
            if self._scan_deadline is not None and self.monotonic() >= self._scan_deadline:
                raise FinderError("scan_time_budget_complete")
            self._emit("settling", "waiting_for_cooldown")
            self._trace("cooldown_wait")
            delay = COOLDOWN_POLL_SECONDS
            if self._scan_deadline is not None:
                delay = min(delay, max(0.0, self._scan_deadline - self.monotonic()))
            await self._sleep(delay)

    async def _run_points(self, plan, observer, settle, unknown_limit, *, reset_counters=True):
        if reset_counters:
            self._run_valid_observations = 0
            self._run_last_invalid_reason = None
        # Skipped points whose GPS was sent stay visited across a controller
        # rebuild: the phone already went there once.
        visited = {x["point_id"] for x in self._results if x.get("point_id")} | set(self._skipped_point_ids)
        unknown_streak = 0
        verified_types = {item.get("type") for entry in self._results for item in entry.get("items", [])
                          if entry.get("outcome") == "found" and item.get("target") is True
                          and item.get("size") == "large" and item.get("type") in TARGET_SCOPE}
        invalid_radar_streak = 0
        consecutive_skips = 0
        while True:
            point = next_point(plan, self._results, visited)
            if point is None:
                if self._dry_run or self._scan_deadline is None:
                    break
                if self._scan_deadline is not None and self.monotonic() >= self._scan_deadline:
                    self._finish_scan_budget()
                    return
                point = self._next_revisit_point(plan)
                if point is None:
                    break
            await self._pause_gate()
            if self._scan_deadline is not None and self.monotonic() >= self._scan_deadline:
                self._finish_scan_budget()
                return
            try:
                self._current = deepcopy(point)
                self._current_point_phase = "awaiting_gps"
                ack = {"gps_ack_at": None, "position_sequence": None}
                self._epoch += 1
                if not self._dry_run:
                    await self._preflight_before_gps()
                    await self._read_only_retry("controller_check_before_gps", observer.check, recovery_seconds=45)
                    if hasattr(observer, "before_move") or hasattr(observer, "prepare_frame"):
                        if self._search_mode == "radar":
                            before_frame = await self._read_only_retry("map_check_before_gps",
                                lambda: observer.before_move(point=point, epoch=self._epoch,
                                    gps_ack_at=None, allow_navigation=False), recovery_seconds=45)
                        elif hasattr(observer, "before_move"):
                            # before_move only captures (no gesture) in every
                            # mode, so a loading map gets the same bounded
                            # read recovery as radar instead of ending a scan.
                            before_frame = await self._read_only_retry("map_check_before_gps",
                                lambda: observer.before_move(point=point, epoch=self._epoch, gps_ack_at=None),
                                recovery_seconds=45)
                        else:
                            before_frame = await observer.prepare_frame()
                        if before_frame.get("screen_state") != "map" and before_frame.get("sparse_map") is not True:
                            raise ObservationError("map_required_before_gps")
                    # A read can become ready at the same instant as stop or the
                    # time limit. Recheck immediately before the only GPS write.
                    if self._stop.is_set():
                        raise asyncio.CancelledError()
                    if self._scan_deadline is not None and self.monotonic() >= self._scan_deadline:
                        raise FinderError("scan_time_budget_complete")
                    self._emit("moving", "single_attempt_gps_write")
                    with self.registry.write_context(self._udid, self._lease):
                        # Never retry a location write with uncertain delivery.
                        self._current_point_phase = "gps_dispatching"
                        self._gps_write_attempts += 1
                        try:
                            self._checkpoint()
                        except FinderError:
                            # Intent was not persisted and dispatch has not run.
                            self._current_point_phase = "awaiting_gps"
                            self._gps_write_attempts -= 1
                            raise
                        self._trace("gps_dispatch")
                        try:
                            ack = await _await(self.write_point(self._udid, point))
                        except BaseException:
                            self._current_point_phase = "gps_delivery_uncertain"
                            raise
                        self._current_point_phase = "gps_sent_waiting_frame"
                        self._trace("gps_ack")
                        self._checkpoint()
                    self._emit("settling", "waiting_for_game_refresh")
                    await self._sleep(settle)
                    # The finder's own GPS write may have just started the user's
                    # teleport cooldown. That cooldown gates the *next* write
                    # (handled before GPS), not this point's read-only checks.
                    await self._read_only_retry("preflight_after_gps",
                        lambda: (self.inspection_preflight or self.preflight)(self._udid), recovery_seconds=45)
                image_bytes = label_image = None
                if not self._dry_run and hasattr(observer, "inspect_candidates"):
                    report_started = self.clock()
                    self._emit("capturing", "reading_map_candidates" if self._search_mode == "radar"
                               else "verifying_mushroom_text")
                    if self._search_mode == "radar":
                        async def radar_read():
                            observed = await _await(observer.inspect_candidates(point=point, epoch=self._epoch,
                                gps_ack_at=ack["gps_ack_at"], stop_requested=self._stop.is_set,
                                inspect_details=False))
                            # A covered/foreign screen after the move is the
                            # user's to fix: re-read here instead of walking
                            # on with a popup open.
                            from core.mushroom_stop_policy import WAIT, action
                            reason = (observed.get("result") or {}).get("reason")
                            if ((observed.get("evidence") or {}).get("radar_observation_verified") is not True
                                    and action(reason) == WAIT):
                                raise ObservationError(reason)
                            return observed
                        report = await self._read_only_retry("radar_observation", radar_read, recovery_seconds=45)
                    else:
                        # This path may send gestures; never replay it after an
                        # uncertain result or delivery timeout.
                        report = await observer.inspect_candidates(point=point, epoch=self._epoch,
                            gps_ack_at=ack["gps_ack_at"], stop_requested=self._stop.is_set)
                    result, evidence = report["result"], report["evidence"]
                    result = self._normalise_observation_result(result)
                    stamp = evidence.get("captured_at")
                    now = self.clock()
                    from core.mushroom_verification_evidence import verified_archive_is_bound
                    archive_bound = (self._search_mode == "verified" and verified_archive_is_bound(
                        report, udid=self._udid, epoch=self._epoch, ack_at=ack["gps_ack_at"],
                        started_at=report_started, now=now))
                    if (type(stamp) not in (float, int) or not math.isfinite(stamp)
                            or type(ack.get("gps_ack_at")) not in (float, int)
                            or not math.isfinite(ack["gps_ack_at"])
                            or not max(ack["gps_ack_at"], report_started) <= stamp <= now
                            or (not 0 <= now - stamp <= MAX_PHONE_FRAME_AGE_SECONDS and not archive_bound)
                            or type(evidence.get("location_epoch")) is not int
                            or evidence.get("location_epoch") != self._epoch
                            or str(evidence.get("device_udid", "")).casefold() != self._udid.casefold()):
                        raise ObservationError("frame_binding_unverified")
                    # The controller's live inspect path may only publish a
                    # positive result after it has safely returned to a verified
                    # map.  Check this before constructing/recording the entry so
                    # an unsafe or incomplete report cannot leak ``found`` to the
                    # session status, history, or target-scope completion logic.
                    if result.get("outcome") == "found":
                        if self._search_mode == "radar":
                            raise FinderError("radar_cannot_confirm_target", 409)
                        if getattr(observer, "_action_blocked", None) is not False:
                            raise FinderError("found_action_blocked", 409)
                        if evidence.get("navigation_roundtrip_verified") is not True:
                            raise FinderError("found_roundtrip_unverified", 409)
                    if self._search_mode == "radar":
                        if (evidence.get("radar_observation_verified") is True
                                and evidence.get("map_navigation_verified") is not True):
                            raise ObservationError("frame_binding_unverified")
                        if evidence.get("radar_observation_verified") is not True:
                            # A current capture of an unchanged/unclear map is
                            # diagnostic evidence, not a clue at the new GPS point.
                            # Keep the reason and screenshot, never create a
                            # misleading revisit card from unbound candidates.
                            result, evidence = deepcopy(result), deepcopy(evidence)
                            for payload in (result, evidence):
                                for key in ("icon_candidates", "pending_candidates", "observed_icon_candidates", "review_clues"):
                                    payload.pop(key, None)
                            if result.get("outcome") == "no_target":
                                result["outcome"] = "unknown"
                    image_bytes = report.get("image_bytes")
                    label_image = report.get("label_overview_image") if self._search_mode == "label" else None
                else:
                    result, evidence = await self._observe(observer, point, ack["gps_ack_at"], len(visited))
                    result = self._normalise_observation_result(result)
            except (FinderError, ObservationError) as exc:
                if not self._point_failure_is_skippable(exc):
                    raise
                consecutive_skips += 1
                self._record_skipped_point(point, exc, gps_sent=self._current_point_phase == "gps_sent_waiting_frame",
                                           visited=visited)
                if consecutive_skips >= MAX_CONSECUTIVE_SKIPPED_POINTS:
                    raise
                continue
            consecutive_skips = 0
            if self._stop.is_set():
                raise asyncio.CancelledError()
            # Classification and evidence describe the image, not ownership
            # or the acknowledged observation point. Write those authoritative
            # fields last so nested payloads cannot relabel live history.
            entry = {**ack, **_classification_record_fields(result), **evidence,
                     "outcome": result.get("outcome"), "reason": result.get("reason"),
                     "items": deepcopy(result.get("items", [])), "density_count": result.get("density_count"),
                     "screen_state": result.get("screen_state"),
                     "session_id": self._session_id, "point_id": point["id"],
                     "search_mode": self._search_mode,
                     "city_id": point["city_id"], "city_name": point["city_name"],
                     "coordinate": {"lat": point["lat"], "lng": point["lng"]},
                     "coordinate_basis": "synthetic_plan" if self._dry_run else "backend_gps_ack_observation_point",
                     "game_location_verified": False,
                     "mushroom_exact_coordinates_verified": False,
                     "device_udid": self._udid, "simulated": self._dry_run,
                     "evidence_source": "synthetic_fixture" if self._dry_run else "phone_screenshot",
                     "observed_at": evidence["captured_at"],
                     "captured_at": evidence["captured_at"],
                     "screenshot_hash": evidence.get("screenshot_hash"),
                     "location_epoch": self._epoch,
                     "gps_ack_at": ack.get("gps_ack_at"),
                     "position_sequence": ack.get("position_sequence")}
            if point.get("base_point_id"):
                entry["base_point_id"] = point["base_point_id"]
                entry["scan_pass"] = point["scan_pass"]
            # A fresh map/detail chain is not geographic proof of the game's
            # actual location; retain the acknowledged observation point only.
            entry["game_location_verified"] = False
            entry["mushroom_exact_coordinates_verified"] = False
            self._record(entry, image_bytes)
            if label_image and self.store is not None and not self._dry_run:
                self._save_label_image(entry, label_image)
            sparse_point = entry.get("reason") == "sparse_map_no_roads" and evidence.get("sparse_map") is True
            if not self._dry_run and self._search_mode == "radar":
                if (evidence.get("radar_observation_verified") is True
                        and evidence.get("map_navigation_verified") is True):
                    self._run_valid_observations += 1
                    invalid_radar_streak = 0
                    self._run_last_invalid_reason = None
                elif sparse_point:
                    # An empty map is a visited place, not a broken reader.
                    self._run_last_invalid_reason = "sparse_map_no_roads"
                else:
                    invalid_radar_streak += 1
                    self._run_last_invalid_reason = entry.get("reason") or "no_valid_observations"
            if entry["outcome"] == "found":
                verified_types.update(item.get("type") for item in entry.get("items", [])
                    if item.get("target") is True and item.get("size") == "large"
                    and item.get("type") in TARGET_SCOPE)
            visited.add(point["id"])
            safe_semantic_unknown = (not self._dry_run and hasattr(observer, "inspect_candidates")
                and ((self._search_mode == "radar"
                        and evidence.get("radar_observation_verified") is True
                        and evidence.get("map_navigation_verified") is True
                        and entry.get("reason") in {"radar_candidates_observed", "radar_objects_for_review"})
                    or (evidence.get("navigation_roundtrip_verified") is True
                        and entry.get("reason") == "candidate_details_unverified")
                    or (evidence.get("candidate_map_recovery_verified") is True
                        and evidence.get("navigation_roundtrip_verified") is True)
                    or (evidence.get("map_navigation_verified") is True
                        and entry.get("reason") == "map_refresh_unverified")
                    or sparse_point))
            unknown_streak = unknown_streak + 1 if entry["outcome"] == "unknown" and not safe_semantic_unknown else 0
            self._emit("observing", entry["reason"])
            if not self._dry_run and getattr(observer, "_action_blocked", False) is True:
                # An unverified post-tap screen must stop the scan, including
                # at its last point. Do not label an unresolved callout done.
                raise FinderError(entry["reason"], 409)
            if self._dry_run and len(verified_types) == len(TARGET_SCOPE):
                self._emit(
                    "completed",
                    "all_target_scope_seen_in_synthetic_fixtures"
                    if self._dry_run else "all_target_scope_observed",
                )
                return
            # A navigable map that has not refreshed is not a valid
            # observation at the new point. Bound consecutive invalid radar
            # captures even when their semantic unknown is safe to navigate.
            if invalid_radar_streak >= unknown_limit:
                raise FinderError(self._run_last_invalid_reason, 409)
            if not self._dry_run and unknown_streak >= unknown_limit:
                raise FinderError("too_many_unknown_frames", 409)
        if not self._dry_run and self._search_mode == "radar" and not self._run_valid_observations:
            raise FinderError(self._run_last_invalid_reason or "no_valid_observations", 409)
        if not self._dry_run and self._search_mode == "radar" and not self._run_valid_observations:
            self._finish_scan_budget()
            return
        self._emit("completed", "dry_run_complete" if self._dry_run else "scan_complete")

    def _next_revisit_point(self, plan):
        """Choose another bounded plan point when time remains.

        Revisit IDs and coordinates are unique but retain ``base_point_id`` so
        checkpoint recovery can continue the least-visited round without
        replaying the same GPS location. Candidate cities win ties; every
        point must catch up before a candidate city can move another full pass
        ahead. The generated ring is deterministic and stays bounded around
        the OSM/user seed; it is an exploration path, not a mushroom location
        claim.
        """
        raw_points = plan.get("points") if isinstance(plan, dict) else None
        if not isinstance(raw_points, list) or not raw_points:
            return None
        points = [point for point in raw_points if isinstance(point, dict)
                  and isinstance(point.get("id"), str) and point.get("id")]
        if not points:
            return None
        by_id = {point["id"]: point for point in points}
        counts = {point_id: 0 for point_id in by_id}
        priority_cities = set()
        occupied = {
            _coordinate_key(point["lat"], point["lng"])
            for point in points
            if isinstance(point.get("lat"), (int, float))
            and isinstance(point.get("lng"), (int, float))
        }
        for entry in self._results:
            if not isinstance(entry, dict):
                continue
            point_id = entry.get("base_point_id") or entry.get("point_id")
            if point_id in counts:
                counts[point_id] += 1
            coordinate = entry.get("coordinate")
            if isinstance(coordinate, dict):
                lat, lng = coordinate.get("lat"), coordinate.get("lng")
                if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
                    occupied.add(_coordinate_key(lat, lng))
            candidates = entry.get("observed_icon_candidates")
            if (entry.get("simulated") is False
                    and entry.get("evidence_source") == "phone_screenshot"
                    and entry.get("navigation_roundtrip_verified") is True
                    and (entry.get("outcome") == "found"
                         or entry.get("outcome") in {"unknown", "ambiguous", "not_observed", "unavailable", "loading"})
                    and isinstance(candidates, list) and candidates):
                city_id = entry.get("city_id")
                if isinstance(city_id, str) and city_id:
                    priority_cities.add(city_id.casefold())
        minimum = min(counts.values())
        eligible = [point for point in points if counts[point["id"]] == minimum]
        # Go to the nearest base from the phone's latest observation point,
        # so a pass does not alternate between distant towns.
        here = next((entry.get("coordinate") for entry in reversed(self._results)
                     if isinstance(entry, dict) and isinstance(entry.get("coordinate"), dict)), None)
        if (isinstance(here, dict) and isinstance(here.get("lat"), (int, float))
                and isinstance(here.get("lng"), (int, float))):
            eligible.sort(key=lambda point: round(_distance_meters(
                here["lat"], here["lng"], point["lat"], point["lng"]) / 10))
        prioritised = [point for point in eligible
                       if str(point.get("city_id", "")).casefold() in priority_cities]
        ordered = prioritised + [point for point in eligible if point not in prioritised]
        step = max(
            REVISIT_MIN_DISTANCE_METERS,
            float(((plan.get("limits") or {}).get("offset_meters") or 0.0)),
        )
        for base in ordered:
            scan_pass = counts[base["id"]] + 1
            ring = (scan_pass - 1) // len(REVISIT_BEARINGS_DEGREES) + 1
            bearing_start = (scan_pass - 1) % len(REVISIT_BEARINGS_DEGREES)
            # A collision can happen when two nearby city seeds share a ring.
            # Try the remaining bearings and then the next two rings before
            # giving up this base; no duplicate coordinate is ever returned.
            for ring_offset in range(3):
                distance = min(
                    REVISIT_MAX_DISTANCE_METERS,
                    step * (ring + ring_offset),
                )
                if distance <= 0:
                    continue
                for bearing_offset in range(len(REVISIT_BEARINGS_DEGREES)):
                    bearing = REVISIT_BEARINGS_DEGREES[
                        (bearing_start + bearing_offset) % len(REVISIT_BEARINGS_DEGREES)
                    ]
                    lat, lng = _destination(base["lat"], base["lng"], distance, bearing)
                    coordinate_key = _coordinate_key(lat, lng)
                    if coordinate_key in occupied:
                        continue
                    point = deepcopy(base)
                    digest = hashlib.sha256(
                        f"{base['id']}|{scan_pass}|{coordinate_key[0]:.7f}|{coordinate_key[1]:.7f}".encode("ascii")
                    ).hexdigest()[:16]
                    point["id"] = f"repeat-{scan_pass}-{digest}"
                    point["lat"], point["lng"] = lat, lng
                    point["base_point_id"] = base["id"]
                    point["scan_pass"] = scan_pass
                    return point
        return None

    async def _run(self, plan, settle, unknown_limit):
        # Restored history is not evidence of progress in this run.
        self._run_valid_observations = 0
        self._run_last_invalid_reason = None
        self._started_at, self._started_monotonic = self.clock(), self.monotonic()
        self._finished_at = self._finished_monotonic = None
        self._scan_deadline = self._started_monotonic + plan["limits"]["max_duration_seconds"]
        LOGGER.info(
            "Mushroom session started session=%s duration=%s planned_points=%s cities=%s dry_run=%s",
            self._session_id[:12], plan["limits"]["max_duration_seconds"], len(plan.get("points", [])),
            len(plan.get("cities", [])), self._dry_run,
        )
        self._recorder = None
        store_root = getattr(self.store, "root", None)
        if not self._dry_run and store_root is not None:
            from core.mushroom_flight_recorder import FlightRecorder
            self._recorder = FlightRecorder(Path(store_root) / "recordings", self._session_id, clock=self.clock)
            self._recorder.event("session_started", search_mode=self._search_mode, udid=self._udid,
                                 limits=plan.get("limits"), points=plan.get("points"))
        try:
            # Stop starting new points at the selected deadline. Allow the
            # current read/return to finish, rather than cancelling a tap at
            # exactly 30 minutes. Still bound an unresolved final operation.
            async with asyncio.timeout(plan["limits"]["max_duration_seconds"] + 60):
                if self._dry_run:
                    await self._run_points(plan, None, settle, unknown_limit)
                else:
                    reconnects = 0
                    while True:
                        self._observer = (self.controller_factory(self._udid, self.calibration_store.get(self._udid)
                            if self.calibration_store is not None else None)
                            if self.controller_factory is not None else self.observer_factory(self._udid))
                        if self._search_mode == "radar":
                            self._observer.read_only_scan = True
                        elif self._search_mode == "label":
                            self._observer.label_collection = True
                        if self._recorder is not None:
                            self._observer.recorder = self._recorder
                        delay = CONTROLLER_RECONNECT_DELAY_SECONDS
                        try:
                            async with _OwnedObserverContext(self, self._observer) as observer:
                                # Connected again: a later drop opens a new
                                # reconnect window.
                                self._reconnect_until = None
                                self._reconnect_startup_failures = 0
                                if reconnects == 0:
                                    await self._run_points(plan, observer, settle, unknown_limit)
                                else:
                                    await self._run_points(plan, observer, settle, unknown_limit,
                                                           reset_counters=False)
                            break
                        except (FinderError, ObservationError) as exc:
                            if self._reconnect_until is not None:
                                # The rebuilt controller did not start yet.
                                if not self._reconnect_startup_retry_allowed(exc):
                                    raise
                                delays = RECONNECT_RETRY_DELAYS_SECONDS
                                delay = delays[min(self._reconnect_startup_failures, len(delays) - 1)]
                                self._reconnect_startup_failures += 1
                                self._trace("controller_reconnect_retry", reason=self._exc_code(exc))
                                self._emit("recovering", "reconnecting_controller")
                                await self._sleep(min(delay, max(0.0, self._reconnect_until - self.monotonic())))
                                continue
                            if not self._controller_reconnect_allowed(exc, reconnects):
                                raise
                            if self._current_point_phase == "gps_sent_waiting_frame" and self._current:
                                # The phone already moved here; the rebuilt
                                # controller must never send it here again.
                                self._record_skipped_point(self._current, exc, gps_sent=True, visited=set())
                            self._reconnect_until = self.monotonic() + RECONNECT_WINDOW_SECONDS
                            self._reconnect_startup_failures = 0
                        reconnects += 1
                        self._controller_reconnect_count += 1
                        self._current_point_phase = "awaiting_gps"
                        self._emit("recovering", "reconnecting_controller")
                        self._trace("controller_reconnect", reason=self._last_recovery_reason)
                        LOGGER.warning("Mushroom controller reconnect session=%s attempt=%s",
                                       (self._session_id or "none")[:12], reconnects)
                        await self._sleep(delay)
        except asyncio.CancelledError:
            # Cancellation can happen during dispatch: no retry or automatic
            # GPS restore. Keep the possibly affected point visible.
            if self._current_point_phase in {"gps_dispatching", "gps_delivery_uncertain"}:
                self._failure_reason = "gps_delivery_uncertain"
                self._emit("needs_attention", "gps_delivery_uncertain")
            else:
                self._emit("stopped", "stopped_location_not_restored")
        except TimeoutError:
            self._failure_reason = "scan_time_budget_exhausted"
            self._emit("needs_attention", "scan_time_budget_exhausted")
        except (FinderError, ObservationError) as exc:
            failure_code = exc.code if isinstance(exc, FinderError) else str(exc)
            diagnostics = getattr(self._observer, "diagnostics", {})
            if (failure_code == "runner_exited" and isinstance(diagnostics, dict)
                    and diagnostics.get("controller_last_error") == "runner_signature_invalid"):
                # The free 7-day signing of the phone's control runner lapsed:
                # say so instead of a generic "assistant exited".
                failure_code = "runner_signature_invalid"
            self._failure_reason = failure_code
            if isinstance(diagnostics, dict):
                stages = {"native_tunnel", "identity", "controller_probe", "runner_config", "runner_start",
                          "runner_wait", "wda_ready", "foreground", "session", "screen", "ready", "cleanup"}
                errors = {"timeout", "device_not_found", "runner_missing", "runner_exited", "connection_refused",
                          "connection_lost", "permission_denied", "invalid_response", "empty_response",
                          "relay_unavailable", "testmanagerd_unavailable", "unknown"}
                raw_stage = diagnostics.get("controller_stage")
                raw_error = diagnostics.get("controller_error")
                raw_last_error = diagnostics.get("controller_last_error")
                stage = raw_stage if isinstance(raw_stage, str) and raw_stage in stages else "unknown"
                error = raw_error if isinstance(raw_error, str) and raw_error in errors else "unknown"
                last_error = raw_last_error if isinstance(raw_last_error, str) and raw_last_error in errors else "unknown"
                if stage != "unknown" or error != "unknown" or last_error != "unknown":
                    LOGGER.warning("Mushroom controller stopped session=%s stage=%s error=%s last_error=%s",
                                   (self._session_id or "none")[:12], stage, error, last_error)
            if failure_code == "scan_time_budget_complete":
                self._finish_scan_budget()
            else:
                self._emit("needs_attention", failure_code)
        except Exception as exc:
            # Exception values can contain transport data; retain only the
            # type for bounded local diagnostics, not raw payloads/secrets.
            logging.getLogger(__name__).warning("Mushroom scan failed: %s", type(exc).__name__)
            self._failure_reason = "scan_failed_delivery_may_be_uncertain"
            self._emit("needs_attention", "scan_failed_delivery_may_be_uncertain")
        finally:
            self._prune_orphan_reads(schedule=False)
            if (self._observer_cleanup_deferred or self._orphan_read_tasks
                    or (self._observer is not None and getattr(self._observer, "cleanup_verified", True) is False)):
                self._cleanup_reason = "observer_cleanup_unverified"
                self._emit("needs_attention", self._failure_reason or "observer_cleanup_unverified")
            elif self._lease:
                self.registry.release(self._udid, self._lease)
                self._lease = None
            self._updated_at = self.clock()
            try:
                self._checkpoint()
            except (ValueError, OSError, FinderError):
                self._checkpoint_error = "checkpoint_save_failed"
                self._emit("needs_attention", self._failure_reason or self._cleanup_reason or "checkpoint_save_failed")
                self._trace("checkpoint_failed", reason="checkpoint_save_failed")
            self._trace("terminal", save_frame=self._state == "needs_attention")
            if getattr(self, "_recorder", None) is not None:
                self._recorder.close()

    async def pause(self, session_id):
        if session_id != self._session_id:
            raise FinderError("session_changed", 409)
        if (self._task is None or self._task.done() or self._stop.is_set()
                or self._state in {"needs_attention", "stopping", "stopped", "completed"}
                or self._cleanup_reason):
            raise FinderError("scan_not_running", 409)
        if self._state in {"paused", "pausing"}:
            return self.status()
        self._pause.set()
        self._emit("pausing", "pause_after_current_point")
        return self.status()

    async def inspect_phone(self, udid, *, confirmed=False, read_position=None):
        """Observe the currently acknowledged location without moving it."""
        async with self._lock:
            if self._task is not None and not self._task.done() or self._operation_busy or self._lease:
                raise FinderError("mushroom_busy", 409)
            if confirmed is not True or read_position is None:
                raise FinderError("confirmation_required")
            if not self.observer_factory or not self.preflight:
                raise FinderError("phone_scanner_unavailable", 503)
            async def inspect_preflight():
                await _await((self.inspection_preflight or self.preflight)(udid))
                return await _await(read_position(udid))
            startup = self._reserve_startup(udid, inspect_preflight)
        try:
            point, ack = await self._await_startup(startup)
            async with self._lock:
                self._claim_startup(startup)
                self._udid, self._dry_run = udid, False
                self._results, self._epoch, self._current = [], 1, point
                self._search_mode = "verified"
                self._observer = None
                self._stop, self._pause, self._resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
                self._emit("starting", "current_point_read_only")
                self._task = asyncio.create_task(self._run_inspection(point, ack))
                return self.status()
        except asyncio.CancelledError:
            await self._cancel_startup_request(startup)
            raise

    async def _run_inspection(self, point, ack):
        try:
            async with asyncio.timeout(45):
                self._observer = self.observer_factory(self._udid)
                async with self._observer as observer:
                    result, evidence = await self._observe(observer, point, ack["gps_ack_at"], 0)
                if self._stop.is_set():
                    raise asyncio.CancelledError()
                self._record({**ack, **_classification_record_fields(result), **evidence,
                    "outcome": result.get("outcome"), "reason": result.get("reason"),
                    "items": deepcopy(result.get("items", [])), "density_count": result.get("density_count"),
                    "screen_state": result.get("screen_state"),
                    "session_id": self._session_id, "search_mode": "verified",
                    "point_id": point["id"], "city_id": point["city_id"],
                    "city_name": point["city_name"], "coordinate": {"lat": point["lat"], "lng": point["lng"]},
                    "coordinate_basis": "backend_cached_gps_ack_observation_point",
                    "game_location_verified": False,
                    "mushroom_exact_coordinates_verified": False,
                    "device_udid": self._udid, "simulated": False,
                    "evidence_source": "phone_screenshot", "observed_at": evidence["captured_at"],
                    "captured_at": evidence["captured_at"],
                    "screenshot_hash": evidence.get("screenshot_hash"),
                    "location_epoch": self._epoch,
                    "gps_ack_at": ack.get("gps_ack_at"),
                    "position_sequence": ack.get("position_sequence")})
                self._emit("completed", "current_point_inspected")
        except asyncio.CancelledError:
            self._emit("stopped", "stopped_location_not_restored")
        except TimeoutError:
            self._emit("needs_attention", "phone_inspection_timeout")
        except ObservationError as exc:
            self._emit("needs_attention", str(exc))
        except Exception:
            self._emit("needs_attention", "phone_inspection_failed")
        finally:
            if self._observer is not None and getattr(self._observer, "cleanup_verified", True) is False:
                self._emit("needs_attention", "observer_cleanup_unverified")
            elif self._lease:
                self.registry.release(self._udid, self._lease)
                self._lease = None


    async def resume(self, session_id):
        if session_id != self._session_id:
            raise FinderError("session_changed", 409)
        if (self._state != "paused" or self._task is None or self._task.done()
                or self._stop.is_set() or self._cleanup_reason):
            raise FinderError("scan_not_paused", 409)
        self._resume.set()
        return self.status()

    async def stop(self, session_id=None):
        async with self._lock:
            if session_id is not None and session_id != self._session_id:
                raise FinderError("session_changed", 409)
            if await self._stop_revisit():
                return self.status()
            if self._preflight_task is not None:
                startup = self._preflight_task
                self._emit("stopping", "scan_preflight_cancelled")
                await self._abort_startup(startup, "scan_preflight_cancelled")
                if self._preflight_task is not None:
                    raise FinderError("scan_cleanup_unverified", 503)
                self._emit("stopped", "scan_preflight_cancelled")
                return self.status()
            if self._task is not None and not self._task.done():
                self._emit("stopping", "stopping_owned_scan_only")
                self._stop.set()
                self._resume.set()
                # A second cancel can interrupt the first cancellation's
                # cleanup. Repeated stop requests only wait for that owner.
                if not self._task.cancelling():
                    self._task.cancel()
                done, _ = await asyncio.wait({self._task}, timeout=SCAN_STOP_WAIT_SECONDS)
                if not done:
                    self._cleanup_reason = "scan_cleanup_unverified"
                    self._emit("needs_attention", "scan_cleanup_unverified")
                    raise FinderError("scan_cleanup_unverified", 503)
                if self._task.cancelled():
                    self._emit("stopped", "stopped_before_owned_io")
                elif self._task.exception() is not None:
                    self._failure_reason = self._failure_reason or "scan_failed_delivery_may_be_uncertain"
                    self._emit("needs_attention", self._failure_reason)
            # A cancellation-swallowing passive read is detached from the
            # scan task, but remains fenced as owned I/O.  Stop may wait a
            # bounded interval for it to quiesce; it never cancels or releases
            # that live child and never starts controller cleanup underneath it.
            self._prune_orphan_reads(schedule=False)
            if self._orphan_read_tasks:
                await asyncio.wait(tuple(self._orphan_read_tasks), timeout=SCAN_STOP_WAIT_SECONDS)
                self._prune_orphan_reads(schedule=False)
                if self._orphan_read_tasks:
                    self._cleanup_reason = "scan_cleanup_unverified"
                    self._emit("needs_attention", self._failure_reason or "scan_cleanup_unverified")
                    raise FinderError("scan_cleanup_unverified", 503)
            self._schedule_deferred_cleanup()
            if self._lease and (self._task is None or self._task.done()):
                cleanup = getattr(self, "_cleanup_task", None)
                if cleanup is not None or getattr(self, "_cleanup_retry_required", False) or (self._observer is not None
                        and getattr(self._observer, "cleanup_verified", True) is False):
                    if cleanup is None:
                        cleanup = asyncio.create_task(self._observer.__aexit__(None, None, None))
                        self._cleanup_task = cleanup
                        # If the HTTP caller goes away, keep ownership of this
                        # task and retrieve exceptions without releasing lease.
                        cleanup.add_done_callback(lambda task: None if task.cancelled() else task.exception())
                    self._cleanup_retry_required = True
                    self._cleanup_reason = "observer_cleanup_unverified"
                    try:
                        done, _ = await asyncio.wait({cleanup}, timeout=OBSERVER_CLEANUP_WAIT_SECONDS)
                    except asyncio.CancelledError:
                        self._emit("needs_attention", "observer_cleanup_unverified")
                        raise
                    if not done:
                        self._emit("needs_attention", "observer_cleanup_unverified")
                        raise FinderError("observer_cleanup_unverified", 503)
                    self._cleanup_task = None
                    try:
                        cleanup.result()
                    except (Exception, asyncio.CancelledError):
                        self._emit("needs_attention", "observer_cleanup_unverified")
                        raise FinderError("observer_cleanup_unverified", 503) from None
                    if getattr(self._observer, "cleanup_verified", True) is False:
                        self._emit("needs_attention", "observer_cleanup_unverified")
                        raise FinderError("observer_cleanup_unverified", 503)
                self.registry.release(self._udid, self._lease)
                self._lease = None
                self._cleanup_reason = None
                self._cleanup_retry_required = False
                if self._reason in {"observer_cleanup_unverified", "scan_cleanup_unverified"}:
                    if self._failure_reason:
                        self._emit("needs_attention", self._failure_reason)
                    else:
                        self._emit("stopped", "stopped_location_not_restored")
            return self.status()

    async def shutdown(self):
        await self.stop()
