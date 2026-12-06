"""Server-owned supervisor for the iPhone ordinary-petal watcher.

The watcher is deliberately a separate process.  It owns the native device
session, screenshots, OCR output and UI actions; this module only starts one
known child, consumes a small JSON telemetry protocol and stops that child.
It does not import GPS code or accept a client supplied executable/path.

The child protocol is line-delimited JSON::

    {"type": "status", "state": "watching", ...}
    {"type": "final", "state": "off", "reason": "stopped_actions_only", ...}

The only command sent to a child is ``{"command":"stop"}``.  In particular,
an uncertain click is never replayed by the supervisor and a crashed child is
never restarted automatically.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import math
import os
import platform
import re
import signal
import sys
import time
import uuid
from core.petal_catalog import (
    begin_catalog_scan,
    catalog_age_seconds,
    CATALOG_SAVE_SECONDS,
    COUNT_TTL_SECONDS,
    MAX_FUTURE_SECONDS,
    default_queue,
    empty_catalog,
    flower_name,
    load_queue,
    mark_catalog_partial,
    merge_inventory,
    merge_catalog,
    sanitize_catalog,
    validate_queue,
)
from core.petal_rate import PlantingRate
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


logger = logging.getLogger("locwarp.petal")


DEVICE_UDID = "00008000-0000000000000001"
DEVICE_NAME = "My iPhone"
FLOWER_ORDER = ("白色花瓣", "黃色花瓣", "紅色花瓣", "藍色花瓣")
THRESHOLD = 5

# The public contract intentionally has a small, finite state set.  ``off``
# is also used for an idle, never-started service.
PETAL_STATES = frozenset(
    {"off", "starting", "watching", "waiting", "switching", "verifying", "stopping", "needs_attention"}
)

# These limits apply before any data is copied into API-visible state.  A
# watcher is trusted code, but bounded parsing keeps a broken child from
# growing the backend's memory or log files indefinitely.
MAX_OUTPUT_LINE = 128 * 1024
MAX_PREFERENCES_BYTES = 256 * 1024
MAX_STDERR_BYTES = 8 * 1024
MAX_REASON_LENGTH = 160
MAX_EVENTS = 64
MAX_INVENTORY = 1_000_000
MAX_DIAGNOSTIC_ITEMS = 32
# Unix timestamps are part of the protocol (ack_at/updated_at), so the
# bound must cover current epochs while still rejecting unbounded JSON values.
MAX_DIAGNOSTIC_NUMBER = 1_000_000_000_000.0
DIAGNOSTIC_SUMMARY_INTERVAL = 30.0
MAX_QUEUE_PROGRESS_ENTRIES = 240
QUEUE_PROGRESS_STATES = frozenset(
    {"current", "ready", "low", "empty", "skipped", "not_found", "unknown"}
)

# Diagnostics are deliberately a closed protocol.  The worker may add a
# numeric value to one of these records without giving the supervisor a way
# to accidentally copy OCR text, screenshots, paths, or credentials into API
# state or logs.  Keep this list broad enough for the watch policy, but finite
# and explicit so an unknown field is never persisted.
_DIAGNOSTIC_TOP_LEVEL_NUMBERS = frozenset(
    {
        "frame_age_seconds",
        "header_remaining",
        "wait_elapsed_seconds",
        "retry_in_seconds",
        "recovery_attempt",
        "max_recovery_attempts",
        "ack_at",
        "updated_at",
        "controller_elapsed_seconds",
        "capture_seconds", "ocr_seconds", "total_seconds",
        "scan_page", "scan_retry", "scan_max_retries", "scan_frame_max_y_delta",
        "scan_frame_count_before", "scan_frame_count_after",
        "scan_header_difference",
        "coverage_pages_seen", "coverage_unresolved_count", "catalog_page_count",
        "catalog_view_rank", "catalog_label_y", "header_signature_age",
        "queue_entries_dropped",
        "scan_stop_page", "scan_low_stock_value", "scan_restore_gestures",
        "controller_reconnect_attempt",
    }
)
_DIAGNOSTIC_TOP_LEVEL_BOOLEANS = frozenset({
    "planting", "header_conflict", "source_count_confirmed",
    "observation_only", "needs_manual_check", "action_fresh", "observation_fresh",
    "navigation_disabled", "unexpected_selection_change", "scan_frame_names_changed",
    "coverage_top_confirmed", "coverage_bottom_confirmed", "coverage_complete",
    "catalog_current", "catalog_stale", "catalog_view_confirmed",
    "scan_header_visible_identity",
})
_DIAGNOSTIC_TOP_LEVEL_CODES = frozenset(
    {"source", "target", "action", "action_stage", "controller_stage", "controller_error", "controller_transport",
     "controller_cleanup_error", "controller_last_error", "controller_wait_reason", "selection_before", "selection_after", "scan_phase",
     "scan_id", "catalog_scan_id", "catalog_view", "coverage_state", "header_state",
     "scan_stop_reason", "scan_stop_phase", "scan_low_stock_source", "scan_restore_result"}
)
_DIAGNOSTIC_ITEM_CODES = frozenset({"code", "flower"})
_DIAGNOSTIC_ITEM_NUMBERS = frozenset(
    {
        "count",
        "remaining",
        "available",
        "required",
        "threshold",
        "age_seconds",
        "frame_age_seconds",
        "header_remaining",
        "wait_elapsed_seconds",
        "retry_in_seconds",
        "recovery_attempt",
        "max_recovery_attempts",
        "ack_at",
        "attempt",
        "elapsed_seconds",
        "retry_after_seconds",
        "source_age_seconds",
        "target_remaining",
        "switch_count",
        "observed_at",
        "last_switch_at",
        "at",
        "value",
        "confidence",
        "updated_at",
        "page_index",
        "view_rank",
        "label_y",
        "pages_seen",
        "unresolved_count",
    }
)
_DIAGNOSTIC_ITEM_BOOLEANS = frozenset({
    "planting", "verified", "fresh", "current", "identity_verified", "count_verified",
    "top_confirmed", "bottom_confirmed",
})
_DIAGNOSTIC_LIST_FIELDS = frozenset({"issues", "skipped"})
_SAFE_FLOWERS = frozenset(FLOWER_ORDER)
_SAFE_DIAGNOSTIC_ISSUE_CODES = frozenset(
    {
        "frame_stale",
        "screen_size_mismatch",
        "menu_unverified",
        "selected_flower_unknown",
        "card_missing",
        "count_unreadable",
        "source_count_unreadable",
        "low_stock_read_retry",
        "confidence_low",
        "label_outside_safe_area",
        "source_header_mismatch",
        "source_count_unconfirmed",
        # Keep these two generic test/forward-compatibility codes bounded and
        # explicit; arbitrary worker text is still rejected.
        "screen_stale",
        "capture_failed",
        "device_locked_or_unknown",
        "active_app_mismatch",
    }
)
_SAFE_DIAGNOSTIC_ACTIONS = frozenset(
    {"open_menu", "expand_sheet", "reveal_four_colors", "switch", "catalog_scroll"}
)
_SAFE_DIAGNOSTIC_ACTION_STAGES = frozenset(
    {"requested", "gate_rejected", "uncertain", "acknowledged", "verifying", "unconfirmed", "verified", "failed"}
)
_CONTROLLER_ENUMS = {
    "scan_phase": frozenset({"page_stable", "page_settling"}),
    "controller_wait_reason": frozenset({"waiting_for_game_foreground", "waiting_for_device_unlock"}),
    "controller_cleanup_error": frozenset({"cleanup_unverified"}),
    "controller_stage": frozenset({"native_tunnel", "identity", "controller_probe", "runner_config", "runner_start", "runner_wait", "wda_ready",
                                   "foreground", "session", "screen", "ready", "cleanup"}),
    "controller_error": frozenset({"timeout", "device_not_found", "runner_missing", "runner_exited",
                                   "connection_refused", "connection_lost", "permission_denied", "invalid_response", "empty_response", "relay_unavailable",
                                   "testmanagerd_unavailable", "runner_signature_invalid", "unknown"}),
    "controller_transport": frozenset({"native_rsd", "wifi_worker_rsd"}),
}
_CONTROLLER_ENUMS["controller_last_error"] = _CONTROLLER_ENUMS["controller_error"]
# First cause of a stopped catalog scan (CatalogRuntime._note_scan_stop).
_CONTROLLER_ENUMS["scan_stop_reason"] = frozenset({
    "catalog_header_mismatch", "catalog_invalid", "catalog_restore_unverified", "duplicate_frame",
    "freshness_failed", "header_conflict", "header_fingerprint_invalid", "header_mismatch",
    "page_changed_during_capture", "page_geometry_invalid", "planting_state_changed",
    "planting_unknown", "screen_size_mismatch", "screen_unverified", "scroll_not_moving",
    "scroll_unsafe", "scroll_unacknowledged", "scroll_delivery_unverified", "selected_ambiguous",
    "selected_mismatch", "selected_unknown", "transient", "unexpected_selection_change",
    "scan_limit", "scan_low_stock", "scan_refused", "scan_failed",
})
_CONTROLLER_ENUMS["scan_stop_phase"] = frozenset({"seeking_top", "traversing", "restoring"})
_CONTROLLER_ENUMS["scan_low_stock_source"] = frozenset({"header", "header_full", "header_roi", "selected_card"})
_CONTROLLER_ENUMS["scan_restore_result"] = frozenset({"restored", "failed", "skipped_safety"})

# A code is safe to expose as a diagnostic label only when it is a short
# lower-case token.  This intentionally rejects arbitrary human text and
# common path/URL/token forms while preserving worker reason codes.
_SAFE_DIAGNOSTIC_CODE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,63}$")

# Worker reasons are an API enum, not free-form exception text.  Keep the
# existing lifecycle/controller/catalog vocabulary alongside the loop reasons
# so older workers remain observable while unknown tokens fail closed.
_SAFE_REASON_CODES = frozenset({
    "off", "starting", "watching", "waiting", "switching", "verifying", "stopping",
    "needs_attention", "stopped", "stopping_actions_only", "stopped_actions_only",
    "stopped_action_unverified", "watching_menu", "planting", "checking_controller",
    "waiting_for_game_foreground", "waiting_for_device_unlock", "controller_unavailable",
    "controller_check_failed", "controller_cleanup_error", "cleanup_unverified",
    "device_locked_or_unknown", "active_app_mismatch", "existing_session_do_not_replace",
    "uncalibrated_screen", "identity_mismatch", "catalog_scanning", "catalog_scan_busy",
    "catalog_scan", "catalog_scan_stopped", "catalog_restoring",
    "preselecting_queue_flower", "queue_flower_preselected", "preselect_unavailable",
    "controller_reconnecting", "controller_lost", "restoring_source", "seeking_top", "page_observed",
    "catalog_page_settling", "catalog_page_retry", "catalog_target_not_found", "catalog_target_unverified",
    "catalog_target_verified", "catalog_restore_unverified", "catalog_header_mismatch",
    "catalog_selection_unverified", "catalog_stock_unverified", "catalog_invalid",
    "catalog_stale", "catalog_unverified", "scan_requested", "scan_start_failed",
    "scan_interrupted", "scan_failed", "scan_complete", "scan_low_stock", "scan_limit",
    "coverage_incomplete", "coverage_unresolved", "header_mismatch", "header_conflict",
    "selected_mismatch", "selected_ambiguous", "selected_unknown", "unexpected_selection_change",
    "scroll_unacknowledged", "scroll_not_moving", "scroll_delivery_unverified", "screen_unverified", "screen_or_target_unverified",
    "inventory_or_screen_unverified", "screen_stale", "menu_unverified", "selected_flower_unknown",
    "count_unreadable", "source_count_unreadable", "source_count_unconfirmed", "source_header_mismatch",
    "capture_or_connection_failed", "capture_failed", "capture_waiting", "post_tap_capture_unavailable",
    "post_tap_waiting_for_screen", "waiting_for_manual_planting", "planting_unverified",
    "navigation_disabled_read_only", "no_allowed_stock", "low_stock_read_retry", "action_freshness_unverified",
    "switch_requested", "switch_delivery_unverified", "verifying_switch", "switch_verified",
    "switch_unconfirmed", "switch_in_progress", "queue_updated", "queue_applied",
    "queue_delivery_unverified", "queue_revision_changed", "queue_exhausted", "no_usable_entries",
    "target_unavailable", "selected_flower_offscreen", "manual_selection_adopted", "locating_next_flower",
    "target_outside_calibrated_label", "stale_or_unverified_action", "catalog_geometry_unverified",
    "target_stock_unverified", "target_stock_insufficient", "source_low", "worker_exited", "worker_stalled",
    "worker_watchdog_failed", "worker_command_failed", "worker_not_ready", "worker_missing",
    "worker_output_invalid", "worker_output_oversize", "worker_output_read_failed",
    "worker_stderr_read_failed", "worker_start_failed", "worker_start_timeout", "diagnostics_changed",
    "diagnostics_summary", "queue_entries_dropped", "preferences_save_failed", "invalid_worker_state",
    "invalid_worker_status", "petal_cleanup_error", "stop_timeout", "stop_unverified", "stale", "ok",
    "unknown", "unavailable", "availability_check_failed", "ocr_helper_missing", "service_shutting_down",
    "watcher_already_running", "lifecycle_busy", "device_automation_busy", "petal_unavailable",
    "python_dependencies_missing", "macos_required", "ocr_language_missing", "ocr_unavailable", "catalog_view_unverified", "catalog_source_unverified",
    "catalog_header_unverified", "catalog_target_empty", "petals_exhausted_manual_start",
    "running_menu_unverified", "planting_state_changed", "planting_unknown", "freshness_failed",
    "page_changed_during_capture", "page_geometry_invalid", "header_fingerprint_invalid",
    "header_identity_guard", "header_full_frame_remaining", "invalid_scroll_direction", "duplicate_frame",
    "scan_too_close_to_switch",
    "confirmation_required", "device_not_allowed", "worker_start_failed", "worker_start_timeout",
})

# The worker can spend time deleting a WDA session and closing its native
# tunnel after it receives the stop command.  Give that graceful path enough
# time, then use bounded escalation so shutdown cannot hang forever.
GRACEFUL_STOP_TIMEOUT = 22.0
TERMINATE_TIMEOUT = 2.0
KILL_TIMEOUT = 2.0
TASK_CLEANUP_TIMEOUT = 1.0
# A flushed line is already available on a normal asyncio pipe when the child
# exits; this small grace window covers one event-loop turn without delaying a
# fault stop or application shutdown when the reader is blocked on a broken
# stream.
READER_DRAIN_TIMEOUT = 0.01
SPAWN_TIMEOUT = 5.0
STARTUP_TIMEOUT = 65.0
TELEMETRY_TIMEOUT = 45.0
WATCHDOG_INTERVAL = 1.0

REQUIRED_DEPENDENCIES = ("pymobiledevice3", "pmd_pytcp", "PIL")


class PetalServiceError(RuntimeError):
    """Base class for safe API-facing service errors."""

    status_code = 500
    code = "petal_service_error"

    def __init__(self, message: str | None = None, *, code: str | None = None):
        self.code = code or self.code
        super().__init__(message or self.code)


class PetalInputError(PetalServiceError):
    status_code = 400
    code = "invalid_petal_request"


class PetalUnavailableError(PetalServiceError):
    status_code = 503
    code = "petal_unavailable"


class PetalBusyError(PetalServiceError):
    status_code = 409
    code = "petal_busy"


class PetalStartError(PetalServiceError):
    status_code = 503
    code = "petal_start_failed"


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return converted if math.isfinite(converted) else None


def _safe_protocol_time(value: Any, *, now: float | None = None) -> float | None:
    """Accept only bounded, non-negative protocol times at or before ``now``."""

    converted = _finite_number(value)
    if converted is None or converted < 0:
        return None
    if now is not None and converted > now + MAX_FUTURE_SECONDS:
        return None
    return converted


def _safe_reason(value: Any, default: str) -> str:
    """Keep worker reasons to the closed enum-like token protocol."""

    safe = _safe_diagnostic_code(value)
    if safe is not None and safe in _SAFE_REASON_CODES:
        return safe[:MAX_REASON_LENGTH]
    fallback = _safe_diagnostic_code(default)
    if fallback is not None and fallback in _SAFE_REASON_CODES:
        return fallback[:MAX_REASON_LENGTH]
    return "unknown"


def _safe_nonnegative_int(value: Any, *, maximum: int = MAX_INVENTORY) -> int | None:
    if type(value) is not int or value < 0 or value > maximum:
        return None
    return value


def _safe_diagnostic_number(value: Any) -> int | float | None:
    """Return a finite, bounded JSON number for worker diagnostics."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(converted) or abs(converted) > MAX_DIAGNOSTIC_NUMBER:
        return None
    # Preserve integer counts in the status contract while still accepting
    # ordinary floating-point timing values.
    return int(value) if type(value) is int else converted


def _safe_diagnostic_code(value: Any) -> str | None:
    """Keep only short, lower-case diagnostic enum-like tokens."""

    if not isinstance(value, str) or not _SAFE_DIAGNOSTIC_CODE.fullmatch(value):
        return None
    return value


def _safe_diagnostic_issue_code(value: Any) -> str | None:
    safe = _safe_diagnostic_code(value)
    return safe if safe in _SAFE_DIAGNOSTIC_ISSUE_CODES else None


def _sanitize_diagnostic_item(value: Any) -> dict[str, Any] | None:
    """Sanitize one ``issues``/``skipped`` record without copying raw text."""

    if not isinstance(value, Mapping):
        return None
    result: dict[str, Any] = {}
    for key in _DIAGNOSTIC_ITEM_CODES:
        if key not in value:
            continue
        raw = value.get(key)
        if key == "flower":
            if raw in _SAFE_FLOWERS:
                result[key] = raw
        else:
            safe = _safe_diagnostic_issue_code(raw)
            if safe is not None:
                result[key] = safe
    for key in _DIAGNOSTIC_ITEM_NUMBERS:
        if key not in value:
            continue
        if value.get(key) is None:
            result[key] = None
            continue
        safe = _safe_diagnostic_number(value.get(key))
        if safe is not None:
            result[key] = safe
    for key in _DIAGNOSTIC_ITEM_BOOLEANS:
        if key in value and type(value.get(key)) is bool:
            result[key] = value[key]
    # Records without a safe code cannot be meaningfully correlated and are
    # discarded rather than becoming an anonymous dump of numeric values.
    return result if "code" in result else None


def _safe_progress_flower(value: Any) -> str | None:
    name = flower_name(value)
    return name if name is not None else None


def _sanitize_queue_progress(value: Any, *, now: float | None = None) -> dict[str, Any] | None:
    """Sanitize the bounded queue progress protocol from a worker line."""

    if not isinstance(value, Mapping):
        return None
    # Missing/malformed telemetry is unknown, never an invented active queue.
    required = {"current", "next", "position", "total", "locate", "entries", "finished"}
    if not required.issubset(value):
        return None
    if (type(value["total"]) is not int or not 0 <= value["total"] <= MAX_QUEUE_PROGRESS_ENTRIES
            or type(value["finished"]) is not bool
            or not isinstance(value["entries"], (list, tuple))
            or len(value["entries"]) != value["total"]):
        return None
    for key in ("current", "next"):
        if value[key] is not None and _safe_progress_flower(value[key]) is None:
            return None
    if (value["position"] is not None and
            (type(value["position"]) is not int or not 1 <= value["position"] <= value["total"])):
        return None
    result: dict[str, Any] = {
        "current": None,
        "next": None,
        "position": None,
        "total": 0,
        "locate": None,
        "entries": [],
        "finished": False,
    }
    for key in ("current", "next"):
        if key in value:
            raw = value.get(key)
            result[key] = None if raw is None else _safe_progress_flower(raw)
    total = value.get("total")
    if type(total) is int and 0 <= total <= MAX_QUEUE_PROGRESS_ENTRIES:
        result["total"] = total
    else:
        result["total"] = 0
    position = value.get("position")
    if type(position) is int and 1 <= position <= MAX_QUEUE_PROGRESS_ENTRIES:
        # A position beyond a supplied total is not meaningful.  Keep null so
        # the UI cannot present an invented queue location.
        result["position"] = position if position <= result["total"] else None
    else:
        result["position"] = None

    locate = value.get("locate")
    if isinstance(locate, Mapping):
        target = _safe_progress_flower(locate.get("target"))
        elapsed = _safe_diagnostic_number(locate.get("elapsed"))
        budget = _safe_diagnostic_number(locate.get("budget"))
        if (target is not None and elapsed is not None and budget is not None
                and elapsed >= 0 and budget >= 0):
            result["locate"] = {
                "target": target,
                "elapsed": elapsed,
                "budget": budget,
            }
        else:
            result["locate"] = None
    # Invalid locate payloads stay explicitly null in the canonical shape.

    raw_entries = value.get("entries")
    if isinstance(raw_entries, (list, tuple)):
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in raw_entries[:MAX_QUEUE_PROGRESS_ENTRIES]:
            if not isinstance(raw, Mapping):
                return None
            flower_id = _safe_progress_flower(raw.get("flower_id"))
            state = raw.get("state")
            if flower_id is None or flower_id in seen or state not in QUEUE_PROGRESS_STATES:
                return None
            item: dict[str, Any] = {"flower_id": flower_id, "state": state}
            if "last_count" in raw:
                count = raw.get("last_count")
                item["last_count"] = (
                    _safe_nonnegative_int(count) if count is not None else None
                )
            else:
                item["last_count"] = None
            if "observed_at" in raw:
                observed = _safe_diagnostic_number(raw.get("observed_at"))
                if observed is not None and observed < 0:
                    observed = None
                if (observed is not None and now is not None
                        and observed > float(now) + MAX_FUTURE_SECONDS):
                    observed = None
                item["observed_at"] = observed
            else:
                item["observed_at"] = None
            seen.add(flower_id)
            entries.append(item)
        result["entries"] = entries
    finished = value.get("finished")
    result["finished"] = finished if type(finished) is bool else False
    return result


def _sanitize_diagnostics(value: Any, *, now: float | None = None) -> dict[str, Any] | None:
    """Return the closed, JSON-safe diagnostics subset from a worker line."""

    if not isinstance(value, Mapping):
        return None
    result: dict[str, Any] = {}
    if "queue_progress" in value:
        progress = _sanitize_queue_progress(value.get("queue_progress"), now=now)
        if progress is not None:
            result["queue_progress"] = progress
    for key in _DIAGNOSTIC_LIST_FIELDS:
        if key not in value:
            continue
        raw_items = value.get(key)
        if not isinstance(raw_items, (list, tuple)):
            result[key] = []
            continue
        items: list[dict[str, Any]] = []
        for item in raw_items[:MAX_DIAGNOSTIC_ITEMS]:
            safe_item = _sanitize_diagnostic_item(item)
            if safe_item is not None:
                items.append(safe_item)
        result[key] = items

    for key in _DIAGNOSTIC_TOP_LEVEL_NUMBERS:
        if key not in value:
            continue
        if value.get(key) is None:
            result[key] = None
            continue
        safe = _safe_diagnostic_number(value.get(key))
        if key == "controller_elapsed_seconds" and safe is not None and safe < 0:
            continue
        if safe is not None:
            result[key] = safe
    for key in _DIAGNOSTIC_TOP_LEVEL_BOOLEANS:
        if key in value and type(value.get(key)) is bool:
            result[key] = value[key]
    for key in _DIAGNOSTIC_TOP_LEVEL_CODES:
        if key not in value:
            continue
        raw = value.get(key)
        if key in {"source", "target", "selection_before", "selection_after"} and flower_name(raw):
            safe = raw
        elif key == "action":
            safe = raw if raw in _SAFE_DIAGNOSTIC_ACTIONS else None
        elif key == "action_stage":
            safe = raw if raw in _SAFE_DIAGNOSTIC_ACTION_STAGES else None
        elif key in _CONTROLLER_ENUMS:
            safe = raw if isinstance(raw, str) and raw in _CONTROLLER_ENUMS[key] else None
        else:
            safe = _safe_diagnostic_code(raw)
        if safe is not None:
            result[key] = safe
    return result


def _diagnostic_event_signature(value: Mapping[str, Any] | None) -> str | None:
    """Return the non-volatile part used for event throttling.

    Frame age, elapsed waits, retry countdowns, and other numeric readings can
    change on every worker frame.  They remain in status/log summaries, but do
    not make a new event by themselves.  Codes, flowers, policy booleans,
    enum stages, and recovery transitions do.
    """

    if value is None:
        return None

    def stable_item(item: Any) -> dict[str, Any]:
        if not isinstance(item, Mapping):
            return {}
        return {
            key: item[key]
            for key in (*_DIAGNOSTIC_ITEM_CODES, *_DIAGNOSTIC_ITEM_BOOLEANS)
            if key in item
        }

    stable: dict[str, Any] = {}
    if "queue_progress" in value and isinstance(value["queue_progress"], Mapping):
        progress = value["queue_progress"]
        stable["queue_progress"] = {
            key: progress[key]
            for key in ("current", "next", "position", "total", "finished", "locate")
            if key in progress
        }
        stable["queue_progress"]["entries"] = [
            {
                key: item[key]
                for key in ("flower_id", "state")
                if key in item
            }
            for item in progress.get("entries", [])
            if isinstance(item, Mapping)
        ]
    for key in _DIAGNOSTIC_LIST_FIELDS:
        if key in value:
            stable[key] = [stable_item(item) for item in value[key]]
    for key in (*_DIAGNOSTIC_TOP_LEVEL_BOOLEANS, *_DIAGNOSTIC_TOP_LEVEL_CODES):
        if key in value:
            stable[key] = value[key]
    for key in ("recovery_attempt", "max_recovery_attempts", "scan_page", "scan_retry"):
        if key in value:
            stable[key] = value[key]
    return json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _source_root() -> Path:
    # backend/core/petal_service.py -> source root
    return Path(__file__).resolve().parents[2]


def _frozen_resource_candidates(name: str) -> tuple[Path, ...]:
    """Return only app-owned resource locations for a frozen backend.

    No environment variable or request-provided path is consulted.  The
    first two layouts cover a PyInstaller executable beside its resources and
    an Electron macOS app where the backend lives below Contents/Resources.
    """

    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if isinstance(meipass, str) and meipass:
        candidates.append(Path(meipass) / name)
    try:
        executable_dir = Path(sys.executable).resolve().parent
    except (OSError, RuntimeError):
        executable_dir = None
    if executable_dir is not None:
        candidates.extend(
            (
                executable_dir / name,
                executable_dir.parent / "Resources" / name,
                executable_dir.parent.parent / "Resources" / name,
            )
        )
    return tuple(candidates)


def _windows_ocr():
    """The worker's in-process Windows OCR module (scripts/petal_ocr_windows.py)."""

    if not getattr(sys, "frozen", False):
        scripts = str(_source_root() / "scripts")
        if scripts not in sys.path:
            sys.path.append(scripts)
    import petal_ocr_windows

    return petal_ocr_windows


def resolve_ocr_path() -> Path | None:
    """Resolve the app-owned petal OCR helper without accepting user paths.

    Windows has no helper binary: the worker reads in-process with
    Windows.Media.Ocr, selected by the fixed ``BUILTIN_OCR`` marker.
    """

    if sys.platform == "win32":
        try:
            ocr = _windows_ocr()
        except ImportError:
            return None
        return Path(ocr.BUILTIN_OCR) if ocr.availability()[0] else None
    name = "locwarp-petal-ocr"
    if getattr(sys, "frozen", False):
        candidates = _frozen_resource_candidates(name)
    else:
        root = _source_root()
        # The source build output is the supported development location.  The
        # two in-tree alternatives make the resolver useful for local Swift
        # builds without exposing an arbitrary path setting to the client.
        candidates = (
            root / "dist-macos" / name,
            root / "macos" / "build" / name,
            root / "macos" / "petal-ocr" / ".build" / "release" / name,
        )
    for candidate in candidates:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
        except OSError:
            continue
    return None


def resolve_worker_script() -> Path | None:
    """Resolve the source worker entrypoint inside this checkout."""

    if getattr(sys, "frozen", False):
        return None
    candidate = _source_root() / "scripts" / "petal_watch_worker.py"
    try:
        return candidate if candidate.is_file() else None
    except OSError:
        return None


def _dependency_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def check_availability() -> tuple[bool, str | None]:
    """Report whether this host can start the fixed watcher runtime.

    This is intentionally a capability check only.  It does not enumerate
    USB devices, open a tunnel, contact WDA, or start a process.
    """

    system = platform.system()
    if system == "Windows":
        try:
            ocr_ready, ocr_reason = _windows_ocr().availability()
        except ImportError:
            ocr_ready, ocr_reason = False, "ocr_helper_missing"
        if not ocr_ready:
            return False, ocr_reason or "ocr_helper_missing"
    elif system != "Darwin":
        return False, "macos_required"
    elif resolve_ocr_path() is None:
        return False, "ocr_helper_missing"
    if resolve_worker_script() is None and not getattr(sys, "frozen", False):
        return False, "worker_missing"
    missing = [name for name in REQUIRED_DEPENDENCIES if not _dependency_available(name)]
    if missing:
        return False, "python_dependencies_missing"
    return True, None


def _json_line(payload: Mapping[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _petal_log_path(log_dir: str | os.PathLike[str] | None = None) -> Path:
    configured = log_dir
    if configured is None:
        configured = os.environ.get("LOCWARP_LOG_DIR")
    if configured is None or not str(configured).strip():
        configured = Path.home() / ".locwarp" / "logs"
    return Path(configured).expanduser() / "petals.log"


def close_petal_file_logging() -> None:
    """Detach and close the petal-only log handler.

    Windows cannot delete or move a file another handle still holds open,
    so callers that remove the log directory (tests, a relocated data dir)
    must release ``petals.log`` first.  The handler is re-attached lazily on
    the next persisted telemetry event.
    """
    for handler in list(logger.handlers):
        if getattr(handler, "_locwarp_petal_file_handler", False):
            logger.removeHandler(handler)
            with contextlib.suppress(Exception):
                handler.close()


def _configure_petal_file_logging(path: Path) -> RotatingFileHandler | None:
    """Attach one bounded JSON-lines handler for the requested petal log.

    The application already has a general backend handler.  A separate
    ``petals.log`` keeps this high-signal protocol history easy to collect and
    limits it to 1 MiB plus three backups.  Handler setup is best-effort so a
    read-only home directory cannot prevent the watcher API from starting.
    """

    try:
        target = path.expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
    except (OSError, RuntimeError):
        logger.debug("petal telemetry log directory unavailable", exc_info=True)
        return None

    # Tests and embedded callers may create more than one service in a
    # process.  Reuse the same handler for the same path and close a previous
    # petal-only handler when the configured directory changes, preventing a
    # test run from ever continuing to write to an older real log.
    for handler in list(logger.handlers):
        if not getattr(handler, "_locwarp_petal_file_handler", False):
            continue
        existing = getattr(handler, "baseFilename", None)
        if existing and Path(existing).resolve() == target and not getattr(
            getattr(handler, "stream", None), "closed", False
        ):
            return handler
        logger.removeHandler(handler)
        with contextlib.suppress(Exception):
            handler.close()

    try:
        handler = RotatingFileHandler(
            target,
            maxBytes=1024 * 1024,
            backupCount=3,
            encoding="utf-8",
            delay=True,
        )
    except (OSError, ValueError):
        logger.debug("petal telemetry log handler unavailable", exc_info=True)
        return None
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.setLevel(logging.INFO)
    setattr(handler, "_locwarp_petal_file_handler", True)
    logger.addHandler(handler)
    # ``logger`` is also used for warnings in the existing lifecycle tests;
    # setting its level explicitly ensures telemetry is not lost before the
    # main application's logging configuration has run.
    if logger.level == logging.NOTSET or logger.level > logging.INFO:
        logger.setLevel(logging.INFO)
    return handler


async def _default_spawn(command: list[str], **kwargs: Any) -> Any:
    return await asyncio.create_subprocess_exec(*command, **kwargs)


class PetalService:
    """Own exactly one petal watcher child process for the application.

    ``spawn`` and the resolver/checker hooks are intentionally injectable for
    hardware-free tests.  Production callers should use the defaults and
    inject the service into ``AppState`` once during application startup.
    """

    def __init__(
        self,
        *,
        spawn: Callable[..., Awaitable[Any]] | None = None,
        availability_checker: Callable[[], tuple[bool, str | None]] | None = None,
        ocr_resolver: Callable[[], Path | None] | None = None,
        worker_resolver: Callable[[], Path | None] | None = None,
        clock: Callable[[], float] | None = None,
        monotonic: Callable[[], float] | None = None,
        graceful_stop_timeout: float = GRACEFUL_STOP_TIMEOUT,
        terminate_timeout: float = TERMINATE_TIMEOUT,
        kill_timeout: float = KILL_TIMEOUT,
        spawn_timeout: float = SPAWN_TIMEOUT,
        startup_timeout: float = STARTUP_TIMEOUT,
        telemetry_timeout: float = TELEMETRY_TIMEOUT,
        watchdog_interval: float = WATCHDOG_INTERVAL,
        log_dir: str | os.PathLike[str] | None = None,
        log_path: str | os.PathLike[str] | None = None,
        preferences_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self._spawn_factory = spawn or _default_spawn
        self._availability_checker = availability_checker
        self._ocr_resolver = ocr_resolver or resolve_ocr_path
        self._worker_resolver = worker_resolver or resolve_worker_script
        self._clock = clock or time.time
        self._monotonic = monotonic or time.monotonic
        self._graceful_stop_timeout = max(0.01, float(graceful_stop_timeout))
        self._terminate_timeout = max(0.01, float(terminate_timeout))
        self._kill_timeout = max(0.01, float(kill_timeout))
        self._spawn_timeout = max(0.01, float(spawn_timeout))
        self._startup_timeout = max(0.01, float(startup_timeout))
        self._telemetry_timeout = max(0.01, float(telemetry_timeout))
        self._watchdog_interval = max(0.01, float(watchdog_interval))
        configured_log = (
            Path(log_path).expanduser()
            if log_path is not None
            else _petal_log_path(log_dir)
        )
        self._petal_log_path = configured_log
        # Tests injecting log paths get private preferences alongside their log.
        self._preferences_path = Path(preferences_path) if preferences_path else (
            configured_log.parent / "petal-preferences.json" if log_path is not None or log_dir is not None
            else Path.home() / ".locwarp" / "petal-preferences.json")
        self._catalog = empty_catalog()
        self._queue = default_queue()
        self._catalog_dirty = False
        self._last_catalog_save_mono: float | None = None
        self._queue_entries_dropped = 0
        self._command_lock = asyncio.Lock()
        try:
            if self._preferences_path.is_file() and self._preferences_path.stat().st_size <= MAX_PREFERENCES_BYTES:
                saved = json.loads(self._preferences_path.read_text())
                if not isinstance(saved, Mapping):
                    raise ValueError("invalid_preferences")
                # Catalog and queue are independent durable records.  A
                # malformed/old catalog must not silently wipe a valid queue,
                # and vice versa; each is recovered at its own safety boundary.
                try:
                    self._catalog = sanitize_catalog(saved.get("catalog", {}), now=self._clock())
                except (ValueError, TypeError, KeyError):
                    self._catalog = empty_catalog()
                if self._catalog["state"] == "scanning":
                    self._catalog = mark_catalog_partial(
                        self._catalog, "scan_interrupted", evidence_at=self._clock(),
                        now=self._clock(),
                    )
                    self._catalog_dirty = True
                try:
                    self._queue, self._queue_entries_dropped = load_queue(
                        saved.get("queue", {}), self._catalog
                    )
                except (ValueError, TypeError, KeyError):
                    # Keep ordinary defaults as the only safe fallback.  This
                    # branch is intentionally separate so catalog evidence is
                    # still visible after a queue parse failure.
                    self._queue = default_queue()
        except (OSError, ValueError, TypeError, KeyError):
            # Preserve whichever independently parsed record is still safe.
            # A truncated preferences file cannot provide either record, so
            # the initialized defaults remain in place.
            pass
        # Do not create ~/.locwarp/logs merely by importing the API module;
        # attach the handler lazily on the first persisted telemetry event.
        # This also keeps hardware-free status/API imports entirely local.
        self._petal_log_handler: RotatingFileHandler | None = None

        self._lifecycle_lock = asyncio.Lock()
        self._process: Any | None = None
        self._session_id: str | None = None
        self._reader_task: asyncio.Task[Any] | None = None
        self._stderr_task: asyncio.Task[Any] | None = None
        self._wait_task: asyncio.Task[Any] | None = None
        self._watchdog_task: asyncio.Task[Any] | None = None
        self._generation = 0
        self._stopping = False
        self._stop_escalated = False
        self._preserve_stop_failure = False
        self._shutdown_requested = False
        self._final_received = False
        self._stop_final_state: str | None = None
        self._stop_final_reason: str | None = None
        self._started_mono: float | None = None
        self._last_status_mono: float | None = None
        self._diagnostics: dict[str, Any] | None = None
        self._diagnostics_signature: str | None = None
        self._last_diagnostics_event_mono: float | None = None

        if self._queue_entries_dropped:
            self._diagnostics = {"queue_entries_dropped": self._queue_entries_dropped}
            self._diagnostics_signature = _diagnostic_event_signature(self._diagnostics)

        self._available = False
        self._unavailable_reason: str | None = None
        self._state = "off"
        self._enabled = False
        self._reason = "off"
        self._current_flower: str | None = None
        self._remaining: int | None = None
        self._inventory: dict[str, int | None] = {flower: None for flower in FLOWER_ORDER}
        self._observed_at: float | None = None
        self._last_switch_at: float | None = None
        self._switch_count = 0
        self._events: list[dict[str, Any]] = []
        # Measured petals per minute (and per route speed); the route speed
        # comes from the GPS engine through ``speed_reader`` (api/petals.py).
        self._planting_rate = PlantingRate(on_segment=self._log_planting_segment)
        self.speed_reader: Callable[[], float | None] | None = None

        if self._catalog_dirty or self._queue_entries_dropped:
            try:
                self._save_preferences()
            except OSError:
                # A read-only/corrupt preferences directory must not prevent
                # the service from exposing the safely-marked partial scan.
                logger.warning("petal interrupted catalog could not be persisted")

        # Compute initial capability once without touching a device.  Status
        # refreshes it as well, so a helper installed after app launch can be
        # observed without restarting the process.
        self._refresh_availability()

    # ----- capability and command construction -------------------------

    def _refresh_availability(self) -> tuple[bool, str | None]:
        try:
            if self._availability_checker is not None:
                result = self._availability_checker()
                available = bool(result[0])
                reason = result[1] if len(result) > 1 else None
            else:
                available, reason = check_availability()
        except Exception:
            # Availability is a user-facing capability flag; do not surface
            # a module path or traceback through the API.
            logger.debug("petal availability check failed", exc_info=True)
            available, reason = False, "availability_check_failed"
        self._available = bool(available)
        self._unavailable_reason = None if self._available else _safe_reason(reason, "unavailable")
        return self._available, self._unavailable_reason

    def _build_command(self, ocr_path: Path) -> tuple[list[str], Path | None]:
        ocr = str(ocr_path)
        if getattr(sys, "frozen", False):
            # main.py dispatches this flag before importing FastAPI.
            command, cwd = [sys.executable, "--petal-watch-worker", "--ocr", ocr, "--udid", DEVICE_UDID], None
        else:
            worker = self._worker_resolver()
            if worker is None:
                raise PetalUnavailableError(code="worker_missing")
            root = _source_root()
            command, cwd = [sys.executable, str(worker), "--ocr", ocr, "--udid", DEVICE_UDID], root

        # Reuse the existing iPhone Wi-Fi worker's private relay when one is
        # alive. This avoids racing a second native tunnel against the GPS
        # tunnel. With no live relay, retain the native remoted/USB path.
        try:
            from api.device import get_wifi_controller_relay

            relay = get_wifi_controller_relay(DEVICE_UDID)
        except Exception:
            relay = None
        self._child_relay_token = None
        if isinstance(relay, Mapping):
            relay_socket = relay.get("relay_socket")
            rsd_address = relay.get("rsd_address")
            rsd_port = relay.get("rsd_port")
            if (isinstance(relay_socket, str) and relay_socket
                    and isinstance(rsd_address, str) and rsd_address
                    and type(rsd_port) is int and 1 <= rsd_port <= 65535):
                command += [
                    "--relay-socket", relay_socket,
                    "--rsd-address", rsd_address,
                    "--rsd-port", str(rsd_port),
                ]
                # Windows loopback relay: the token goes to the child's
                # environment, never onto its command line.
                relay_token = relay.get("relay_token")
                if isinstance(relay_token, str) and relay_token:
                    self._child_relay_token = relay_token
        return command, cwd

    def _catalog_command_json(self) -> str:
        """Return a bounded, already-sanitized catalog seed for the worker."""

        try:
            seed_catalog = sanitize_catalog(self._catalog, now=self._clock())
            encoded = json.dumps(seed_catalog, ensure_ascii=False, separators=(",", ":")).encode()
        except (TypeError, ValueError, OverflowError):
            return json.dumps(empty_catalog(), ensure_ascii=False, separators=(",", ":"))
        if len(encoded) <= MAX_OUTPUT_LINE:
            return encoded.decode("utf-8")
        # The worker only needs durable identity/index hints to resume a read-
        # only scan.  Drop optional topology verbosity in the command-line
        # seed, never live entries/counts, and keep the transport bounded.
        compact = deepcopy(seed_catalog)
        compact["coverage"] = dict(
            scan_id=compact.get("scan_id"),
            top_confirmed=bool(compact.get("coverage", {}).get("top_confirmed")),
            bottom_confirmed=bool(compact.get("coverage", {}).get("bottom_confirmed")),
            unresolved_slots=[], pages_seen=compact.get("coverage", {}).get("pages_seen", 0),
            evidence_at=compact.get("updated_at"), complete=False,
        )
        compact["entries"] = [
            {
                key: item[key]
                for key in ("id", "name", "ordinary", "count", "confidence",
                            "identity_confidence", "identity_verified", "count_verified",
                            "current", "verified", "observed_at", "count_stale", "location")
                if key in item
            }
            for item in compact.get("entries", [])
            if isinstance(item, Mapping)
        ]
        try:
            encoded = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode()
        except (TypeError, ValueError, OverflowError):
            return json.dumps(empty_catalog(), ensure_ascii=False, separators=(",", ":"))
        # A pathological worker seed must not make process creation fail via an
        # unbounded argument.  Preserve metadata and a bounded entry prefix;
        # never return a byte-truncated (invalid JSON) argument.
        while len(encoded) > MAX_OUTPUT_LINE and compact.get("entries"):
            compact["entries"] = compact["entries"][: max(1, len(compact["entries"]) // 2)]
            encoded = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode()
        if len(encoded) > MAX_OUTPUT_LINE:
            encoded = json.dumps(empty_catalog(), ensure_ascii=False, separators=(",", ":")).encode()
        return encoded.decode("utf-8")

    async def _spawn_child(self, command: list[str], cwd: Path | None) -> Any:
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            # A full bounded catalog can exceed asyncio's default 64 KiB.
            "limit": MAX_OUTPUT_LINE + 1,
            # The worker may own a native helper; a private session allows a
            # forced shutdown to target only this child tree.
            "start_new_session": os.name != "nt",
        }
        if cwd is not None:
            kwargs["cwd"] = str(cwd)
        relay_token = getattr(self, "_child_relay_token", None)
        if relay_token:
            from core.loopback_relay import TOKEN_ENV

            kwargs["env"] = {**os.environ, TOKEN_ENV: relay_token}
        return await self._spawn_factory(command, **kwargs)

    # ----- public status -------------------------------------------------

    def _status_snapshot(self) -> dict[str, Any]:
        now = _finite_number(self._clock())
        catalog = sanitize_catalog(self._catalog, now=now)
        catalog["age_seconds"] = catalog_age_seconds(catalog, now=now)
        return {
            "available": self._available,
            "unavailable_reason": self._unavailable_reason,
            "device_udid": DEVICE_UDID,
            "device_name": DEVICE_NAME,
            "state": self._state,
            "enabled": self._enabled,
            "worker_running": self._process is not None,
            "restart_ready": self._process is None and not self._stopping and not self._lifecycle_lock.locked(),
            "catalog": catalog,
            "queue": deepcopy(self._queue),
            "reason": self._reason,
            "current_flower": self._current_flower,
            "remaining": self._remaining,
            "inventory": dict(self._inventory),
            "observed_at": self._observed_at,
            "last_switch_at": self._last_switch_at,
            "switch_count": self._switch_count,
            "diagnostics": deepcopy(self._diagnostics),
            "events": deepcopy(self._events),
            "threshold": THRESHOLD,
            "order": list(FLOWER_ORDER),
            "session_id": self._session_id,
            "queue_entries_dropped": self._queue_entries_dropped,
            "planting_rate": self._planting_rate.snapshot(),
        }

    async def status(self) -> dict[str, Any]:
        self._refresh_availability()
        return self._status_snapshot()

    async def get_status(self) -> dict[str, Any]:
        return await self.status()

    def snapshot(self) -> dict[str, Any]:
        """Synchronous snapshot for diagnostics/tests; no I/O is performed."""

        return self._status_snapshot()

    # ----- lifecycle -----------------------------------------------------

    @staticmethod
    def _validate_start_request(udid: Any, confirmed: Any) -> None:
        if udid != DEVICE_UDID:
            raise PetalInputError("only the approved iPhone device is supported", code="device_not_allowed")
        if confirmed is not True:
            raise PetalInputError("explicit confirmation is required", code="confirmation_required")

    def _event_counts(self) -> dict[str, Any]:
        return {
            "switch_count": self._switch_count,
            "remaining": self._remaining,
            "inventory": dict(self._inventory),
        }

    def _log_event(self, *, timestamp: float, reason: str, planting_rate: dict[str, Any] | None = None) -> None:
        """Persist one already-sanitized event as a bounded JSON line."""

        if self._petal_log_handler not in logger.handlers:
            self._petal_log_handler = _configure_petal_file_logging(self._petal_log_path)

        record: dict[str, Any] = {
            "at": timestamp,
            "session_id": self._session_id,
            "state": self._state,
            "reason": _safe_diagnostic_code(reason) or "unknown",
            "counts": self._event_counts(),
        }
        if self._diagnostics is not None:
            record["diagnostics"] = deepcopy(self._diagnostics)
        if planting_rate is not None:
            record["planting_rate"] = planting_rate
        # ``default`` is intentionally absent: every value in this record is
        # produced by the closed telemetry contract above.  Should an
        # implementation regression introduce an unsupported value, omit the
        # line rather than serializing its repr into the diagnostic file.
        try:
            logger.info(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        except (TypeError, ValueError, OverflowError):
            logger.debug("petal telemetry event could not be serialized", exc_info=True)

    def _log_planting_segment(self, segment: dict[str, Any]) -> None:
        """One closed per-speed measurement (numbers only) for later comparison."""

        timestamp = _finite_number(self._clock())
        self._log_event(timestamp=timestamp if timestamp is not None else 0.0,
                        reason="planting_rate_segment", planting_rate=dict(segment))

    def _route_speed(self) -> float | None:
        if self.speed_reader is None:
            return None
        try:
            speed = self.speed_reader()
        except Exception:
            return None
        return _finite_number(speed)

    def _record_event(self, reason: str) -> None:
        timestamp = _finite_number(self._clock())
        if timestamp is None:
            timestamp = 0.0
        safe_reason = _safe_reason(reason, "unknown")
        event: dict[str, Any] = {
            "at": timestamp,
            "reason": safe_reason,
            "state": self._state,
            "session_id": self._session_id,
        }
        if self._diagnostics is not None:
            event["diagnostics"] = deepcopy(self._diagnostics)
        self._events.append(event)
        if len(self._events) > MAX_EVENTS:
            del self._events[: len(self._events) - MAX_EVENTS]
        self._log_event(timestamp=timestamp, reason=safe_reason)

    def _update_diagnostics(self, payload: Any) -> None:
        """Apply a worker diagnostic snapshot and emit only useful events."""

        sanitized = _sanitize_diagnostics(payload, now=_finite_number(self._clock()))
        if sanitized is None:
            return
        previous_signature = self._diagnostics_signature
        current_signature = _diagnostic_event_signature(sanitized)
        first_snapshot = self._diagnostics is None
        meaningful_change = first_snapshot or current_signature != previous_signature
        self._diagnostics = sanitized
        self._diagnostics_signature = current_signature

        try:
            now = float(self._monotonic())
        except (TypeError, ValueError, OverflowError):
            now = 0.0
        if meaningful_change or (
            self._last_diagnostics_event_mono is None
            or now - self._last_diagnostics_event_mono >= DIAGNOSTIC_SUMMARY_INTERVAL
        ):
            reason = "diagnostics_changed" if meaningful_change else "diagnostics_summary"
            self._record_event(reason)
            self._last_diagnostics_event_mono = now

    def _transition(self, state: str, reason: str, *, enabled: bool | None = None) -> None:
        if state not in PETAL_STATES:
            state = "needs_attention"
            reason = "invalid_worker_state"
        safe_reason = _safe_reason(reason, state)
        changed = state != self._state or safe_reason != self._reason
        self._state = state
        self._reason = safe_reason
        if enabled is not None:
            self._enabled = bool(enabled)
        if changed:
            self._record_event(safe_reason)

    def _reset_telemetry(self) -> None:
        self._current_flower = None
        self._remaining = None
        self._inventory = {flower: None for flower in FLOWER_ORDER}
        self._observed_at = None
        self._last_switch_at = None
        self._switch_count = 0
        # Diagnostics belong to a worker session.  They intentionally remain
        # visible after a terminal line/process exit for post-mortem status,
        # then are cleared when the next session is created.
        self._diagnostics = None
        self._diagnostics_signature = None
        self._last_diagnostics_event_mono = None

    def _begin_catalog_scan(self, scan_id: str) -> None:
        """Start a new logical scan without erasing durable identity/index."""

        self._catalog = begin_catalog_scan(self._catalog, scan_id, self._clock())
        self._catalog_dirty = True

    def _mark_catalog_partial(self, reason: str = "scan_interrupted") -> None:
        """Revoke current-count proof after a failed/interrupted scan."""

        self._catalog = mark_catalog_partial(
            self._catalog, reason, evidence_at=self._clock(), now=self._clock()
        )
        self._catalog_dirty = True

    def _merge_catalog(self, incoming: Mapping[str, Any]) -> None:
        """Apply current-scan evidence while retaining stale known entries."""

        self._catalog = merge_catalog(self._catalog, incoming, now=self._clock())
        self._catalog_dirty = True

    def _save_preferences(self):
        # Atomic local-only preferences; no screenshot/tap geometry is stored.
        import tempfile
        path = self._preferences_path
        path.parent.mkdir(parents=True, exist_ok=True)
        name = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".petals-", delete=False) as stream:
                name = stream.name
                json.dump({"catalog": self._catalog, "queue": self._queue}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            self._catalog_dirty = False
            try:
                self._last_catalog_save_mono = float(self._monotonic())
            except (TypeError, ValueError, OverflowError):
                self._last_catalog_save_mono = None
        finally:
            if name and os.path.exists(name):
                os.unlink(name)

    def _flush_catalog(self, *, force: bool = False) -> bool:
        """Persist catalog evidence on a bounded cadence or lifecycle edge."""

        if not self._catalog_dirty:
            return False
        if not force:
            try:
                now = float(self._monotonic())
            except (TypeError, ValueError, OverflowError):
                now = 0.0
            if (self._last_catalog_save_mono is not None
                    and now - self._last_catalog_save_mono < CATALOG_SAVE_SECONDS):
                return False
        try:
            self._save_preferences()
        except OSError:
            self._record_event("preferences_save_failed")
            return False
        return True

    async def _send_command(self, payload):
        async with self._command_lock:
            if payload.get("command") == "queue":
                self._assert_queue_automation_available()
            process = self._process
            if process is None or self._stopping or self._final_received:
                raise PetalBusyError(code="worker_not_ready")
            try:
                process.stdin.write(_json_line(payload))
                await asyncio.wait_for(process.stdin.drain(), 3)
            except Exception:
                raise PetalStartError(code="worker_command_failed") from None

    @staticmethod
    def _assert_queue_automation_available():
        from core.device_automation import automation_registry, AutomationBusyError
        try:
            automation_registry.assert_available(DEVICE_UDID)
        except AutomationBusyError as exc:
            raise PetalBusyError(code="device_automation_busy") from exc

    async def update_queue(self, value):
        self._assert_queue_automation_available()
        async with self._lifecycle_lock:
            self._assert_queue_automation_available()
            if self._stopping:
                raise PetalBusyError(code="lifecycle_busy")
            try:
                updated = validate_queue(value, self._catalog, expected_revision=self._queue["revision"])
            except ValueError as exc:
                if str(exc) == "queue_revision_conflict":
                    raise PetalBusyError(code=str(exc)) from None
                raise PetalInputError(code=str(exc)) from None
            updated["revision"] += 1
            previous = self._queue
            self._queue = updated
            try:
                self._save_preferences()
            except OSError:
                self._queue = previous
                raise PetalStartError(code="preferences_save_failed") from None
            if self._process is not None:
                try:
                    await self._send_command({"command": "queue", "queue": updated})
                except PetalServiceError:
                    # A removed flower must not keep running under the old
                    # queue when delivery of its revocation is uncertain.
                    if self._process is not None:
                        await self._stop_process_locked(self._process,self._session_id,
                            terminal_state="needs_attention",terminal_reason="queue_delivery_unverified",
                            preserve_failure=True)
                    raise
            self._record_event("queue_updated")
        return self._status_snapshot()

    async def scan_catalog(self, udid, confirmed):
        self._validate_start_request(udid, confirmed)
        from core.device_automation import automation_registry, AutomationBusyError
        try:
            automation_registry.assert_available(udid)
        except AutomationBusyError as exc:
            raise PetalBusyError(code="device_automation_busy") from exc
        if self._lifecycle_lock.locked() or self._stopping or self._catalog["state"] == "scanning":
            raise PetalBusyError(code="catalog_scan_busy")
        if self._state in {"switching", "verifying"}:
            raise PetalBusyError(code="switch_in_progress")
        if (self._enabled and (self._diagnostics or {}).get("planting") is not False
                and self._remaining is not None and self._remaining <= 75):
            raise PetalBusyError(code="scan_too_close_to_switch")
        scan_id = uuid.uuid4().hex
        self._begin_catalog_scan(scan_id)
        try:
            if self._process is None:
                await self.start(udid, confirmed, scan_id=scan_id)
            else:
                await self._send_command({"command": "scan", "scan_id": scan_id})
        except Exception:
            self._mark_catalog_partial("scan_start_failed")
            raise
        return self._status_snapshot()

    async def start(self, udid: str, confirmed: bool, *, scan_id=None) -> dict[str, Any]:
        """Start one watcher after strict request and capability validation."""

        self._validate_start_request(udid, confirmed)
        from core.device_automation import automation_registry, AutomationBusyError
        try:
            automation_registry.assert_available(udid)
        except AutomationBusyError as exc:
            raise PetalBusyError(code="device_automation_busy") from exc
        # Do not queue a request behind another lifecycle operation.  A
        # queued start could otherwise run immediately after a stop returns
        # and look like a duplicate launch to the caller that initiated the
        # race.  The existing child remains the sole owner until the caller
        # explicitly retries after the operation has settled.
        if self._lifecycle_lock.locked():
            raise PetalBusyError(code="lifecycle_busy")
        async with self._lifecycle_lock:
            if self._shutdown_requested:
                raise PetalBusyError(code="service_shutting_down")
            if self._process is not None or self._stopping or self._state in {
                "starting", "watching", "waiting", "switching", "verifying", "stopping"
            }:
                raise PetalBusyError(code="watcher_already_running")
            available, unavailable_reason = self._refresh_availability()
            if not available:
                self._enabled = False
                self._transition("off", unavailable_reason or "unavailable", enabled=False)
                raise PetalUnavailableError(code=unavailable_reason or "petal_unavailable")

            try:
                ocr_path = self._ocr_resolver()
            except Exception:
                ocr_path = None
            if ocr_path is None:
                self._available = False
                self._unavailable_reason = "ocr_helper_missing"
                self._transition("off", "ocr_helper_missing", enabled=False)
                raise PetalUnavailableError(code="ocr_helper_missing")

            try:
                command, cwd = self._build_command(Path(ocr_path))
                command += ["--queue-json", json.dumps(self._queue, ensure_ascii=False)]
                command += ["--catalog-json", self._catalog_command_json()]
                if scan_id:
                    command += ["--scan-only", "--scan-id", scan_id]
            except PetalServiceError:
                raise
            except Exception as exc:
                del exc
                self._transition("needs_attention", "worker_command_failed", enabled=False)
                raise PetalStartError(code="worker_command_failed") from None

            self._generation += 1
            session_id = uuid.uuid4().hex
            self._session_id = session_id
            self._final_received = False
            self._stop_final_state = None
            self._stop_final_reason = None
            self._preserve_stop_failure = False
            self._started_mono = self._monotonic()
            self._last_status_mono = None
            self._stopping = False
            self._stop_escalated = False
            self._reset_telemetry()
            self._queue["applied_revision"] = None
            self._events = []
            self._transition("starting", "starting", enabled=True)

            try:
                process = await asyncio.wait_for(
                    self._spawn_child(command, cwd), timeout=self._spawn_timeout
                )
            except Exception as exc:
                self._process = None
                reason = "worker_start_timeout" if isinstance(exc, asyncio.TimeoutError) else "worker_start_failed"
                self._transition("needs_attention", reason, enabled=False)
                raise PetalStartError(code=reason) from None

            self._process = process
            self._reader_task = asyncio.create_task(
                self._read_stdout(session_id, process), name="petal-worker-stdout"
            )
            self._stderr_task = asyncio.create_task(
                self._read_stderr(session_id, process), name="petal-worker-stderr"
            )
            self._wait_task = asyncio.create_task(
                self._wait_process(session_id, process), name="petal-worker-wait"
            )
            self._watchdog_task = asyncio.create_task(
                self._watchdog(session_id, process), name="petal-worker-watchdog"
            )
            return self._status_snapshot()

    async def stop(self) -> dict[str, Any]:
        """Stop the current child once, with bounded escalation.

        The lifecycle lock remains held for the entire stop sequence.  A
        concurrent start therefore cannot create a replacement process while
        the old one is still stopping.
        """

        async with self._lifecycle_lock:
            process = self._process
            session_id = self._session_id
            if process is None:
                self._stopping = False
                self._enabled = False
                self._flush_catalog(force=True)
                if self._state != "needs_attention":
                    self._transition("off", "stopped", enabled=False)
                return self._status_snapshot()
            # A watchdog/protocol-fault stop may have already sent the one
            # graceful command and exhausted escalation.  Never send a
            # second command for the same uncertain child.
            if self._stopping:
                return self._status_snapshot()
            return await self._stop_process_locked(
                process,
                session_id,
                terminal_state="off",
                terminal_reason=None,
                preserve_failure=False,
            )

    async def shutdown(self) -> None:
        """Application-lifecycle hook; callers must await this method."""

        self._shutdown_requested = True
        await self.stop()
        # If an escalated child is still alive, leave its wait task/process
        # reference in place so no later operation can create a sibling.
        await self._cancel_io_tasks(exclude=None)

    async def _stop_process_locked(
        self,
        process: Any,
        session_id: str | None,
        *,
        terminal_state: str,
        terminal_reason: str | None,
        preserve_failure: bool,
    ) -> dict[str, Any]:
        """Stop a matching child while ``_lifecycle_lock`` is held."""

        if process is not self._process or session_id != self._session_id:
            return self._status_snapshot()
        self._stopping = True
        self._enabled = False
        self._preserve_stop_failure = preserve_failure
        self._stop_final_state = terminal_state
        self._stop_final_reason = terminal_reason
        self._transition(
            "stopping",
            terminal_reason if preserve_failure and terminal_reason else "stopping",
            enabled=False,
        )

        # Exactly one graceful command; never retry an uncertain UI tap.
        await self._send_stop_once(process)
        exited = await self._wait_bounded(process, self._graceful_stop_timeout)
        if not exited:
            self._stop_escalated = True
            self._signal_process(process, "terminate")
            exited = await self._wait_bounded(process, self._terminate_timeout)
        if not exited:
            self._signal_process(process, "kill")
            exited = await self._wait_bounded(process, self._kill_timeout)

        if exited:
            # The wait task normally performs this transition.  Calling the
            # same identity-checked finalizer here covers fakes and processes
            # whose wait task has not resumed yet. Give stdout one scheduling
            # turn, plus a bounded drain, to consume a flushed terminal status
            # before cancellation.
            await self._drain_reader_brief()
            await asyncio.sleep(0)
            await self._finalize_process_exit(session_id, process, stopping=True)
            await self._cancel_io_tasks(exclude=asyncio.current_task())
        else:
            # Keep the process reference and stopping state. This prevents a
            # later start from launching a second child if the OS has not
            # confirmed that this one exited.
            self._transition(
                "stopping",
                terminal_reason if preserve_failure and terminal_reason else "stop_timeout",
                enabled=False,
            )
        return self._status_snapshot()

    async def _stop_for_fault(self, session_id: str, process: Any, reason: str) -> None:
        """Fail closed and stop a child after protocol/watchdog loss."""

        async with self._lifecycle_lock:
            if session_id != self._session_id or process is not self._process or self._stopping:
                return
            await self._stop_process_locked(
                process,
                session_id,
                terminal_state="needs_attention",
                terminal_reason=reason,
                preserve_failure=True,
            )

    async def _watchdog(self, session_id: str, process: Any) -> None:
        """Bound startup and telemetry silence without restarting the child."""

        try:
            while True:
                await asyncio.sleep(self._watchdog_interval)
                if session_id != self._session_id or process is not self._process or self._stopping:
                    return
                now = self._monotonic()
                if self._state == "starting":
                    if self._started_mono is not None and now - self._started_mono >= self._startup_timeout:
                        await self._stop_for_fault(session_id, process, "worker_stalled")
                        return
                    continue
                if self._state not in {"watching", "waiting", "switching", "verifying"}:
                    continue
                if self._last_status_mono is not None and now - self._last_status_mono >= self._telemetry_timeout:
                    await self._stop_for_fault(session_id, process, "worker_stalled")
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            # A watchdog implementation failure is itself a fail-closed
            # condition.  The child is stopped if it is still current.
            await self._stop_for_fault(session_id, process, "worker_watchdog_failed")

    # ----- child protocol ------------------------------------------------

    async def _send_stop_once(self, process: Any) -> None:
        stdin = getattr(process, "stdin", None)
        if stdin is None:
            return
        try:
            stdin.write(_json_line({"command": "stop"}))
            drain = getattr(stdin, "drain", None)
            if callable(drain):
                await asyncio.wait_for(drain(), 3)
        except Exception:
            # Escalation still runs.  Do not expose the exception text, which
            # can contain a native transport path or a private payload.
            logger.debug("petal worker stop command could not be delivered", exc_info=True)

    @staticmethod
    async def _await_process(process: Any, timeout: float | None = None) -> tuple[bool, Any]:
        wait = getattr(process, "wait", None)
        if not callable(wait):
            return getattr(process, "returncode", None) is not None, getattr(process, "returncode", None)
        try:
            if timeout is None:
                return True, await wait()
            return True, await asyncio.wait_for(wait(), timeout=max(0.001, timeout))
        except asyncio.TimeoutError:
            return False, None
        except asyncio.CancelledError:
            raise
        except Exception:
            return True, None

    async def _wait_bounded(self, process: Any, timeout: float) -> bool:
        done, _ = await self._await_process(process, timeout)
        return done

    @staticmethod
    def _signal_process(process: Any, action: str) -> None:
        pid = getattr(process, "pid", None)
        if isinstance(pid, int) and pid > 0 and os.name != "nt":
            try:
                sig = signal.SIGTERM if action == "terminate" else signal.SIGKILL
                os.killpg(pid, sig)
                return
            except (ProcessLookupError, OSError):
                # A test double may expose a synthetic pid; fall through to
                # its method.  Real subprocesses normally use start_new_session
                # and are handled by killpg above.
                pass
        method = getattr(process, action, None)
        if callable(method):
            try:
                method()
                return
            except (ProcessLookupError, OSError):
                return
            except Exception:
                logger.debug("petal worker %s failed", action, exc_info=True)
        if isinstance(pid, int) and pid > 0:
            try:
                sig = signal.SIGTERM if action == "terminate" else signal.SIGKILL
                if os.name != "nt":
                    os.killpg(pid, sig)
                else:
                    os.kill(pid, sig)
            except (ProcessLookupError, OSError):
                pass

    async def _wait_process(self, session_id: str, process: Any) -> None:  # type: ignore[override]
        wait = getattr(process, "wait", None)
        code: Any = None
        try:
            if callable(wait):
                code = await wait()
            else:
                code = getattr(process, "returncode", None)
        except asyncio.CancelledError:
            raise
        except Exception:
            code = None
        # A graceful worker writes its final JSON status immediately before
        # exiting.  Let the reader task consume that flushed line before the
        # finalizer changes the session identity.
        await self._drain_reader_brief()
        await asyncio.sleep(0)
        await self._finalize_process_exit(session_id, process, stopping=self._stopping)

    async def _finalize_process_exit(self, session_id: str | None, process: Any, *, stopping: bool) -> None:
        if session_id is None or session_id != self._session_id or process is not self._process:
            return
        self._process = None
        self._stopping = False
        if self._catalog["state"] == "scanning":
            # A crash/kill may never send a terminal telemetry line. Do not
            # leave scanning latched and block every subsequent scan request.
            self._mark_catalog_partial("scan_interrupted")
        self._flush_catalog(force=True)
        if stopping:
            terminal_state = self._stop_final_state
            terminal_reason = self._stop_final_reason
            if self._preserve_stop_failure:
                self._transition("needs_attention", terminal_reason or "worker_stalled", enabled=False)
            elif terminal_state == "needs_attention":
                self._transition("needs_attention", terminal_reason or "stop_unverified", enabled=False)
            elif terminal_state == "off":
                self._transition("off", terminal_reason or "stopped", enabled=False)
            else:
                self._transition("off", "stopped", enabled=False)
            self._session_id = None
        else:
            if self._state == "needs_attention":
                # Preserve a terminal worker fault such as
                # ``controller_unavailable`` instead of replacing it with a
                # generic process-exit reason.
                self._enabled = False
            elif not (self._final_received and self._state == "off"):
                self._transition("needs_attention", "worker_exited", enabled=False)
            else:
                self._enabled = False
            # There is no live child left to which this session id could
            # refer.  Clearing it also makes late reader output harmless via
            # the existing session/process identity checks.
            self._session_id = None
        self._wait_task = None
        watchdog = self._watchdog_task
        self._watchdog_task = None
        current = asyncio.current_task()
        if watchdog is not None and watchdog is not current and not watchdog.done():
            watchdog.cancel()

    async def _cancel_io_tasks(self, *, exclude: asyncio.Task[Any] | None) -> None:
        tasks = (self._reader_task, self._stderr_task, self._watchdog_task)
        for task in tasks:
            if task is not None and task is not exclude and not task.done():
                task.cancel()
        for task in tasks:
            if task is not None and task is not exclude:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(asyncio.shield(task), timeout=TASK_CLEANUP_TIMEOUT)
        self._reader_task = None
        self._stderr_task = None
        self._watchdog_task = None

    async def _drain_reader_brief(self) -> None:
        """Give a flushed terminal line a short chance to reach the reader.

        This is deliberately bounded and shielded: a broken child must never
        hold lifecycle shutdown open indefinitely, while a normal graceful
        stop should preserve the worker's terminal reason.
        """

        reader = self._reader_task
        current = asyncio.current_task()
        if reader is None or reader is current or reader.done():
            return
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
            await asyncio.wait_for(asyncio.shield(reader), timeout=READER_DRAIN_TIMEOUT)

    @staticmethod
    async def _readline(stream: Any) -> bytes | None:
        readline = getattr(stream, "readline", None)
        if callable(readline):
            try:
                result = await readline()
            except (asyncio.IncompleteReadError, EOFError):
                return b""
            return result
        return None

    async def _read_stdout(self, session_id: str, process: Any) -> None:
        stream = getattr(process, "stdout", None)
        if stream is None:
            return
        try:
            readline = getattr(stream, "readline", None)
            if callable(readline):
                while True:
                    raw = await self._readline(stream)
                    if raw in (None, b""):
                        break
                    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_OUTPUT_LINE:
                        await self._stop_for_fault(session_id, process, "worker_output_oversize")
                        return
                    if not self._handle_worker_line(session_id, process, bytes(raw)):
                        await self._stop_for_fault(session_id, process, "worker_output_invalid")
                        return
            else:
                async for raw in stream:
                    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_OUTPUT_LINE:
                        await self._stop_for_fault(session_id, process, "worker_output_oversize")
                        return
                    if not self._handle_worker_line(session_id, process, bytes(raw)):
                        await self._stop_for_fault(session_id, process, "worker_output_invalid")
                        return
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._stop_for_fault(session_id, process, "worker_output_read_failed")

    async def _read_stderr(self, session_id: str, process: Any) -> None:
        stream = getattr(process, "stderr", None)
        if stream is None:
            return
        total = 0
        try:
            readline = getattr(stream, "readline", None)
            if callable(readline):
                while True:
                    raw = await self._readline(stream)
                    if raw in (None, b""):
                        break
                    size = len(raw) if isinstance(raw, (bytes, bytearray)) else 0
                    total += size
                    if total <= MAX_STDERR_BYTES:
                        # Consume, but never log raw stderr: OCR/native output
                        # can include paths, screen text, or device details.
                        logger.warning("petal worker stderr suppressed (%d bytes)", size)
            else:
                async for raw in stream:
                    size = len(raw) if isinstance(raw, (bytes, bytearray)) else 0
                    total += size
                    if total <= MAX_STDERR_BYTES:
                        logger.warning("petal worker stderr suppressed (%d bytes)", size)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._record_if_current(session_id, "worker_stderr_read_failed")

    def _record_if_current(self, session_id: str, reason: str) -> None:
        if session_id == self._session_id and self._process is not None:
            self._record_event(reason)

    def _apply_inventory_message(self, payload: Mapping[str, Any]) -> bool:
        """Merge one bounded worker inventory message into catalog + status."""

        cards = payload.get("cards")
        if not isinstance(cards, Mapping):
            return True
        now = _finite_number(self._clock())
        payload_stamp = payload.get("observed_at")
        catalog, changed, changed_names = merge_inventory(
            self._catalog,
            cards,
            observed_at=payload_stamp,
            now=now,
        )
        # Keep the public live snapshot useful for ordinary and discovered
        # flowers alike, while the durable catalog remains the authoritative
        # per-entry evidence store.
        changed_set = set(changed_names)
        for name in changed_set:
            raw_card = cards.get(name)
            count = _safe_nonnegative_int(raw_card.get("count")) if isinstance(raw_card, Mapping) else None
            if count is not None:
                self._inventory[name] = count
        if changed:
            self._catalog = catalog
            self._catalog_dirty = True
            self._observed_at = max(
                (self._catalog.get("live_updated_at"), self._observed_at),
                key=lambda item: float(item) if _finite_number(item) is not None else float("-inf"),
            )
            self._flush_catalog(force=False)
        return True

    def _handle_worker_line(self, session_id: str, process: Any, raw: bytes) -> bool:
        if session_id != self._session_id or process is not self._process:
            return True
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._record_event("worker_output_invalid")
            return False
        if not isinstance(payload, Mapping):
            self._record_event("worker_output_invalid")
            return False
        message_type = payload.get("type")
        if message_type == "catalog":
            try:
                catalog = sanitize_catalog(payload.get("catalog"), now=self._clock())
                current_scan_id = self._catalog.get("scan_id")
                incoming_scan_id = catalog.get("scan_id")
                if current_scan_id is not None and incoming_scan_id == current_scan_id:
                    self._merge_catalog(catalog)
                    self._last_status_mono = self._monotonic()
                    if self._catalog["state"] != "scanning":
                        self._flush_catalog(force=True)
                        self._record_event(self._catalog["reason"])
                elif incoming_scan_id != current_scan_id:
                    # Late output from a prior worker/scan must not replace the
                    # current catalog or its coverage proof.
                    self._record_event("catalog_stale")
            except (ValueError, TypeError, OSError):
                self._record_event("catalog_invalid")
            return True
        if message_type == "inventory":
            self._last_status_mono = self._monotonic()
            return self._apply_inventory_message(payload)
        if message_type == "queue_applied":
            revision = payload.get("revision")
            if type(revision) is int and 0 <= revision <= self._queue["revision"]:
                self._queue["applied_revision"] = revision
                self._record_event("queue_applied")
            return True
        if message_type not in (None, "status", "final"):
            return True
        if message_type == "final":
            self._final_received = True
        result = self._apply_worker_status(payload, session_id=session_id, process=process)
        if message_type == "final":
            self._flush_catalog(force=True)
        return result

    def _apply_worker_status(self, payload: Mapping[str, Any], *, session_id: str, process: Any) -> bool:
        """Apply only whitelisted telemetry from the current child session."""

        if session_id != self._session_id or process is not self._process:
            return True
        if payload.get("type") == "inventory":
            self._last_status_mono = self._monotonic()
            return self._apply_inventory_message(payload)
        state = payload.get("state")
        if not isinstance(state, str) or state not in PETAL_STATES:
            self._transition("needs_attention", "invalid_worker_status", enabled=False)
            return False
        self._last_status_mono = self._monotonic()
        reason = _safe_reason(payload.get("reason"), state)

        if "current_flower" in payload:
            flower = payload.get("current_flower")
            self._current_flower = flower_name(flower)
        if "remaining" in payload:
            self._remaining = _safe_nonnegative_int(payload.get("remaining"))
        if "inventory" in payload and isinstance(payload.get("inventory"), Mapping):
            incoming = payload["inventory"]
            for flower in list(incoming)[:MAX_QUEUE_PROGRESS_ENTRIES]:
                if flower_name(flower) is None:
                    continue
                # An empty/partial worker snapshot is not proof that previously
                # observed stock became zero/unknown.  Only keys present in the
                # bounded payload can update the per-flower value.
                if flower not in incoming:
                    continue
                value = incoming.get(flower)
                if isinstance(value, Mapping):
                    if "count" not in value:
                        continue
                    value = value.get("count")
                self._inventory[flower] = _safe_nonnegative_int(value)
        now = _finite_number(self._clock())
        if "observed_at" in payload:
            raw_observed_at = payload.get("observed_at")
            observed_at = _safe_protocol_time(raw_observed_at, now=now)
            if raw_observed_at is None or observed_at is not None:
                self._observed_at = observed_at
        if "last_switch_at" in payload:
            raw_last_switch_at = payload.get("last_switch_at")
            last_switch_at = _safe_protocol_time(raw_last_switch_at, now=now)
            if raw_last_switch_at is None or last_switch_at is not None:
                self._last_switch_at = last_switch_at
        if "switch_count" in payload:
            count = _safe_nonnegative_int(payload.get("switch_count"))
            if count is not None:
                self._switch_count = count

        # Absence is meaningful: terminal worker lines commonly omit the
        # snapshot, so retain the latest safe diagnostics until the next
        # session instead of replacing them with null.
        has_diagnostics = "diagnostics" in payload

        enabled = state not in {"off", "needs_attention", "stopping"}
        if state == "watching":
            self._planting_rate.observe(self._observed_at, self._current_flower, self._remaining,
                                        self._route_speed())
        elif state in {"off", "needs_attention"}:
            self._planting_rate.pause()
        if state in {"off", "needs_attention"} and self._catalog["state"] == "scanning":
            self._mark_catalog_partial("scan_interrupted")
        if state == "starting" and self._state != "starting":
            self._started_mono = self._monotonic()
        if self._stopping:
            # Keep the public state ``stopping`` until process exit, while
            # retaining the child's terminal outcome (including an uncertain
            # stop action) for the final status transition.
            # The worker currently labels terminal messages as ``status``
            # for compatibility with its streaming publisher; accept those
            # terminal states as well as an explicit future ``final`` type.
            if payload.get("type") == "final" or state in {"off", "needs_attention"}:
                self._stop_final_state = state
                self._stop_final_reason = reason
            if has_diagnostics:
                self._update_diagnostics(payload.get("diagnostics"))
            return True
        # Transition events must pair the new state/counts with this same
        # frame's diagnostics, never the previous frame's failure/stage.
        if has_diagnostics:
            sanitized = _sanitize_diagnostics(
                payload.get("diagnostics"), now=_finite_number(self._clock())
            )
            if sanitized is not None:
                self._diagnostics = sanitized
        self._transition(state, reason, enabled=enabled)
        if has_diagnostics:
            self._update_diagnostics(payload.get("diagnostics"))
        return True


# Compatibility alias for callers that use the supervisor terminology.
PetalSupervisor = PetalService


__all__ = [
    "DEVICE_UDID",
    "DEVICE_NAME",
    "FLOWER_ORDER",
    "THRESHOLD",
    "COUNT_TTL_SECONDS",
    "CATALOG_SAVE_SECONDS",
    "PETAL_STATES",
    "PetalService",
    "PetalSupervisor",
    "PetalServiceError",
    "PetalInputError",
    "PetalUnavailableError",
    "PetalBusyError",
    "PetalStartError",
    "check_availability",
    "resolve_ocr_path",
    "resolve_worker_script",
]
