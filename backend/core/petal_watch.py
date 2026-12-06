"""GPS-independent, single-flight four-petal watcher. Device I/O is injected.

It never starts/stops planting, launches apps, buys flowers or sends GPS.
Unknown delivery is terminal: there is no automatic tap retry.
"""
import asyncio
import math
import time

from core.petal_policy import PetalPolicy, PetalReading, PetalRule
from core.petal_catalog import flower_name, default_queue, header_matches

FLOWERS = ("白色花瓣", "黃色花瓣", "紅色花瓣", "藍色花瓣")
TARGET_DEVICE = "00008000-0000000000000001"
COL_X = dict(zip(FLOWERS, (.20, .50, .80, .20)))
OBSERVATION_MAX_AGE = 15
ACTION_MAX_AGE = 5
NAVIGATION_DISABLED_REASON = "navigation_disabled_read_only"
ACTION_FRESHNESS_REASON = "action_freshness_unverified"
UNEXPECTED_SELECTION_REASON = "unexpected_selection_change"
COUNT_READ_RECOVERY_REASON = "low_stock_read_retry"
PETALS_EXHAUSTED_REASON = "petals_exhausted_manual_start"
LOW_STOCK_OBSERVATION_MAX_COUNT = 15
LOW_STOCK_RECOVERY_WINDOW = 45
LOW_STOCK_RETRY_SECONDS = 1
COUNT_READ_RETRY_SECONDS = 8
# Passive screen waits read every 2s, then 8s after 30s.  Past the wait's
# limit they slow to this cadence; a lock/foreground gate fails before any
# capture, so the slow cadence is cheap and resumes within ~10s once the
# game is back.  retry + bounded observe (14s) stays below the 45s watchdog.
PASSIVE_SLOW_RETRY_SECONDS = 10
# A closed or collapsed planting menu is usually restored within seconds by
# the player; read it on the fast cadence for this long before slowing down.
MENU_RECHECK_WINDOW = 120
SWITCH_THRESHOLD = 5
MIN_USEFUL_EXTRA = 10
TARGET_FAILURE_LIMIT = 2
TARGET_SKIP_SECONDS = 1800
COUNT_TTL_SECONDS = 43200
CONSUMPTION_PER_SECOND = .1
PRELOCATE_MIN_LEAD = 25
VERIFY_MAX_SECONDS = 180
MANUAL_BASELINE_FRAMES = 2
# Idle queue pre-selection: one bounded locate + one tap, then wait for the
# player to press play. Verification is short because nothing is consuming.
PRESELECT_VERIFY_SECONDS = 30
# Capture lost this long with nothing in flight means the controller channel
# itself is gone (2026-10-20/22: two waits of 83 and 67 minutes never
# recovered). The worker then rebuilds the controller, like a fresh start.
CAPTURE_RECONNECT_SECONDS = 120
INVENTORY_EMIT_SECONDS = 30
SCREEN_GATES = frozenset({"device_locked_or_unknown", "active_app_mismatch"})
SWITCH_GATES = SCREEN_GATES | frozenset({"running_menu_unverified", "screen_or_target_unverified",
    "source_header_mismatch", "target_stock_unverified", "target_stock_insufficient",
    "target_outside_calibrated_label", "stale_or_unverified_action",
    "catalog_target_unverified", "catalog_selection_unverified", "catalog_header_mismatch",
    "catalog_stock_unverified", "catalog_geometry_unverified", "catalog_unverified", "queue_revision_changed"})


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


class WatchFault(RuntimeError):
    pass


class ControllerLost(RuntimeError):
    """Capture failed for CAPTURE_RECONNECT_SECONDS with no action in flight."""


class PetalWatch:
    def __init__(self, phone, snapshot_path, publish, stop, *, clock=time.time,
                 monotonic=time.monotonic, sleep=asyncio.sleep, controls=None):
        self.phone, self.path, self.publish, self.stop = phone, snapshot_path, publish, stop
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep
        self.policy = PetalPolicy(TARGET_DEVICE, [PetalRule(x) for x in FLOWERS], threshold=5, max_age=5)
        self.switch_count = 0
        self.last_switch_at = None
        self.action_uncertain = False
        self.last_frame = None
        self.navigation = set()
        self.recovery_attempt = 0
        self.diagnostics = {}
        self.skipped_flowers = set()
        self.mismatch_since = None
        self.mismatch_reason = None
        self.last_selected = None
        self.selection_fault = False
        self.selection_before = None
        self.selection_after = None
        self.controls = controls
        self.applied_revision = None
        self.queue = default_queue()
        self.catalog_runtime = None
        self.catalog_snapshot = controls.get('catalog') if controls is not None else None
        self.known_stock = {}
        self.source_context = None
        self.target_failures = {}
        self.target_skip_until = {}
        self.queue_finished = False
        self.queue_wait_reason = None
        self.locate_progress = None
        self.preselect_attempts = set()
        self.capture_lost_since = None
        self.last_inventory_emit = -math.inf
        self.inventory_dirty = False
        self.inventory_queued_changed = False
        self.manual_adoption_allowed = False
        self.manual_baseline = None
        self._seed_stock(self.catalog_snapshot)
        # A low count is only a read-cadence hint.  It is never fed back into
        # PetalPolicy after a gap, and it is invalidated by a new selection or
        # a different watch session.  ``low_recovery_since`` bounds the fast
        # re-read window after one such fresh observation is followed by an
        # unreadable count.
        self.low_observation_selected = None
        self.low_observation_at = None
        self.low_recovery_selected = None
        self.low_recovery_since = None
        self.phone.stop_requested = stop.is_set
        if controls is not None:
            self.phone.queue_revision = lambda: controls["queue"]["revision"]
        # Only this two-fresh-frame policy owns the explicit headerless path;
        # one-shot/manual device tools retain strict header agreement.
        self.phone.allow_headerless_switch = True

    def emit(self, state, reason, reading=None):
        if reading is not None:
            self.last_frame = reading
        frame = self.last_frame or {}
        menu = frame.get("menu", {})
        selected = menu.get("selected")
        self.diagnostics["updated_at"] = self.clock()
        if self.controls is not None:
            self.diagnostics["queue_progress"] = self._queue_progress(selected)
        self.publish({"type": "status", "state": state, "reason": reason,
            "current_flower": flower_name(selected),
            "remaining": menu.get("cards", {}).get(selected, {}).get("count"),
            "inventory": {x: menu.get("cards", {}).get(x, {}).get("count") for x in FLOWERS},
            "observed_at": frame.get("observed_at"), "last_switch_at": self.last_switch_at,
            "switch_count": self.switch_count, "diagnostics": dict(self.diagnostics)})

    def _stock_fresh(self, stock):
        stamp = stock.get("observed_at") if isinstance(stock, dict) else None
        return (finite(stamp) and 0 <= self.clock() - stamp <= COUNT_TTL_SECONDS
                and type(stock.get("count")) is int and stock["count"] >= 0
                and stock.get("count_confirmed") is True)

    def _seed_stock(self, catalog):
        for entry in (catalog or {}).get("entries", [])[:240]:
            if (isinstance(entry, dict) and flower_name(entry.get("id"))
                    and entry.get("count_verified") is True
                    and entry.get("current") is not False and not entry.get("count_stale")):
                stock = {"count": entry.get("count"), "observed_at": entry.get("observed_at"),
                         "count_confirmed": True}
                if self._stock_fresh(stock):
                    self.known_stock[entry["id"]] = stock

    def _merge_stock(self, observed):
        queued = {e["flower_id"] for e in self.queue["entries"]}
        for name, stock in list(observed.items())[:240]:
            if not flower_name(name) or not self._stock_fresh(stock):
                continue
            prior = self.known_stock.get(name, {})
            if finite(prior.get("observed_at")) and stock["observed_at"] < prior["observed_at"]:
                continue
            if prior.get("count") != stock["count"]:
                self.inventory_queued_changed |= name in queued
            if prior != stock:
                self.inventory_dirty = True
            self.known_stock[name] = {k: stock[k] for k in ("count", "observed_at", "count_confirmed")}

    def _emit_inventory(self):
        if self.controls is None or not self.inventory_dirty:
            return
        if (not self.inventory_queued_changed
                and self.clock() - self.last_inventory_emit < INVENTORY_EMIT_SECONDS):
            return
        cards = {name: dict(stock) for name, stock in self.known_stock.items()
                 if self._stock_fresh(stock)}
        self.publish({"type": "inventory", "observed_at": self.clock(),
                      "cards": dict(list(cards.items())[:240])})
        self.last_inventory_emit = self.clock()
        self.inventory_dirty = self.inventory_queued_changed = False

    def _candidate_rules(self, source):
        rules = list(self.policy.rules)
        candidates = rules[1:] if rules and rules[0].flower == source else []
        eligible = []
        for rule in candidates:
            until = self.target_skip_until.get(rule.flower, 0)
            if until > self.clock():
                continue
            if until:
                self.target_skip_until.pop(rule.flower, None)
                self.target_failures.pop(rule.flower, None)
            stock = self.known_stock.get(rule.flower, {})
            if (self._stock_fresh(stock)
                    and stock["count"] < rule.reserve + SWITCH_THRESHOLD + MIN_USEFUL_EXTRA):
                continue
            eligible.append(rule)
        return eligible

    def _queue_progress(self, current):
        entries = self.queue["entries"]
        names = [e["flower_id"] for e in entries]
        index = names.index(current) if current in names else None
        ordered = entries[index + 1:] + (entries[:index] if self.queue.get("repeat") else []) if index is not None else entries
        next_name = None
        for entry in ordered:
            name, reserve = entry["flower_id"], entry["reserve"]
            stock = self.known_stock.get(name, {})
            if self.target_skip_until.get(name, 0) > self.clock():
                continue
            if self._stock_fresh(stock) and stock["count"] < reserve + SWITCH_THRESHOLD + MIN_USEFUL_EXTRA:
                continue
            next_name = name
            break
        items = []
        for entry in entries:
            name = entry["flower_id"]
            stock = self.known_stock.get(name, {})
            fresh = self._stock_fresh(stock)
            count = stock.get("count") if fresh else None
            state = ("current" if name == current else
                     "skipped" if self.target_skip_until.get(name, 0) > self.clock() else
                     "not_found" if self.target_failures.get(name, 0) else
                     "unknown" if count is None else "empty" if count == 0 else
                     "low" if count < entry["reserve"] + SWITCH_THRESHOLD + MIN_USEFUL_EXTRA else "ready")
            items.append({"flower_id": name, "state": state, "last_count": count,
                          "observed_at": stock.get("observed_at") if fresh else None})
        locate = None
        if self.locate_progress:
            locate = {"target": self.locate_progress["target"],
                      "elapsed": max(0, self.monotonic() - self.locate_progress["started"]),
                      "budget": self.locate_progress["budget"]}
        return {"current": flower_name(current), "next": next_name,
                "position": index + 1 if index is not None else None, "total": len(entries),
                "locate": locate, "entries": items, "finished": self.queue_finished}

    def _runtime_publish(self, payload):
        if payload.get("type") == "inventory":
            stamp = payload.get("observed_at")
            self._merge_stock({name: {**card, "observed_at": card.get("observed_at", stamp)}
                               for name, card in payload.get("cards", {}).items()})
            self._emit_inventory()
        elif self.locate_progress and payload.get("type") == "status":
            # Keep the runtime's closed diagnostics (e.g. header drift) in the
            # log instead of re-emitting the stale pre-locate frame only.
            if isinstance(payload.get("diagnostics"), dict):
                self.diagnostics.update(payload["diagnostics"])
            self.emit("waiting", "locating_next_flower")
        else:
            self.publish(payload)

    def _locate_rows(self, source, target):
        entries = {e.get("id"): e for e in (self.catalog_snapshot or {}).get("entries", [])}
        def row(name):
            location = entries.get(name, {}).get("location") or {}
            value = location.get("row", location.get("view_rank"))
            return value if type(value) is int and 0 <= value <= 240 else None
        source_row, target_row = row(source), row(target)
        return abs(target_row - source_row) if source_row is not None and target_row is not None else None

    def readings(self, frame):
        menu = frame["menu"]
        return [PetalReading(TARGET_DEVICE, frame["observed_at"], flower,
                    card.get("count"), menu.get("planting"), card.get("confidence", 0),
                    menu.get("valid") is True)
                for flower, card in menu.get("cards", {}).items()
                if flower_name(flower) and flower not in self.skipped_flowers]

    def frame_age(self, frame):
        stamp = frame.get("observed_at") if isinstance(frame, dict) else None
        return self.clock() - stamp if finite(stamp) else None

    def observation_fresh(self, frame):
        age = self.frame_age(frame)
        return finite(age) and 0 <= age <= OBSERVATION_MAX_AGE

    def action_fresh(self, frame):
        age = self.frame_age(frame)
        return finite(age) and 0 <= age <= ACTION_MAX_AGE

    def _clear_low_recovery(self):
        self.low_observation_selected = None
        self.low_observation_at = None
        self.low_recovery_selected = None
        self.low_recovery_since = None

    @staticmethod
    def _source_count_verified(frame):
        """Return a proof that the selected card's count is not an OCR guess."""

        if not isinstance(frame, dict):
            return False
        menu = frame.get("menu", {})
        selected = flower_name(menu.get("selected"))
        if not selected:
            return False
        card = menu.get("cards", {}).get(selected, {})
        count = card.get("count")
        if type(count) is not int or count < 0:
            return False
        confidence = card.get("confidence")
        if not finite(confidence) or not .9 <= confidence <= 1:
            return False
        if menu.get("header_conflict") is True:
            return False
        header = menu.get("header_remaining")
        if type(header) is int:
            header_confidence = menu.get("header_roi_confidence")
            if (header_confidence is not None
                    and (not finite(header_confidence) or header_confidence < .9)):
                return False
            return header == count
        return (menu.get("selection_evidence") == "unique_card_highlight"
                and card.get("count_confirmed") is True)

    def _remember_low_observation(self, frame):
        """Remember only fresh low evidence for a bounded read retry hint.

        This deliberately stores no count.  Unknown frames therefore cannot
        carry a previous number into a policy decision or a switch proposal.
        """

        if not self.observation_fresh(frame):
            return
        menu = frame.get("menu", {})
        selected = flower_name(menu.get("selected"))
        if (menu.get("valid") is not True or menu.get("planting") is not True
                or not selected or self.selection_fault):
            self._clear_low_recovery()
            return
        card = menu.get("cards", {}).get(selected, {})
        count = card.get("count")
        if (not self._source_count_verified(frame)
                or type(count) is not int
                or count > next((r.reserve for r in self.policy.rules if r.flower == selected), 0)
                   + LOW_STOCK_OBSERVATION_MAX_COUNT):
            # A known abundant count is a new observation and ends an old
            # low-stock recovery round.  An unreadable count is intentionally
            # left alone so the hint can shorten only the next bounded read.
            if type(count) is int:
                self._clear_low_recovery()
            return
        if self.last_selected is not None and selected != self.last_selected:
            self._clear_low_recovery()
            return
        self.low_observation_selected = selected
        self.low_observation_at = frame.get("observed_at")

    def _low_observation_recent(self, selected):
        if not selected or selected != self.low_observation_selected:
            return False
        stamp = self.low_observation_at
        age = self.clock() - stamp if finite(stamp) else None
        return finite(age) and 0 <= age <= OBSERVATION_MAX_AGE

    def _count_recovery_retry(self, frame):
        """Select a bounded read cadence without changing any action gate."""

        selected = self._selected(frame)
        # Once a fresh low observation opened a recovery round, retain only
        # the selected/session identity for that round.  The old count itself
        # is never consulted after this point; the round simply expires into
        # the eight-second count-read cadence.
        if (self.low_recovery_selected is not None
                and self.low_recovery_selected != selected):
            self._clear_low_recovery()
        if (self.low_recovery_selected is None
                and self._low_observation_recent(selected)):
            self.low_recovery_selected = selected
            self.low_recovery_since = self.monotonic()
        if self.low_recovery_selected == selected and self.low_recovery_since is not None:
            elapsed = self.monotonic() - self.low_recovery_since
            if finite(elapsed) and elapsed < LOW_STOCK_RECOVERY_WINDOW:
                return LOW_STOCK_RETRY_SECONDS
        elapsed = (self.monotonic() - self.mismatch_since
                   if self.mismatch_since is not None else 0)
        if finite(elapsed) and elapsed < 30:
            return 2
        return COUNT_READ_RETRY_SECONDS

    def _count_read_failure(self, frame):
        """Classify a fresh, known menu as an inventory-read problem.

        A skipped target card is included here, but never treated as proof that
        the menu needs expanding.  Menu validity/selection gates stay in the
        ordinary screen-recovery path.
        """

        if not isinstance(frame, dict):
            return False
        if not self.observation_fresh(frame):
            return False
        menu = frame.get("menu", {})
        if menu.get("valid") is not True or not flower_name(menu.get("selected")):
            return False
        selected = menu["selected"]
        source = menu.get("cards", {}).get(selected, {})
        count = source.get("count")
        if type(count) is not int or count < 0:
            return True
        confidence = source.get("confidence")
        if not finite(confidence) or not .9 <= confidence <= 1:
            return True
        if menu.get("header_conflict") is True:
            return True
        header = menu.get("header_remaining")
        header_confidence = menu.get("header_roi_confidence")
        if (header_confidence is not None
                and (not finite(header_confidence) or header_confidence < .9)):
            return True
        if type(header) is not int and not (
                menu.get("selection_evidence") == "unique_card_highlight"
                and source.get("count_confirmed") is True):
            return True
        # ``complete`` has already classified optional cards when this method
        # is called from the run loop.  Read that local diagnostic instead of
        # trusting an untrusted frame extension.
        if self.controls is not None:
            return False
        skipped = self.diagnostics.get("skipped", [])
        return any(item.get("code") in {
            "card_missing", "count_unreadable", "confidence_low",
            "label_outside_safe_area",
        } for item in skipped if isinstance(item, dict))

    def _verified_exhaustion(self, frame):
        """Recognize explicit idle/empty evidence before generic card errors."""

        if not self.observation_fresh(frame):
            return False
        menu = frame.get("menu", {})
        if menu.get("valid") is not True:
            return False
        if menu.get("planting") is not False:
            return False
        # A disabled/grey play control is useful context, but is not itself a
        # zero-count proof.  Require the selected card (or its header) to be
        # independently verified at exactly zero, including when the parser
        # also supplies ``planting_state=exhausted``.
        selected = flower_name(menu.get("selected"))
        if not selected or not self._source_count_verified(frame):
            return False
        return menu.get("cards", {}).get(selected, {}).get("count") == 0

    @staticmethod
    def _selected(frame):
        selected = frame.get("menu", {}).get("selected") if isinstance(frame, dict) else None
        return flower_name(selected)

    def _selection_diagnostics(self):
        self.diagnostics.update(
            selection_before=self.selection_before,
            selection_after=self.selection_after,
            observation_only=True,
            needs_manual_check=True,
        )

    def _track_selection(self, frame):
        """Reject unrequested selection changes without trying to select back.

        During a deliberately dispatched switch the expected target is verified
        by ``switch`` itself.  Every other observed change is a separate safety
        fault: navigation, a manual touch, or a stale/incorrect OCR result must
        never become an implicit switch proposal.
        """
        if not self.observation_fresh(frame):
            return not self.selection_fault
        selected = self._selected(frame)
        if self.controls is not None and self.manual_adoption_allowed and not self.action_uncertain:
            menu = frame.get("menu", {})
            valid = (self.action_fresh(frame) and menu.get("planting") is True
                     and menu.get("selection_evidence") == "unique_card_highlight"
                     and selected in {e["flower_id"] for e in self.queue["entries"]}
                     and selected != self.last_selected and self._source_count_verified(frame))
            if valid:
                stamp = frame["observed_at"]
                baseline = self.manual_baseline
                if baseline is None or baseline[0] != selected:
                    self.manual_baseline = (selected, stamp, 1, stamp)
                elif stamp > baseline[3]:
                    self.manual_baseline = (selected, baseline[1], baseline[2] + 1, stamp)
                baseline = self.manual_baseline
                if baseline[2] >= MANUAL_BASELINE_FRAMES and stamp - baseline[1] >= 2:
                    self.last_selected = selected
                    self.selection_fault = False
                    self.selection_before = self.selection_after = None
                    self.manual_adoption_allowed = False
                    self.manual_baseline = None
                    self.source_context = None
                    self.policy._reset("screen_unverified")
                    self.target_failures.clear()
                    self.target_skip_until.clear()
                    self.queue_finished = False
                    self.emit("watching", "manual_selection_adopted", frame)
                    return True
                return False
            self.manual_baseline = None
        if self.selection_fault:
            self._selection_diagnostics()
            return False
        if self.action_uncertain:
            return True
        if selected is None:
            return True  # missing/OCR-obscured card is not proof of a change
        if self.last_selected is None:
            if selected is not None:
                self.last_selected = selected
            return True
        if selected == self.last_selected:
            return True
        self.selection_before = self.last_selected
        self.selection_after = selected
        self.selection_fault = True
        self.policy._reset(UNEXPECTED_SELECTION_REASON)
        self.diagnostics.update(
            action="switch",
            action_stage="failed",
            **{"unexpected_selection_change": True},
        )
        self._selection_diagnostics()
        return False

    def apply_queue(self, current=None):
        if self.controls is None:
            return
        queue = self.controls.get("queue", self.queue)
        if queue.get("revision") != self.applied_revision and not self.action_uncertain:
            # The supervisor validates names/reserves/revisions before sending.
            entries = queue.get("entries", [])
            if not isinstance(entries, list) or len(entries) > 240:
                raise WatchFault("invalid_queue")
            if any(not isinstance(e, dict) or not flower_name(e.get("flower_id"))
                   or type(e.get("reserve")) is not int or not 0 <= e["reserve"] <= 10000 for e in entries):
                raise WatchFault("invalid_queue")
            self.queue = queue
            self.target_failures.clear()
            self.target_skip_until.clear()
            self.queue_finished = False
            self.applied_revision = queue["revision"]
            self.policy._reset("queue_updated")
            self.publish({"type":"queue_applied", "revision":self.applied_revision})
        entries = self.queue["entries"]
        names = [e["flower_id"] for e in entries]
        if current is None:
            return
        if current in names:
            index = names.index(current)
            entries = entries[index:] + (entries[:index] if self.queue["repeat"] else [])
        else:
            entries = [{"flower_id":current,"reserve":0}] + entries
        self.policy.rules = tuple(PetalRule(e["flower_id"],e["reserve"]) for e in entries)

    async def observe(self):
        method = self.phone.observe_catalog if self.controls is not None else self.phone.observe
        frame = await asyncio.wait_for(method(self.path), timeout=14 if self.controls is not None else 10)
        catalog = frame.get("catalog", {})
        if catalog.get("valid") is True:
            menu = frame["menu"]
            menu.update(valid=True, cards={**menu.get("cards",{}), **catalog["cards"]},
                        selected=catalog.get("selected"), selection_evidence="unique_card_highlight")
            if self.action_fresh(frame):
                self._merge_stock({name: {"count": card.get("count"), "count_confirmed": True,
                                        "observed_at": frame.get("observed_at")}
                                   for name, card in catalog["cards"].items()
                                   if card.get("count_confirmed") is True
                                   and finite(card.get("confidence")) and .9 <= card["confidence"] <= 1})
                self._emit_inventory()
            if self.source_context and not self.action_uncertain and menu.get("selected") is None:
                source = self.source_context
                header = menu.get("header_remaining")
                if (any(header_matches(ref, catalog.get("header_signature"))
                        for ref in self._identity_refs(source))
                        and type(header) is int and not menu.get("header_conflict")
                        and menu.get("header_roi_remaining") == header
                        and menu.get("header_roi_confidence",0) >= .9):
                    menu.update(selected=source["name"],selection_evidence="header_identity_guard")
                    menu["cards"][source["name"]] = dict(count=header,confidence=.95,count_confirmed=True)
        return frame

    async def prepare_catalog_target(self, frame):
        """Plan from cached counts, authorize only with a separate fresh frame."""
        self.queue_wait_reason = None
        if self.controls is None or not frame.get("catalog", {}).get("valid"):
            return frame
        menu = frame["menu"]
        source = menu.get("selected")
        card = menu.get("cards", {}).get(source, {})
        current = next((r for r in self.policy.rules if r.flower == source), None)
        if current is None or type(card.get("count")) is not int:
            return frame
        if not self.action_fresh(frame) or menu.get("planting") is not True:
            return frame
        candidates = self._candidate_rules(source)
        names = [e["flower_id"] for e in self.queue["entries"]]
        self.queue_finished = (not self.queue["repeat"] and bool(names) and source == names[-1])
        if not candidates or self.queue_finished:
            self.queue_wait_reason = "queue_exhausted" if self.queue_finished else "no_usable_entries"
            self.policy.rules = (current,)
            return None
        target = candidates[0]
        from core.petal_catalog_runtime import (CatalogRuntime, LOCATE_BASE_SECONDS,
            LOCATE_SECONDS_PER_ROW, LOCATE_MAX_SECONDS)
        rows = self._locate_rows(source, target.flower)
        budget = min(LOCATE_MAX_SECONDS, LOCATE_BASE_SECONDS + LOCATE_SECONDS_PER_ROW * rows) if rows is not None else LOCATE_MAX_SECONDS
        lead = max(PRELOCATE_MIN_LEAD, math.ceil(1.5 * budget * CONSUMPTION_PER_SECOND))
        if card["count"] > current.reserve + SWITCH_THRESHOLD + lead:
            self.source_context = None
            return frame
        visible = frame["catalog"]["cards"].get(target.flower)
        if (visible and visible.get("count_confirmed") is True
                and type(visible.get("count")) is int
                and visible["count"] < target.reserve + SWITCH_THRESHOLD + MIN_USEFUL_EXTRA):
            self.queue_wait_reason = "target_unavailable"
            return None
        if (source in FLOWERS and target.flower in FLOWERS and visible
                and visible.get("action_safe") is True
                and menu.get("selection_evidence") == "unique_card_highlight"
                and card.get("count_confirmed") is True
                and isinstance(visible.get("tap"), (list, tuple)) and len(visible["tap"]) == 2
                and abs(visible["tap"][0] - COL_X[target.flower]) <= .045
                and .50 <= visible["tap"][1] <= .89):
            self.policy.rules = (current, target)
            return frame
        context = dict(name=source, header_signature=frame["catalog"].get("header_signature"))
        self.source_context = context
        point = visible.get("tap") if visible else None
        tappable = (visible and visible.get("action_safe") is True
                    and isinstance(point, (tuple, list)) and len(point) == 2
                    and all(finite(v) for v in point) and .50 <= point[1] <= .89)
        if not tappable:
            runtime = CatalogRuntime(self.phone, self.path, self._runtime_publish, self.stop,
                                     clock=self.clock, monotonic=self.monotonic,
                                     catalog=self.catalog_snapshot)
            revision = self.applied_revision
            self.locate_progress = dict(target=target.flower, started=self.monotonic(), budget=budget)
            self.emit("waiting", "locating_next_flower", frame)
            try:
                located = await runtime.locate(target.flower, source, context["header_signature"],
                                               reserve=current.reserve, target_reserve=target.reserve,
                                               budget_rows=rows)
            finally:
                self.locate_progress = None
            self._extend_identity(context, located)
            self._merge_stock(located.observed)
            self._emit_inventory()
            if self.stop.is_set():
                return None
            if self.controls["queue"]["revision"] != revision:
                self.policy._reset("queue_updated")
                return None
            if located.status != "found":
                if located.status in {"not_found", "budget_exhausted"}:
                    failures = self.target_failures.get(target.flower, 0) + 1
                    self.target_failures[target.flower] = failures
                    if failures >= TARGET_FAILURE_LIMIT:
                        self.target_skip_until[target.flower] = self.clock() + TARGET_SKIP_SECONDS
                        self.queue_wait_reason = "target_unavailable"
                    else:
                        self.queue_wait_reason = "catalog_target_not_found"
                elif located.status in {"target_empty", "target_low"}:
                    self.queue_wait_reason = "target_unavailable"
                elif located.status == "source_low":
                    self.queue_wait_reason = "source_low"
                else:
                    self.queue_wait_reason = "catalog_target_unverified"
                return None
            # Do not reuse returned geometry as permission to tap.
            frame = await self.observe()
            menu = frame["menu"]
            if self.controls["queue"]["revision"] != revision:
                self.policy._reset("queue_updated")
                return None
        matched = next((ref for ref in self._identity_refs(context)
                        if header_matches(ref, frame["catalog"].get("header_signature"))), None)
        if matched is None or frame["catalog"].get("selected") not in (None, source):
            raise WatchFault("unexpected_selection_change")
        header = menu.get("header_remaining")
        if (menu.get("selected") != source or type(header) is not int
                or menu.get("header_conflict") or menu.get("header_roi_remaining") != header):
            return None
        target_card = frame["catalog"]["cards"].get(target.flower)
        if (not target_card or target_card.get("count_confirmed") is not True
                or target_card.get("action_safe") is not True
                or type(target_card.get("count")) is not int):
            return None
        if target_card["count"] < target.reserve + SWITCH_THRESHOLD + MIN_USEFUL_EXTRA:
            self.queue_wait_reason = "target_unavailable"
            return None
        self.policy.rules = (current, target)
        frame["catalog_target_verified"] = True
        frame["catalog_source"] = {**context, "header_signature": matched, "count": header}
        return frame

    @staticmethod
    def _identity_refs(context):
        """Header signatures that prove an offscreen source (see LocateResult)."""
        return context.get("header_signatures") or [context["header_signature"]]

    @staticmethod
    def _extend_identity(context, located):
        extra = [list(sig) for sig in getattr(located, "identity_signatures", ()) or ()]
        context["header_signatures"] = [context["header_signature"], *extra]

    def _note_capture_loss(self):
        """Ask the worker to rebuild the controller once capture stayed lost.

        Only read-only waits reach here; an uncertain tap/scroll keeps its own
        terminal handling and is never followed by a reconnect.
        """
        now = self.monotonic()
        if self.capture_lost_since is None:
            self.capture_lost_since = now
        elif now - self.capture_lost_since >= CAPTURE_RECONNECT_SECONDS and not self.action_uncertain:
            raise ControllerLost("capture_lost")

    def _preselect_candidates(self, source):
        """Queue entries to pre-select while idle, in queue order after ``source``."""
        entries = list(self.queue.get("entries", [])) if isinstance(self.queue, dict) else []
        names = [e["flower_id"] for e in entries]
        if source in names:
            index = names.index(source)
            order = entries[index + 1:] + (entries[:index] if self.queue.get("repeat") else [])
        else:
            order = entries
        candidates = []
        for entry in order:
            name = entry["flower_id"]
            if name == source or self.target_skip_until.get(name, 0) > self.clock():
                continue
            stock = self.known_stock.get(name, {})
            if (self._stock_fresh(stock)
                    and stock["count"] < entry["reserve"] + SWITCH_THRESHOLD + MIN_USEFUL_EXTRA):
                continue
            candidates.append(entry)
        return candidates

    async def preselect_queue_target(self, frame):
        """While the player is not planting, select the first usable queue flower.

        Runs only on explicit not-planting evidence when the selected flower is
        outside the queue or below its useful stock. One bounded locate, one
        fresh-frame tap with every catalog gate, then a short verification; it
        never starts planting. Each (revision, source, target) is tried once.
        Returns True when an attempt was made (the caller re-observes).
        """
        menu = frame.get("menu", {})
        source = menu.get("selected")
        catalog = frame.get("catalog", {})
        if (self.controls is None or self.action_uncertain or self.selection_fault
                or menu.get("planting") is not False or not self.action_fresh(frame)
                or catalog.get("valid") is not True or flower_name(source) is None
                or menu.get("selection_evidence") != "unique_card_highlight"):
            return False
        entries = list(self.queue.get("entries", []))
        names = [e["flower_id"] for e in entries]
        card = menu.get("cards", {}).get(source, {})
        count = card.get("count")
        source_reserve = next((e["reserve"] for e in entries if e["flower_id"] == source), 0)
        if (source in names and type(count) is int and card.get("count_confirmed") is True
                and count >= source_reserve + SWITCH_THRESHOLD + MIN_USEFUL_EXTRA):
            return False
        candidates = self._preselect_candidates(source)
        if not candidates:
            return False
        target = candidates[0]
        key = (self.applied_revision, source, target["flower_id"])
        if key in self.preselect_attempts:
            return False
        self.preselect_attempts.add(key)
        signature = catalog.get("header_signature")
        revision = self.controls["queue"]["revision"]
        from core.petal_catalog_runtime import (CatalogRuntime, LOCATE_BASE_SECONDS,
            LOCATE_SECONDS_PER_ROW, LOCATE_MAX_SECONDS)
        rows = self._locate_rows(source, target["flower_id"])
        budget = (min(LOCATE_MAX_SECONDS, LOCATE_BASE_SECONDS + LOCATE_SECONDS_PER_ROW * rows)
                  if rows is not None else LOCATE_MAX_SECONDS)
        runtime = CatalogRuntime(self.phone, self.path, self._runtime_publish, self.stop,
                                 clock=self.clock, monotonic=self.monotonic,
                                 catalog=self.catalog_snapshot)
        self.locate_progress = dict(target=target["flower_id"], started=self.monotonic(), budget=budget)
        # Same offscreen source proof as a planting cross-page switch: once
        # the source card scrolls away, a matching header keeps its identity.
        # It stays set after an unavailable attempt so a scrolled-away menu
        # still reads as the same source instead of selected_flower_offscreen.
        self.source_context = dict(name=source, header_signature=signature)
        self.emit("waiting", "preselecting_queue_flower", frame)
        try:
            located = await runtime.locate(target["flower_id"], source, signature,
                                           reserve=source_reserve, target_reserve=target["reserve"],
                                           budget_rows=rows, source_guard=False)
        finally:
            self.locate_progress = None
        self._extend_identity(self.source_context, located)
        self._merge_stock(located.observed)
        self._emit_inventory()
        if self.stop.is_set() or self.controls["queue"]["revision"] != revision:
            return True
        if located.status != "found":
            if located.status in {"not_found", "budget_exhausted"}:
                self.target_failures[target["flower_id"]] = self.target_failures.get(target["flower_id"], 0) + 1
            self.emit("waiting", "preselect_unavailable", frame)
            return True
        # Never reuse locate geometry as tap permission.
        fresh = await self.observe()
        fmenu, fcatalog = fresh.get("menu", {}), fresh.get("catalog", {})
        target_card = fcatalog.get("cards", {}).get(target["flower_id"])
        header = fmenu.get("header_remaining")
        if (self.stop.is_set() or self.controls["queue"]["revision"] != revision
                or fmenu.get("planting") is not False or not self.action_fresh(fresh)
                or fcatalog.get("selected") not in (None, source)
                or fmenu.get("selected") not in (None, source)
                or not any(header_matches(ref, fcatalog.get("header_signature"))
                           for ref in self._identity_refs(self.source_context))
                or not target_card or target_card.get("action_safe") is not True
                or target_card.get("count_confirmed") is not True
                or type(target_card.get("count")) is not int
                or target_card["count"] < target["reserve"] + SWITCH_THRESHOLD + MIN_USEFUL_EXTRA):
            self.emit("waiting", "preselect_unavailable", fresh)
            return True
        fresh["catalog_target_verified"] = True
        matched = next(ref for ref in self._identity_refs(self.source_context)
                       if header_matches(ref, fcatalog.get("header_signature")))
        fresh["catalog_source"] = dict(name=source, header_signature=matched, count=header)
        self.diagnostics.update(source=source, target=target["flower_id"],
                                action="switch", action_stage="requested")
        self.action_uncertain = True
        try:
            ack = await self.phone.tap_catalog_label(fresh, target=target["flower_id"],
                                                     source=source, idle=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if str(exc) in SWITCH_GATES and getattr(self.phone, "actions_enabled", True) is True:
                # Rejected by a gate before dispatch: nothing reached the phone.
                self.action_uncertain = False
                self.diagnostics["action_stage"] = "gate_rejected"
                self.emit("waiting", "preselect_unavailable", fresh)
                return True
            self.diagnostics["action_stage"] = "uncertain"
            raise WatchFault("switch_delivery_unverified") from exc
        if not finite(ack):
            raise WatchFault("switch_delivery_unverified")
        self.diagnostics.update(action_stage="acknowledged", ack_at=ack)
        started = self.monotonic()
        while not self.stop.is_set():
            if self.monotonic() - started >= PRESELECT_VERIFY_SECONDS:
                raise WatchFault("switch_unconfirmed")
            await self.delay(.6)
            try:
                seen = await asyncio.wait_for(self.observe(), timeout=14)
            except asyncio.CancelledError:
                raise
            except Exception:
                continue
            if not self.observation_fresh(seen) or seen.get("observed_at", 0) <= ack:
                continue
            selected = self._selected(seen)
            if selected not in (None, source, target["flower_id"]):
                raise WatchFault("switch_unconfirmed")
            if selected == target["flower_id"]:
                self.action_uncertain = False
                self.source_context = None
                self.last_selected = selected
                self.selection_fault = False
                self.diagnostics.update(action_stage="verified")
                self.emit("waiting", "queue_flower_preselected", seen)
                return True
        return True

    async def handle_controls(self):
        if self.controls is None or self.action_uncertain:
            return False
        self.apply_queue()
        scan_id = self.controls.pop("scan_id", None)
        if not scan_id:
            return False
        from core.petal_catalog_runtime import CatalogRuntime
        self.catalog_runtime = CatalogRuntime(self.phone,self.path,self.publish,self.stop,
                                              clock=self.clock,monotonic=self.monotonic)
        self.emit("waiting", "catalog_scanning")
        reserves = {e["flower_id"]: e["reserve"] for e in self.queue["entries"]}
        self.catalog_snapshot = await self.catalog_runtime.scan(scan_id, reserves=reserves)
        self._seed_stock(self.catalog_snapshot)
        self.policy._reset("screen_unverified")
        reason = self.catalog_snapshot.get("reason")
        if reason in {"header_mismatch", "selected_mismatch", "selected_ambiguous", "header_conflict"}:
            raise WatchFault("unexpected_selection_change")
        if (reason == "scroll_delivery_unverified"
                or getattr(self.phone, "actions_enabled", True) is False):
            self.action_uncertain = True
            self.policy.enabled = False
            raise WatchFault("scroll_delivery_unverified")
        if reason in {"unexpected_selection_change", "catalog_restore_unverified",
                      "scroll_unacknowledged", "catalog_header_mismatch", "scan_failed"}:
            raise WatchFault(reason)
        if self.controls.get("scan_only"):
            self.stop.set()
        return True

    def complete(self, frame):
        """Observation gates are separate from optional target click gates.

        The selected card is not clicked: its fresh number, selection and header
        agreement suffice for observation. Each future target still needs exact
        identity, stock confidence AND safe geometry before entering policy.
        """
        menu = frame.get("menu", {})
        age = self.frame_age(frame)
        observation_fresh = finite(age) and 0 <= age <= OBSERVATION_MAX_AGE
        action_fresh = finite(age) and 0 <= age <= ACTION_MAX_AGE
        issues, skipped = [], []
        if not observation_fresh:
            issues.append({"code": "frame_stale"})
        if frame.get("ocr", {}).get("width") != 1179 or frame.get("ocr", {}).get("height") != 2556:
            issues.append({"code": "screen_size_mismatch"})
        if menu.get("valid") is not True:
            issues.append({"code": "menu_unverified"})
        selected = menu.get("selected")
        if not flower_name(selected):
            issues.append({"code": "selected_flower_unknown"})
        self.skipped_flowers = set()
        flowers = list(dict.fromkeys([*(e["flower_id"] for e in self.queue["entries"]),
                                      *([selected] if flower_name(selected) else [])])) if self.controls is not None else FLOWERS
        for flower in flowers:
            card = menu.get("cards", {}).get(flower, {})
            count, confidence = card.get("count"), card.get("confidence", 0)
            failures = []
            if not card:
                failures.append({"code": "card_missing", "flower": flower})
            else:
                if type(count) is not int or count < 0:
                    failures.append({"code": "count_unreadable", "flower": flower})
                if not finite(confidence) or not .9 <= confidence <= 1:
                    failures.append({"code": "confidence_low", "flower": flower,
                                     "confidence": confidence if finite(confidence) else None})
                if flower != selected:
                    point = card.get("tap")
                    if (not isinstance(point, (list, tuple)) or len(point) != 2
                            or not all(finite(x) for x in point)
                            or (abs(point[0] - COL_X[flower]) > .045 if self.controls is None
                                else min(abs(point[0]-x) for x in (.20,.50,.80)) > .05)
                            or not .50 <= point[1] <= .89):
                        failures.append({"code": "label_outside_safe_area", "flower": flower})
            if flower == selected:
                issues.extend(failures)
            else:
                skipped.extend(failures)
                if failures:
                    self.skipped_flowers.add(flower)
        if flower_name(selected):
            source = menu.get("cards", {}).get(selected, {})
            header = menu.get("header_remaining")
            if menu.get("header_conflict") or (header is not None and source.get("count") != header):
                issues.append({"code": "source_header_mismatch", "flower": selected})
            elif header is None and not (menu.get("selection_evidence") == "unique_card_highlight"
                                         and source.get("count_confirmed") is True):
                issues.append({"code": "source_count_unconfirmed", "flower": selected})
        self.diagnostics = {"issues": issues, "skipped": skipped,
                            **{key: frame[raw]/1000 for key,raw in
                               (("capture_seconds","capture_duration_ms"),("ocr_seconds","ocr_duration_ms"),
                                ("total_seconds","total_duration_ms")) if finite(frame.get(raw))},
                            "frame_age_seconds": round(age, 3) if finite(age) else None,
                            "observation_fresh": observation_fresh,
                            "action_fresh": action_fresh,
                            "planting": menu.get("planting"),
                            "header_remaining": menu.get("header_remaining"),
                            "header_conflict": menu.get("header_conflict") is True,
                            "source_count_confirmed": menu.get("cards", {}).get(selected, {}).get("count_confirmed") is True,
                            "recovery_attempt": self.recovery_attempt, "max_recovery_attempts": 3}
        self._remember_low_observation(frame)
        return not issues

    async def delay(self, seconds):
        # Tests inject an advancing sleep; live sleeps wake as soon as stop is set.
        if self.sleep is not asyncio.sleep:
            await self.sleep(seconds)
            return
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def wait_screen(self, reason, frame=None, *, limit=180, passive=False,
                          manual_check=False):
        # Any gap invalidates confirmation samples; previously seen low stock
        # must not become a trigger after a lock, modal or screen transition.
        self.policy._reset("screen_unverified")
        if self.mismatch_since is None or self.mismatch_reason != reason:
            self.mismatch_since = self.monotonic()
        self.mismatch_reason = reason
        elapsed = self.monotonic() - self.mismatch_since
        count_failure = reason == COUNT_READ_RECOVERY_REASON
        if not count_failure:
            # A menu/foreground/selection boundary is a new session for the
            # read cadence too.  Only the dedicated count-read path may retain
            # its selected-flower identity through an unread frame.
            self._clear_low_recovery()
        if count_failure:
            retry = self._count_recovery_retry(frame or self.last_frame or {})
            # Count/OCR gaps are bounded read failures, not menu recovery.
            # They must never inherit the 30-second screen backoff.
            needs_help = limit is not None and elapsed >= limit
        else:
            retry = 2 if elapsed < 30 else 8
            expired = limit is not None and elapsed >= limit
            needs_help = manual_check or expired
            if expired and passive:
                # Keep observing, never spend the time budget on taps.
                retry = PASSIVE_SLOW_RETRY_SECONDS
        self.diagnostics.update(wait_elapsed_seconds=round(elapsed, 1),
                                retry_in_seconds=retry, recovery_attempt=self.recovery_attempt,
                                max_recovery_attempts=3, observation_only=True,
                                needs_manual_check=needs_help)
        if needs_help and not passive:
            self.diagnostics["retry_in_seconds"] = 0
            self.emit("waiting", reason, frame)
            raise WatchFault(reason)
        self.emit("waiting", reason, frame)
        await self.delay(retry)

    async def navigate(self, frame):
        """Keep menu recovery strictly read-only.

        The old implementation dispatched open/expand/scroll gestures when OCR
        missed a card.  Those gestures can land on a flower card and change the
        selected flower.  Keep the method for the injected phone API, but make
        the production watcher report a manual-check wait instead.  The prompt
        is shown at once, while reads stay on the fast cadence so the watch
        resumes within seconds of the player reopening the menu.
        """
        menu = frame["menu"]
        if self.stop.is_set():
            return False
        action = None
        if menu.get("valid") is not True and menu.get("sheet_y") is None:
            action = "open_menu"
        elif menu.get("valid") is False and isinstance(menu.get("sheet_y"), (int,float)) and .56 < menu["sheet_y"] < .63:
            action = "expand_sheet"
        if action is None:
            return False
        self.diagnostics.update(action=action, action_stage="failed",
                                navigation_disabled=True, observation_only=True,
                                needs_manual_check=True)
        await self.wait_screen(
            NAVIGATION_DISABLED_REASON,
            frame,
            limit=MENU_RECHECK_WINDOW,
            passive=True,
            manual_check=True,
        )
        return True

    async def switch(self, proposal, frame):
        if self.stop.is_set():
            return
        if self.controls is not None and frame.get("queue_revision") != self.controls["queue"]["revision"]:
            self.policy.reject_before_dispatch()
            return
        if not self.action_fresh(frame):
            self.action_uncertain = False
            self.diagnostics.update(action="switch", action_stage="gate_rejected",
                                    observation_only=True, needs_manual_check=True)
            await self.wait_screen(ACTION_FRESHNESS_REASON, frame, limit=60, passive=True)
            return
        self.diagnostics.update(source=proposal.source, target=proposal.target,
                                action="switch", action_stage="requested")
        self.emit("switching", "switch_requested", frame)
        self.action_uncertain = True
        # Dispatch and post-dispatch observation have distinct failure modes.
        # Never turn a missing label after a known ACK into a second tap.
        try:
            method = self.phone.tap_catalog_label if frame.get("catalog_target_verified") else self.phone.tap_label
            ack = await method(frame, target=proposal.target, source=proposal.source)
            if not self.policy.mark_dispatched(ack):
                raise WatchFault("switch_delivery_unverified")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if (str(exc) in SWITCH_GATES and getattr(self.phone, "actions_enabled", True) is True
                    and self.policy.reject_before_dispatch()):
                self.action_uncertain = False
                self.diagnostics["action_stage"] = "gate_rejected"
                await self.wait_screen(str(exc) if str(exc) in SCREEN_GATES else
                    "inventory_or_screen_unverified", frame, passive=True)
                return
            self.policy.switch_failed()
            self.diagnostics["action_stage"] = "uncertain"
            self.emit("verifying", "switch_delivery_unverified")
            raise WatchFault("switch_delivery_unverified") from exc

        self.diagnostics.update(action_stage="acknowledged", ack_at=ack, observation_only=True)
        self.emit("verifying", "verifying_switch")
        started = self.monotonic()
        capture_failed_since = None
        while not self.stop.is_set():
            elapsed = self.monotonic() - started
            if elapsed >= VERIFY_MAX_SECONDS:
                self.policy.switch_failed()
                raise WatchFault("switch_unconfirmed")
            interval = min(.6 if elapsed < 12 else 2 if elapsed < 60 else 8,
                           VERIFY_MAX_SECONDS - elapsed)
            await self.delay(interval)
            if self.stop.is_set():
                return
            # Report liveness before a read as well as after it, so a 30s
            # passive delay + slow OCR cleanup cannot trip the 45s watchdog.
            self.diagnostics.update(wait_elapsed_seconds=round(self.monotonic()-started, 1),
                                    retry_in_seconds=0)
            self.emit("verifying", "verifying_switch" if elapsed < 12 else "post_tap_waiting_for_screen")
            try:
                # Bound each read independently; passive waiting never retries
                # a tap, creates a new session, or starts/stops planting.
                remaining = VERIFY_MAX_SECONDS - (self.monotonic() - started)
                if remaining <= 0:
                    self.policy.switch_failed()
                    raise WatchFault("switch_unconfirmed")
                fresh = await asyncio.wait_for(self.observe(), timeout=min(14, remaining))
                if self.stop.is_set():
                    return
                if self.monotonic() - started >= VERIFY_MAX_SECONDS:
                    self.policy.switch_failed()
                    raise WatchFault("switch_unconfirmed")
                valid = self.complete(fresh) and self.action_fresh(fresh)
                capture_failed_since = None
                selected = self._selected(fresh)
                if (valid and fresh["observed_at"] > ack
                        and selected not in (None, proposal.source, proposal.target)):
                    self.policy.switch_failed()
                    raise WatchFault("switch_unconfirmed")
                elapsed = self.monotonic() - started
                self.diagnostics.update(source=proposal.source, target=proposal.target, action="switch",
                    action_stage="verifying" if elapsed < 60 else "unconfirmed", ack_at=ack,
                    wait_elapsed_seconds=round(elapsed, 1), retry_in_seconds=interval,
                    observation_only=True, needs_manual_check=elapsed >= 60)
                self.emit("verifying", "verifying_switch" if elapsed < 12 else "post_tap_waiting_for_screen", fresh)
                reading = next((x for x in self.readings(fresh) if x.flower == fresh["menu"].get("selected")), None)
                if (reading is not None and valid
                        and self.policy.verify(reading, self.clock())):
                    names = [e["flower_id"] for e in self.queue["entries"]]
                    if (proposal.source in names and proposal.target in names
                            and names.index(proposal.target) < names.index(proposal.source)):
                        self.target_failures.clear()
                        self.target_skip_until.clear()
                    self.switch_count += 1
                    self.last_switch_at = self.clock()
                    self.action_uncertain = False
                    self.last_selected = self._selected(fresh)
                    self.selection_fault = False
                    self.selection_before = self.selection_after = None
                    self.navigation.clear()
                    self.recovery_attempt = 0
                    self.mismatch_since = self.mismatch_reason = None
                    self.diagnostics.update(action_stage="verified", observation_only=False,
                        needs_manual_check=False, retry_in_seconds=0, wait_elapsed_seconds=0,
                        recovery_attempt=0)
                    self.emit("watching", "switch_verified", fresh)
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if isinstance(exc, WatchFault):
                    raise
                code = str(exc)
                recoverable_gate = code in ("device_locked_or_unknown", "active_app_mismatch")
                if recoverable_gate:
                    capture_failed_since = None
                elif capture_failed_since is None:
                    capture_failed_since = self.monotonic()
                elapsed = self.monotonic() - started
                self.diagnostics = {"issues":[{"code": code if recoverable_gate else "capture_failed"}],
                    "skipped":[], "source":proposal.source, "target":proposal.target,
                    "action":"switch", "action_stage":"unconfirmed", "ack_at":ack,
                    "observation_only":True, "needs_manual_check":True,
                    "wait_elapsed_seconds":round(elapsed,1), "retry_in_seconds":interval}
                # A broken capture channel cannot be repaired by blindly
                # recreating UI sessions. Bound real I/O failure, not OCR gaps.
                if capture_failed_since is not None and self.monotonic() - capture_failed_since >= 60:
                    self.policy.switch_failed()
                    self.diagnostics["retry_in_seconds"] = 0
                    self.emit("verifying", "post_tap_capture_unavailable")
                    raise WatchFault("post_tap_capture_unavailable") from exc
                self.emit("verifying", "post_tap_waiting_for_screen")

    async def run(self):
        while not self.stop.is_set():
            if await self.handle_controls():
                continue
            if self.mismatch_since is not None:
                self.diagnostics.update(wait_elapsed_seconds=round(self.monotonic()-self.mismatch_since, 1),
                                        retry_in_seconds=0)
                self.emit("waiting", self.mismatch_reason)
            try:
                # Even the slow passive cadence (PASSIVE_SLOW_RETRY_SECONDS)
                # must leave room below the supervisor's 45s telemetry
                # watchdog for a bounded read.
                frame = await self.observe()
            except Exception as exc:
                code = str(exc)
                self.diagnostics = {"issues": [], "skipped": []}
                if code in ("device_locked_or_unknown", "active_app_mismatch"):
                    await self.wait_screen(code, limit=120, passive=True)
                    continue
                self._note_capture_loss()
                await self.wait_screen("capture_waiting", limit=120, passive=True)
                continue
            self.capture_lost_since = None
            if self.stop.is_set():
                return
            menu = frame["menu"]
            self.apply_queue(menu.get("selected"))
            if (self.controls is not None and frame.get("catalog", {}).get("valid") is True
                    and menu.get("selected") is None):
                await self.wait_screen("selected_flower_offscreen", frame, passive=True, manual_check=True)
                continue
            if not self._track_selection(frame):
                await self.wait_screen(UNEXPECTED_SELECTION_REASON, frame, limit=0, passive=True)
                continue
            # Explicit idle/empty evidence must win over a missing optional
            # card or unreadable target.  This is still observation-only: the
            # watcher never starts planting or selects a replacement here.
            if self._verified_exhaustion(frame):
                if not self.action_uncertain and not self.selection_fault:
                    self.manual_adoption_allowed = True
                self._clear_low_recovery()
                self.diagnostics = {"issues": [], "skipped": [],
                                    "planting": False,
                                    "observation_only": True,
                                    "needs_manual_check": True}
                await self.wait_screen(PETALS_EXHAUSTED_REASON, frame,
                                       limit=None, passive=True,
                                       manual_check=True)
                continue
            if self.controls is not None and self.complete(frame) and not self.selection_fault:
                try:
                    prepared = await self.prepare_catalog_target(frame)
                except Exception as exc:
                    if (str(exc) in {"unexpected_selection_change", "scroll_delivery_unverified",
                                     "catalog_header_mismatch"}
                            or getattr(self.phone, "actions_enabled", True) is False):
                        self.action_uncertain = getattr(self.phone, "actions_enabled", True) is False
                        raise WatchFault("scroll_delivery_unverified" if self.action_uncertain else str(exc)) from exc
                    if str(exc) in SCREEN_GATES:
                        await self.wait_screen(str(exc), frame, limit=120, passive=True)
                        continue
                    if isinstance(exc, TimeoutError) or str(exc) in {"capture_or_connection_failed", "capture_failed"}:
                        self._note_capture_loss()
                        await self.wait_screen("capture_waiting", limit=120, passive=True)
                        continue
                    # Programming/protocol failures are not evidence that a
                    # flower is absent, and must not become a silent retry.
                    raise WatchFault("controller_unavailable") from exc
                if prepared is None:
                    await self.wait_screen(self.queue_wait_reason or "catalog_target_unverified",
                                           frame, passive=True)
                    continue
                frame, menu = prepared, prepared["menu"]
            complete = self.complete(frame)
            if not self._track_selection(frame):
                await self.wait_screen(UNEXPECTED_SELECTION_REASON, frame, limit=0, passive=True)
                continue
            if not complete:
                if await self.navigate(frame):
                    continue
                reason = (COUNT_READ_RECOVERY_REASON
                          if self._count_read_failure(frame)
                          else "inventory_or_screen_unverified")
                await self.wait_screen(reason, frame,
                                       limit=LOW_STOCK_RECOVERY_WINDOW
                                       if reason == COUNT_READ_RECOVERY_REASON else 180,
                                       passive=True)
                continue
            if menu.get("planting") is False and await self.preselect_queue_target(frame):
                continue
            if menu.get("planting") is not True:
                await self.wait_screen("waiting_for_manual_planting" if menu.get("planting") is False
                                       else "planting_unverified", frame,
                                       limit=None if menu.get("planting") is False else 120, passive=True)
                continue
            if not self.action_fresh(frame):
                await self.wait_screen(ACTION_FRESHNESS_REASON, frame, limit=60, passive=True)
                continue
            samples = self.readings(frame)
            current = next(x for x in samples if x.flower == menu["selected"])
            if self.controls is not None:
                if self.applied_revision != self.controls["queue"]["revision"]:
                    continue
                frame["queue_revision"] = self.applied_revision
            proposal = self.policy.observe(current, samples, self.clock())
            if self.policy.reason == "no_allowed_stock":
                if self.controls is not None:
                    await self.wait_screen("no_usable_entries", frame, limit=120, passive=True)
                    continue
                if self.skipped_flowers:
                    if await self.navigate(frame):
                        continue
                    await self.wait_screen(COUNT_READ_RECOVERY_REASON, frame,
                                           limit=LOW_STOCK_RECOVERY_WINDOW,
                                           passive=True)
                    continue
                await self.wait_screen("no_allowed_stock", frame, limit=60, passive=True)
                continue
            if self.mismatch_since is not None:
                self.navigation.clear()
                self.recovery_attempt = 0
            self.mismatch_since = None
            self.mismatch_reason = None
            if proposal:
                await self.switch(proposal, frame)
            else:
                self.emit("watching", self.policy.reason, frame)
                reserve = next((r.reserve for r in self.policy.rules if r.flower == current.flower), 0)
                extra = current.remaining - reserve
                await self.delay(.7 if extra <= SWITCH_THRESHOLD else 2 if extra <= 15 else 10)
