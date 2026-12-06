"""Bounded, read-only runtime for scanning the expanded petal catalog.

This module deliberately knows only the observation and scroll contracts.  It
never taps a flower, starts/stops planting, sends GPS, or persists catalog
coordinates.  A controller owns the actual scroll implementation and may
cancel the worker task at any point; cancellation is intentionally propagated.
"""

import asyncio
import inspect
import logging
import math
import time
import traceback
from copy import deepcopy
from dataclasses import dataclass
from typing import Literal

from .petal_catalog import (
    CatalogAccumulator,
    MAX_PAGES,
    MAX_SCAN_SECONDS,
    flower_name,
    header_matches,
)
from .petal_catalog_coverage import CatalogCoverage


FRESH_SECONDS = 15.0  # Observation deadline, not permission to use old geometry.
ACTION_FRESH_SECONDS = 5.0
IO_TIMEOUT_SECONDS = 14.0
# Locate has its own bounded budget. A scan may pass a shorter remaining
# deadline, but a single target never gets an unbounded number of reads or
# gestures just because its saved logical rank is far away.
LOCATE_BASE_SECONDS = 30
LOCATE_SECONDS_PER_ROW = 4
LOCATE_MAX_SECONDS = 240
MAX_LOCATE_SECONDS = LOCATE_MAX_SECONDS  # compatibility alias for old callers
LOCATE_MAX_GESTURES = 120
MAX_LOCATE_GESTURES = LOCATE_MAX_GESTURES  # compatibility alias for old callers
SWITCH_THRESHOLD = 5
MIN_USEFUL_EXTRA = 10
SCAN_REFUSE_BUFFER = 75
SCAN_STOP_BUFFER = 30
LOCATE_SOURCE_BUFFER = SWITCH_THRESHOLD + 2
HEADER_REREAD_LIMIT = 3
# The planting header bottle changes while planting (2026-10-23 22:49: four
# drifting frames with the source highlight visible ended a locate as a false
# unexpected_selection_change). Remember recent signatures that a visible
# unique highlight confirmed, and accept a header matching any of them.
IDENTITY_SIGNATURE_LIMIT = 6
# One unreadable frame (e.g. planting state at the list bottom, 2026-10-10
# 20:40 page 28) must not end a scan. Re-read without any gesture; identity,
# header and freshness problems stay fail-closed.
FRAME_REREAD_LIMIT = 2
FRAME_REREAD_REASONS = frozenset({"planting_unknown", "catalog_invalid", "page_geometry_invalid",
                                  "header_fingerprint_invalid", "duplicate_frame"})
SCROLL_SETTLE_SECONDS = .35
PAGE_RETRY_SECONDS = .25
PAGE_MAX_RETRIES = 3
PAGE_CAPTURE_SECONDS = 24
# About ten pixels on the calibrated screen. Compare raw coordinates, not
# rounded buckets: .6249 -> .6251 must not look like a whole page movement.
PAGE_Y_TOLERANCE = .004
EDGE_Y_TOLERANCE = .0015
SCREEN_RECHECK_SECONDS = 1
SCREEN_RECHECK_ATTEMPTS = 16
SCREEN_RECOVERY_SECONDS = 15
SCREEN_GATE_CODES = frozenset({'active_app_mismatch', 'device_locked_or_unknown'})


class _CatalogProblem(Exception):
    """A bounded, fail-closed scan problem with a sanitized reason."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class _ScanLimit(_CatalogProblem):
    def __init__(self):
        super().__init__("scan_limit")


@dataclass(frozen=True)
class LocateResult:
    """The bounded result of one read-only target locate attempt.

    ``frame`` is present only for ``found`` and is the fresh frame that still
    contains the target card's ephemeral action geometry.  ``observed`` is a
    small, geometry-free inventory view collected from fresh frames during the
    attempt; it is deliberately independent from the tap permission.
    """

    status: Literal[
        "found", "not_found", "target_empty", "target_low", "source_low",
        "transient", "budget_exhausted",
    ]
    frame: dict | None
    observed: dict[str, dict]
    gestures: int
    elapsed: float
    direction: Literal["up", "down", None]
    # Header signatures captured while the unique highlight confirmed the
    # source on a fresh frame; an offscreen header proof may match any.
    identity_signatures: tuple = ()


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _selected(frame):
    catalog = frame.get("catalog", {}) if isinstance(frame, dict) else {}
    menu = frame.get("menu", {}) if isinstance(frame, dict) else {}
    value = catalog.get("selected")
    if value is None:
        value = menu.get("selected")
    return value


def _selection_conflict(frame):
    if not isinstance(frame, dict):
        return False
    catalog = frame.get("catalog")
    menu = frame.get("menu")
    if not isinstance(catalog, dict) or not isinstance(menu, dict):
        return False
    catalog_selected = catalog.get("selected")
    menu_selected = menu.get("selected")
    return (catalog_selected is not None and menu_selected is not None
            and catalog_selected != menu_selected)


def _header_signature(frame):
    catalog = frame.get("catalog", {}) if isinstance(frame, dict) else {}
    value = catalog.get("header_signature")
    if not isinstance(value, list) or len(value) != 48:
        return None
    if not all(_finite(item) for item in value):
        return None
    return list(value)


def _scroll_region_valid(frame):
    catalog = frame.get("catalog", {}) if isinstance(frame, dict) else {}
    if catalog.get("scroll_safe") is not True:
        return False
    region = catalog.get("scroll_region")
    return (isinstance(region, (list, tuple)) and len(region) == 4
            and all(_finite(item) for item in region)
            and 0 <= region[0] < region[2] <= 1
            and 0 <= region[1] < region[3] <= 1)


def _acknowledged(value):
    if value is True:
        return True
    # PetalDevice._dispatch returns its successful delivery timestamp rather
    # than a boolean.  It raises (and disables actions) on an uncertain POST,
    # so a finite numeric timestamp is the controller's ACK contract.
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        return True
    if isinstance(value, dict):
        return value.get("ack") is True or value.get("ok") is True
    return False


def _watch_fault(reason):
    """Construct the watcher's closed fault type without import-time cycles."""

    try:
        from .petal_watch import WatchFault
    except Exception:  # pragma: no cover - only used by isolated import shims
        return RuntimeError(reason)
    return WatchFault(reason)


def _reserve(value):
    """Return a bounded non-negative integer reserve, or the safe default."""

    if type(value) is int and value >= 0:
        return value
    if type(value) is float and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    return 0


def _card_count(card):
    if not isinstance(card, dict):
        return None
    count = card.get("count")
    confidence = card.get("confidence")
    if (type(count) is not int or count < 0 or not _finite(confidence)
            or not .9 <= confidence <= 1
            or card.get("count_confirmed") is not True):
        return None
    return count


def _card_y(card):
    if not isinstance(card, dict):
        return None
    tap = card.get("tap")
    if isinstance(tap, (list, tuple)) and len(tap) == 2 and _finite(tap[1]):
        return float(tap[1])
    value = card.get("row_y", card.get("label_y"))
    return float(value) if _finite(value) else None


def _page_key(frame):
    if not isinstance(frame, dict):
        return None
    catalog = frame.get("catalog")
    cards = catalog.get("cards") if isinstance(catalog, dict) else None
    if not isinstance(cards, dict) or not cards:
        return None
    for name, card in cards.items():
        tap = card.get("tap") if isinstance(card, dict) else None
        if (flower_name(name) is None or not isinstance(tap, (list, tuple))
                or len(tap) != 2 or not all(_finite(item) for item in tap)
                or not all(0 <= item <= 1 for item in tap)):
            return None
    try:
        value = tuple(sorted((name, float(card["tap"][1])) for name, card in cards.items()))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None
    return value if isinstance(value, tuple) and value else None


def _page_difference(first, second):
    first, second = dict(first or ()), dict(second or ())
    changed = first.keys() != second.keys()
    shared = first.keys() & second.keys()
    delta = max((abs(first[name] - second[name]) for name in shared), default=0.0)
    return changed, delta, len(first), len(second)


def _same_page(first, second, *, tolerance=PAGE_Y_TOLERANCE):
    changed, delta, _, _ = _page_difference(first, second)
    return bool(first and second and not changed and delta <= tolerance)


def _edge_progress(anchor, current, duplicate):
    # Retain the streak origin, not the immediately preceding frame. Otherwise
    # small monotonic movements can add up while falsely declaring an edge.
    if _same_page(anchor, current, tolerance=EDGE_Y_TOLERANCE):
        return anchor, duplicate + 1
    return current, 0


def _card_is_usable(card):
    if not isinstance(card, dict):
        return False
    # ``action_safe`` is parser-produced evidence: deriving permission from a
    # y coordinate alone could hide clipping, back-button overlap, or another
    # geometry rejection. Missing and explicit-false values are both unsafe.
    action_safe = card.get("action_safe")
    y = _card_y(card)
    tap = card.get("tap")
    tap_valid = (isinstance(tap, (list, tuple)) and len(tap) == 2
                 and all(_finite(item) and 0 <= item <= 1 for item in tap))
    return (action_safe is True and y is not None and .50 <= y <= .89
            and tap_valid and _card_count(card) is not None)


def _inventory_frame(frame):
    """Keep invalid per-card counts from becoming first-frame evidence."""
    result = deepcopy(frame)
    cards = result.get("catalog", {}).get("cards", {})
    if not isinstance(cards, dict):
        return result
    for card in cards.values():
        if not isinstance(card, dict):
            continue
        count, confidence = card.get("count"), card.get("confidence")
        if (type(count) is not int or count < 0 or not _finite(confidence)
                or not .9 <= confidence <= 1):
            card["count"] = None
            card["confidence"] = 0
    return result


def _coverage_frame(first, second):
    """Blank slots require agreement in two independently captured images."""
    result=deepcopy(second)
    earlier=first.get('catalog',{}).get('slots',[])
    for slot in result.get('catalog',{}).get('slots',[]):
        if slot.get('state')=='empty' and not any(
                previous.get('state')=='empty'
                and previous.get('column')==slot.get('column')
                and _finite(previous.get('row_y')) and _finite(slot.get('row_y'))
                and abs(previous['row_y']-slot['row_y']) < PAGE_Y_TOLERANCE
                for previous in earlier if isinstance(previous,dict)):
            slot['state']='unread'
    return result


def _without_catalog_coordinates(frame):
    """Return a locate result without stale tap/bbox coordinates."""
    result = deepcopy(frame)
    catalog = result.get("catalog") if isinstance(result, dict) else None
    if isinstance(catalog, dict) and isinstance(catalog.get("cards"), dict):
        cleaned = {}
        for name, card in catalog["cards"].items():
            if not isinstance(card, dict):
                continue
            item = dict(card)
            item.pop("tap", None)
            item.pop("bbox", None)
            cleaned[name] = item
        catalog["cards"] = cleaned
        # Slot-level evidence also contains ephemeral OCR rectangles. Expose
        # only logical topology from locate, even when a caller inspects slots.
        if isinstance(catalog.get('slots'),list):
            catalog['slots']=[{key:slot[key] for key in
                ('name','state','row_y','column','count','confidence','count_confirmed','count_status')
                if key in slot} for slot in catalog['slots'] if isinstance(slot,dict)]
    return result


class CatalogRuntime:
    """Bounded catalog scanner and fresh, source-checked target locator."""

    def __init__(self, phone, path, publish, stop, *, clock=time.time,
                 monotonic=time.monotonic, catalog=None):
        self.phone = phone
        self.path = path
        self.publish = publish
        self.stop = stop
        self.clock = clock
        self.monotonic = monotonic
        self.last_frame = None
        self.last_catalog = None
        self._gestures = 0
        self._last_observed_at = None
        self._scan_context = None
        self._locate_active = False
        self._active_time_limit = MAX_SCAN_SECONDS
        self._active_gesture_limit = MAX_PAGES
        self._expected_planting = None
        self.coverage = CatalogCoverage()
        self.index = deepcopy(catalog) if isinstance(catalog, dict) else {}
        self._header_drift = None
        self._restoration_evidence = None
        self._inventory_only = False
        self._source_reserve = 0
        self._target_reserve = 0
        self._locate_deadline = None
        self._locate_started = None
        self._locate_gesture_start = 0
        self._locate_observed = {}
        self._scan_refuse = False
        self._source_reserves = {}
        self._restore_terminal_reason = None
        self._low_stock_trigger = None
        self._scan_stop = None
        self._restore_gestures = 0
        self._identity_signatures = []

    def _stopped(self):
        value = getattr(self.stop, "is_set", None)
        return bool(value() if callable(value) else value)

    def _check_stop(self):
        if self._stopped():
            raise asyncio.CancelledError()

    def _rank_for(self, name):
        """Return a saved logical row/rank hint, never a tap coordinate."""

        for entry in self.index.get("entries", ()) if isinstance(self.index, dict) else ():
            if not isinstance(entry, dict) or entry.get("id") != name:
                continue
            location = entry.get("location")
            if not isinstance(location, dict):
                continue
            for key in ("view_rank", "row", "page_index"):
                value = location.get(key)
                if type(value) is int and value >= 0:
                    return value
        return None

    def _locate_budget(self, target, source, budget_rows):
        if type(budget_rows) is int and budget_rows >= 0:
            rows = budget_rows
        elif type(budget_rows) is float and math.isfinite(budget_rows) and budget_rows >= 0:
            rows = int(math.ceil(budget_rows))
        else:
            target_rank = self._rank_for(target)
            source_rank = self._rank_for(source)
            if target_rank is None or source_rank is None:
                # Unknown distance needs the full bounded search window; a
                # missing index is not evidence that the target is nearby.
                return LOCATE_MAX_SECONDS
            rows = abs(target_rank - source_rank)
        rows = max(0, min(int(rows), 10_000))
        return min(LOCATE_MAX_SECONDS,
                   LOCATE_BASE_SECONDS + LOCATE_SECONDS_PER_ROW * rows)

    @staticmethod
    def _source_readings(frame, source):
        """Collect conservative source counts from independent header/card reads."""

        menu = frame.get("menu", {}) if isinstance(frame, dict) else {}
        if not isinstance(menu, dict):
            return []
        readings = []
        for key in ("header_remaining", "header_full_frame_remaining"):
            value = menu.get(key)
            if type(value) is int and value >= 0:
                readings.append(value)
        roi = menu.get("header_roi_remaining")
        confidence = menu.get("header_roi_confidence")
        if (type(roi) is int and roi >= 0 and _finite(confidence)
                and confidence >= .9):
            readings.append(roi)
        catalog = frame.get("catalog", {}) if isinstance(frame, dict) else {}
        cards = catalog.get("cards", {}) if isinstance(catalog, dict) else {}
        card = cards.get(source) if isinstance(cards, dict) else None
        count = _card_count(card)
        selected = _selected(frame)
        if count is not None and selected == source:
            readings.append(count)
        return readings

    def _source_low(self, frame, source):
        readings = self._source_readings(frame, source)
        # The selected name is only used for optional card evidence; the fixed
        # bottle header remains authoritative while the source is off-screen.
        if not readings:
            return None
        return min(readings)

    def _record_observed(self, frame):
        """Merge only confirmed count evidence from one fresh frame."""

        if not isinstance(frame, dict):
            return
        stamp = frame.get("observed_at")
        if not _finite(stamp):
            return
        cards = frame.get("catalog", {}).get("cards", {})
        if not isinstance(cards, dict):
            return
        for name, card in cards.items():
            if flower_name(name) is None:
                continue
            count = _card_count(card)
            if count is None:
                continue
            prior = self._locate_observed.get(name)
            if prior is None or stamp >= prior.get("observed_at", -math.inf):
                self._locate_observed[name] = {
                    "count": count,
                    "count_confirmed": True,
                    "observed_at": float(stamp),
                }
        # A malformed/hostile parser must never grow this message without
        # bound even if it returns more than the catalog contract allows.
        if len(self._locate_observed) > 240:
            ordered = sorted(self._locate_observed.items(),
                             key=lambda item: item[1]["observed_at"], reverse=True)
            self._locate_observed = dict(ordered[:240])

    async def _emit_inventory(self, frame, started):
        """Publish bounded live counts seen by locate, retaining frame proof."""

        self._record_observed(frame)
        if not self._locate_observed:
            return
        stamp = frame.get("observed_at") if isinstance(frame, dict) else None
        payload = {
            "type": "inventory",
            "observed_at": stamp,
            "cards": {
                name: {"count": item["count"], "count_confirmed": True,
                       "observed_at": item["observed_at"]}
                for name, item in self._locate_observed.items()
            },
        }
        await self._await_bounded(self.publish(payload), started)

    def _locate_result(self, status, *, frame=None, direction=None):
        elapsed = 0.0
        if self._locate_started is not None:
            elapsed = self.monotonic() - self._locate_started
        if not _finite(elapsed) or elapsed < 0:
            elapsed = 0.0
        gestures = max(0, self._gestures - self._locate_gesture_start)
        return LocateResult(identity_signatures=tuple(tuple(s) for s in self._identity_signatures),
                            status=status, frame=deepcopy(frame) if status == "found" else None,
                            observed=deepcopy(self._locate_observed), gestures=gestures,
                            elapsed=float(elapsed), direction=direction)

    def _remaining(self, started):
        remaining = self._active_time_limit - (self.monotonic() - started)
        if self._locate_deadline is not None:
            remaining = min(remaining, self._locate_deadline - self.monotonic())
        if not _finite(remaining) or remaining <= 0:
            raise _ScanLimit()
        return remaining

    async def _await_bounded(self, awaitable, started, *, timeout=None):
        try:
            self._check_stop()
            if timeout is None:
                timeout = IO_TIMEOUT_SECONDS
            remaining = min(self._remaining(started), timeout)
        except BaseException:
            close = getattr(awaitable, "close", None)
            if callable(close):
                close()
            raise
        if inspect.isawaitable(awaitable):
            return await asyncio.wait_for(awaitable, timeout=remaining)
        return awaitable

    async def _emit(self, catalog, started=None):
        if started is not None:
            self._check_stop()
        payload = {"type": "catalog", "catalog": deepcopy(catalog)}
        value = self.publish(payload)
        if inspect.isawaitable(value):
            timeout = (IO_TIMEOUT_SECONDS if started is None else
                       min(self._remaining(started), IO_TIMEOUT_SECONDS))
            await asyncio.wait_for(value, timeout=timeout)

    async def _locate_heartbeat(self, started):
        if self._scan_context is not None:
            reason = 'catalog_restoring'
        elif self._locate_active:
            reason = "locating_next_flower"
        elif isinstance(self.last_catalog, dict) and self.last_catalog.get("state") == "scanning":
            reason = "catalog_scanning"
        else:
            return
        self._check_stop()
        value = self.publish({"type": "status", "state": "waiting",
                              "reason": reason})
        if inspect.isawaitable(value):
            await asyncio.wait_for(value, timeout=min(self._remaining(started),
                                                      IO_TIMEOUT_SECONDS))

    def _fresh_frame(self, frame, baseline, original_selected):
        if not isinstance(frame, dict):
            raise _CatalogProblem("catalog_invalid")
        stamp = frame.get("observed_at")
        now = self.clock()
        if not _finite(stamp) or not _finite(now) or not 0 <= now - stamp <= FRESH_SECONDS:
            raise _CatalogProblem("freshness_failed")
        if self._last_observed_at is not None and stamp <= self._last_observed_at:
            raise _CatalogProblem("duplicate_frame")
        ocr = frame.get("ocr")
        if (not isinstance(ocr, dict) or ocr.get("width") != 1179
                or ocr.get("height") != 2556):
            raise _CatalogProblem("screen_size_mismatch")
        menu = frame.get("menu")
        if not isinstance(menu, dict) or type(menu.get("planting")) is not bool:
            raise _CatalogProblem("planting_unknown")
        if (self._expected_planting is not None
                and menu.get("planting") != self._expected_planting):
            raise _CatalogProblem("planting_state_changed")
        catalog = frame.get("catalog")
        if not isinstance(catalog, dict) or catalog.get("valid") is not True:
            raise _CatalogProblem("catalog_invalid")
        if _selection_conflict(frame):
            raise _CatalogProblem("selected_mismatch")
        selected = _selected(frame)
        source_visible = (original_selected is not None and selected == original_selected
                          and catalog.get('selected') == original_selected)
        # A different unique highlight is positive evidence of an unexpected
        # user selection. Check it before bottle/header comparison so a stale
        # signature cannot hide the stronger identity signal.
        if (original_selected is not None and selected is not None
                and selected != original_selected):
            raise _CatalogProblem("selected_mismatch")
        if menu.get("header_conflict") is True and not source_visible:
            raise _CatalogProblem("header_conflict")
        signature = _header_signature(frame)
        if signature is None:
            raise _CatalogProblem("header_fingerprint_invalid")
        if baseline is not None and not self._header_identity_matches(baseline, signature):
            # Exact selected-card highlight independently confirms identity.
            # Remember this signature as a further offscreen proof; it never
            # permits a flower tap by itself.
            if not source_visible:
                raise _CatalogProblem("header_mismatch")
            self._header_drift = sum(abs(a-b) for a,b in zip(baseline,signature))/48
            self._identity_signatures = (self._identity_signatures
                                         + [list(signature)])[-IDENTITY_SIGNATURE_LIMIT:]
        if selected is not None and flower_name(selected) is None:
            raise _CatalogProblem("selected_ambiguous")
        if _page_key(frame) is None:
            raise _CatalogProblem("page_geometry_invalid")
        self._last_observed_at = stamp
        self.last_frame = frame
        return frame

    def _header_identity_matches(self, baseline, signature):
        return any(header_matches(reference, signature)
                   for reference in [baseline, *self._identity_signatures])

    def _scan_low_stock(self, frame, *, limit=None):
        """Stop inventory traversal before an active source reaches its reserve."""
        if self._expected_planting is not True or not isinstance(frame, dict):
            return False
        menu = frame.get("menu")
        if not isinstance(menu, dict):
            return False

        def valid_count(value):
            return type(value) is int and value >= 0

        # Keep every independently accepted header reading.  A conflict must
        # not hide a low value: this guard only stops further inventory scroll,
        # so the conservative outcome is to stop on any credible low sample.
        readings = [("header", menu.get("header_remaining")),
                    ("header_full", menu.get("header_full_frame_remaining"))]
        roi_remaining = menu.get("header_roi_remaining")
        roi_confidence = menu.get("header_roi_confidence")
        if (valid_count(roi_remaining) and _finite(roi_confidence)
                and roi_confidence >= .9):
            readings.append(("header_roi", roi_remaining))

        selected = _selected(frame)
        card = frame.get('catalog',{}).get('cards',{}).get(selected,{})
        # A high-confidence single OCR count is not enough to override a low
        # header.  Only the parser's independent/two-read confirmation may add
        # selected-card evidence, and a low confirmed card is also sufficient.
        if (isinstance(card, dict) and valid_count(card.get('count'))
                and card.get('count_confirmed') is True
                and _finite(card.get('confidence')) and card['confidence'] >= .9):
            readings.append(("selected_card", card['count']))
        if limit is None:
            limit = self._source_reserve + SCAN_STOP_BUFFER
        low = [(value, kind) for kind, value in readings
               if valid_count(value) and value <= limit]
        if low:
            # Which independent reading stopped the scan, for the stop record.
            value, kind = min(low)
            self._low_stock_trigger = (kind, value)
        return bool(low)

    def _scan_refused_for_reserve(self, frame):
        """Return true when a scan would spend the source's protected lead."""

        if self._expected_planting is not True:
            return False
        readings = self._source_readings(frame, _selected(frame))
        return bool(readings and min(readings) <= self._source_reserve + SCAN_REFUSE_BUFFER)

    def _screen_remaining(self, deadline):
        remaining = deadline - self.monotonic()
        if not _finite(remaining) or remaining <= 0:
            raise _CatalogProblem('screen_unverified')
        return remaining

    async def _observe(self, started, baseline, original_selected, *, timeout=None, navigation=False,
                       screen_deadline=None):
        for reread in range(FRAME_REREAD_LIMIT + 1):
            try:
                return await self._observe_once(started, baseline, original_selected, timeout=timeout,
                                                navigation=navigation, screen_deadline=screen_deadline)
            except _CatalogProblem as exc:
                if exc.reason not in FRAME_REREAD_REASONS or reread == FRAME_REREAD_LIMIT:
                    raise
            await self._await_bounded(asyncio.sleep(PAGE_RETRY_SECONDS), started)

    async def _observe_once(self, started, baseline, original_selected, *, timeout=None, navigation=False,
                            screen_deadline=None):
        await self._locate_heartbeat(started)
        self._check_stop()
        observe = (getattr(self.phone,'observe_catalog_inventory',self.phone.observe_catalog)
                   if self._inventory_only else self.phone.observe_catalog)
        if navigation:
            # A new screenshot/full OCR without optional inventory label ROIs.
            # Used only to refresh a gutter gesture, never as flower-tap proof.
            observe=getattr(self.phone,'observe_catalog_navigation',observe)
        for attempt in range(SCREEN_RECHECK_ATTEMPTS):
            read_timeout = timeout
            if screen_deadline is not None:
                read_timeout = min(timeout or IO_TIMEOUT_SECONDS, self._screen_remaining(screen_deadline))
            try:
                frame = await self._await_bounded(observe(self.path), started, timeout=read_timeout)
                break
            except Exception as exc:
                code = getattr(exc, 'code', None) or str(exc)
                if code not in SCREEN_GATE_CODES:
                    raise
                if screen_deadline is None:
                    screen_deadline = self.monotonic() + SCREEN_RECOVERY_SECONDS
                self._screen_remaining(screen_deadline)
                await self._screen_wait(started, code)
                if attempt + 1 == SCREEN_RECHECK_ATTEMPTS:
                    raise _CatalogProblem('screen_unverified') from exc
                await self._await_bounded(asyncio.sleep(min(SCREEN_RECHECK_SECONDS,
                    self._screen_remaining(screen_deadline))), started)
        self._header_drift = None
        frame = self._fresh_frame(frame, baseline, original_selected)
        if getattr(self, '_screen_rechecking', False):
            await self._await_bounded(self.publish({'type':'status','state':'waiting',
                'reason':'catalog_scanning','diagnostics':{'controller_wait_reason':None}}), started)
            self._screen_rechecking = False
        if self._header_drift is not None:
            await self._await_bounded(self.publish({'type':'status','state':'waiting',
                'reason':'catalog_scanning', 'diagnostics':{
                    'scan_header_difference':round(self._header_drift,3),
                    'scan_header_visible_identity':True}}),started)
        return frame

    async def _observe_locate(self, started, baseline, source, *, navigation=False,
                              screen_deadline=None):
        """Read a locate frame, boundedly rereading transient bottle conflicts."""

        header_failures = 0
        while True:
            try:
                frame = await self._observe(started, baseline, source,
                                            navigation=navigation,
                                            screen_deadline=screen_deadline)
            except _CatalogProblem as exc:
                if exc.reason == "header_conflict":
                    header_failures += 1
                    if header_failures <= HEADER_REREAD_LIMIT:
                        continue
                    raise _CatalogProblem("transient") from exc
                if exc.reason == "header_mismatch":
                    header_failures += 1
                    if header_failures <= HEADER_REREAD_LIMIT:
                        continue
                    raise _CatalogProblem("catalog_header_mismatch") from exc
                raise

            # A visible source with a drifting bottle stays identified by its
            # unique highlight (a different highlight is selected_mismatch);
            # _fresh_frame already remembered the new signature.
            await self._emit_inventory(frame, started)
            return frame

    async def _screen_wait(self, started, code):
        # A safe GET-only pause is not a failed or replayable touch action.
        self._screen_rechecking = True
        await self._await_bounded(self.publish({'type':'status','state':'waiting',
            'reason':'catalog_scanning', 'diagnostics':{'controller_wait_reason':
                'waiting_for_device_unlock' if code == 'device_locked_or_unknown'
                else 'waiting_for_game_foreground'}}), started)

    async def _scroll(self, frame, direction, started, baseline, original_selected,
                      *, locate=False):
        # Notifications can temporarily make SpringBoard the AX foreground.
        # Wait without touching it; share one deadline with fresh observation
        # so nested preflight retries cannot multiply the recovery budget.
        screen_deadline = None
        for attempt in range(SCREEN_RECHECK_ATTEMPTS):
            if screen_deadline is not None:
                self._screen_remaining(screen_deadline)
            try:
                return await self._scroll_once(frame, direction, started, baseline,
                                              original_selected, locate=locate,
                                              screen_deadline=screen_deadline)
            except Exception as exc:
                code = getattr(exc, 'code', None) or str(exc)
                if getattr(exc, 'petal_scroll_not_dispatched', False) is not True or code not in SCREEN_GATE_CODES:
                    raise
                # The controller explicitly proves that this proposal never
                # reached dispatch, so it must not consume the locate/scan
                # gesture budget or appear in LocateResult.gestures.
                self._gestures = max(0, self._gestures - 1)
                if screen_deadline is None:
                    screen_deadline = self.monotonic() + SCREEN_RECOVERY_SECONDS
                self._screen_remaining(screen_deadline)
                await self._screen_wait(started, code)
                if attempt + 1 == SCREEN_RECHECK_ATTEMPTS:
                    raise _CatalogProblem('screen_unverified') from exc
                await self._await_bounded(asyncio.sleep(min(SCREEN_RECHECK_SECONDS,
                    self._screen_remaining(screen_deadline))), started)
                # Fresh screenshot, header/source and gutter checks all run
                # again. Never reuse geometry from before the app transition.
                if locate:
                    frame = await self._observe_locate(
                        started, baseline, original_selected, navigation=True,
                        screen_deadline=screen_deadline)
                else:
                    frame = await self._observe(started, baseline, original_selected,
                                                navigation=True,
                                                screen_deadline=screen_deadline)

    async def _scroll_once(self, frame, direction, started, baseline, original_selected, *,
                           locate=False, screen_deadline=None):
        self._check_stop()
        self._remaining(started)
        if direction not in ("up", "down"):
            raise ValueError("invalid_scroll_direction")
        # Slow OCR can still contribute inventory; geometry cannot. Request a
        # new frame, never manufacture a newer timestamp for an old screenshot.
        if self.clock()-frame['observed_at'] > ACTION_FRESH_SECONDS:
            if locate:
                frame = await self._observe_locate(started, baseline, original_selected,
                                                   navigation=True,
                                                   screen_deadline=screen_deadline)
            else:
                frame = await self._observe(started, baseline, original_selected,
                                            navigation=True,
                                            screen_deadline=screen_deadline)
        if self.clock()-frame['observed_at'] > ACTION_FRESH_SECONDS:
            raise _CatalogProblem('freshness_failed')
        if not _scroll_region_valid(frame):
            raise _CatalogProblem("scroll_unsafe")
        if self._gestures >= self._active_gesture_limit:
            raise _ScanLimit()
        self._gestures += 1
        # Once the controller has accepted a scroll, an exception is treated as
        # uncertain side effect by the caller; this runtime never auto-restores.
        await self._locate_heartbeat(started)
        self._check_stop()
        try:
            try:
                ack = await self._await_bounded(
                    self.phone.scroll_catalog(frame, direction=direction), started)
            except Exception as exc:
                # A controller explicitly marks a foreground preflight
                # rejection as not dispatched; the outer recovery loop may
                # reread and retry that proposal. Any other exception happened
                # after dispatch was attempted and is terminal.
                if (getattr(exc, "petal_scroll_not_dispatched", False) is True
                        and (getattr(exc, "code", None) or str(exc)) in SCREEN_GATE_CODES):
                    raise
                raise _watch_fault("scroll_delivery_unverified") from exc
            if not _acknowledged(ack):
                raise _watch_fault("scroll_delivery_unverified")
            # The controller has acknowledged the one allowed dispatch. Any
            # failure while settling or obtaining the post-gesture frame is
            # terminal; replaying this proposal could double-apply a scroll.
            await self._await_bounded(asyncio.sleep(SCROLL_SETTLE_SECONDS), started)
            self._check_stop()
            if locate:
                return await self._observe_locate(started, baseline, original_selected,
                                                  screen_deadline=screen_deadline)
            return await self._observe(started, baseline, original_selected,
                                       screen_deadline=screen_deadline)
        except asyncio.TimeoutError as exc:
            raise _watch_fault("scroll_delivery_unverified") from exc
        except (_CatalogProblem, asyncio.CancelledError):
            raise
        except Exception as exc:
            if (getattr(exc, "petal_scroll_not_dispatched", False) is True
                    and (getattr(exc, "code", None) or str(exc)) in SCREEN_GATE_CODES):
                raise
            raise _watch_fault("scroll_delivery_unverified") from exc

    async def _publish_progress(self, accumulator, *, state, reason, pages,
                                started=None):
        accumulator.value.update(state=state, reason=reason, page_count=pages,
                                 updated_at=self.clock())
        accumulator.update_coverage({**self.coverage.summary(),
            'views':self.coverage.views, 'pages_seen':pages,
            'scan_id':accumulator.value.get('scan_id'),'evidence_at':self.clock()})
        snapshot = accumulator.snapshot()
        self.last_catalog = deepcopy(snapshot)
        await self._emit(snapshot, started)

    def _note_scan_stop(self, reason, phase, pages):
        """Remember only the first cause, phase and page of a stopped scan."""

        if self._scan_stop is None:
            self._scan_stop = dict(reason=reason, phase=phase, page=int(pages))

    async def _publish_scan_stop(self, restore_result):
        """Publish the stop record as closed codes and small integers only."""

        stop = self._scan_stop
        if stop is None:
            return
        diagnostics = {"scan_stop_reason": stop["reason"], "scan_stop_phase": stop["phase"],
                       "scan_stop_page": stop["page"], "scan_restore_result": restore_result,
                       "scan_restore_gestures": int(self._restore_gestures)}
        if self._low_stock_trigger is not None and stop["reason"] in {"scan_low_stock", "scan_refused"}:
            kind, value = self._low_stock_trigger
            diagnostics.update(scan_low_stock_source=kind, scan_low_stock_value=value)
        try:
            value = self.publish({"type": "status", "state": "waiting",
                                  "reason": "catalog_scan_stopped", "diagnostics": diagnostics})
            if inspect.isawaitable(value):
                await asyncio.wait_for(value, timeout=IO_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A lost diagnostic must not change the scan result.
            pass

    async def _restore_source(self, started, baseline, source):
        """Read-only bounded return to the planted source after a stopped scan.

        Uses the scan-context locate (row-sized budget, gesture cap, one
        reversal) instead of a single gesture, so a source several pages
        away is found again. No tap is possible on this path and an
        uncertain gesture is still terminal, never replayed.
        """

        frame = self.last_frame
        if not isinstance(frame, dict):
            return False
        if _selected(frame) == source:
            return True
        before = self._gestures
        self._scan_context = (started, baseline, source)
        try:
            restored = await self.locate(source, source, baseline,
                                         reserve=self._source_reserve)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = getattr(exc, "reason", None) or str(exc)
            if reason == "header_mismatch":
                reason = "catalog_header_mismatch"
            elif reason in {"selected_mismatch", "selected_ambiguous"}:
                reason = "unexpected_selection_change"
            if reason in {"scroll_delivery_unverified", "unexpected_selection_change",
                          "catalog_header_mismatch"}:
                self._restore_terminal_reason = reason
            return False
        finally:
            self._scan_context = None
            self._restore_gestures += max(0, self._gestures - before)
        if isinstance(restored, LocateResult) and restored.status == "found":
            return True
        return isinstance(self.last_frame, dict) and _selected(self.last_frame) == source

    async def _capture_page(self, first, started, baseline, original_selected,
                            accumulator, pages, seen_pages, *, source_observer=None):
        if source_observer is not None:
            original_selected = source_observer(first)
        deadline = self.monotonic() + PAGE_CAPTURE_SECONDS
        key = _page_key(first)
        if key is None:
            raise _CatalogProblem("page_geometry_invalid")
        for retry in range(PAGE_MAX_RETRIES + 1):
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                raise _CatalogProblem("page_changed_during_capture")
            second = await self._observe(started, baseline, original_selected,
                                         timeout=min(IO_TIMEOUT_SECONDS, remaining))
            if source_observer is not None:
                original_selected = source_observer(second)
            next_key = _page_key(second)
            changed, delta, before, after = _page_difference(key, next_key)
            stable = _same_page(key, next_key)
            # Numeric/boolean evidence only; no screenshots or raw OCR text.
            payload = {"type": "status", "state": "waiting",
                "reason": "catalog_page_settling" if stable else "catalog_page_retry",
                "diagnostics": {"scan_phase": "page_stable" if stable else "page_settling",
                    "scan_page": pages + 1, "scan_retry": retry,
                    "scan_max_retries": PAGE_MAX_RETRIES,
                    "scan_frame_names_changed": changed,
                    "scan_frame_max_y_delta": round(delta, 6),
                    "scan_frame_count_before": before, "scan_frame_count_after": after}}
            payload['diagnostics']['scan_scrollbar'] = dict(second['catalog'].get('scrollbar', {}))
            await self._await_bounded(self.publish(payload), started)
            if stable:
                break
            if retry == PAGE_MAX_RETRIES:
                raise _CatalogProblem("page_changed_during_capture")
            # Discard the unmatched evidence; the next pair must be consecutive.
            # No extra scroll/tap occurs while waiting for a stable page.
            first, key = second, next_key
            await self._await_bounded(asyncio.sleep(PAGE_RETRY_SECONDS), started)
        if not any(_same_page(key, seen) for seen in seen_pages):
            seen_pages.add(_page_key(second))
            pages += 1
        accumulator.record_view(_inventory_frame(first), _inventory_frame(second), page_index=max(0,pages-1))
        self.coverage.observe(_coverage_frame(first,second), max(0,pages-1))
        for name,(row,column) in self.coverage.positions.items():
            if name in accumulator.entries and name in second['catalog']['cards']:
                accumulator.entries[name]['location'] = dict(
                    page_index=max(0,pages-1),view_rank=row,row=row,column=column,
                    label_y=second['catalog']['cards'][name]['tap'][1],
                    neighbor_names=[n for n in second['catalog']['cards'] if n != name][:4],
                    scan_id=accumulator.value.get('scan_id'),evidence_at=second['observed_at'])
        await self._publish_progress(accumulator, state="scanning",
                                     reason="page_observed", pages=pages,
                                     started=started)
        return second, pages

    async def scan(self, scan_id, *, reserve=0, reserves=None):
        """Scan the catalog with bounded scrolls and two-frame inventory proof."""
        started = self.monotonic()
        self._source_reserve = _reserve(reserve)
        if isinstance(reserves, dict):
            self._source_reserves = {
                name: _reserve(value) for name, value in reserves.items()
                if flower_name(name) is not None
            }
        else:
            self._source_reserves = {}
        self._scan_refuse = False
        self._restore_terminal_reason = None
        self._low_stock_trigger = None
        self._scan_stop = None
        self._restore_gestures = 0
        self._identity_signatures = []
        self._inventory_only = True
        accumulator = CatalogAccumulator(scan_id, self.clock())
        self.last_catalog = accumulator.snapshot()
        self.last_frame = None
        self._gestures = 0
        self._last_observed_at = None
        self._active_time_limit = MAX_SCAN_SECONDS
        self._active_gesture_limit = MAX_PAGES
        self._expected_planting = None
        self.coverage = CatalogCoverage()
        pages, seen_pages = 0, set()
        baseline = None
        original_selected = None
        phase = "seeking_top"
        try:
            await self._publish_progress(accumulator, state="scanning",
                                         reason="seeking_top", pages=0,
                                         started=started)
            first = await self._observe(started, None, None)
            baseline = _header_signature(first)
            original_selected = _selected(first)
            self._source_reserve = self._source_reserves.get(
                original_selected, _reserve(reserve))
            # A stopped scan can leave the selected bottle offscreen. Seek
            # the top using only fresh catalog/gutter/header evidence; learn
            # its identity when the unique highlight becomes visible. This
            # never permits a flower tap or relaxes the fixed-header gate.
            def discover_source(frame):
                nonlocal original_selected
                selected = _selected(frame)
                if original_selected is None and flower_name(selected) is not None:
                    original_selected = selected
                    self._source_reserve = self._source_reserves.get(
                        original_selected, _reserve(reserve))
                return original_selected
            self._expected_planting = first["menu"]["planting"]
            low_stock = self._scan_low_stock(first)
            if not low_stock and self._scan_refused_for_reserve(first):
                # Refuse a long inventory traversal while the source is inside
                # the lead needed for recovery. This is still read-only and
                # leaves the existing frame as the authoritative evidence.
                self._scan_refuse = True
                low_stock = True

            # Stable geometry plus an independent scrollbar edge prove the
            # boundary. An accepted but ineffective gesture cannot prove it.
            current = first
            previous = _page_key(current)
            duplicate = 0
            top_proved = False
            while not top_proved and not low_stock:
                current = await self._scroll(current, "up", started, baseline,
                                             original_selected)
                discover_source(current)
                low_stock = self._scan_low_stock(current)
                if low_stock:
                    break
                key = _page_key(current)
                previous, duplicate = _edge_progress(previous, key, duplicate)
                top_proved = duplicate >= 2
                bar=current['catalog'].get('scrollbar',{})
                if top_proved and bar.get('valid') is True and bar.get('at_top') is not True:
                    raise _CatalogProblem('scroll_not_moving')
            bar=current['catalog'].get('scrollbar',{})
            self.coverage.top = top_proved and bar.get('valid') is True and bar.get('at_top') is True
            if not low_stock:
                current, pages = await self._capture_page(
                    current, started, baseline, original_selected,
                    accumulator, pages, seen_pages, source_observer=discover_source)
                discover_source(current)
                # The scrollbar can fade/bounce in the first post-gesture
                # frame. Use the settled capture, not that transient frame,
                # together with the already-proved no-movement edge streak.
                bar = current['catalog'].get('scrollbar', {})
                if top_proved and bar.get('valid') is True and bar.get('at_top') is not True:
                    raise _CatalogProblem('scroll_not_moving')
                self.coverage.top = top_proved and bar.get('valid') is True and bar.get('at_top') is True
                low_stock = self._scan_low_stock(current)

            # Traverse down until two unchanged geometry results after scrolls
            # prove the bottom. Every page still receives two fresh captures.
            if not low_stock:
                phase = "traversing"
            previous = _page_key(current)
            duplicate = 0
            bottom_proved = False
            while not bottom_proved and not low_stock:
                current = await self._scroll(current, "down", started, baseline,
                                             original_selected)
                discover_source(current)
                low_stock = self._scan_low_stock(current)
                if low_stock:
                    break
                current, pages = await self._capture_page(
                    current, started, baseline, original_selected,
                    accumulator, pages, seen_pages, source_observer=discover_source)
                discover_source(current)
                # Compare settled pages, never the transient first frame after a drag.
                key = _page_key(current)
                previous, duplicate = _edge_progress(previous, key, duplicate)
                low_stock = self._scan_low_stock(current)
                bottom_proved = duplicate >= 2
                bar=current['catalog'].get('scrollbar',{})
                if bottom_proved and bar.get('valid') is True and bar.get('at_bottom') is not True:
                    raise _CatalogProblem('scroll_not_moving')
                if not low_stock and not bottom_proved and pages >= MAX_PAGES:
                    raise _ScanLimit()
            bar=current['catalog'].get('scrollbar',{})
            self.coverage.bottom = bottom_proved and bar.get('valid') is True and bar.get('at_bottom') is True

            if low_stock:
                self._note_scan_stop("scan_refused" if self._scan_refuse else "scan_low_stock",
                                     phase, pages)
            if original_selected is None:
                raise _CatalogProblem("scan_low_stock" if low_stock else "selected_unknown")
            phase = "restoring"

            # Reuse the same bounded budget and the public locate contract for
            # reverse search.  Equal target/source means "restore source" and
            # selects the reverse direction without tapping it.
            await self._publish_progress(accumulator,state='scanning',reason='restoring_source',
                                         pages=pages,started=started)
            self._scan_context = (started, baseline, original_selected)
            self._restoration_evidence = [accumulator, pages, seen_pages]
            restore_before = self._gestures
            try:
                # When the source is still the uniquely selected flower, the
                # fresh frame already proves restoration. Do not run the
                # public action-safe locate path merely because its card is
                # outside the tap band: scan restoration never taps it.
                if (isinstance(self.last_frame, dict)
                        and _selected(self.last_frame) == original_selected):
                    restored = None
                else:
                    try:
                        restored = await self.locate(
                            original_selected, original_selected, baseline,
                            reserve=self._source_reserve)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # WatchFault and uncertain delivery are safety
                        # terminal; never attempt a compensating gesture.
                        raise
            finally:
                self._scan_context = None
                self._restore_gestures = max(0, self._gestures - restore_before)
                pages = self._restoration_evidence[1]
                self._restoration_evidence = None
            restored_ok = (isinstance(restored, LocateResult)
                           and restored.status == "found")
            # Restoration is read-only identity proof, not a tap proposal. If
            # locate ended on a fresh frame whose unique highlight still
            # identifies the source, accept that frame even when its card is
            # outside the action band. The public LocateResult contract still
            # requires ``found.frame`` to be action_safe; this exception stays
            # inside scan's internal restore path.
            if (not restored_ok and isinstance(self.last_frame, dict)
                    and _selected(self.last_frame) == original_selected):
                restored_ok = True
            if not restored_ok:
                raise _CatalogProblem("catalog_restore_unverified")
            current = self.last_frame
            self.last_frame = current
            await self._publish_scan_stop("restored")
            if low_stock:
                accumulator.value.update(state="partial", reason="scan_low_stock")
                await self._publish_progress(accumulator, state="partial",
                                             reason="scan_low_stock", pages=pages,
                                             started=None)
                return deepcopy(self.last_catalog)
            covered = self.coverage.summary()['complete']
            state, reason = ('complete','scan_complete') if covered else ('partial','coverage_unresolved')
            accumulator.value.update(state=state, reason=reason)
            await self._publish_progress(accumulator, state=state,
                                         reason=reason, pages=pages,
                                         started=started)
            return deepcopy(self.last_catalog)
        except asyncio.CancelledError:
            # Do not swallow cancellation.  The worker owns prompt stop and
            # can publish its terminal state after the task has been cancelled.
            raise
        except _CatalogProblem as exc:
            reason = exc.reason
            # Keep the first cause even when restoration later fails; the
            # final reason alone used to hide it behind selected_flower_offscreen.
            self._note_scan_stop(reason, phase, pages)
            safety_reasons = {
                "scroll_unsafe", "scroll_unacknowledged", "scroll_delivery_unverified",
                "screen_unverified", "freshness_failed", "header_mismatch",
                "header_conflict", "selected_mismatch", "selected_ambiguous",
                "planting_state_changed",
            }
            restore_result = "skipped_safety"
            if (reason not in safety_reasons and original_selected is not None
                    and baseline is not None):
                self._restore_terminal_reason = None
                recovered = await self._restore_source(
                    started, baseline, original_selected)
                restore_result = "restored" if recovered else "failed"
                if not recovered:
                    reason = (self._restore_terminal_reason
                              or "selected_flower_offscreen")
            await self._publish_scan_stop(restore_result)
            accumulator.value.update(state="partial", reason=reason)
            try:
                await self._publish_progress(accumulator, state="partial",
                                             reason=reason, pages=pages,
                                             started=None)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.last_catalog = deepcopy(accumulator.snapshot())
            return deepcopy(self.last_catalog)
        except Exception as exc:
            # Keep the error class and code locations, never raw exception
            # text, screenshot contents, endpoints or credentials.
            locations = [f"{entry.name}:{entry.lineno}" for entry in traceback.extract_tb(exc.__traceback__)]
            logging.getLogger(__name__).error('catalog scan failed: %s at %s',
                type(exc).__name__, ' > '.join(locations))
            reason = "scan_failed"
            closed_reason = str(exc) if str(exc) in {
                "scroll_delivery_unverified", "unexpected_selection_change",
                "catalog_header_mismatch",
            } else None
            self._note_scan_stop(closed_reason or "scan_failed", phase, pages)
            restore_result = "skipped_safety"
            if closed_reason is not None:
                reason = closed_reason
            elif original_selected is not None and baseline is not None:
                self._restore_terminal_reason = None
                recovered = await self._restore_source(
                    started, baseline, original_selected)
                restore_result = "restored" if recovered else "failed"
                if not recovered:
                    reason = (self._restore_terminal_reason
                              or "selected_flower_offscreen")
            await self._publish_scan_stop(restore_result)
            accumulator.value.update(state="partial", reason=reason)
            try:
                await self._publish_progress(accumulator, state="partial",
                                             reason=reason, pages=pages,
                                             started=None)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.last_catalog = deepcopy(accumulator.snapshot())
            return deepcopy(self.last_catalog)

    async def locate(self, target, source, signature, *, reserve=0, budget_rows=None,
                     target_reserve=None, source_guard=True):
        """Locate a target with a dynamic, fail-closed read-only budget.

        ``reserve`` protects the currently planted source. ``target_reserve``
        protects the target and defaults to the same value for the common
        queue-wide reserve case. The returned frame is still ephemeral and is
        suitable for a single caller-owned tap proposal only when ``status``
        is ``"found"``.
        """

        same_identity = target == source
        valid_signature = _header_signature({"catalog": {
            "header_signature": signature}}) is not None
        if (flower_name(target) is None or flower_name(source) is None
                or not valid_signature):
            return LocateResult("transient", None, {}, 0, 0.0, None)

        source_reserve = _reserve(reserve)
        target_reserve_value = (source_reserve if target_reserve is None
                                else _reserve(target_reserve))
        context = self._scan_context
        budget = self._locate_budget(target, source, budget_rows)
        attempt_started = self.monotonic()
        self._locate_started = attempt_started
        self._locate_observed = {}
        self._source_reserve = source_reserve
        self._target_reserve = target_reserve_value
        self._locate_gesture_start = self._gestures

        if context is None:
            # A runtime reused after scan must regain the full action-quality
            # observer. The index is a direction hint, never permission to tap.
            self._inventory_only = False
            self._identity_signatures = []
            started = attempt_started
            self._gestures = 0
            self._locate_gesture_start = 0
            self._last_observed_at = None
            previous_time_limit = self._active_time_limit
            previous_gesture_limit = self._active_gesture_limit
            previous_expected_planting = self._expected_planting
            previous_deadline = self._locate_deadline
            self._active_time_limit = budget
            self._active_gesture_limit = MAX_LOCATE_GESTURES
            self._locate_deadline = attempt_started + budget
            self._expected_planting = None
            baseline = list(signature)
        else:
            started, baseline, context_source = context
            if context_source != source:
                return self._locate_result("transient")
            previous_time_limit = self._active_time_limit
            previous_gesture_limit = self._active_gesture_limit
            previous_expected_planting = self._expected_planting
            previous_deadline = self._locate_deadline
            # Locate shares the scan deadline but cannot consume more than its
            # row-sized target budget or its own gesture cap.
            shared_deadline = self.monotonic() + budget
            if previous_deadline is not None:
                shared_deadline = min(shared_deadline, previous_deadline)
            self._locate_deadline = shared_deadline
            self._active_gesture_limit = min(
                previous_gesture_limit,
                self._gestures + MAX_LOCATE_GESTURES,
            )
            self._locate_gesture_start = self._gestures

        was_locate_active = self._locate_active
        self._locate_active = True
        direction = None
        try:
            frame = await self._observe_locate(started, baseline, source)
            if self._expected_planting is None:
                self._expected_planting = frame["menu"]["planting"]
            # Scan's equal-identity restoration only scrolls the planted
            # source back into view and can never tap. It must not stop on a
            # low or unreadable source count: a scan that stopped for low
            # stock is exactly when the watcher needs the source visible to
            # switch. Public locates keep the reserve guard.
            # ``source_guard=False`` is the idle queue pre-selection: the
            # source is not planting, so its count cannot fall during locate.
            restore_identity = same_identity and self._scan_context is not None
            skip_source_gate = restore_identity or not source_guard
            source_count = None if skip_source_gate else self._source_low(frame, source)
            if not skip_source_gate and source_count is None:
                return self._locate_result("transient", direction=direction)
            if not skip_source_gate and source_count <= source_reserve + LOCATE_SOURCE_BUFFER:
                return self._locate_result("source_low", direction=direction)

            seen = set()
            direction = self._indexed_direction(target, frame) or (
                'up' if same_identity else 'down')
            reversed_once = False
            duplicate = 0
            edge_anchor = None
            while True:
                self._check_stop()
                try:
                    self._remaining(started)
                except _ScanLimit:
                    return self._locate_result("budget_exhausted", direction=direction)

                # Source/header reserve guard runs before target evaluation and
                # before every possible gesture, including a target already on
                # the current page.
                if not skip_source_gate:
                    source_count = self._source_low(frame, source)
                    if source_count is None:
                        return self._locate_result("transient", direction=direction)
                    if source_count <= source_reserve + LOCATE_SOURCE_BUFFER:
                        return self._locate_result("source_low", direction=direction)

                key = _page_key(frame)
                if key is None:
                    return self._locate_result("transient", direction=direction)

                cards = frame.get("catalog", {}).get("cards", {})
                card = cards.get(target) if isinstance(cards, dict) else None
                visible = isinstance(card, dict)
                count = _card_count(card)
                if visible and count is not None and not same_identity:
                    if count == 0:
                        return self._locate_result("target_empty", direction=direction)
                    if count < target_reserve_value + SWITCH_THRESHOLD + MIN_USEFUL_EXTRA:
                        return self._locate_result("target_low", direction=direction)

                selected = _selected(frame)
                source_ok = (selected == source
                             or (not same_identity and selected is None))
                # Every ordinary/public ``found`` result carries one fresh
                # action frame. Scan's internal equal-identity restoration is
                # read-only and never hands its frame to a tap proposal; it
                # may therefore accept a selected source card outside the tap
                # band so restoration can finish without an extra gesture.
                if (source_ok and visible and count is not None
                        and (_card_is_usable(card) or restore_identity)):
                    # Observation freshness (15 s) is sufficient for counts,
                    # but a caller may only use action geometry for 5 s. Take
                    # one fresh read before exposing a tap-capable result;
                    # no gesture is issued by this refresh.
                    if self.clock() - frame["observed_at"] > ACTION_FRESH_SECONDS:
                        frame = await self._observe_locate(started, baseline, source)
                        continue
                    return self._locate_result("found", frame=frame,
                                               direction=direction)

                # A visible card outside the action band is still a positive
                # location. Scroll it toward the middle of the safe band;
                # treating it as a miss would walk past nearby specials.
                if visible:
                    y = _card_y(card)
                    if y is not None:
                        if y < .50:
                            direction = "up"
                        elif y > .89:
                            direction = "down"
                        elif card.get("action_safe") is not True:
                            direction = "up" if y < .695 else "down"

                if duplicate >= 2:
                    if not reversed_once:
                        direction = 'up' if direction == 'down' else 'down'
                        reversed_once = True
                        seen = set()
                        duplicate = 0
                        edge_anchor = None
                        continue
                    return self._locate_result("not_found", direction=direction)

                marker = (direction, key)
                if marker in seen and duplicate == 0:
                    if not reversed_once:
                        direction = 'up' if direction == 'down' else 'down'
                        reversed_once = True
                        seen = set()
                        duplicate = 0
                        edge_anchor = None
                        continue
                    return self._locate_result("not_found", direction=direction)
                seen.add(marker)
                if self._gestures >= self._active_gesture_limit:
                    return self._locate_result("budget_exhausted", direction=direction)
                prior_key = key
                try:
                    frame = await self._scroll(frame, direction, started, baseline,
                                               source, locate=True)
                except _CatalogProblem as exc:
                    if exc.reason in {"scroll_unacknowledged", "scroll_delivery_unverified"}:
                        raise _watch_fault("scroll_delivery_unverified") from exc
                    if exc.reason == "unexpected_selection_change":
                        raise _watch_fault("unexpected_selection_change") from exc
                    if exc.reason in {"catalog_header_mismatch", "header_mismatch"}:
                        raise _watch_fault("catalog_header_mismatch") from exc
                    if exc.reason in {"header_conflict", "transient"}:
                        return self._locate_result("transient", direction=direction)
                    if exc.reason == "screen_unverified":
                        return self._locate_result("transient", direction=direction)
                    if exc.reason in {"scan_limit", "freshness_failed"}:
                        return self._locate_result("budget_exhausted", direction=direction)
                    raise
                except asyncio.TimeoutError as exc:
                    # A timeout after the controller dispatched a scroll is an
                    # unknown delivery. Never replay that gesture.
                    raise _watch_fault("scroll_delivery_unverified") from exc
                next_key = _page_key(frame)
                edge_anchor, duplicate = _edge_progress(
                    prior_key if edge_anchor is None else edge_anchor, next_key, duplicate)
        except asyncio.CancelledError:
            raise
        except _CatalogProblem as exc:
            if exc.reason in {"selected_mismatch", "selected_ambiguous",
                              "unexpected_selection_change"}:
                raise _watch_fault("unexpected_selection_change") from exc
            if exc.reason == "catalog_header_mismatch":
                raise _watch_fault("catalog_header_mismatch") from exc
            if exc.reason in {"header_conflict", "transient", "screen_unverified",
                              "freshness_failed", "planting_state_changed"}:
                return self._locate_result("transient", direction=direction)
            if exc.reason in {"scan_limit", "page_geometry_invalid"}:
                return self._locate_result("budget_exhausted", direction=direction)
            return self._locate_result("transient", direction=direction)
        except asyncio.TimeoutError:
            return self._locate_result("transient", direction=direction)
        finally:
            self._locate_active = was_locate_active
            self._active_time_limit = previous_time_limit
            self._active_gesture_limit = previous_gesture_limit
            self._expected_planting = previous_expected_planting
            self._locate_deadline = previous_deadline

    def _indexed_direction(self, target, frame):
        """Saved logical ranks choose a search direction, never a tap point."""
        ranks = {}
        for entry in self.index.get('entries',[]):
            if not isinstance(entry,dict):
                continue
            loc = entry.get('location')
            if isinstance(loc,dict) and type(loc.get('view_rank',loc.get('row'))) is int:
                ranks[entry.get('id')] = loc.get('view_rank',loc.get('row'))
        row = ranks.get(target)
        visible = [ranks[n] for n in frame.get('catalog',{}).get('cards',{}) if n in ranks]
        if row is None or not visible:
            return None
        return 'up' if row < min(visible) else 'down' if row > max(visible) else None
