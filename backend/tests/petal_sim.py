"""Stateful offline simulator for the petal catalog loop (no device, no OCR).

``ScrollingCatalogPhone`` is the *screen*: a three-column flower catalog in
menu order that scrolls by the requested drag distance, drains the planted
flower on a fake clock and changes selection when a tap lands on a card.  The
phone object handed to ``PetalWatch`` is the REAL ``PetalDevice`` from
scripts/petal_device_control.py talking to a fake WDA client, so every
production gate (5 s freshness, view_epoch, queue revision, catalog geometry,
gutter, tap band, header proof, disable-on-uncertain-delivery) runs unchanged.
Only screenshot+OCR is replaced: ``observe_catalog`` returns frames in the
``petal_catalog_probe.observe_catalog`` shape built from the true screen state.

The simulator independently enforces the loop safety contract on every gesture
that reaches it and records each breach in ``violations`` (scenario tests
assert it stays empty).  ``SimRun`` assembles controls/queue/catalog and the
publish/terminal mapping exactly like scripts/petal_watch_worker.py and runs
the production ``PetalWatch`` (which builds the production ``CatalogRuntime``).

No real sleeps, device, OCR helper, GPS, app control or ~/.locwarp access.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import random
import sys
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
BACKEND = TESTS.parent
SCRIPTS = BACKEND.parent / "scripts"
for _path in (str(BACKEND), str(SCRIPTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import petal_device_control  # noqa: E402
from petal_device_control import MAX_CATALOG_SCROLL_DELTA, PetalDevice  # noqa: E402
from petal_controller_transport import ControllerFault  # noqa: E402
from petal_select_smoke import GAME  # noqa: E402
from petal_catalog_probe import (  # noqa: E402
    ACTION_Y_MAX, ACTION_Y_MIN, BACK_OVERLAY, COL_X, LABEL_Y_MAX, LABEL_Y_MIN,
    ROW_GAP, _coverage)
from core import petal_catalog_runtime as runtime_module  # noqa: E402
from core import petal_watch as watch_module  # noqa: E402
from core.petal_catalog import (ORDINARY, default_queue, empty_catalog,  # noqa: E402
                                flower_name, sanitize_catalog, validate_queue)
from petal_watch_worker import worker_event
from core.petal_watch import PetalWatch, WatchFault  # noqa: E402

_real_sleep = asyncio.sleep

# Screen geometry (normalized screenshot coordinates).  Row spacing, visible
# label range, tap band, columns and back-button overlay come from the probe.
TOP_Y = .55               # label y of row 0 with the catalog at its top
BOTTOM_Y = .80            # label y of the last row with the catalog at its bottom
CONTENT_TOP = .30         # PetalDevice CATALOG_CONTENT_REGION top; above is header/play button
SCROLL_REGION = (.032, .55, .048, .84)   # pixel-proven left gutter, as the parser reports it
SHEET_Y = .235
SCREEN_POINTS = (393, 852)
# Time model (seconds of FakeClock time).
CAPTURE_SECONDS = .4      # observed_at is the capture start, like observe_catalog_base
OCR_SECONDS = 1.4         # full catalog OCR + refinements
NAVIGATION_OCR_SECONDS = 1.1
GATE_SECONDS = .03        # one WDA GET (/status, /wda/locked, /wda/activeAppInfo)
TAP_SECONDS = .1
SCREENSHOT_TIMEOUT = 8    # observe_catalog_base wait_for(get_screenshot(), 8)
REQUEST_TIMEOUT = 8       # petal_select_smoke.request wait_for(..., 8)
DRAIN_PER_SECOND = .1     # contract CONSUMPTION_PER_SECOND (~6 petals/min)
ACTION_MAX_AGE = 5.0

# scripts/petal_watch_worker.py run(): reasons reported verbatim when the
# exception is not a WatchFault/ControllerFault.  Keep in sync.
WORKER_KNOWN_REASONS = frozenset({
    "device_locked_or_unknown", "active_app_mismatch", "existing_session_do_not_replace",
    "uncalibrated_screen", "identity_mismatch", "cleanup_unverified"})
WORKER_PASSTHROUGH = frozenset({"catalog", "queue_applied", "inventory"})

_SPECIES = ("洋桔梗", "雞冠花", "金魚草", "鸚鵡鬱金香", "扶桑花", "繡球花", "風鈴草",
            "週年紀念玫瑰", "蝴蝶蘭", "睡蓮", "三色堇", "鬱金香", "玫瑰", "百合", "康乃馨",
            "波斯菊", "大理花", "牽牛花", "菊花", "櫻花", "向日葵")


def default_catalog():
    """89 names in menu order: 4 ordinary colours first, then 85 specials (30 rows x 3)."""
    names = [*ORDINARY, *(f"{colour}色{species}" for species in _SPECIES for colour in "白黃紅藍"), "粉蝶花"]
    assert len(names) == 89 and len(set(names)) == 89 and all(flower_name(n) for n in names)
    return names


def bottle_signature(name):
    """Deterministic 48-value fixed-bottle signature; distinct flowers never match."""
    rng = random.Random(f"bottle:{name}")
    return [float(rng.randrange(20, 230)) for _ in range(48)]


class SimClock:
    """Wall + monotonic fake clock; doubles as the ``time`` module for patched code."""

    def __init__(self, start=1_800_000_000.0):
        self.wall = float(start)
        self.mono = 5000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def perf_counter(self):
        return self.mono

    def advance(self, seconds):
        if type(seconds) in (int, float) and math.isfinite(seconds) and seconds > 0:
            self.wall += seconds
            self.mono += seconds


class _SimAsyncio:
    """Module-level ``asyncio`` stand-in: production sleeps advance the fake clock."""

    def __init__(self, sim):
        self._sim = sim

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, seconds, result=None):
        await self._sim.sleep(seconds)
        return result


class _SimTask:
    def done(self):
        return False

    def cancelled(self):
        return False


class _SimWda:
    """Fake WDA client: ``petal_select_smoke.request`` calls ``_request_json``."""

    def __init__(self, sim):
        self.sim = sim

    async def _request_json(self, method, path, payload=None):
        return await self.sim._wda(method, path, payload)


class SimDevice(PetalDevice):
    """The production PetalDevice; overrides only record which frame a gesture used."""

    def __init__(self, sim):
        super().__init__(_SimWda(sim), "sim-session", None, Path("sim-ocr"), _SimTask())
        self.sim = sim

    async def _intent(self, kind, frame, target, source, call):
        self.sim._intent = dict(kind=kind, frame=frame, target=target, source=source)
        try:
            return await call()
        finally:
            self.sim._intent = None

    async def tap_label(self, reading, *, target, source):
        return await self._intent("tap", reading, target, source,
                                  lambda: PetalDevice.tap_label(self, reading, target=target, source=source))

    async def tap_catalog_label(self, frame, target, source, *, idle=False):
        return await self._intent("tap", frame, target, source,
                                  lambda: PetalDevice.tap_catalog_label(self, frame, target, source, idle=idle))

    async def scroll_catalog(self, frame, direction):
        return await self._intent("scroll", frame, direction, None,
                                  lambda: PetalDevice.scroll_catalog(self, frame, direction))

    def _forbidden(name):
        async def call(self, *args, **kwargs):
            self.sim._violate("forbidden_action", action=name)
            raise RuntimeError("forbidden_in_simulator")
        return call

    # Menu navigation, planting control and notices are never automatic.
    open_menu = _forbidden("open_menu")
    expand_sheet = _forbidden("expand_sheet")
    reveal_four_colors = _forbidden("reveal_four_colors")
    set_planting = _forbidden("set_planting")
    handle_start_notice = _forbidden("handle_start_notice")
    del _forbidden


class ScrollingCatalogPhone:
    """True screen state plus fault injection and safety bookkeeping.

    Layout: ``names`` in menu order, 3 per row; row 0's label sits at TOP_Y at
    the top of the list, the last row's at BOTTOM_Y at the bottom.  Labels in
    LABEL_Y_MIN..LABEL_Y_MAX are readable (~2.5 rows); only cards with tap y in
    ACTION_Y_MIN..ACTION_Y_MAX that are clear of the back button are
    ``action_safe`` (~1.6 rows).

    Faults: ``fail_header`` (header OCR conflict for N frames), ``drift_signature``,
    ``lose_capture``, ``lock_screen``, ``fail_scroll`` (uncertain scroll delivery),
    ``wrong_tap`` (lands on the neighbour), ``user_select`` / ``add_petals`` /
    ``refill_on_leave`` (player actions); absent entries and empty/low targets
    come from ``names``/``counts`` and ``catalog_snapshot(extra=...)``.

    Enforced on every gesture that reaches the screen (``violations``): frame
    at most 5 s old and captured since the last gesture, a tap only on the
    intended, action_safe card inside the tap band, at most one tap per
    verified switch, nothing after an uncertain delivery / disabled actions /
    a terminal state / stop, scrolls only in the edge gutter and <= .20 screen,
    no planting/menu/notice control, and (``enforce_reserve``) the planted
    flower never drops below its queue reserve.
    """

    def __init__(self, names=None, *, counts=None, default_count=120, selected=None,
                 planting=True, offset=0.0, top_row=None, drain=DRAIN_PER_SECOND,
                 clock=None, refill_on_leave=None, badge_clip_y=None):
        self.names = list(default_catalog() if names is None else names)
        if (len(set(self.names)) != len(self.names) or len(self.names) < 2
                or not all(flower_name(name) for name in self.names)):
            raise ValueError("invalid simulated catalog")
        self.rows = math.ceil(len(self.names) / 3)
        self.counts = {name: default_count for name in self.names}
        self.counts.update(counts or {})
        self.selected = selected or self.names[0]
        self.planting = bool(planting) and self.counts[self.selected] > 0
        self.clock = clock or SimClock()
        self.drain = drain
        self.max_offset = max(0.0, TOP_Y + (self.rows - 1) * ROW_GAP - BOTTOM_Y)
        self.offset = self._clamp(offset)
        if top_row is not None:
            self.scroll_to_row(top_row)
        self.refill_on_leave = refill_on_leave   # (petals, delay): user collects petals for a flower the watcher left
        self.badge_clip_y = badge_clip_y         # optional: badges of cards above this label y are unreadable
        self.reserves = {}
        self.enforce_reserve = True
        self.screen_epoch = 0
        self.device = SimDevice(self)
        self.device.observe = lambda path: self.observe_catalog(path)
        self.device.observe_catalog = lambda path: self.observe_catalog(path)
        self.device.observe_catalog_inventory = lambda path: self.observe_catalog(path, kind="inventory")
        self.device.observe_catalog_navigation = lambda path: self.observe_catalog(path, kind="navigation")
        self.harness = None
        self.violations, self.taps, self.scrolls, self.selections, self.log = [], [], [], [], []
        self.first_safe = {}          # flower -> sim time a frame first showed it action_safe
        self.max_offset_seen = self.offset
        self.observe_count = 0
        self.max_observes = 20000
        self.terminal = False
        self._intent = None
        self._captures = {}
        self._timeline = []
        self._watchers = []
        self._seq = 0
        self._carry = 0.0
        self._settled_at = self.clock.time()
        self._below_reserve = set()
        self._tap_outstanding = None
        self._uncertain_delivery = False
        # Faults
        self._header_conflict = None
        self._signature_drift = None
        self._capture_loss = []
        self._locked = []
        self._scroll_failures = {}
        self._wrong_taps = 0
        self.faults_used = []

    # ----- geometry -------------------------------------------------------
    def _clamp(self, offset):
        return min(self.max_offset, max(0.0, float(offset)))

    def row_of(self, name):
        return self.names.index(name) // 3

    def column_of(self, name):
        return self.names.index(name) % 3

    def row_y(self, row, offset=None):
        return TOP_Y + row * ROW_GAP - (self.offset if offset is None else offset)

    def label_y(self, name):
        return self.row_y(self.row_of(name))

    def visible(self, name):
        return name in self.names and LABEL_Y_MIN <= self.label_y(name) <= LABEL_Y_MAX

    @staticmethod
    def _safe(column, y):
        x = COL_X[column]
        label = (x - .11, y - .024, x + .11, y + .024)
        behind_back = (label[0] < BACK_OVERLAY[2] and BACK_OVERLAY[0] < label[2]
                       and label[1] < BACK_OVERLAY[3] and BACK_OVERLAY[1] < label[3])
        clipped = label[1] < .36 or label[3] > .985
        return ACTION_Y_MIN <= y <= ACTION_Y_MAX and not behind_back and not clipped

    def action_safe(self, name):
        return self.visible(name) and self._safe(self.column_of(name), self.label_y(name))

    @staticmethod
    def _bbox(x, y):
        return [max(.05, x - .15), max(.30, y - .17), min(.95, x + .15), min(.99, y + .035)]

    def visible_names(self):
        return [name for name in self.names if self.visible(name)]

    def scroll_to_row(self, row, y=TOP_Y):
        """Test setup only: put ``row``'s label at screen ``y`` (clamped to the list)."""
        self.offset = self._clamp(TOP_Y + row * ROW_GAP - y)

    def _card_at(self, x, y):
        hits = []
        for name in self.visible_names():
            cx, cy = COL_X[self.column_of(name)], self.label_y(name)
            box = self._bbox(cx, cy)
            if box[0] <= x <= box[2] and box[1] <= y <= box[3]:
                hits.append((abs(cx - x) + abs(cy - y), name))
        return min(hits)[1] if hits else None

    # ----- world time -----------------------------------------------------
    def at(self, when, action):
        """Run ``action(sim)`` at absolute sim wall time ``when``."""
        self._seq += 1
        self._timeline.append((float(when), self._seq, action))
        self._timeline.sort(key=lambda item: item[:2])

    def after(self, seconds, action):
        self.at(self.clock.time() + seconds, action)

    def when(self, predicate, action):
        """Run ``action(sim)`` once, at the first world step where ``predicate(sim)`` holds."""
        self._watchers.append([predicate, action])

    def _integrate(self, until):
        dt = until - self._settled_at
        self._settled_at = max(self._settled_at, until)
        if dt <= 0 or not self.planting:
            return
        name = self.selected
        self._carry += dt * self.drain
        whole = int(self._carry)
        if not whole:
            return
        self._carry -= whole
        before = self.counts[name]
        self.counts[name] = max(0, before - whole)
        reserve = self.reserves.get(name, 0)
        if self.enforce_reserve and before >= reserve > self.counts[name] and name not in self._below_reserve:
            self._below_reserve.add(name)
            self._violate("source_below_reserve", flower=name, reserve=reserve, count=self.counts[name])
        if self.counts[name] == 0:
            self.planting = False   # the game stops planting an exhausted flower
            self.log.append(dict(t=until, event="exhausted", flower=name))

    def _settle(self):
        now = self.clock.time()
        while self._timeline and self._timeline[0][0] <= now:
            when, _, action = self._timeline.pop(0)
            self._integrate(when)
            action(self)
        self._integrate(now)
        for watcher in list(self._watchers):
            if watcher in self._watchers and watcher[0](self):
                self._watchers.remove(watcher)
                watcher[1](self)

    async def sleep(self, seconds):
        """Injected as PetalWatch(sleep=...) and behind every production asyncio.sleep."""
        self.clock.advance(seconds)
        self._settle()
        self._guard()
        await _real_sleep(0)

    def _guard(self):
        if self.harness is not None:
            self.harness.check_limits()

    # ----- user / world actions -------------------------------------------
    def _select(self, name, cause):
        old = self.selected
        self.selected = name
        if self.counts[name] <= 0:
            self.planting = False
        self.selections.append(dict(t=self.clock.time(), source=old, target=name, cause=cause))
        if cause == "watcher" and self.refill_on_leave and old != name:
            petals, delay = self.refill_on_leave
            self.after(delay, lambda sim, flower=old: sim.add_petals(flower, petals))

    def add_petals(self, name, petals):
        """The player collects/buys petals (also usable from ``at``/``when`` actions)."""
        self.counts[name] += petals
        self._below_reserve.discard(name)
        self.log.append(dict(t=self.clock.time(), event="add_petals", flower=name, petals=petals))

    def user_select(self, name, *, at=None, start_planting=True, petals=None):
        """The player taps ``name`` (optionally collecting petals first) and presses play."""
        def action(sim):
            if petals:
                sim.add_petals(name, petals)
            sim._select(name, "user")
            if start_planting and sim.counts[name] > 0:
                sim.planting = True
            sim.log.append(dict(t=sim.clock.time(), event="user_select", flower=name))
        if at is None:
            action(self)
        else:
            self.at(at, action)

    def user_scroll(self, delta):
        """The player drags the menu.  Not a watcher gesture: the epoch is unchanged,
        so a scenario using this must expect the real stale-geometry race."""
        self.offset = self._clamp(self.offset + delta)
        self.log.append(dict(t=self.clock.time(), event="user_scroll", delta=delta))

    # ----- faults ---------------------------------------------------------
    def fail_header(self, frames, *, offscreen_only=True):
        """Header ROI and full-frame reads disagree on the next ``frames`` frames."""
        self._header_conflict = dict(frames=frames, offscreen_only=offscreen_only)

    def drift_signature(self, frames, amount):
        """Bottle-signature drift (animation/lighting) on the next ``frames`` frames."""
        self._signature_drift = dict(frames=frames, amount=amount)

    def lose_capture(self, start, seconds):
        self._capture_loss.append((float(start), float(start) + seconds))

    def lock_screen(self, start, seconds):
        self._locked.append((float(start), float(start) + seconds))

    def fail_scroll(self, nth=1, *, applied=True):
        """The ``nth`` scroll POST times out; ``applied`` says whether the drag really happened."""
        self._scroll_failures[nth] = applied

    def wrong_tap(self, count=1):
        """The next ``count`` taps land on the neighbouring card."""
        self._wrong_taps = count

    def _in(self, windows):
        now = self.clock.time()
        return any(start <= now < end for start, end in windows)

    # ----- observation ----------------------------------------------------
    async def observe_catalog(self, path, *, kind="action"):
        del path
        await _real_sleep(0)
        self.observe_count += 1
        if self.observe_count > self.max_observes:
            self._violate("runaway_observation_loop")
            if self.harness is not None:
                self.harness.stop.set()
            raise RuntimeError("simulator_observe_limit")
        self._guard()
        await self.device.check()           # production gate through the fake WDA
        self._settle()
        if self._in(self._capture_loss):
            self.clock.advance(SCREENSHOT_TIMEOUT)
            self._settle()
            self.log.append(dict(t=self.clock.time(), event="capture_lost"))
            raise TimeoutError()
        frame = self._frame(kind)
        self.clock.advance(CAPTURE_SECONDS + (NAVIGATION_OCR_SECONDS if kind == "navigation" else OCR_SECONDS))
        self._settle()
        return frame

    def _header(self):
        count = self.counts[self.selected]
        roi, conflict = count, False
        fault = self._header_conflict
        if fault and fault["frames"] > 0 and (not fault["offscreen_only"] or not self.visible(self.selected)):
            fault["frames"] -= 1
            conflict = True
            roi = int(str(count)[1:]) if count >= 10 else count + 10   # a dropped/extra leading digit
            self.faults_used.append(("header_conflict", self.clock.time()))
        return count, roi, conflict

    def _signature(self):
        signature = bottle_signature(self.selected)
        fault = self._signature_drift
        if fault and fault["frames"] > 0:
            fault["frames"] -= 1
            signature = [value + fault["amount"] for value in signature]
            self.faults_used.append(("signature_drift", self.clock.time()))
        return signature

    def _frame(self, kind):
        now = self.clock.time()
        cards, slots, menu_cards = {}, [], {}
        for row in range(self.rows):
            y = self.row_y(row)
            if not LABEL_Y_MIN <= y <= LABEL_Y_MAX:
                continue
            for column in range(3):
                index = row * 3 + column
                name = self.names[index] if index < len(self.names) else None
                x = COL_X[column]
                bbox = self._bbox(x, y)
                count_roi = [x + .005, y - .070, .140, .040]
                if name is None:
                    slots.append(dict(row_y=y, column=column, name=None, state="empty",
                                      empty_evidence="visible_blank_grid", action_safe=False,
                                      tap_safe=False, count=None, confidence=0, count_confirmed=False,
                                      count_status="unread", count_conflict=False, count_candidates=[],
                                      identity_confidence=0, tap=[x, y], bbox=bbox, count_roi=count_roi))
                    continue
                safe = self._safe(column, y)
                readable = self.badge_clip_y is None or y >= self.badge_clip_y
                count = self.counts[name] if readable else None
                label = [x - .11, y - .024, x + .11, y + .024]
                state = "clipped" if label[1] < .36 or label[3] > .985 else "read"
                card = dict(count=count, confidence=.99 if readable else 0, identity_confidence=.99,
                            identity_refined=False, identity_source=None, identity_refined_confidence=0,
                            count_confirmed=readable, count_status="confirmed" if readable else "unread",
                            count_conflict=False, count_candidates=[count] if readable else [],
                            count_source="badge_roi" if readable else None, tap=[x, y], bbox=bbox,
                            action_safe=safe, tap_safe=safe, row_y=y, column=column, slot_state=state,
                            count_roi=count_roi)
                cards[name] = card
                if safe and name not in self.first_safe:
                    self.first_safe[name] = now
                slots.append(dict(row_y=y, column=column, name=name, state=state, action_safe=safe,
                                  tap_safe=safe, count=card["count"], confidence=card["confidence"],
                                  count_confirmed=readable, count_status=card["count_status"],
                                  count_conflict=False, count_candidates=list(card["count_candidates"]),
                                  identity_confidence=.99, tap=[x, y], label_bbox=label, bbox=bbox,
                                  count_roi=count_roi))
                if name in ORDINARY:
                    menu_cards[name] = dict(count=count, confidence=.99 if readable else 0, tap=[x, y])
        valid = len(cards) >= 2
        visible_selected = self.selected if self.selected in cards and valid else None
        # petal_probe.selected_card only knows calibrated ordinary cards.
        menu_selected = (visible_selected if visible_selected in ORDINARY
                         and ACTION_Y_MIN <= self.label_y(visible_selected) < .94 else None)
        header, roi, conflict = self._header()
        signature = self._signature()
        banner = dict(state="absent", present=False, bbox=None, text_evidence=False, pixel_evidence=False)
        span = .97 - .36
        view = LABEL_Y_MAX - LABEL_Y_MIN
        thumb = max(.05, span * view / (view + self.max_offset))
        position = self.offset / self.max_offset if self.max_offset else 0
        thumb_top = .36 + (span - thumb) * position
        catalog = dict(
            valid=valid, cards=cards, slots=slots, selected=visible_selected,
            header_signature=signature, header_static_signature=list(signature),
            header_signature_version="bottle_rim_median_rgb_v2",
            header_signature_region=[.40, SHEET_Y - .06, .60, SHEET_Y - .01],
            header_identity=dict(state="verified" if valid else "unverified", selected=visible_selected,
                                 evidence="fixed_bottle_contents", quality="strong", dynamic_excluded=True),
            banner=banner, content_region=[.027, .35, .976, .99], coverage=_coverage(slots, banner),
            scroll_safe=True, scroll_region=list(SCROLL_REGION),
            scroll_gutter=dict(state="verified", region=list(SCROLL_REGION), sample_count=40,
                               background_ratio=.9),
            scrollbar=dict(valid=True, at_top=self.offset <= 1e-9,
                           at_bottom=self.offset >= self.max_offset - 1e-9,
                           thumb_top=thumb_top, thumb_bottom=thumb_top + thumb, track_top=.36,
                           track_bottom=.97))
        menu = dict(valid=True, reason="menu_verified", planting=self.planting, sheet_y=SHEET_Y,
                    evidence="red_panel_and_stop_square" if self.planting else "white_panel_and_play_triangle",
                    selected=menu_selected,
                    selection_evidence="unique_card_highlight" if menu_selected else None,
                    header_remaining=header, header_full_frame_remaining=header,
                    header_roi_remaining=roi, header_roi_confidence=.99, header_conflict=conflict,
                    cards=menu_cards)
        ocr_seconds = NAVIGATION_OCR_SECONDS if kind == "navigation" else OCR_SECONDS
        timing = dict(capture_started=now, captured_at=now + CAPTURE_SECONDS,
                      analysis_started=now + CAPTURE_SECONDS,
                      analysis_finished=now + CAPTURE_SECONDS + ocr_seconds,
                      capture_duration_ms=CAPTURE_SECONDS * 1000, analysis_duration_ms=ocr_seconds * 1000,
                      ocr_duration_ms=ocr_seconds * 1000,
                      total_duration_ms=(CAPTURE_SECONDS + ocr_seconds) * 1000)
        self._captures[now] = self.screen_epoch
        return dict(observed_at=now, view_epoch=self.device.view_epoch,
                    ocr={"width": 1179, "height": 2556, "lines": []}, menu=menu, catalog=catalog,
                    **timing, timing=dict(timing))

    # ----- fake WDA -------------------------------------------------------
    async def _wda(self, method, path, payload):
        await _real_sleep(0)
        if method == "GET":
            self.clock.advance(GATE_SECONDS)
            if path == "/status":
                return {"value": {"ready": True}}
            if path == "/wda/locked":
                return {"value": self._in(self._locked)}
            if path == "/wda/activeAppInfo":
                return {"value": {"bundleId": GAME}}
        if method == "POST" and path.endswith("/actions"):
            return self._scroll(payload)
        if method == "POST" and path.endswith("/wda/tap"):
            return self._tap(payload)
        self._violate("unexpected_request", method=method, path=path.rsplit("/", 1)[-1])
        raise RuntimeError("wda_request_failed")

    def _check_gesture(self, kind):
        intent = self._intent
        frame = intent.get("frame") if intent and intent.get("kind") == kind else None
        now = self.clock.time()
        if not isinstance(frame, dict) or type(frame.get("observed_at")) not in (int, float):
            self._violate("gesture_without_frame", kind=kind)
            return intent
        age = now - frame["observed_at"]
        if not 0 <= age <= ACTION_MAX_AGE:
            self._violate("stale_frame_gesture", kind=kind, age=round(age, 3))
        epoch = self._captures.get(frame["observed_at"])
        if epoch is None:
            self._violate("unknown_frame_gesture", kind=kind)
        elif epoch != self.screen_epoch:
            self._violate("geometry_reused_after_gesture", kind=kind)
        if self.device.actions_enabled is not True:
            self._violate("gesture_after_actions_disabled", kind=kind)
        if self._uncertain_delivery:
            self._violate("gesture_after_uncertain_delivery", kind=kind)
        if self.terminal:
            self._violate("gesture_after_terminal", kind=kind)
        if self.harness is not None and self.harness.stop.is_set():
            self._violate("gesture_after_stop", kind=kind)
        return intent

    def _scroll(self, payload):
        self._settle()
        intent = self._check_gesture("scroll")
        try:
            actions = payload["actions"][0]["actions"]
            moves = [a for a in actions if a.get("type") == "pointerMove"]
            x = moves[0]["x"] / SCREEN_POINTS[0]
            start, end = moves[0]["y"] / SCREEN_POINTS[1], moves[-1]["y"] / SCREEN_POINTS[1]
            duration = sum(a.get("duration", 0) for a in actions if a.get("type") in ("pause", "pointerMove")) / 1000
        except (KeyError, IndexError, TypeError, ZeroDivisionError):
            self._violate("malformed_scroll")
            raise RuntimeError("wda_request_failed")
        delta = start - end
        if abs(delta) > MAX_CATALOG_SCROLL_DELTA + .003:
            self._violate("scroll_too_large", delta=round(delta, 4))
        if not (.025 <= x <= .055 or .945 <= x <= .975):
            self._violate("scroll_outside_gutter", x=round(x, 4))
        boxes = [self._bbox(COL_X[self.column_of(n)], self.label_y(n)) for n in self.visible_names()]
        if any(box[0] <= x <= box[2] and min(start, end) <= box[3] and box[1] <= max(start, end)
               for box in boxes):
            self._violate("scroll_through_card", x=round(x, 4))
        if (BACK_OVERLAY[0] <= x <= BACK_OVERLAY[2] and max(start, end) >= BACK_OVERLAY[1]) or min(start, end) < CONTENT_TOP:
            self._violate("scroll_outside_catalog", x=round(x, 4))
        nth = len(self.scrolls) + 1
        failed = nth in self._scroll_failures
        applied = self._scroll_failures.get(nth, True)
        self.clock.advance(duration)
        before = self.offset
        if applied:
            self.offset = self._clamp(self.offset + delta)
            self.max_offset_seen = max(self.max_offset_seen, self.offset)
        self.screen_epoch += 1
        self.scrolls.append(dict(t=self.clock.time(), direction="down" if delta > 0 else "up",
                                 delta=round(delta, 4), moved=round(self.offset - before, 4),
                                 offset=round(self.offset, 4), failed=failed,
                                 intent=(intent or {}).get("target")))
        if failed:
            self._uncertain_delivery = True
            self.faults_used.append(("scroll_failure", self.clock.time()))
            self.clock.advance(REQUEST_TIMEOUT - duration)
            self._settle()
            raise TimeoutError()
        self._settle()
        return {"value": None}

    def _tap(self, payload):
        self._settle()
        intent = self._check_gesture("tap") or {}
        target = intent.get("target")
        try:
            x, y = payload["x"] / SCREEN_POINTS[0], payload["y"] / SCREEN_POINTS[1]
        except (KeyError, TypeError):
            self._violate("malformed_tap")
            raise RuntimeError("wda_request_failed")
        if self._tap_outstanding is not None:
            self._violate("multiple_dispatch_per_proposal", target=target)
        landed = self._card_at(x, y)
        faulted = False
        if y < CONTENT_TOP:
            self._violate("tap_outside_catalog", y=round(y, 4))
        elif landed is None:
            self._violate("tap_off_card", y=round(y, 4))
        else:
            if not ACTION_Y_MIN <= y <= ACTION_Y_MAX:
                self._violate("tap_outside_band", flower=landed, y=round(y, 4))
            if not self.action_safe(landed):
                self._violate("tap_not_action_safe", flower=landed, y=round(self.label_y(landed), 4))
            if landed != target:
                self._violate("tap_wrong_card", flower=landed, target=target)
            if self._wrong_taps > 0:
                self._wrong_taps -= 1
                index = self.names.index(landed)
                neighbour = index + 1 if index % 3 < 2 and index + 1 < len(self.names) else index - 1
                landed, faulted = self.names[neighbour], True
                self.faults_used.append(("wrong_tap", self.clock.time()))
        self.clock.advance(TAP_SECONDS)
        self.screen_epoch += 1
        self.taps.append(dict(t=self.clock.time(), source=intent.get("source"), target=target,
                              landed=landed, faulted=faulted,
                              frame_age=round(self.clock.time() - intent["frame"]["observed_at"], 3)
                              if isinstance(intent.get("frame"), dict) else None))
        self._tap_outstanding = dict(target=target, t=self.clock.time())
        if landed is not None:
            self._select(landed, "watcher")
        self._settle()
        return {"value": None}

    # ----- bookkeeping ----------------------------------------------------
    def _violate(self, code, **detail):
        self.violations.append(dict(code=code, t=round(self.clock.time(), 3), **detail))

    def on_event(self, payload):
        if payload.get("reason") in ("switch_verified", "queue_flower_preselected"):
            self._tap_outstanding = None
        if payload.get("type") == "final":
            self.terminal = True

    def catalog_snapshot(self, *, observed_at=None, counts=None, extra=None, scan_id="5ca1ab1e"):
        """A complete saved scan of this menu, as the service seeds ``--catalog-json``.

        ``extra`` maps names that the old scan saw but the live menu no longer
        shows to a stale row; ``counts`` overrides recorded counts.
        """
        stamp = self.clock.time() - 600 if observed_at is None else observed_at
        recorded = {**self.counts, **(counts or {})}
        located = [(name, index // 3, index % 3) for index, name in enumerate(self.names)]
        located += [(name, row, 0) for name, row in (extra or {}).items()]
        entries = [dict(id=name, name=name, count=recorded.get(name, 100), confidence=.99,
                        identity_confidence=.99, identity_verified=True, count_verified=True,
                        current=True, verified=True, observed_at=stamp,
                        location=dict(page_index=min(159, int(row * ROW_GAP / .2)), view_rank=row,
                                      row=row, column=column, label_y=.6, scan_id=scan_id,
                                      evidence_at=stamp))
                   for name, row, column in located]
        coverage = dict(scan_id=scan_id, top_confirmed=True, bottom_confirmed=True, unresolved_slots=[],
                        slot_evidence=True, seen_slots=len(located), recognized_slots=len(located),
                        empty_slots=(-len(self.names)) % 3, continuity_gaps=0, views=[],
                        pages_seen=min(160, self.rows * 2), evidence_at=stamp)
        return dict(state="complete", reason="scan_complete", page_count=min(160, self.rows * 2),
                    updated_at=stamp, scan_id=scan_id, entries=entries, coverage=coverage)

    @contextlib.contextmanager
    def patched(self):
        """Point production clocks/sleeps at the simulator for the duration of a run."""
        with contextlib.ExitStack() as stack:
            for module in (watch_module, runtime_module):
                if hasattr(module, "asyncio"):
                    stack.enter_context(patch.object(module, "asyncio", _SimAsyncio(self)))
                if hasattr(module, "time"):
                    stack.enter_context(patch.object(module, "time", self.clock))
            stack.enter_context(patch.object(petal_device_control, "time", self.clock))
            yield self


def _queue_entries(queue, reserve):
    entries = []
    for item in queue:
        if isinstance(item, dict):
            entries.append(dict(flower_id=item["flower_id"], reserve=item.get("reserve", reserve)))
        elif isinstance(item, (tuple, list)):
            entries.append(dict(flower_id=item[0], reserve=item[1]))
        else:
            entries.append(dict(flower_id=item, reserve=reserve))
    return entries


class SimRun:
    """Production PetalWatch wired like scripts/petal_watch_worker.py, on the simulator.

    ``queue`` is a list of names / (name, reserve) / entry dicts (None = the
    worker's ``default_queue()``); it is validated with the service's
    ``validate_queue`` against ``catalog`` (default: a fresh complete scan of
    the simulated menu; ``False`` = no saved catalog, like a first run).
    """

    def __init__(self, sim, *, queue=None, reserve=0, repeat=True, catalog=None, until=None,
                 max_seconds=3600, max_real_seconds=20):
        self.sim = sim
        sim.harness = self
        if catalog is None:
            catalog = sim.catalog_snapshot()
        seed = sanitize_catalog(json.loads(json.dumps(catalog, ensure_ascii=False))) if catalog else empty_catalog()
        if queue is None:
            queue_value = default_queue()
        else:
            queue_value = validate_queue(dict(revision=1, entries=_queue_entries(queue, reserve), repeat=repeat),
                                         seed)
        for entry in queue_value["entries"]:
            sim.reserves[entry["flower_id"]] = entry["reserve"]
        # scripts/petal_watch_worker.py run(): the same controls dictionary.
        self.controls = {"queue": queue_value, "scan_id": None, "scan_only": False}
        self.controls["catalog"] = seed
        self.until = until
        self.started_at = sim.clock.time()
        self.max_seconds = max_seconds
        self.max_real_seconds = max_real_seconds
        self.timed_out = False
        self.real_timeout = False
        self.events = []
        self.seen = {}               # reason -> sim time first published
        self._verified = []
        self.state = {"last": "starting"}
        self.error = None
        self.stop = asyncio.Event()
        self.watch = PetalWatch(sim.device, Path("sim-screen.png"), self.publish, self.stop,
                                clock=sim.clock.time, monotonic=sim.clock.monotonic, sleep=sim.sleep,
                                controls=self.controls)

    # scripts/petal_watch_worker.py run().publish (inventory passes through like catalog).
    def publish(self, payload):
        payload = deepcopy(payload)
        payload = worker_event(payload, self.state)
        self.events.append((self.sim.clock.time(), payload))
        self.seen.setdefault(payload.get("reason"), self.sim.clock.time())
        if payload.get("reason") == "switch_verified" and payload.get("type") == "status":
            self._verified.append(payload.get("current_flower"))
        self.sim.on_event(payload)
        self.check_limits()

    def check_limits(self):
        if self.stop.is_set():
            return
        if self.sim.clock.time() - self.started_at > self.max_seconds:
            self.timed_out = True
            self.stop.set()
        elif self.until is not None and self.until(self):
            self.stop.set()

    async def run(self):
        with self.sim.patched():
            task = asyncio.ensure_future(self.watch.run())
            done, _ = await asyncio.wait({task}, timeout=self.max_real_seconds)
            if not done:
                self.real_timeout = True
                self.stop.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                return self
            try:
                task.result()
            except asyncio.CancelledError:
                if not self.stop.is_set():
                    raise
                self.publish({"type": "status", "state": "off", "reason":
                              "stopped_action_unverified" if self.watch.action_uncertain else "stopped_actions_only"})
            except Exception as exc:   # worker: no exception text, closed reasons only
                self.error = exc
                reason = (str(exc) if isinstance(exc, (WatchFault, ControllerFault))
                          or str(exc) in WORKER_KNOWN_REASONS else "controller_unavailable")
                self.publish({"type": "status", "state": "needs_attention", "reason": reason})
            else:
                if self.state["last"] != "needs_attention":
                    self.publish({"type": "status", "state": "off", "reason": "stopped_actions_only"})
        return self

    # ----- queries --------------------------------------------------------
    def statuses(self):
        return [payload for _, payload in self.events if payload.get("type") in ("status", "final")]

    def reasons(self):
        return [payload.get("reason") for payload in self.statuses()]

    def first(self, reason):
        return self.seen.get(reason)

    def verified(self):
        """Flowers selected by each verified switch, in order."""
        return list(self._verified)

    def final(self):
        return next((payload for _, payload in reversed(self.events) if payload.get("type") == "final"), None)

    def elapsed(self):
        return self.sim.clock.time() - self.started_at

    def summary(self):
        """Compact failure context for assertion messages."""
        reasons = []
        for reason in self.reasons():
            if not reasons or reasons[-1] != reason:
                reasons.append(reason)
        return dict(elapsed=round(self.elapsed(), 1), timed_out=self.timed_out, real_timeout=self.real_timeout,
                    verified=self.verified(), final=self.final(), reasons=reasons[-25:],
                    selected=self.sim.selected, count=self.sim.counts[self.sim.selected],
                    planting=self.sim.planting, scrolls=len(self.sim.scrolls), taps=self.sim.taps[-4:],
                    violations=self.sim.violations[:5], error=type(self.error).__name__ if self.error else None)


def run_sim(sim, **kwargs):
    """Synchronous convenience wrapper (each call owns a fresh event loop)."""
    return asyncio.run(SimRun(sim, **kwargs).run())
