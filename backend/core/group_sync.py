"""Strict multi-device simulation coordination.

The desktop can keep more than one iPhone connected at the same time.  The
normal group implementation uses one primary engine and lightweight follower
engines, which is deliberately efficient but has an important safety edge:
if the primary or a follower disappears, the surviving phone must not keep
walking while the other phone is being recovered.

``GroupSyncCoordinator`` owns only that cross-device safety policy.  It does
not own a device connection, a route handler, or a global engine lock.  It is
called from the engine event/health callbacks in ``main.py`` and uses short
critical sections around its own bookkeeping.  Device operations happen after
the bookkeeping lock is released so an engine's emitted state events cannot
deadlock the coordinator.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from models.schemas import SimulationState

logger = logging.getLogger(__name__)


GROUP_MODES = frozenset({"continue", "strict"})
DEFAULT_GROUP_MODE = "strict"
GROUP_EVENT_HISTORY_LIMIT = 32


DYNAMIC_STATES = frozenset({
    SimulationState.NAVIGATING,
    SimulationState.LOOPING,
    SimulationState.MULTI_STOP,
    SimulationState.RANDOM_WALK,
})


class FollowerAttachError(RuntimeError):
    """A follower could not produce its bounded first-write readiness ACK."""


def _key(udid: str | None) -> str:
    return str(udid or "").strip().lower()


def _state_value(state: Any) -> str:
    value = getattr(state, "value", state)
    return str(value or "")


def _is_dynamic(state: Any) -> bool:
    value = getattr(state, "value", state)
    return value in DYNAMIC_STATES or value in {
        item.value for item in DYNAMIC_STATES
    }


@dataclass
class _Ack:
    udid: str
    sequence: int
    lat: float
    lng: float
    requested_at: float
    acknowledged_at: float
    latency_ms: float
    # ``sequence`` is local to an engine.  A follower can additionally carry
    # the primary's sequence so that ACK telemetry is compared against the
    # same logical observation instead of two unrelated per-device counters.
    group_sequence: int | None = None
    group_id: str | None = None
    accepted: bool = True


@dataclass
class _Recovery:
    group_id: str
    expected: dict[str, str]
    primary_key: str | None
    snapshot: dict | None
    lost: set[str] = field(default_factory=set)
    degraded: set[str] = field(default_factory=set)
    rejoined: set[str] = field(default_factory=set)
    paused: set[str] = field(default_factory=set)
    attempt: int = 1
    max_attempts: int = 3
    primary_lost: bool = False
    # A resilient leader handoff may leave the old leader missing while the
    # promoted survivor keeps walking. Once that survivor has entered its
    # route (or was already running one), never replay the snapshot on each
    # later peer rejoin.
    leader_handoff_complete: bool = False
    reconcile_inflight: bool = False
    cancelled: bool = False
    # A recovery remains inspectable after automatic retries are exhausted.
    # ``terminal`` is deliberately separate from ``cancelled``: retry is
    # allowed for an exhausted session, while a user cancellation suppresses
    # every late reconnect/resume callback for that session.
    terminal: bool = False
    terminal_reason: str | None = None
    deadline_at: float | None = None
    # A normal auto-sync follower may be registered before a strict recovery
    # has a group id.  If that writer is retired when the recovery boundary
    # opens, a later healthy callback must re-attach it and await its first
    # ACK before the leader is allowed to resume.
    follower_attach_required: set[str] = field(default_factory=set)
    # Preserve the precise attach/reconcile failure that led to a retry or
    # terminal state. The public status payload is intentionally additive so
    # an exhausted recovery does not collapse useful diagnostics into the
    # generic ``follower_attach_failed`` terminal reason.
    last_failure: list[dict[str, str]] = field(default_factory=list)


class GroupSyncCoordinator:
    """Coordinate strict pause/recovery semantics for a device group.

    A coordinator is intentionally attached to one ``AppState`` instance.
    Groups are discovered from the engine table at the first dynamic-channel
    degradation; no persistent membership is written to disk.  This keeps
    single-device behaviour unchanged and avoids treating a newly connected
    idle phone as a member of an unrelated route.
    """

    EVENT_TYPE = "group_sync"

    def __init__(
        self,
        app_state,
        *,
        strict_sync: bool = True,
        mode: str | None = None,
        policy: str | None = None,
        max_recovery_attempts: int = 3,
        retry_delays: tuple[float, ...] = (1.0, 2.0),
        clock: Callable[[], float] = time.monotonic,
        recovery_timeout: float = 30.0,
        max_recovery_seconds: float | None = None,
        max_recovery_duration: float | None = None,
        follower_ack_timeout: float = 5.0,
        first_ack_timeout: float | None = None,
        follower_failure_threshold: int = 3,
        **compat_options: Any,
    ) -> None:
        self.app_state = app_state
        # ``strict_sync`` is the historical constructor flag.  Keep its
        # default strict behaviour for library callers/tests, while allowing
        # AppState to opt into the new resilient policy with ``mode=``.
        # ``policy`` is accepted as a readable alias for API/integration
        # callers that use the public status terminology.
        requested_mode = mode if mode is not None else policy
        if requested_mode is None:
            requested_mode = "strict" if bool(strict_sync) else "continue"
        requested_mode = str(requested_mode or "").strip().casefold()
        if requested_mode not in GROUP_MODES:
            raise ValueError("group mode must be 'continue' or 'strict'")
        self.mode = requested_mode
        self.strict_sync = self.mode == "strict"
        self.max_recovery_attempts = max(1, int(max_recovery_attempts))
        self.retry_delays = tuple(max(0.0, float(value)) for value in retry_delays) or (1.0,)
        self._clock = clock
        # Keep the constructor tolerant of names used by the earlier review
        # notes/tests (``max_outage_seconds`` and ``attach_timeout``) while
        # exposing one canonical contract to callers.
        if max_recovery_seconds is None:
            max_recovery_seconds = max_recovery_duration
        if max_recovery_seconds is None:
            max_recovery_seconds = compat_options.pop("max_outage_seconds", None)
        if max_recovery_seconds is not None:
            recovery_timeout = max_recovery_seconds
        if first_ack_timeout is None:
            first_ack_timeout = compat_options.pop("attach_timeout", None)
        if first_ack_timeout is not None:
            follower_ack_timeout = first_ack_timeout
        self.recovery_timeout = max(0.0, float(recovery_timeout))
        self.follower_ack_timeout = max(0.05, float(follower_ack_timeout))
        self.follower_failure_threshold = max(1, int(follower_failure_threshold))
        self._lock = asyncio.Lock()
        self._recovery: _Recovery | None = None
        self._last_payload: dict[str, Any] | None = None
        self._follower_starter: Callable[[str, str], Any] | None = None
        # Explicit recovery retry asks the owning Wi-Fi/session layer to
        # schedule a reconnect for a frozen member.  The callback is optional
        # so the core remains usable in hardware-free tests; when absent the
        # app state's manager is consulted lazily at retry time.
        self._recovery_reconnector: Callable[[str, str], Any] | None = None
        self._retry_task: asyncio.Task | None = None
        self._deadline_task: asyncio.Task | None = None
        self._resume_tasks: dict[str, set[asyncio.Task]] = {}
        self._follower_tasks: dict[str, set[asyncio.Task]] = {}
        self._reconnect_tasks: dict[str, set[asyncio.Task]] = {}
        # Normal auto-sync starts before a recovery has a group id.  Keep
        # those unscoped writers separately so the first recovery boundary can
        # retire them instead of letting a stale ``group_id=None`` loop write
        # through the pause/terminal transition.
        self._unscoped_follower_tasks: set[asyncio.Task] = set()
        self._cancelled_groups: set[str] = set()
        # Transport handoffs (USB <-> Wi-Fi) are owned by the Wi-Fi/session
        # layer, but their route safety boundary belongs here.  Keep the
        # operation metadata in-memory so a controller can complete or roll
        # back the exact group session it started without mutating the route
        # snapshot or discovering a new member set.
        self._transport_switches: dict[str, dict[str, Any]] = {}
        self._route_hold: bool = False
        self._route_hold_group_id: str | None = None

        # Membership is intentionally process-local.  ``_configured_members``
        # contains explicit include/exclude choices; an omitted identity is
        # enabled by default.  ``_frozen_members`` is populated at the actual
        # group route/follower start and is then the only source used by a
        # recovery.  This prevents an idle third phone connected later from
        # becoming an implicit member of an already-running route.
        self._configured_members: dict[str, bool] = {}
        self._configured_udids: dict[str, str] = {}
        self._resting_members: set[str] = set()
        self._frozen_members: dict[str, str] | None = None
        self._frozen_route_kind: str | None = None
        self._frozen_at: float | None = None
        # Initial teleports emit IDLE before a route handler reaches its
        # dynamic state.  Keep the membership snapshot through that startup
        # window; otherwise two-device routes can lose their frozen set
        # before either loop actually begins.
        self._route_start_pending: bool = False
        self._membership_generation: int = 0
        # Follower writers need a per-member fence in resilient mode. A
        # single group generation would retire every healthy follower when a
        # peer drops, defeating the point of ``continue`` mode. The public
        # membership generation still advances at every recovery boundary;
        # these member tokens identify only the writer that must be retired
        # (or all writers for a leader handoff/stop).
        self._member_generations: dict[str, int] = {}

        # Position ACK telemetry.  This is deliberately in-memory: it is
        # operational telemetry, not user data, and a new session should not
        # inherit old timing values.
        # Keep the concrete engine identity separately from route/recovery
        # state. A replacement can arrive while a recovery is already
        # terminal, and that lifecycle callback still needs to retire the old
        # engine's local sequence before an explicit retry.
        self._engine_refs: dict[str, Any] = {}
        self._acks: dict[str, _Ack] = {}
        self._last_ack_delta_ms: float = 0.0
        self._max_ack_delta_ms: float = 0.0
        self._last_group_sequence: int | None = None
        self._expected_positions: dict[str, tuple[float, float, int | None]] = {}
        self._follower_failure_counts: dict[str, int] = {}
        # Public group status is deliberately additive and bounded.  Keep a
        # compact event trail in memory; it is operational telemetry, never
        # persisted route/user data.
        self._event_history: deque[dict[str, Any]] = deque(
            maxlen=GROUP_EVENT_HISTORY_LIMIT
        )
        self._last_event_wall: float | None = None
        # Lifespan shutdown happens before the device/session teardown.  A
        # late disconnect/health callback must not create a fresh recovery or
        # schedule an auto-resume while those owners are being dismantled.
        self._shutting_down = False

    @property
    def is_recovering(self) -> bool:
        """Whether a strict group is waiting for a member to recover."""
        recovery = self._recovery
        return bool(
            recovery is not None
            and not recovery.cancelled
            and not recovery.terminal
        )

    @property
    def has_frozen_group(self) -> bool:
        """Whether a route/follower group has a frozen membership snapshot."""
        return bool(self._frozen_members)

    @property
    def holds_route(self) -> bool:
        """Whether this coordinator owns a route handoff/recovery boundary.

        The old USB/Wi-Fi watchdogs historically checked only
        :attr:`is_recovering`.  That is intentionally false for an exhausted
        recovery, and a user-cancelled recovery is removed from
        ``_recovery``.  Both states still retain a snapshot and must block a
        late legacy ``resume_from_snapshot`` callback.  A frozen live group
        also belongs to the coordinator even before it enters recovery.
        """
        return bool(
            self._route_hold
            or self._recovery is not None
            or self._frozen_members
        )

    @property
    def blocks_auto_resume(self) -> bool:
        """Alias used by transport/watchdog integrations."""
        return self.holds_route

    @property
    def route_hold_group_id(self) -> str | None:
        recovery = self._recovery
        if recovery is not None:
            return recovery.group_id
        return self._route_hold_group_id

    @property
    def recovery_group_id(self) -> str | None:
        recovery = self._recovery
        return recovery.group_id if recovery is not None else None

    @property
    def last_payload(self) -> dict[str, Any] | None:
        return dict(self._last_payload) if self._last_payload else None

    @property
    def max_ack_delta_ms(self) -> float:
        return round(self._max_ack_delta_ms, 1)

    def set_follower_starter(self, starter: Callable[[str, str], Any] | None) -> None:
        """Set the main-process callback used to attach a follower task.

        The import direction is kept one-way: this core module does not import
        ``main.py`` (which would create a circular import during app startup).
        """
        self._follower_starter = starter

    def set_recovery_reconnector(
        self,
        reconnector: Callable[[str, str], Any] | None,
    ) -> None:
        """Set the callback used by explicit retry to request a reconnect.

        The canonical callback receives ``(udid, group_id)`` and may return
        either an immediate value or an awaitable.  No reconnect is requested
        for an active recovery; this hook is only reached after the operator
        explicitly retries a terminal session.
        """
        self._recovery_reconnector = reconnector

    @property
    def is_shutting_down(self) -> bool:
        """Whether lifecycle teardown has revoked recovery callbacks."""
        return bool(self._shutting_down)

    @property
    def policy(self) -> str:
        """Public name for the active group mode."""
        return self.mode

    @property
    def group_mode(self) -> str:
        """Compatibility alias used by settings/UI integrations."""
        return self.mode

    @property
    def membership_generation(self) -> int:
        """Current route/recovery generation used by callback fences."""
        return int(self._membership_generation)

    @property
    def route_generation(self) -> int:
        """Alias for the generation exposed in the status contract."""
        return int(self._membership_generation)

    def follower_generation(self, udid: str | None) -> int:
        """Return the callback fence for one follower identity.

        ``main._start_group_follower`` captures this value when it creates a
        writer. In continue mode, a recovery for phone B must not invalidate
        the still-healthy follower C; strict mode and route stop/handoff bump
        all member tokens together.
        """
        key = _key(udid)
        return int(self._member_generations.get(key, self._membership_generation))

    def _bump_member_generations_locked(
        self,
        members: set[str] | None = None,
    ) -> None:
        """Advance callback fences for selected members.

        Callers hold ``self._lock`` or are in a synchronous route boundary.
        Using the current group generation as the token keeps status and
        callback diagnostics easy to correlate while allowing unaffected
        continue-mode members to retain their existing token.
        """
        if members is None:
            members = set(self._frozen_members or {})
            if self._recovery is not None:
                members.update(self._recovery.expected)
        for key in members:
            normalised = _key(key)
            if normalised:
                self._member_generations[normalised] = self._membership_generation

    def set_policy(
        self,
        mode: str,
        *,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Change the group policy before a route/recovery is active.

        The policy is a process setting, not a membership mutation.  It is
        therefore safe to persist it through :class:`AppState` while keeping
        the concrete frozen member set and route checkpoint untouched.  A
        live group must be stopped/cancelled first so a mode switch cannot
        change semantics half-way through a recovery.
        """
        requested = str(mode or "").strip().casefold()
        if requested not in GROUP_MODES:
            return {
                "ok": False,
                "code": "invalid_group_mode",
                "message": "群組模式必須是 continue 或 strict",
                **self.status_payload(),
            }
        if requested != self.mode and (
            self._recovery is not None
            or self._group_route_is_active()
        ):
            return {
                "ok": False,
                "code": "group_active",
                "message": "群組路線執行中，請先停止後再切換模式",
                **self.status_payload(),
            }
        self.mode = requested
        self.strict_sync = requested == "strict"
        try:
            setattr(self.app_state, "_group_mode", requested)
        except Exception:
            pass
        if persist:
            saver = getattr(self.app_state, "save_settings", None)
            if callable(saver):
                try:
                    saver()
                except Exception:
                    logger.warning("group sync: failed to persist policy", exc_info=True)
        return {"ok": True, "mode": requested, "policy": requested, **self.status_payload()}

    # ``set_mode`` appeared in an early integration draft; retain it as a
    # small alias so callers do not need to know which spelling the backend
    # currently uses.
    set_mode = set_policy

    def _record_event_locked(self, payload: dict[str, Any]) -> None:
        """Append one compact lifecycle event and refresh history in payload."""
        status = str(payload.get("status") or payload.get("phase") or "event")
        phase = str(payload.get("phase") or status)
        event: dict[str, Any] = {
            "at": round(time.time(), 3),
            "phase": phase,
            "mode": self.mode,
            "generation": int(self._membership_generation),
        }
        for source, target in (
            ("trigger_udid", "udid"),
            ("udid", "udid"),
            ("leader_udid", "leader_udid"),
        ):
            value = payload.get(source)
            if value is not None and target not in event:
                event[target] = value
        reason = payload.get("reason")
        if reason:
            event["reason"] = str(reason)
        code = payload.get("code")
        if code:
            event["code"] = str(code)
        self._event_history.append(event)
        self._last_event_wall = float(event["at"])
        history = [dict(item) for item in self._event_history]
        payload["recent_events"] = history
        # ``history`` is a deliberately documented alias for clients that
        # used the first kx.24 draft name.  Both values are bounded copies.
        payload["history"] = [dict(item) for item in history]

    def _set_last_payload_locked(
        self,
        payload: dict[str, Any],
        *,
        event: bool = True,
    ) -> dict[str, Any]:
        """Store a payload and, for lifecycle emissions, add history."""
        if event:
            self._record_event_locked(payload)
        self._last_payload = dict(payload)
        return payload

    def _follower_task_for(self, key: str) -> Any | None:
        """Find the live follower task for a member, ignoring stale tasks."""
        task_sets: list[set[Any]] = [
            self._unscoped_follower_tasks,
            *self._follower_tasks.values(),
        ]
        app_tasks = getattr(self.app_state, "_group_follower_tasks", None)
        if isinstance(app_tasks, set):
            task_sets.append(app_tasks)
        for task_set in task_sets:
            for task in list(task_set):
                if getattr(task, "done", lambda: True)():
                    continue
                follower = _key(getattr(task, "follower_udid", None))
                if follower == key:
                    return task
        return None

    def _follower_leader_for(self, key: str) -> str | None:
        task = self._follower_task_for(key)
        if task is None:
            return None
        generation = getattr(task, "group_generation", None)
        if generation is not None and int(generation) != self.follower_generation(key):
            return None
        return _key(getattr(task, "primary_udid", None)) or None

    def _latest_delivery_age_ms(self, key: str) -> float | None:
        ack = self._acks.get(key)
        if ack is None:
            return None
        try:
            now = float(self._clock())
            age = max(0.0, (now - float(ack.acknowledged_at)) * 1000.0)
            # Test doubles sometimes use an independent synthetic clock. In
            # that case an enormous age is less truthful than unavailable.
            if age > 86_400_000.0:
                return None
            return round(age, 1)
        except Exception:
            return None

    def _activity_for_member(
        self,
        key: str,
        *,
        engine: Any | None,
        recovery: _Recovery | None,
        leader_key: str | None,
    ) -> str:
        """Derive a truthful renderer role from state, recovery and task."""
        state = _state_value(getattr(engine, "state", None))
        if recovery is not None:
            if key in recovery.lost:
                return "offline" if key not in recovery.rejoined else "rejoining"
            if key in recovery.degraded:
                return "recovering"
            if key in recovery.rejoined:
                return "rejoining"
        if engine is None or state == SimulationState.DISCONNECTED.value:
            return "waiting_device" if recovery is not None else "offline"
        if leader_key and key == leader_key:
            if state == SimulationState.PAUSED.value:
                return "paused"
            if _is_dynamic(state):
                return "leading"
            return "rejoining" if recovery is not None else "idle"
        follower_leader = self._follower_leader_for(key)
        if follower_leader:
            if state == SimulationState.PAUSED.value:
                return "paused"
            return "following"
        if state == SimulationState.PAUSED.value:
            return "paused"
        if _is_dynamic(state):
            # An independent dynamic engine in a group is still active, but
            # it is not safe to call it a follower without an owned task.
            return "leading"
        return "idle"

    def member_activity(self, udid: str | None) -> str:
        """Return the current effective activity for one known member."""
        key = _key(udid)
        if not key:
            return "offline"
        payload = self.status_payload()
        for member in payload.get("members", []):
            if _key(member.get("udid")) == key:
                return str(member.get("activity") or "idle")
        engine = self._lookup_engine(key)
        if engine is None:
            return "offline"
        return self._activity_for_member(
            key,
            engine=engine,
            recovery=self._recovery,
            leader_key=_key(payload.get("leader_udid")),
        )

    # ── Membership / route-session boundary ──────────────────────────

    @staticmethod
    def _normalise_member_list(values: Any) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for value in values or []:
            display = str(value or "").strip()
            key = _key(display)
            if display and key not in seen:
                seen.add(key)
                result.append(display)
        return result

    def _member_enabled(self, key: str) -> bool:
        if not bool(self._configured_members.get(key, True)) or key in self._resting_members:
            return False
        # Persisted Wi-Fi intent is authoritative across process restarts.
        # The in-memory group membership map intentionally does not duplicate
        # that preference, so a disabled session cannot sneak into an implicit
        # USB group merely because its old engine object is still connected.
        manager = (
            getattr(self.app_state, "wifi_sessions", None)
            or getattr(self.app_state, "wifi_session_manager", None)
        )
        if manager is not None:
            try:
                session = manager.session(key)
            except Exception:
                session = None
            if isinstance(session, dict) and session.get("enabled") is False:
                return False
        return True

    def _candidate_group_members(self) -> dict[str, str]:
        """Return currently connected, explicitly-enabled engine identities."""
        return {
            key: udid
            for key, (udid, _engine) in self._engines().items()
            if self._member_enabled(key)
        }

    def _set_engine_checkpoint_members(self, members: dict[str, str]) -> None:
        values = list(members.values())
        for key in members:
            engine = self._lookup_engine(key)
            setter = getattr(engine, "set_checkpoint_members", None)
            if callable(setter):
                try:
                    setter(values)
                except Exception:
                    logger.debug("group sync: checkpoint membership update failed", exc_info=True)

    def freeze_membership(
        self,
        members: list[str] | tuple[str, ...] | set[str] | None = None,
        *,
        requested_udid: str | None = None,
        allow_implicit_group: bool = True,
        route_kind: str | None = None,
    ) -> dict[str, Any]:
        """Freeze the intended group at the route/follower start boundary.

        This method is synchronous on purpose: location endpoints call it in
        the same event-loop turn immediately before scheduling a route task.
        No device operation is performed here.  A list supplied by a caller
        is authoritative; otherwise an explicitly-targeted action uses the
        currently connected enabled set.  Legacy requests that omit ``udid``
        can opt out of implicit group formation to preserve single-device
        behavior when a second phone is merely connected and idle.
        """
        # A new explicit route start is the operator's acknowledgement that a
        # previously cancelled group should no longer hold the old snapshot.
        # Do this before the existing-frozen fast path, otherwise a cancelled
        # session would keep blocking the legacy reconnect watchdog forever.
        if route_kind and self._route_hold and self._recovery is None:
            self._route_hold = False
            self._route_hold_group_id = None
            self._last_payload = None
            self._acks.clear()
            self._expected_positions.clear()
            self._last_group_sequence = None
            self._last_ack_delta_ms = 0.0
            self._max_ack_delta_ms = 0.0

        if self._frozen_members:
            self._set_engine_checkpoint_members(self._frozen_members)
            return self.membership_status()

        if members is not None:
            requested = self._normalise_member_list(members)
            selected: dict[str, str] = {}
            engines = self._engines()
            for display in requested:
                key = _key(display)
                if not self._member_enabled(key):
                    continue
                # Preserve an explicit missing identity in the frozen set so
                # the subsequent recovery reports it instead of silently
                # shrinking the group.
                selected[key] = engines.get(key, (display, None))[0]
        elif requested_udid is not None and allow_implicit_group:
            selected = self._candidate_group_members()
        else:
            selected = {}

        # A one-device action remains a normal SimulationEngine action.
        if len(selected) < 2:
            return self.membership_status(selected=selected)

        self._frozen_members = dict(selected)
        self._frozen_route_kind = str(route_kind or "route")
        self._frozen_at = self._clock()
        # An auto-sync can freeze a group after its leader is already moving.
        # In that case there is no startup-only idle window to protect: the
        # next all-IDLE transition is a real completion/stop and must release
        # the snapshot.  Only a group whose expected engines are all currently
        # non-dynamic needs the TeleportHandler startup guard.
        engine_rows = self._engines()
        self._route_start_pending = not any(
            key in engine_rows
            and _is_dynamic(getattr(engine_rows[key][1], "state", None))
            for key in self._frozen_members
        )
        self._route_hold = True
        self._membership_generation += 1
        self._bump_member_generations_locked(set(self._frozen_members))
        self._acks.clear()
        self._expected_positions.clear()
        self._last_ack_delta_ms = 0.0
        self._max_ack_delta_ms = 0.0
        self._last_group_sequence = None
        self._set_engine_checkpoint_members(self._frozen_members)
        logger.info(
            "group sync: froze membership (%s) at %s",
            ",".join(self._frozen_members.values()),
            self._frozen_route_kind,
        )
        return self.membership_status()

    def is_member_expected(self, udid: str | None) -> bool:
        key = _key(udid)
        if not key:
            return False
        recovery = self._recovery
        if recovery is not None and key in recovery.expected:
            return True
        return bool(self._frozen_members and key in self._frozen_members)

    def is_member_enabled(self, udid: str | None) -> bool:
        """Return the effective include/rest/Wi-Fi-enabled preference."""
        key = _key(udid)
        return bool(key and self._member_enabled(key))

    def set_member_enabled(self, udid: str, enabled: bool, *, resting: bool | None = None) -> dict[str, Any]:
        """Configure explicit include/exclude before a group starts.

        Changing a frozen member during an active route/recovery is rejected;
        callers must cancel/stop the current group first.  This is safer than
        silently changing ``expected_count`` while a snapshot is in flight.
        """
        display = str(udid or "").strip()
        key = _key(display)
        if not key:
            return {"ok": False, "reason": "udid_required", **self.membership_status()}
        recovery = self._recovery
        if self._frozen_members and (
            recovery is not None
            or self._route_start_pending
            or any(
                _is_dynamic(getattr(engine, "state", None))
                for _member_key, (_udid, engine) in self._engines().items()
                if _member_key in self._frozen_members
            )
        ):
            return {
                "ok": False,
                "reason": "group_active",
                "message": "群組路線執行中，請先停止或取消後再變更成員",
                **self.membership_status(),
            }
        self._configured_members[key] = bool(enabled)
        self._configured_udids[key] = display
        if resting is None:
            resting = not bool(enabled)
        if resting:
            self._resting_members.add(key)
        else:
            self._resting_members.discard(key)
        # An explicit cancellation parks the old engines but must not make
        # their paused snapshot an undeletable membership set.  The cancelled
        # route remains guarded against late resume, while the next explicit
        # route may form a fresh frozen set.
        if (
            recovery is None
            and isinstance(self._last_payload, dict)
            and self._last_payload.get("status") == "cancelled"
        ):
            self._frozen_members = None
            self._frozen_route_kind = None
            self._frozen_at = None
            self._route_start_pending = False
        # Explicitly excluding a pre-existing but idle engine should not leave
        # a stale frozen set around from a completed route.
        if self._frozen_members and not self._group_route_is_active():
            self._frozen_members = None
            self._frozen_route_kind = None
            self._frozen_at = None
            self._route_start_pending = False
        return {"ok": True, "udid": display, "enabled": bool(enabled), **self.membership_status()}

    def _group_route_is_active(self) -> bool:
        if self.is_recovering:
            return True
        if not self._frozen_members:
            return False
        if self._route_start_pending:
            return True
        return any(
            _is_dynamic(getattr(engine, "state", None))
            or _state_value(getattr(engine, "state", None)) == SimulationState.PAUSED.value
            for key, (_udid, engine) in self._engines().items()
            if key in self._frozen_members
        )

    def _clear_frozen_if_idle(self, *, force: bool = False) -> None:
        if not self._frozen_members or self._recovery is not None:
            return
        # TeleportHandler intentionally emits a final IDLE event before the
        # corresponding route task enters NAVIGATING/LOOPING.  Do not treat
        # that startup-only idle window as route completion.  A route failure
        # event may explicitly bypass this guard once all members are idle.
        if getattr(self, "_route_start_pending", False) and not force:
            return
        engines = self._engines()
        if not all(
            key in engines
            and _state_value(getattr(engines[key][1], "state", None)) == SimulationState.IDLE.value
            for key in self._frozen_members
        ):
            return
        self._frozen_members = None
        self._frozen_route_kind = None
        self._frozen_at = None
        self._route_start_pending = False
        self._expected_positions.clear()
        self._acks.clear()
        self._last_group_sequence = None
        # Explicit cancellation is a hold until a subsequent route start
        # acknowledges it; a normally completed route can release the old
        # watchdog guard once every frozen member is idle.
        if not (
            isinstance(self._last_payload, dict)
            and self._last_payload.get("status") == "cancelled"
        ):
            self._route_hold = False
            self._route_hold_group_id = None

    def cancel_pending_route_start(self, udid: str | None = None) -> bool:
        """Release a not-yet-started group route after an explicit user stop.

        ``SimulationEngine.stop()`` intentionally has no lifecycle event when
        an engine is already IDLE, while route preparation calls the same
        method internally from ``_ensure_stopped``.  The user-facing stop
        endpoint therefore calls this narrow marker explicitly; generic
        engine.stop calls must not clear a startup membership snapshot.

        The snapshot is cleared only once every expected engine is IDLE.  If a
        peer is still in teleport/preparation, clearing ``_route_start_pending``
        lets its eventual IDLE event complete the same cleanup without leaving
        an indefinite hold.
        """
        if not self._frozen_members or self._recovery is not None:
            return False
        key = _key(udid)
        if key and key not in self._frozen_members:
            return False
        self._route_start_pending = False
        before = self._frozen_members is not None
        self._clear_frozen_if_idle(force=True)
        return before and self._frozen_members is None

    def membership_status(self, *, selected: dict[str, str] | None = None) -> dict[str, Any]:
        engines = self._engines()
        if self._frozen_members is not None:
            frozen = dict(self._frozen_members)
        elif selected is not None:
            frozen = dict(selected)
        else:
            # Before a route starts, expose the current inventory plus any
            # persisted explicit include/exclude choices.  This gives the UI
            # a useful membership list without making those devices an
            # implicit group until ``freeze_membership`` is called.
            frozen = {key: item[0] for key, item in engines.items()}
            for key, display in self._configured_udids.items():
                frozen.setdefault(key, display)
            for key in self._configured_members:
                frozen.setdefault(key, key)
            for key in self._resting_members:
                frozen.setdefault(key, self._configured_udids.get(key, key))
        rows = []
        for key, udid in frozen.items():
            engine = engines.get(key, (udid, None))[1]
            rows.append({
                "udid": udid,
                "enabled": self._member_enabled(key),
                "resting": key in self._resting_members,
                "frozen": bool(self._frozen_members and key in self._frozen_members),
                "connected": key in engines and _state_value(getattr(engine, "state", None)) != SimulationState.DISCONNECTED.value,
                "state": _state_value(getattr(engine, "state", "disconnected")),
            })
        return {
            "membership_frozen": bool(self._frozen_members),
            "membership_generation": self._membership_generation,
            "route_kind": self._frozen_route_kind,
            "members": rows,
            "udids": [item["udid"] for item in rows],
        }

    def status_payload(self) -> dict[str, Any]:
        """Return a read-only status snapshot for the HTTP/diagnostics layer."""
        recovery = self._recovery
        if recovery is not None:
            if recovery.cancelled:
                status = "cancelled"
            elif recovery.terminal:
                status = "exhausted"
            elif (
                not self.strict_sync
                and not (
                    set(self._available_engines()).intersection(recovery.expected)
                    - recovery.lost
                    - recovery.degraded
                )
            ):
                # Continue mode can truthfully distinguish an all-lost
                # checkpoint from an ordinary partial recovery. Preserve
                # that lifecycle phase for GET/snapshot callers until the
                # bounded deadline transitions it to ``exhausted``.
                status = "waiting_device"
            else:
                status = "recovering"
            return dict(self._payload_locked(status))
        # ``cancel_recovery`` removes the active object so a later disconnect
        # can start a fresh session, but the cancelled payload remains the
        # authoritative read-only status until a new explicit route starts.
        if (
            self._route_hold
            and isinstance(self._last_payload, dict)
            and self._last_payload.get("status") == "cancelled"
        ):
            return dict(self._last_payload)
        status = "active" if self._frozen_members else "idle"
        return dict(self._payload_locked(status))

    def _engines(self) -> dict[str, tuple[str, Any]]:
        result: dict[str, tuple[str, Any]] = {}
        for udid, engine in list(
            getattr(self.app_state, "simulation_engines", {}).items()
        ):
            result[_key(udid)] = (str(udid), engine)
        return result

    def _available_engines(self) -> dict[str, tuple[str, Any]]:
        result: dict[str, tuple[str, Any]] = {}
        for key, item in self._engines().items():
            engine = item[1]
            if _state_value(getattr(engine, "state", None)) != SimulationState.DISCONNECTED.value:
                result[key] = item
        return result

    def _lookup_engine(self, udid: str) -> Any | None:
        item = self._engines().get(_key(udid))
        return item[1] if item else None

    @staticmethod
    def _capture(engine: Any, *, allow_disconnected: bool = False) -> dict | None:
        if engine is None:
            return None
        capture = getattr(engine, "capture_resumable_snapshot", None)
        if not callable(capture):
            return None
        try:
            # New engines accept the explicit disconnected option.  The
            # fallback keeps lightweight test doubles and older engines
            # compatible without weakening the normal dynamic-state guard.
            try:
                return capture(allow_disconnected=allow_disconnected)
            except TypeError:
                return capture()
        except Exception:
            logger.debug("group sync: snapshot capture failed", exc_info=True)
            return None

    def _snapshot_for_trigger(self, trigger_key: str) -> dict | None:
        engines = self._engines()
        trigger = engines.get(trigger_key)
        if trigger:
            snap = self._capture(trigger[1], allow_disconnected=True)
            if snap:
                return snap
        primary_key = _key(getattr(self.app_state, "_primary_udid", None))
        primary = engines.get(primary_key)
        if primary:
            snap = self._capture(primary[1])
            if snap:
                return snap
        for _key_name, (_udid, engine) in engines.items():
            snap = self._capture(engine)
            if snap:
                return snap
        return None

    def _new_recovery_locked(
        self,
        trigger_key: str,
        *,
        degraded: bool,
    ) -> _Recovery | None:
        engines = self._engines()
        frozen = dict(self._frozen_members or {})
        if frozen:
            expected = frozen
        else:
            expected = {
                key: udid
                for key, (udid, _engine) in engines.items()
                if self._member_enabled(key)
            }
        if len(expected) < 2:
            return None
        if trigger_key not in expected:
            return None

        trigger = engines.get(trigger_key)
        trigger_snapshot = self._snapshot_for_trigger(trigger_key)
        dynamic_present = any(
            _is_dynamic(getattr(engine, "state", None))
            for _udid, engine in engines.values()
        )
        # A disconnected engine is already marked DISCONNECTED by the
        # caller, so use its captured route snapshot as the dynamic evidence.
        if not dynamic_present and trigger_snapshot is None and not frozen:
            return None

        primary_key = _key(getattr(self.app_state, "_primary_udid", None))
        recovery = _Recovery(
            group_id=uuid.uuid4().hex,
            expected=expected,
            primary_key=primary_key if primary_key in expected else None,
            snapshot=trigger_snapshot,
            max_attempts=self.max_recovery_attempts,
            deadline_at=(self._clock() + self.recovery_timeout)
            if self.recovery_timeout > 0
            else self._clock(),
        )
        # ACK skew is session telemetry; do not carry a previous route's
        # maximum into a newly formed group.
        self._acks.clear()
        self._last_ack_delta_ms = 0.0
        self._max_ack_delta_ms = 0.0
        self._last_group_sequence = None
        self._expected_positions.clear()
        if degraded:
            recovery.degraded.add(trigger_key)
        else:
            recovery.lost.add(trigger_key)
            recovery.primary_lost = trigger_key == recovery.primary_key
        # A recovery is a new public callback generation even when the frozen
        # membership set is unchanged. In resilient mode only the affected
        # member's writer is fenced; healthy followers retain their tokens so
        # they keep walking. A primary handoff/strict recovery fences every
        # member because all old follower relationships are invalid.
        self._membership_generation += 1
        if self.strict_sync or trigger_key == recovery.primary_key:
            self._bump_member_generations_locked(set(expected))
        else:
            self._bump_member_generations_locked({trigger_key})
        return recovery

    def _payload_locked(self, status: str, **extra: Any) -> dict[str, Any]:
        recovery = self._recovery
        if recovery is None:
            membership = self.membership_status()
            # A connected inventory is not itself a strict group.  Only the
            # explicit route-start freeze contributes to expected/ready
            # counts; otherwise a newly connected idle phone would make the
            # status look active and could be mistaken for group membership.
            expected = (
                {
                    _key(item["udid"]): item["udid"]
                    for item in membership.get("members", [])
                }
                if self._frozen_members
                else {}
            )
            available = self._available_engines()
            ready_keys = set(available).intersection(expected)
            preferred = _key(getattr(self.app_state, "_primary_udid", None))
            leader_key = preferred if preferred in expected else None
            if leader_key is None and expected:
                leader_key = next(iter(expected))
            members = []
            for row in membership.get("members", []):
                key = _key(row.get("udid"))
                engine = self._lookup_engine(key)
                member = dict(row)
                member["activity"] = self._activity_for_member(
                    key,
                    engine=engine,
                    recovery=None,
                    leader_key=leader_key,
                )
                member["latest_delivery_age_ms"] = self._latest_delivery_age_ms(key)
                member["last_delivery_age_ms"] = member["latest_delivery_age_ms"]
                members.append(member)
            latest_ages = {
                row["udid"]: row.get("latest_delivery_age_ms")
                for row in members
                if row.get("latest_delivery_age_ms") is not None
            }
            return {
                "status": status,
                "phase": status,
                "strict_sync": self.strict_sync,
                "mode": self.mode,
                "policy": self.mode,
                "generation": int(self._membership_generation),
                "expected_count": len(expected),
                "total": len(expected),
                "connected_count": len(ready_keys),
                "ready_count": len(ready_keys),
                "attempt": 0,
                "max_attempts": self.max_recovery_attempts,
                "missing_udids": [expected[key] for key in sorted(set(expected) - ready_keys)],
                "lost_udids": [],
                "degraded_udids": [],
                "paused_udids": [],
                "reconnected_count": 0,
                "group_id": None,
                "primary_udid": (
                    expected.get(leader_key) if leader_key is not None else None
                ),
                "leader_udid": (
                    expected.get(leader_key) if leader_key is not None else None
                ),
                "route_kind": self._frozen_route_kind,
                "membership_frozen": bool(self._frozen_members),
                "snapshot_available": False,
                "holds_route": bool(self._route_hold or self._frozen_members),
                "blocks_auto_resume": bool(self._route_hold or self._frozen_members),
                "terminal": status in {"exhausted", "cancelled"},
                "retry_available": False,
                "failed": [],
                "last_failure": [],
                "members": members,
                "latest_delivery_age_ms": latest_ages,
                "latest_delivery_age": latest_ages,
                "recent_events": [dict(item) for item in self._event_history],
                "history": [dict(item) for item in self._event_history],
                "transport_switches": [dict(item) for item in self._transport_switches.values()],
                "last_ack_delta_ms": round(self._last_ack_delta_ms, 1),
                "max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
                **extra,
            }

        available = self._available_engines()
        expected_keys = set(recovery.expected)
        ready_keys = set(available).intersection(expected_keys)
        ready_keys.difference_update(recovery.lost)
        ready_keys.difference_update(recovery.degraded)
        missing_keys = expected_keys - ready_keys

        members = []
        preferred_leader = _key(getattr(self.app_state, "_primary_udid", None))
        # A leader pointer may still name a disconnected member during the
        # loss callback. Only an actually ready member can be reported as the
        # current leader; all-lost recovery must expose ``leader_udid=None``
        # instead of advertising a stale primary.
        leader_key = preferred_leader if preferred_leader in ready_keys else None
        if recovery.primary_lost:
            # AppState normally updates _primary_udid during device removal;
            # keep a direct coordinator caller truthful as well by selecting
            # the first currently available survivor.
            for candidate in available:
                if (
                    candidate in expected_keys
                    and candidate not in recovery.lost
                    and candidate not in recovery.degraded
                ):
                    leader_key = candidate
                    break
        if (
            leader_key is None
            and not recovery.primary_lost
            and recovery.primary_key in ready_keys
        ):
            leader_key = recovery.primary_key
        for key, udid in recovery.expected.items():
            engine_item = available.get(key) or self._engines().get(key)
            engine = engine_item[1] if engine_item else None
            activity = self._activity_for_member(
                key,
                engine=engine,
                recovery=recovery,
                leader_key=leader_key,
            )
            latest_age = self._latest_delivery_age_ms(key)
            members.append({
                "udid": udid,
                "state": _state_value(getattr(engine, "state", "disconnected")),
                "connected": key in ready_keys,
                "lost": key in recovery.lost,
                "degraded": key in recovery.degraded,
                "rejoined": key in recovery.rejoined,
                "enabled": self._member_enabled(key),
                "resting": key in self._resting_members,
                "frozen": bool(self._frozen_members and key in self._frozen_members),
                "activity": activity,
                "latest_delivery_age_ms": latest_age,
                "last_delivery_age_ms": latest_age,
            })
        latest_ages = {
            item["udid"]: item.get("latest_delivery_age_ms")
            for item in members
            if item.get("latest_delivery_age_ms") is not None
        }

        payload: dict[str, Any] = {
            "status": status,
            "phase": (
                "recovering"
                if status in {"paused", "recovering", "recovery_failed"}
                else status
            ),
            "group_id": recovery.group_id,
            "strict_sync": self.strict_sync,
            "mode": self.mode,
            "policy": self.mode,
            "generation": int(self._membership_generation),
            "expected_count": len(expected_keys),
            "total": len(expected_keys),
            "connected_count": len(ready_keys),
            "ready_count": len(ready_keys),
            "reconnected_count": len(recovery.rejoined),
            "missing_udids": [recovery.expected[k] for k in sorted(missing_keys)],
            "lost_udids": [recovery.expected[k] for k in sorted(recovery.lost)],
            "degraded_udids": [recovery.expected[k] for k in sorted(recovery.degraded)],
            "paused_udids": [recovery.expected[k] for k in sorted(recovery.paused)],
            "attempt": recovery.attempt,
            "max_attempts": recovery.max_attempts,
            "primary_udid": recovery.expected.get(recovery.primary_key or ""),
            "leader_udid": (
                recovery.expected.get(leader_key or "")
                if leader_key is not None else None
            ),
            "route_kind": self._frozen_route_kind or (recovery.snapshot or {}).get("kind"),
            "members": members,
            "last_ack_delta_ms": round(self._last_ack_delta_ms, 1),
            "max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
            "membership_frozen": bool(self._frozen_members),
            "snapshot_available": recovery.snapshot is not None,
            # These two fields are the renderer/watchdog contract.  They are
            # intentionally explicit instead of requiring callers to infer a
            # hold from ``is_recovering`` (which is false after exhaustion or
            # cancellation).
            "holds_route": True,
            "blocks_auto_resume": True,
            "terminal": bool(recovery.terminal or recovery.cancelled),
            "recovery_exhausted": bool(recovery.terminal),
            "retry_available": bool(recovery.terminal and not recovery.cancelled),
            "terminal_reason": recovery.terminal_reason,
            "failed": [dict(item) for item in recovery.last_failure],
            "last_failure": [dict(item) for item in recovery.last_failure],
            "transport_switches": [
                dict(item)
                for item in self._transport_switches.values()
                if item.get("group_id") in {None, recovery.group_id}
            ],
            "deadline_at": recovery.deadline_at,
            "deadline_remaining_seconds": (
                round(max(0.0, recovery.deadline_at - self._clock()), 2)
                if recovery.deadline_at is not None else None
            ),
            "latest_delivery_age_ms": latest_ages,
            "latest_delivery_age": latest_ages,
            "recent_events": [dict(item) for item in self._event_history],
            "history": [dict(item) for item in self._event_history],
        }
        payload.update(extra)
        return payload

    async def _emit(self, status: str, **extra: Any) -> dict[str, Any]:
        async with self._lock:
            payload = self._payload_locked(status, **extra)
            self._set_last_payload_locked(payload)
        await self._broadcast_payload(payload, "event")
        return payload

    async def _broadcast_payload(self, payload: dict[str, Any], label: str = "event") -> None:
        try:
            from api.websocket import broadcast

            await broadcast(self.EVENT_TYPE, payload)
        except Exception:
            logger.debug("group sync: %s broadcast failed", label, exc_info=True)

    def _schedule_deadline(self, group_id: str) -> None:
        """Start the bounded-outage timer for one recovery session."""
        if self._shutting_down:
            return
        old = self._deadline_task
        if old is not None and not old.done() and old is not asyncio.current_task():
            old.cancel()
        if self.recovery_timeout <= 0:
            # Let the caller finish emitting the initial paused event before
            # the terminal transition is scheduled.
            delay = 0.0
        else:
            delay = self.recovery_timeout

        async def wait_for_deadline() -> None:
            try:
                await asyncio.sleep(delay)
                while True:
                    async with self._lock:
                        recovery = self._recovery
                        if (
                            recovery is None
                            or recovery.group_id != group_id
                            or recovery.cancelled
                            or recovery.terminal
                            or self._shutting_down
                        ):
                            return
                        deadline = recovery.deadline_at
                        remaining = (
                            max(0.0, float(deadline) - self._clock())
                            if deadline is not None else 0.0
                        )
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(remaining, 0.25))
                await self._mark_exhausted(group_id, reason="recovery_deadline")
            except asyncio.CancelledError:
                return

        self._deadline_task = asyncio.create_task(wait_for_deadline())

    async def _mark_exhausted(self, group_id: str, *, reason: str) -> dict[str, Any] | None:
        """Transition a stalled recovery to a real terminal state.

        The recovery object is retained so its expected members, paused set,
        and resumable snapshot remain available to an explicit retry/cancel
        request.  ``is_recovering`` becomes false immediately.
        """
        tasks: list[asyncio.Task] = []
        async with self._lock:
            recovery = self._recovery
            if (
                recovery is None
                or recovery.group_id != group_id
                or recovery.cancelled
                or recovery.terminal
            ):
                return None
            recovery.terminal = True
            recovery.terminal_reason = str(reason or "recovery_exhausted")
            recovery.reconcile_inflight = False
            failed_details = [dict(item) for item in recovery.last_failure]
            payload = self._payload_locked(
                "exhausted",
                reason=recovery.terminal_reason,
                code="recovery_exhausted",
                failed=failed_details,
                last_failure=failed_details,
            )
            self._set_last_payload_locked(payload)
            retry_task = self._retry_task
            self._retry_task = None
            # A strict terminal recovery is a hard route boundary: no stale
            # route writer may survive the final retry/deadline. Continue
            # mode is intentionally different. A healthy leader (and its
            # healthy followers) must keep walking after a missing phone's
            # bounded recovery expires; only reconnect monitors/retry work is
            # cancelled. Returning members can then be re-armed against that
            # live leader rather than being rejected forever.
            if self.strict_sync:
                for task_set in (
                    self._resume_tasks.pop(group_id, set()),
                    self._follower_tasks.pop(group_id, set()),
                    self._reconnect_tasks.pop(group_id, set()),
                    self._unscoped_follower_tasks,
                ):
                    tasks.extend(task_set)
                self._unscoped_follower_tasks.clear()
            else:
                tasks.extend(self._reconnect_tasks.pop(group_id, set()))
                # Drop completed bookkeeping entries but retain live leader,
                # follower, and handoff tasks as part of the still-running
                # route. Explicit cancel/stop will retire all of them.
                for task_set in (
                    self._resume_tasks.get(group_id, set()),
                    self._follower_tasks.get(group_id, set()),
                    self._unscoped_follower_tasks,
                ):
                    task_set.difference_update(
                        [task for task in task_set if task.done()]
                    )
            if retry_task is not None:
                tasks.append(retry_task)
            if group_id not in self._cancelled_groups:
                # Keep only a bounded number of terminal group ids for late
                # callback checks; the current recovery object remains the
                # authoritative retained snapshot.
                if len(self._cancelled_groups) > 32:
                    self._cancelled_groups.pop()
        current_task = asyncio.current_task()
        pending_tasks = {
            task for task in set(tasks)
            if task is not current_task
        }
        for task in pending_tasks:
            if not task.done():
                task.cancel()
        # ``_mark_exhausted`` is also called by the automatic retry task
        # itself.  Never gather that current task: doing so creates a
        # self-await cycle and leaves the retry coroutine pending at loop
        # shutdown (the live symptom was ``Task was destroyed but it is
        # pending!`` with a wait_for=GatheringFuture).
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        await self._broadcast_payload(payload, "exhausted")
        logger.warning(
            "group sync: recovery %s exhausted (%s); failures=%s",
            group_id,
            reason,
            payload.get("failed", []),
        )
        return payload

    async def shutdown(self) -> None:
        """Cancel coordinator-owned timers/tasks during app shutdown."""
        async with self._lock:
            self._shutting_down = True
            tasks: list[asyncio.Task] = []
            for task in (self._retry_task, self._deadline_task):
                if task is not None and not task.done() and task is not asyncio.current_task():
                    tasks.append(task)
            self._retry_task = None
            self._deadline_task = None
            for task_set in (
                *self._resume_tasks.values(),
                *self._follower_tasks.values(),
                *self._reconnect_tasks.values(),
            ):
                tasks.extend(
                    task for task in task_set
                    if not task.done() and task is not asyncio.current_task()
                )
            tasks.extend(
                task for task in self._unscoped_follower_tasks
                if not task.done() and task is not asyncio.current_task()
            )
            self._resume_tasks.clear()
            self._follower_tasks.clear()
            self._reconnect_tasks.clear()
            self._unscoped_follower_tasks.clear()
        for task in set(tasks):
            task.cancel()
        if tasks:
            await asyncio.gather(*set(tasks), return_exceptions=True)

    async def _pause_engines(self, targets: list[tuple[str, Any]]) -> None:
        if not targets:
            return

        async def pause_one(item: tuple[str, Any]):
            key, engine = item
            try:
                await engine.pause()
                return key, None
            except Exception as exc:  # pragma: no cover - defensive path
                return key, exc

        results = await asyncio.gather(
            *(pause_one(item) for item in targets),
            return_exceptions=False,
        )
        failures = [
            {"udid": key, "reason": str(exc)}
            for key, exc in results
            if exc is not None
        ]
        if failures:
            logger.warning("group sync: failed to pause members: %s", failures)
            await self._emit("recovery_failed", failed=failures)

    def _retire_follower_tasks_locked(
        self,
        member_keys: set[str] | None = None,
        *,
        all_tasks: bool = False,
    ) -> list[asyncio.Task]:
        """Detach follower writers that target a retired route generation.

        The task itself is cancelled after the coordinator lock is released.
        Keeping this bookkeeping separate prevents a follower's cancellation
        callback from re-entering the lock while a disconnect event is being
        published.
        """
        selected: list[asyncio.Task] = []
        member_keys = {_key(item) for item in (member_keys or set()) if _key(item)}
        for task_set in [
            self._unscoped_follower_tasks,
            *self._follower_tasks.values(),
        ]:
            for task in list(task_set):
                if task.done():
                    task_set.discard(task)
                    continue
                follower_key = _key(getattr(task, "follower_udid", None))
                if all_tasks or follower_key in member_keys:
                    selected.append(task)
                    task_set.discard(task)
        return selected

    def follower_task_allowed(
        self,
        follower_udid: str,
        primary_udid: str,
        *,
        generation: int | None = None,
        group_id: str | None = None,
    ) -> bool:
        """Return whether a follower loop may issue its next write.

        This non-awaiting gate is deliberately cheap: it is called from the
        follower's write loop immediately before each location operation.
        Generation and group-id checks make cancellation/stop wins over a
        late callback even if the old task ignored ``CancelledError`` once.
        """
        if self._shutting_down:
            return False
        if generation is not None and int(generation) != self.follower_generation(follower_udid):
            return False
        if group_id is not None and not self._accepts_group_callback_now(group_id):
            return False
        follower_key = _key(follower_udid)
        primary_key = _key(primary_udid)
        if not follower_key or not primary_key:
            return False
        if _key(getattr(self.app_state, "_primary_udid", None)) != primary_key:
            return False
        recovery = self._recovery
        if recovery is not None:
            if follower_key in recovery.lost or follower_key in recovery.degraded:
                return False
            if primary_key in recovery.lost or primary_key in recovery.degraded:
                return False
        if self._frozen_members and follower_key not in self._frozen_members:
            return False
        return True

    def _terminal_route_hold_locked(self) -> bool:
        """Return whether a stopped route is still holding its old session.

        ``cancel_recovery`` intentionally keeps the frozen membership and
        checkpoint around for diagnostics.  A late health/disconnect callback
        must not mistake that retained state for permission to open a new
        recovery.  An explicit route start clears this hold in
        :meth:`freeze_membership`.
        """
        return bool(
            self._recovery is None
            and self._route_hold
            and isinstance(self._last_payload, dict)
            and self._last_payload.get("status") == "cancelled"
        )

    def _current_leader_key_locked(self, recovery: _Recovery) -> str | None:
        """Resolve the current leader without trusting a stale loss marker.

        The callback that reports a leader loss normally arrives after its
        engine has entered ``DISCONNECTED``.  Therefore the preferred
        ``AppState`` primary is accepted when it is not already marked lost or
        degraded, even if it is no longer in ``_available_engines``.  When
        that pointer is stale, pick a deterministic currently-live survivor.
        """
        expected = set(recovery.expected)
        unavailable = recovery.lost | recovery.degraded
        preferred = _key(getattr(self.app_state, "_primary_udid", None))
        if preferred in expected and preferred not in unavailable:
            return preferred
        available = self._available_engines()
        candidates = [
            key for key in sorted(available)
            if key in expected and key not in unavailable
        ]
        return candidates[0] if candidates else None

    def _rearm_terminal_leader_locked(
        self,
        recovery: _Recovery,
        key: str,
        *,
        degraded: bool,
    ) -> None:
        """Re-open one terminal session for a genuinely new leader loss.

        Reusing the existing object is important: phones that were already
        missing remain missing, and its last resumable checkpoint is retained
        if the callback cannot provide a newer one.  Only a newly captured
        leader snapshot replaces the old checkpoint.
        """
        fresh_snapshot = self._snapshot_for_trigger(key)
        if fresh_snapshot is not None:
            recovery.snapshot = fresh_snapshot
        recovery.terminal = False
        recovery.terminal_reason = None
        recovery.attempt = 1
        recovery.deadline_at = (
            self._clock() + self.recovery_timeout
            if self.recovery_timeout > 0 else self._clock()
        )
        recovery.reconcile_inflight = False
        recovery.last_failure = []
        recovery.primary_lost = True
        recovery.leader_handoff_complete = False
        recovery.rejoined.discard(key)
        recovery.lost.discard(key)
        recovery.degraded.discard(key)
        if degraded:
            recovery.degraded.add(key)
        else:
            recovery.lost.add(key)
        self._membership_generation += 1
        self._bump_member_generations_locked(set(recovery.expected))

    async def _continue_member_degraded(
        self,
        key: str,
        *,
        reason: str | None = None,
    ) -> bool:
        """Record a bounded resilient-channel recovery without pausing peers."""
        cancel_tasks: list[asyncio.Task] = []
        created = False
        rearmed = False
        terminal_ignored = False
        schedule_deadline = False
        promote = False
        async with self._lock:
            if self._shutting_down:
                return False
            recovery = self._recovery
            if recovery is not None and recovery.cancelled:
                # A cancelled object can briefly remain visible while its
                # owner drains callbacks.  Never resurrect that session.
                return False
            if recovery is None:
                if self._terminal_route_hold_locked():
                    return False
                recovery = self._new_recovery_locked(key, degraded=True)
                if recovery is None:
                    return False
                self._recovery = recovery
                self._route_hold = True
                self._route_hold_group_id = recovery.group_id
                created = True
            elif key not in recovery.expected:
                return False
            elif recovery.terminal:
                # Automatic recovery has already reached its bounded
                # terminal state.  Repeated callbacks for the same missing
                # phone must not reset its deadline, snapshot, or lost set.
                # A new loss of the *current healthy leader* is the one
                # meaningful exception: reopen this same object so existing
                # missing members remain part of the new handoff.
                if key in recovery.lost or key in recovery.degraded:
                    terminal_ignored = True
                elif key != self._current_leader_key_locked(recovery):
                    recovery.degraded.add(key)
                    recovery.rejoined.discard(key)
                    self._membership_generation += 1
                    self._bump_member_generations_locked({key})
                    terminal_ignored = True
                else:
                    self._rearm_terminal_leader_locked(
                        recovery, key, degraded=True
                    )
                    rearmed = True
                    schedule_deadline = True
                    promote = True

            if not terminal_ignored:
                recovery.lost.discard(key)
                recovery.degraded.add(key)
                promote = key in {
                    recovery.primary_key,
                    _key(getattr(self.app_state, "_primary_udid", None)),
                }
                if promote:
                    # A leader's channel recovery is a leader handoff
                    # boundary, not a peer-only outage. Pick a live survivor
                    # from the route snapshot so healthy followers do not
                    # retain stale writers aimed at the degraded leader.
                    recovery.primary_lost = True
                    self._bump_member_generations_locked(set(recovery.expected))
                    cancel_tasks = self._retire_follower_tasks_locked(all_tasks=True)
                # Retire this member's writer only for a peer loss. Healthy
                # continue-mode followers keep their original token and
                # continue to receive the live leader position.
                elif self.strict_sync:
                    self._bump_member_generations_locked(set(recovery.expected))
                    cancel_tasks = self._retire_follower_tasks_locked(all_tasks=True)
                else:
                    self._bump_member_generations_locked({key})
                    cancel_tasks = self._retire_follower_tasks_locked({key})
                payload = self._payload_locked(
                    "continuing",
                    trigger_udid=recovery.expected.get(key, key),
                    reason=reason or "location_channel_recovering",
                    created=created,
                    rearmed=rearmed,
                    recovery=True,
                )
                self._set_last_payload_locked(payload)
            else:
                payload = self._payload_locked(
                    "exhausted",
                    trigger_udid=recovery.expected.get(key, key),
                    reason=reason or "terminal_callback_ignored",
                    code="terminal_callback_ignored",
                )
                self._set_last_payload_locked(payload)
        current_task = asyncio.current_task()
        pending_tasks = {
            task for task in set(cancel_tasks)
            if task is not current_task and not task.done()
        }
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        if created or schedule_deadline:
            self._schedule_deadline(payload["group_id"])
        await self._broadcast_payload(payload, "continue degraded")
        if terminal_ignored:
            return True
        await self._maybe_reconcile_continue(force=True)
        return True

    async def _continue_member_lost(
        self,
        key: str,
        *,
        reason: str | None = None,
    ) -> bool:
        """Record member loss while allowing healthy group members to walk."""
        cancel_tasks: list[asyncio.Task] = []
        created = False
        rearmed = False
        terminal_ignored = False
        schedule_deadline = False
        promote = False
        async with self._lock:
            if self._shutting_down:
                return False
            recovery = self._recovery
            if recovery is not None and recovery.cancelled:
                # Do not let a disconnect callback race a user stop into a
                # fresh auto-resume session.
                return False
            if recovery is None:
                if self._terminal_route_hold_locked():
                    return False
                recovery = self._new_recovery_locked(key, degraded=False)
                if recovery is None:
                    return False
                self._recovery = recovery
                self._route_hold = True
                self._route_hold_group_id = recovery.group_id
                created = True
            elif key not in recovery.expected:
                return False
            elif recovery.terminal:
                # Keep the terminal checkpoint/lost set stable for duplicate
                # notifications. Only a genuinely new loss of the current
                # leader reopens the same recovery object and preserves other
                # missing phones for the next snapshot handoff.
                if key in recovery.lost or key in recovery.degraded:
                    terminal_ignored = True
                elif key != self._current_leader_key_locked(recovery):
                    recovery.lost.add(key)
                    recovery.rejoined.discard(key)
                    self._membership_generation += 1
                    self._bump_member_generations_locked({key})
                    terminal_ignored = True
                else:
                    self._rearm_terminal_leader_locked(
                        recovery, key, degraded=False
                    )
                    rearmed = True
                    schedule_deadline = True
                    promote = True

            if not terminal_ignored:
                recovery.degraded.discard(key)
                recovery.lost.add(key)
                recovery.rejoined.discard(key)
                if key == recovery.primary_key or key == _key(getattr(self.app_state, "_primary_udid", None)):
                    recovery.primary_lost = True
                    promote = True
                if self.strict_sync or promote:
                    self._bump_member_generations_locked(set(recovery.expected))
                else:
                    self._bump_member_generations_locked({key})
                # Retire only the lost member for a peer loss. A leader loss
                # retires every old follower writer so none can write against
                # the disappeared leader while promotion is in flight.
                cancel_tasks = self._retire_follower_tasks_locked(
                    None if promote else {key}, all_tasks=promote
                )
                payload = self._payload_locked(
                    "continuing",
                    trigger_udid=recovery.expected.get(key, key),
                    reason=reason or "device_disconnected",
                    created=created,
                    rearmed=rearmed,
                    recovery=True,
                )
                self._set_last_payload_locked(payload)
            else:
                payload = self._payload_locked(
                    "exhausted",
                    trigger_udid=recovery.expected.get(key, key),
                    reason=reason or "terminal_callback_ignored",
                    code="terminal_callback_ignored",
                )
                self._set_last_payload_locked(payload)
        current_task = asyncio.current_task()
        pending_tasks = {
            task for task in set(cancel_tasks)
            if task is not current_task and not task.done()
        }
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        if created or schedule_deadline:
            self._schedule_deadline(payload["group_id"])
        await self._broadcast_payload(payload, "continue member lost")
        if terminal_ignored:
            return True
        # Leader promotion is intentionally outside the lock. It will use the
        # snapshot captured at the loss boundary and wait for route startup;
        # peer loss never touches the healthy leader. Calling the same
        # reconciler for a peer loss is cheap and lets an all-lost group move
        # truthfully to ``waiting_device`` without starting a replay loop.
        await self._maybe_reconcile_continue(force=True)
        return True

    async def _maybe_reconcile_continue(self, *, force: bool = False) -> bool:
        """Rejoin a resilient member against the latest live leader state.

        Unlike strict reconciliation this method considers a partially live
        group healthy enough to continue. A missing member remains in the
        recovery object until it returns or the bounded deadline expires.
        """
        async with self._lock:
            recovery = self._recovery
            if (
                self._shutting_down
                or recovery is None
                or recovery.cancelled
                or recovery.terminal
            ):
                return False
            available = self._available_engines()
            expected_keys = set(recovery.expected)
            live_keys = set(available).intersection(expected_keys)
            live_keys.difference_update(recovery.lost)
            live_keys.difference_update(recovery.degraded)
            if not live_keys:
                payload = self._payload_locked(
                    "waiting_device",
                    reason="all_group_members_missing",
                )
                self._set_last_payload_locked(payload)
                broadcast_waiting = True
                leader_key = None
                leader = None
                snapshot = None
                rejoined = set()
                group_id = recovery.group_id
            else:
                # Keep the surviving primary while it remains live. When it
                # is lost, select a deterministic survivor and atomically
                # update AppState before any new follower is started.
                preferred = _key(getattr(self.app_state, "_primary_udid", None))
                if recovery.primary_lost:
                    candidates = [preferred]
                else:
                    candidates = [recovery.primary_key, preferred]
                leader_key = next(
                    (
                        candidate for candidate in candidates
                        if candidate in live_keys
                    ),
                    None,
                )
                if leader_key is None:
                    leader_key = sorted(live_keys)[0]
                leader = available[leader_key][1]
                primary_lost = recovery.primary_lost
                handoff_needed = (
                    primary_lost and not recovery.leader_handoff_complete
                )
                rejoined = set(recovery.rejoined)
                live_follower_keys = set(live_keys) - {leader_key}
                # A primary handoff needs a snapshot route start; a peer
                # rejoin only needs the current leader's live coordinate.
                snapshot = dict(recovery.snapshot or {}) if recovery.snapshot else None
                group_id = recovery.group_id
                if primary_lost:
                    try:
                        self.app_state._primary_udid = available[leader_key][0]
                    except Exception:
                        self.app_state._primary_udid = leader_key
                if recovery.reconcile_inflight:
                    return True
                # No primary handoff and no returning members means the
                # existing leader is already walking; leave it alone.
                if not primary_lost and not rejoined:
                    return True
                recovery.reconcile_inflight = True
                broadcast_waiting = False

        if broadcast_waiting:
            await self._broadcast_payload(payload, "continue waiting")
            return True
        if not await self._session_active(group_id):
            return False

        failures: list[dict[str, str]] = []
        leader_resume_task: asyncio.Task | None = None
        if handoff_needed:
            # The route snapshot carries segment/lap/random-walk progress.
            # Prefer the survivor's latest position for the handoff start so
            # a just-completed follower write is not pulled backwards to an
            # older snapshot coordinate.
            current = getattr(leader, "current_position", None)
            if snapshot is None:
                failures.append({
                    "udid": self._engines().get(leader_key, (leader_key, None))[0],
                    "reason": "no_route_snapshot",
                })
            else:
                handoff_snapshot = dict(snapshot)
                if current is not None:
                    if hasattr(current, "lat"):
                        handoff_snapshot["current_pos"] = (current.lat, current.lng)
                    elif isinstance(current, (tuple, list)) and len(current) >= 2:
                        handoff_snapshot["current_pos"] = (
                            float(current[0]), float(current[1])
                        )
                try:
                    leader_state = _state_value(getattr(leader, "state", None))
                    active_task = getattr(leader, "_active_task", None)
                    route_running = bool(
                        active_task is not None
                        and not getattr(active_task, "done", lambda: False)()
                    )
                    if (
                        leader_state in {
                            SimulationState.IDLE.value,
                            SimulationState.PAUSED.value,
                            SimulationState.DISCONNECTED.value,
                        }
                        or not route_running
                    ):
                        leader_resume_task = asyncio.create_task(
                            leader.resume_from_snapshot(handoff_snapshot)
                        )
                        self._retain_resume_task(leader_resume_task, group_id)
                        if not await self._wait_for_leader_route(
                            leader, leader_resume_task, group_id=group_id
                        ):
                            failures.append({
                                "udid": self._engines().get(
                                    leader_key, (leader_key, None)
                                )[0],
                                "reason": "leader_resume_did_not_start",
                            })
                except Exception as exc:
                    failures.append({
                        "udid": self._engines().get(leader_key, (leader_key, None))[0],
                        "reason": str(exc) or type(exc).__name__,
                    })

        if not await self._session_active(group_id):
            return False

        if handoff_needed and not failures:
            # The promoted survivor is now the durable live leader. Keep the
            # primary-loss marker (it prevents a returning old leader from
            # stealing leadership), but do not replay this snapshot on every
            # later peer rejoin while the original member remains absent.
            async with self._lock:
                current = self._recovery
                if current is None or current.group_id != group_id:
                    return False
                current.leader_handoff_complete = True

        # A leader handoff retires all old follower writers. Re-attach every
        # currently live survivor (not only a phone that returned during the
        # same callback) so a three-phone continue group remains coherent.
        follower_keys = set(rejoined)
        if handoff_needed:
            follower_keys.update(live_follower_keys)
        for follower_key in sorted(follower_keys):
            if follower_key == leader_key:
                continue
            if not await self._session_active(group_id):
                return False
            item = self._engines().get(follower_key)
            if item is None:
                failures.append({"udid": follower_key, "reason": "engine_missing"})
                continue
            try:
                # Refresh immediately before each write. A previous member's
                # teleport/ACK can take long enough for the leader to move;
                # using one coordinate captured before the loop would make a
                # returning phone visibly jump backwards.
                target = getattr(leader, "current_position", None)
                target_tuple: tuple[float, float] | None = None
                if target is not None:
                    if hasattr(target, "lat"):
                        target_tuple = (float(target.lat), float(target.lng))
                    elif isinstance(target, (tuple, list)) and len(target) >= 2:
                        target_tuple = (float(target[0]), float(target[1]))
                if target_tuple is None:
                    raise RuntimeError("no_latest_leader_position")
                await asyncio.wait_for(
                    item[1].teleport(*target_tuple),
                    timeout=self.follower_ack_timeout,
                )
                # A stop/cancel can win while the device teleport is in
                # flight. Never start a follower writer after that boundary.
                if not await self._session_active(group_id):
                    return False
                await self._attach_follower(
                    follower_key, leader_key, group_id=group_id
                )
            except Exception as exc:
                failures.append({
                    "udid": item[0],
                    "reason": str(exc) or type(exc).__name__,
                    "kind": "follower_attach",
                })

        if failures:
            async with self._lock:
                current = self._recovery
                if (
                    current is None
                    or current.group_id != group_id
                    or not self._session_active_now(group_id)
                ):
                    return False
                current.reconcile_inflight = False
                current.last_failure = [dict(item) for item in failures]
                payload = self._payload_locked(
                    "recovery_failed",
                    failed=failures,
                    attempt=current.attempt,
                )
                self._set_last_payload_locked(payload)
            await self._broadcast_payload(payload, "continue recovery failure")
            # Continue recovery remains bounded by the original deadline. Do
            # not schedule an unbounded replay of the old snapshot.
            return True

        async with self._lock:
            current = self._recovery
            if (
                current is None
                or current.group_id != group_id
                or not self._session_active_now(group_id)
            ):
                return False
            current.reconcile_inflight = False
            # A rejoined member is ready only after its teleport and first
            # follower ACK. The attach helper enforces that bounded ACK.
            current.rejoined.clear()
            live_expected = set(self._available_engines()).intersection(
                set(current.expected)
            )
            missing = (
                set(current.expected) - live_expected
            ) | set(current.lost) | set(current.degraded)
            if missing:
                payload = self._payload_locked(
                    "continuing",
                    reason="partial_group_rejoined",
                    leader_udid=self._engines().get(
                        leader_key, (leader_key, None)
                    )[0],
                )
                self._set_last_payload_locked(payload)
                done = False
            else:
                payload = self._payload_locked(
                    "resumed",
                    reason="group_rejoined",
                    leader_udid=self._engines().get(
                        leader_key, (leader_key, None)
                    )[0],
                )
                self._set_last_payload_locked(payload)
                current.cancelled = True
                self._recovery = None
                self._route_hold = bool(self._frozen_members)
                self._route_hold_group_id = (
                    payload.get("group_id") if self._route_hold else None
                )
                done = True
                retry_task = self._retry_task
                deadline_task = self._deadline_task
                self._retry_task = None
                self._deadline_task = None
                self._resume_tasks.pop(group_id, None)
                self._follower_tasks.pop(group_id, None)
                reconnect_tasks = self._reconnect_tasks.pop(group_id, set())

        if done:
            current_task = asyncio.current_task()
            for task in (retry_task, deadline_task, *reconnect_tasks):
                if task is not None and task is not current_task:
                    task.cancel()
            cleanup = [
                task for task in reconnect_tasks
                if task is not current_task
            ]
            if cleanup:
                await asyncio.gather(*cleanup, return_exceptions=True)
        await self._broadcast_payload(payload, "continue reconciled")
        return True

    async def member_degraded(self, udid: str, *, reason: str | None = None) -> bool:
        """Park a strict group when a location channel starts recovering."""
        key = _key(udid)
        if not self.strict_sync:
            return await self._continue_member_degraded(key, reason=reason)
        pause_targets: list[tuple[str, Any]] = []
        cancel_tasks: list[asyncio.Task] = []
        created = False
        async with self._lock:
            if self._shutting_down:
                return False
            recovery = self._recovery
            if recovery is not None and (recovery.cancelled or recovery.terminal):
                # Terminal/cancelled strict sessions require an explicit
                # retry or a fresh route start; a late callback must not
                # recreate the old checkpoint.
                return False
            if recovery is None:
                if self._terminal_route_hold_locked():
                    return False
                recovery = self._new_recovery_locked(key, degraded=True)
                if recovery is None:
                    return False
                self._recovery = recovery
                self._route_hold = True
                self._route_hold_group_id = recovery.group_id
                created = True
                cancel_tasks = list(self._unscoped_follower_tasks)
                self._unscoped_follower_tasks.clear()
                recovery.follower_attach_required.update(
                    key
                    for task in cancel_tasks
                    for key in (_key(getattr(task, "follower_udid", None)),)
                    if key in recovery.expected
                )
            elif key not in recovery.expected:
                return False

            if key in recovery.lost:
                return True
            already_degraded = key in recovery.degraded
            recovery.degraded.add(key)
            for member_key, (_udid, engine) in self._engines().items():
                if member_key not in recovery.expected:
                    continue
                if _is_dynamic(getattr(engine, "state", None)):
                    recovery.paused.add(member_key)
                    pause_targets.append((member_key, engine))
            payload = self._payload_locked(
                "paused",
                trigger_udid=udid,
                reason=reason or "location_channel_recovering",
                created=created,
            )
            self._set_last_payload_locked(payload)

        for task in set(cancel_tasks):
            if task is not asyncio.current_task() and not task.done():
                task.cancel()
        if cancel_tasks:
            await asyncio.gather(*set(cancel_tasks), return_exceptions=True)
        await self._pause_engines(pause_targets)
        if created:
            self._schedule_deadline(payload["group_id"])
        try:
            from api.websocket import broadcast

            await broadcast(self.EVENT_TYPE, payload)
        except Exception:
            logger.debug("group sync: degraded event broadcast failed", exc_info=True)
        if not already_degraded:
            logger.warning(
                "group sync: paused strict group %s because %s is recovering",
                payload.get("group_id"), udid,
            )
        return True

    async def member_lost(self, udid: str, *, reason: str | None = None) -> bool:
        """Park all surviving dynamic members after a real disconnect."""
        key = _key(udid)
        if not self.strict_sync:
            return await self._continue_member_lost(key, reason=reason)
        pause_targets: list[tuple[str, Any]] = []
        cancel_tasks: list[asyncio.Task] = []
        created = False
        async with self._lock:
            if self._shutting_down:
                return False
            recovery = self._recovery
            if recovery is not None and (recovery.cancelled or recovery.terminal):
                # Terminal/cancelled strict sessions require an explicit
                # retry or a fresh route start; a late callback must not
                # recreate the old checkpoint.
                return False
            if recovery is None:
                if self._terminal_route_hold_locked():
                    return False
                recovery = self._new_recovery_locked(key, degraded=False)
                if recovery is None:
                    return False
                self._recovery = recovery
                self._route_hold = True
                self._route_hold_group_id = recovery.group_id
                created = True
                cancel_tasks = list(self._unscoped_follower_tasks)
                self._unscoped_follower_tasks.clear()
                recovery.follower_attach_required.update(
                    key
                    for task in cancel_tasks
                    for key in (_key(getattr(task, "follower_udid", None)),)
                    if key in recovery.expected
                )
            elif key not in recovery.expected:
                return False

            recovery.degraded.discard(key)
            recovery.lost.add(key)
            recovery.rejoined.discard(key)
            if key == recovery.primary_key:
                recovery.primary_lost = True
            for member_key, (_udid, engine) in self._engines().items():
                if member_key not in recovery.expected or member_key == key:
                    continue
                if _is_dynamic(getattr(engine, "state", None)):
                    recovery.paused.add(member_key)
                    pause_targets.append((member_key, engine))
            payload = self._payload_locked(
                "paused",
                trigger_udid=udid,
                reason=reason or "device_disconnected",
                created=created,
            )
            self._set_last_payload_locked(payload)

        for task in set(cancel_tasks):
            if task is not asyncio.current_task() and not task.done():
                task.cancel()
        if cancel_tasks:
            await asyncio.gather(*set(cancel_tasks), return_exceptions=True)
        await self._pause_engines(pause_targets)
        if created:
            self._schedule_deadline(payload["group_id"])
        try:
            from api.websocket import broadcast

            await broadcast(self.EVENT_TYPE, payload)
        except Exception:
            logger.debug("group sync: lost event broadcast failed", exc_info=True)
        logger.warning(
            "group sync: strict group %s paused after %s disconnected (%d/%d ready)",
            payload.get("group_id"), udid,
            payload.get("ready_count", 0), payload.get("expected_count", 0),
        )
        return True

    async def engine_created(self, udid: str) -> bool:
        """Mark a newly rebuilt engine as rejoined, without resuming yet."""
        key = _key(udid)
        rearmed = False
        schedule_group_id: str | None = None
        async with self._lock:
            if self._shutting_down:
                return False
            engine = self._lookup_engine(udid)
            if engine is None:
                return False
            # Reset per-engine ACK identity before checking recovery state.
            # Reconnect workers can rebuild repeatedly after a terminal
            # recovery; waiting for an active ``lost`` marker here would leave
            # the replacement's local sequence counter colliding with stale
            # telemetry. Repeated notifications for the same object are
            # idempotent and retain its current ACK.
            previous_engine = self._engine_refs.get(key)
            if previous_engine is not engine:
                self._engine_refs[key] = engine
                self._acks.pop(key, None)
                self._expected_positions.pop(key, None)
                self._follower_failure_counts.pop(key, None)
            recovery = self._recovery
            if recovery is None or key not in recovery.expected:
                return False
            if recovery.cancelled:
                return False
            if self._lookup_engine(udid) is None:
                return False
            # A resilient group is allowed to outlive its bounded recovery
            # window when at least one healthy leader still walks. A late
            # engine replacement must be re-armed into a fresh bounded
            # *rejoin* window and aligned to that live leader; it must never
            # be rejected forever or replay its stale local snapshot. If all
            # members are still gone, leave the terminal checkpoint behind an
            # explicit retry gate instead of auto-starting a route.
            if recovery.terminal:
                if self.strict_sync:
                    return False
                available = self._available_engines()
                live_keys = set(available).intersection(recovery.expected)
                live_keys.difference_update(recovery.lost)
                live_keys.difference_update(recovery.degraded)
                live_keys.discard(key)
                if not live_keys:
                    return False
                recovery.terminal = False
                recovery.terminal_reason = None
                recovery.attempt = 1
                recovery.deadline_at = (
                    self._clock() + self.recovery_timeout
                    if self.recovery_timeout > 0 else self._clock()
                )
                recovery.last_failure = []
                recovery.reconcile_inflight = False
                self._membership_generation += 1
                self._bump_member_generations_locked({key})
                rearmed = True
                schedule_group_id = recovery.group_id
            if key not in recovery.lost and key not in recovery.degraded:
                return True
            recovery.lost.discard(key)
            recovery.degraded.discard(key)
            recovery.rejoined.add(key)
            payload = self._payload_locked(
                "recovering",
                trigger_udid=udid,
                reason="engine_reconnected",
                rearmed=rearmed,
            )
            self._set_last_payload_locked(payload)
        if schedule_group_id is not None:
            self._schedule_deadline(schedule_group_id)
        try:
            from api.websocket import broadcast

            await broadcast(self.EVENT_TYPE, payload)
        except Exception:
            logger.debug("group sync: rejoined event broadcast failed", exc_info=True)
        return True

    async def member_reconnected(self, udid: str) -> bool:
        """Reconcile and resume once all expected members are back."""
        key = _key(udid)
        handled = False
        async with self._lock:
            if self._shutting_down:
                return False
            recovery = self._recovery
            if (
                recovery is not None
                and not recovery.cancelled
                and key in recovery.expected
                and (
                    not recovery.terminal
                    or not self.strict_sync
                )
            ):
                handled = True
        if not handled:
            return False
        # ``engine_created`` is normally called by AppState first.  Calling
        # it here as well keeps direct test/integration callers idempotent.
        created = await self.engine_created(udid)
        if not self.strict_sync:
            # Resilient mode deliberately reconciles against the live
            # leader even while another expected member remains missing. The
            # missing member does not pause or rewind a healthy leader.
            if not created:
                async with self._lock:
                    current = self._recovery
                    if current is not None and current.terminal:
                        # All members are still absent: keep the checkpoint
                        # behind the explicit retry gate and do not auto-start
                        # a route from an old snapshot.
                        return False
            await self._maybe_reconcile_continue(force=True)
            return True
        # The explicit auto-sync path has no route-resume task of its own, so
        # it is safe to reconcile while the fresh engine is idle.  Watchdog
        # resume_from_snapshot paths use engine lifecycle events instead and
        # wait until that task reaches a dynamic state (see _maybe_reconcile)
        # to avoid racing its first route setup.
        await self._maybe_reconcile(force=True)
        return True

    async def _request_recovery_reconnects(
        self,
        group_id: str,
        target_udids: list[str],
    ) -> tuple[list[str], list[dict[str, str]]]:
        """Ask the owning session manager to reconnect missing members.

        Explicit retry is a backend operation, so the HTTP caller must not
        rely on a renderer-side fan-out to restart each Wi-Fi worker.  A
        configured callback is preferred for embedders; the production
        ``AppState.wifi_sessions`` manager is resolved lazily so startup can
        inject it after the coordinator is constructed.  Requests are kept
        inside the frozen expected set and stopped as soon as cancel/shutdown
        wins the session race.
        """
        if self._shutting_down or not target_udids:
            return [], []

        callback = self._recovery_reconnector
        manager = None
        manager_callback = False
        if not callable(callback):
            manager = (
                getattr(self.app_state, "wifi_sessions", None)
                or getattr(self.app_state, "wifi_session_manager", None)
            )
            callback = getattr(manager, "connect", None)
            manager_callback = callable(callback)
        if not callable(callback):
            return [], []

        requested: list[str] = []
        failures: list[dict[str, str]] = []
        for udid in target_udids:
            # The endpoint may be racing an explicit cancel or app teardown;
            # never start another worker after that boundary has closed.
            if not await self._session_active(group_id):
                break
            try:
                if manager_callback:
                    result = callback({"udid": udid})
                else:
                    result = callback(udid, group_id)
                if inspect.isawaitable(result):
                    await result
                requested.append(udid)
                if manager_callback and manager is not None:
                    self._schedule_reconnect_monitor(group_id, udid, manager)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.append({
                    "udid": udid,
                    "reason": str(exc) or type(exc).__name__,
                })
        return requested, failures

    def _schedule_reconnect_monitor(
        self,
        group_id: str,
        udid: str,
        manager: Any,
    ) -> None:
        """Watch a manager-owned reconnect until it proves ready.

        ``WifiSessionManager.connect`` is intentionally fire-and-forget.  Its
        immediate ``checking`` snapshot is not enough to clear a group's
        lost/degraded marker, especially when its connector reuses an already
        healthy Network row and therefore does not create a new engine.  A
        small bounded monitor turns the manager's eventual ``ready`` state
        into the normal coordinator ``engine_created``/reconcile path.
        """
        if self._shutting_down:
            return

        async def wait_ready() -> None:
            try:
                session_reader = getattr(manager, "session", None)
                if not callable(session_reader):
                    return
                loop = asyncio.get_running_loop()
                deadline = loop.time() + max(0.1, self.recovery_timeout)
                while loop.time() < deadline:
                    if not await self._session_active(group_id):
                        return
                    try:
                        session = session_reader(udid)
                        if inspect.isawaitable(session):
                            session = await session
                    except Exception:
                        session = None
                    if isinstance(session, dict):
                        phase = str(session.get("phase") or "").lower()
                        if phase == "ready" and session.get("connected") is True:
                            # ``engine_created`` is an idempotent readiness
                            # acknowledgement.  It only clears the group
                            # marker if the exact engine is present; no GPS
                            # coordinate is written by this monitor.
                            if await self.engine_created(udid):
                                await self.member_reconnected(udid)
                            return
                        if phase in {"failed", "action_required", "disabled", "cancelled"}:
                            return
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        return
                    await asyncio.sleep(min(0.1, remaining))
            except asyncio.CancelledError:
                return
            except Exception:
                logger.debug(
                    "group sync: reconnect readiness monitor failed for %s",
                    udid,
                    exc_info=True,
                )

        task = asyncio.create_task(wait_ready())
        self._reconnect_tasks.setdefault(str(group_id), set()).add(task)

        def discard(done_task: asyncio.Task, gid: str = str(group_id)) -> None:
            task_set = self._reconnect_tasks.get(gid)
            if task_set is None:
                return
            task_set.discard(done_task)
            if not task_set:
                self._reconnect_tasks.pop(gid, None)

        task.add_done_callback(discard)

    async def retry_recovery(self, group_id: str | None = None) -> dict[str, Any]:
        """Explicitly retry an exhausted group recovery.

        Automatic retry is bounded by ``max_recovery_attempts``.  This API is
        the deliberate operator gate for another bounded window; it reuses
        the retained snapshot and frozen member set and never discovers new
        members implicitly.
        """
        retry_task: asyncio.Task | None = None
        group_key: str | None = None
        async with self._lock:
            if self._shutting_down:
                payload = self._payload_locked(
                    "shutdown", code="coordinator_shutting_down"
                )
                self._set_last_payload_locked(payload)
                return payload
            recovery = self._recovery
            if recovery is None:
                payload = self._payload_locked("no_recovery", code="no_recovery")
                self._set_last_payload_locked(payload, event=False)
                return payload
            if group_id and recovery.group_id != str(group_id):
                payload = self._payload_locked(
                    "no_recovery", code="group_id_mismatch", requested_group_id=group_id
                )
                self._set_last_payload_locked(payload, event=False)
                return payload
            if recovery.cancelled:
                payload = self._payload_locked("cancelled", code="recovery_cancelled")
                self._set_last_payload_locked(payload)
                return payload
            # Retry is an operator gate for a *terminal* session only.  An
            # active recovery already has a bounded deadline; accepting a
            # duplicate click here would reset that deadline indefinitely and
            # turn a bounded outage into an unbounded one.
            if not recovery.terminal:
                payload = self._payload_locked(
                    "recovering", code="recovery_active", retry=False
                )
                self._set_last_payload_locked(payload)
                return payload
            group_key = recovery.group_id
            available = self._available_engines()
            expected_keys = set(recovery.expected)
            ready_keys = set(available).intersection(expected_keys)
            ready_keys.difference_update(recovery.lost)
            ready_keys.difference_update(recovery.degraded)
            reconnect_targets = [
                recovery.expected[key]
                for key in sorted(expected_keys - ready_keys)
            ]
            recovery.terminal = False
            recovery.terminal_reason = None
            recovery.reconcile_inflight = False
            recovery.attempt = 1
            recovery.deadline_at = (
                self._clock() + self.recovery_timeout
                if self.recovery_timeout > 0 else self._clock()
            )
            # A successful engine rebuild may have happened while the session
            # was terminal.  Do not clear lost/degraded here: engine_created /
            # health-success are the explicit readiness acknowledgements.
            payload = self._payload_locked(
                "recovering", reason="explicit_retry", retry=True
            )
            self._set_last_payload_locked(payload)
            retry_task = self._retry_task
            self._retry_task = None
        if retry_task is not None and retry_task is not asyncio.current_task():
            retry_task.cancel()
        self._schedule_deadline(payload["group_id"])
        requested, reconnect_failures = await self._request_recovery_reconnects(
            group_key or payload["group_id"],
            reconnect_targets,
        )
        # A reconnect callback can synchronously deliver an engine-created
        # event.  Re-read the session before publishing the explicit retry so
        # a concurrent cancel/resume cannot be overwritten by a stale event.
        async with self._lock:
            current = self._recovery
            if (
                current is None
                or current.group_id != payload["group_id"]
                or current.cancelled
                or self._shutting_down
            ):
                return self.last_payload or payload
            payload = self._payload_locked(
                "recovering",
                reason="explicit_retry",
                retry=True,
                reconnect_requested=requested,
                reconnect_failed=reconnect_failures,
            )
            self._set_last_payload_locked(payload)
        await self._broadcast_payload(payload, "explicit retry")
        if self.strict_sync:
            await self._maybe_reconcile(force=True)
        else:
            await self._maybe_reconcile_continue(force=True)
        return self.last_payload or payload

    async def cancel_recovery(self, group_id: str | None = None) -> dict[str, Any]:
        """Cancel recovery and suppress late automatic resume callbacks."""
        tasks: list[asyncio.Task] = []
        async with self._lock:
            if self._shutting_down:
                payload = self._payload_locked(
                    "shutdown", code="coordinator_shutting_down"
                )
                self._set_last_payload_locked(payload)
                return payload
            recovery = self._recovery
            if recovery is None:
                if not self._frozen_members:
                    payload = self._payload_locked("no_recovery", code="no_recovery")
                    self._set_last_payload_locked(payload, event=False)
                    return payload
                # A user stop can race an ordinary route before a channel
                # failure has opened _Recovery. Invalidate the route
                # generation and retire all follower writers here as well as
                # in an active recovery, so a late callback cannot restart
                # the stopped route.
                group_id_value = self._route_hold_group_id or uuid.uuid4().hex
                self._membership_generation += 1
                self._bump_member_generations_locked()
                self._route_hold = True
                self._route_hold_group_id = group_id_value
                tasks.extend(self._retire_follower_tasks_locked(all_tasks=True))
                payload = self._payload_locked(
                    "cancelled",
                    group_id=group_id_value,
                    reason="explicit_cancel",
                    code="group_cancelled",
                )
                self._set_last_payload_locked(payload)
                retry_task = self._retry_task
                deadline_task = self._deadline_task
                self._retry_task = None
                self._deadline_task = None
                if retry_task is not None:
                    tasks.append(retry_task)
                if deadline_task is not None:
                    tasks.append(deadline_task)
                recovery = None
            elif group_id and recovery.group_id != str(group_id):
                payload = self._payload_locked(
                    "no_recovery", code="group_id_mismatch", requested_group_id=group_id
                )
                self._set_last_payload_locked(payload, event=False)
                return payload
            elif recovery is not None:
                recovery.cancelled = True
                recovery.reconcile_inflight = False
                self._cancelled_groups.add(recovery.group_id)
                self._membership_generation += 1
                self._bump_member_generations_locked(set(recovery.expected))
                payload = self._payload_locked(
                    "cancelled", reason="explicit_cancel", code="recovery_cancelled"
                )
                self._set_last_payload_locked(payload)
                retry_task = self._retry_task
                deadline_task = self._deadline_task
                self._retry_task = None
                self._deadline_task = None
                # Keep the terminal payload/snapshot for diagnostics, but remove
                # active recovery so a future disconnect forms a fresh session.
                self._recovery = None
                self._route_hold = True
                self._route_hold_group_id = payload.get("group_id")
                for task_set in (
                    self._resume_tasks.pop(payload.get("group_id"), set()),
                    self._follower_tasks.pop(payload.get("group_id"), set()),
                    self._reconnect_tasks.pop(payload.get("group_id"), set()),
                    self._unscoped_follower_tasks,
                ):
                    tasks.extend(task_set)
                self._unscoped_follower_tasks.clear()
                if retry_task is not None:
                    tasks.append(retry_task)
                if deadline_task is not None:
                    tasks.append(deadline_task)
        current_task = asyncio.current_task()
        pending = {
            task for task in set(tasks)
            if task is not current_task and not task.done()
        }
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self._broadcast_payload(payload, "explicit cancel")
        return payload

    # ── Transport handoff bridge ───────────────────────────────────

    def _transport_payload(self, key: str, **extra: Any) -> dict[str, Any]:
        payload = self.status_payload()
        switch = self._transport_switches.get(key)
        if switch is not None:
            payload["transport_switch"] = dict(switch)
        payload.update(extra)
        return payload

    async def begin_transport_switch(
        self,
        udid: str,
        *,
        from_transport: str | None = None,
        to_transport: str | None = None,
        reason: str | None = None,
        snapshot: dict | None = None,
        group_id: str | None = None,
    ) -> dict[str, Any]:
        """Pause the owning strict group before changing a transport.

        Wi-Fi session callbacks use this at the USB↔Wi-Fi handoff boundary.
        It deliberately delegates pausing/recovery creation to
        :meth:`member_degraded`, so the same frozen member set, deadline, and
        retry policy apply to a transport switch as to a channel failure.
        ``snapshot`` is optional because the coordinator normally captures it
        from the trigger engine; when supplied, it replaces that capture with
        the caller's fresher route snapshot.
        """
        key = _key(udid)
        if not key:
            return self._transport_payload(
                key, ok=False, code="udid_required", status="invalid_request"
            )

        async with self._lock:
            current = self._recovery
            if group_id and current is not None and current.group_id != str(group_id):
                return self._payload_locked(
                    "no_recovery",
                    ok=False,
                    code="group_id_mismatch",
                    requested_group_id=group_id,
                )
            if current is not None and (current.cancelled or current.terminal):
                payload = self._payload_locked(
                    "exhausted" if current.terminal else "cancelled",
                    ok=False,
                    code="transport_switch_blocked",
                    reason="recovery_terminal_or_cancelled",
                )
                self._set_last_payload_locked(payload, event=False)
                return payload
            if (
                current is None
                and self._route_hold
                and isinstance(self._last_payload, dict)
                and self._last_payload.get("status") == "cancelled"
            ):
                payload = self._payload_locked(
                    "cancelled",
                    ok=False,
                    code="transport_switch_blocked",
                    reason="recovery_cancelled",
                )
                self._set_last_payload_locked(payload, event=False)
                return payload

        handled = await self.member_degraded(
            udid,
            reason=reason or "transport_switch",
        )
        if not handled:
            switch = {
                "udid": str(udid),
                "status": "not_group",
                "group_id": None,
                "from_transport": from_transport,
                "to_transport": to_transport,
                "reason": reason or "transport_switch",
                "snapshot_available": False,
            }
            self._transport_switches[key] = switch
            return self._transport_payload(
                key, ok=True, code="not_group", status="not_group"
            )

        async with self._lock:
            if self._shutting_down:
                return self._transport_payload(
                    key,
                    ok=False,
                    code="coordinator_shutting_down",
                    status="shutdown",
                )
            recovery = self._recovery
            if recovery is None:
                return self._transport_payload(
                    key, ok=False, code="no_recovery", status="no_recovery"
                )
            if group_id and recovery.group_id != str(group_id):
                return self._payload_locked(
                    "no_recovery",
                    ok=False,
                    code="group_id_mismatch",
                    requested_group_id=group_id,
                )
            if snapshot is not None:
                recovery.snapshot = dict(snapshot)
            switch = {
                "udid": str(udid),
                "status": "paused",
                "group_id": recovery.group_id,
                "from_transport": from_transport,
                "to_transport": to_transport,
                "reason": reason or "transport_switch",
                "snapshot_available": recovery.snapshot is not None,
            }
            self._transport_switches[key] = switch
            payload = self._payload_locked(
                "paused",
                transport_switch=dict(switch),
                code="transport_switch_started",
            )
            self._set_last_payload_locked(payload)
        # ``member_degraded`` already emitted the initial pause event.  Emit a
        # second enriched event so the transport controller and renderer see
        # the exact switch metadata without a separate polling race.
        await self._broadcast_payload(payload, "transport switch begin")
        return {"ok": True, **payload}

    async def complete_transport_switch(
        self,
        udid: str,
        *,
        transport: str | None = None,
        position_ack: bool | dict | None = None,
        group_id: str | None = None,
    ) -> dict[str, Any]:
        """Complete a transport handoff after the new channel is verified."""
        key = _key(udid)
        switch = self._transport_switches.get(key)
        if group_id and switch is not None and switch.get("group_id") not in {None, str(group_id)}:
            return self._transport_payload(
                key,
                ok=False,
                code="group_id_mismatch",
                status="no_recovery",
                requested_group_id=group_id,
            )
        if position_ack is False or (
            isinstance(position_ack, dict) and position_ack.get("accepted") is False
        ):
            return await self.fail_transport_switch(
                udid,
                reason="position_ack_rejected",
                group_id=group_id,
            )

        async with self._lock:
            recovery = self._recovery
            if recovery is not None and (recovery.cancelled or recovery.terminal):
                payload = self._payload_locked(
                    "exhausted" if recovery.terminal else "cancelled",
                    ok=False,
                    code="transport_switch_blocked",
                    reason="recovery_terminal_or_cancelled",
                )
                self._set_last_payload_locked(payload, event=False)
                return payload
            if recovery is not None and key not in recovery.expected:
                return self._payload_locked(
                    "no_recovery",
                    ok=False,
                    code="member_not_expected",
                    udid=str(udid),
                )

        if recovery is not None:
            handled = await self.handle_location_health(
                udid,
                "healthy",
                reason="transport_switch_complete",
            )
            if not handled:
                # A freshly rebuilt engine may have been marked rejoined by
                # AppState just after this check.  Give the lifecycle hook one
                # idempotent chance to reconcile it without awaiting a route
                # lifetime task.
                await self.engine_created(udid)
                handled = await self.handle_location_health(
                    udid,
                    "healthy",
                    reason="transport_switch_complete",
                )

        switch = self._transport_switches.get(key, {
            "udid": str(udid), "group_id": self.recovery_group_id,
        })
        switch = {
            **switch,
            "status": "completed",
            "transport": transport,
            "position_ack": position_ack,
        }
        self._transport_switches[key] = switch
        payload = self._transport_payload(
            key,
            ok=True,
            code="transport_switch_completed",
            transport_status="completed",
            transport_switch=dict(switch),
            handled=bool(handled) if recovery is not None else True,
        )
        if payload.get("status") == "resumed" or payload.get("group_id") is None:
            self._transport_switches.pop(key, None)
        return payload

    async def fail_transport_switch(
        self,
        udid: str,
        *,
        reason: str | None = None,
        retryable: bool = True,
        group_id: str | None = None,
    ) -> dict[str, Any]:
        """Report a failed transport switch while retaining the route snapshot."""
        key = _key(udid)
        async with self._lock:
            recovery = self._recovery
            if group_id and recovery is not None and recovery.group_id != str(group_id):
                return self._payload_locked(
                    "no_recovery",
                    ok=False,
                    code="group_id_mismatch",
                    requested_group_id=group_id,
                )
            if recovery is not None and (recovery.cancelled or recovery.terminal):
                return self._payload_locked(
                    "exhausted" if recovery.terminal else "cancelled",
                    ok=False,
                    code="transport_switch_blocked",
                    reason="recovery_terminal_or_cancelled",
                )
            if (
                recovery is None
                and self._route_hold
                and isinstance(self._last_payload, dict)
                and self._last_payload.get("status") == "cancelled"
            ):
                return self._transport_payload(
                    key,
                    ok=False,
                    code="transport_switch_blocked",
                    status="cancelled",
                )

        handled = await self.member_degraded(
            udid,
            reason=f"transport_switch_failed:{reason or 'unknown'}",
        )
        switch = self._transport_switches.get(key, {"udid": str(udid)})
        switch = {
            **switch,
            "status": "failed",
            "reason": reason or "transport_switch_failed",
            "retryable": bool(retryable),
            "group_id": self.recovery_group_id or switch.get("group_id"),
        }
        self._transport_switches[key] = switch
        payload = self._transport_payload(
            key,
            ok=bool(handled),
            code="transport_switch_failed" if handled else "not_group",
            transport_status="failed",
            transport_switch=dict(switch),
        )
        return payload

    async def handle_engine_event(self, udid: str, event_type: str, data: dict | None = None) -> bool:
        """Consume engine lifecycle events from the AppState callback."""
        if self._shutting_down:
            return False
        payload = data or {}
        state = _state_value(payload.get("state"))
        cancel_tasks: list[asyncio.Task] = []
        if event_type == "state_change" and state == SimulationState.DISCONNECTED.value:
            return await self.member_lost(udid, reason="device_disconnected")

        async with self._lock:
            if self._shutting_down:
                return False
            recovery = self._recovery
            if recovery is None:
                if event_type == "state_change" and _key(udid) in (self._frozen_members or {}):
                    if _is_dynamic(state):
                        self._route_start_pending = False
                    elif state == SimulationState.IDLE.value:
                        if payload.get("route_failed"):
                            self.cancel_pending_route_start(udid)
                        else:
                            self._clear_frozen_if_idle()
                return False
            if recovery.terminal or recovery.cancelled or _key(udid) not in recovery.expected:
                return False
            # A user-initiated stop while waiting for a member must cancel the
            # pending automatic resume.  Without this guard, replugging a
            # phone after the user pressed Stop would unexpectedly restart the
            # previous route.
            if (
                event_type == "state_change"
                and state == SimulationState.IDLE.value
                and _key(udid) in recovery.paused
                and not recovery.reconcile_inflight
            ):
                recovery.cancelled = True
                payload_out = self._payload_locked(
                    "cancelled", reason="user_or_route_stopped", trigger_udid=udid
                )
                self._membership_generation += 1
                self._bump_member_generations_locked(set(recovery.expected))
                self._set_last_payload_locked(payload_out)
                # Keep only the terminal payload for diagnostics.  A later
                # disconnect must form a fresh recovery session instead of
                # reusing the cancelled membership/snapshot.
                self._recovery = None
                self._route_hold = True
                self._route_hold_group_id = payload_out.get("group_id")
                retry_task = self._retry_task
                deadline_task = self._deadline_task
                self._retry_task = None
                self._deadline_task = None
                for task_set in (
                    self._resume_tasks.pop(payload_out.get("group_id"), set()),
                    self._follower_tasks.pop(payload_out.get("group_id"), set()),
                ):
                    cancel_tasks.extend(task_set)
                if retry_task is not None:
                    cancel_tasks.append(retry_task)
                if deadline_task is not None:
                    cancel_tasks.append(deadline_task)
            else:
                payload_out = None
                retry_task = None

        for task in set(cancel_tasks):
            if task is not asyncio.current_task() and not task.done():
                task.cancel()
        if cancel_tasks:
            await asyncio.gather(*set(cancel_tasks), return_exceptions=True)

        if payload_out is not None:
            try:
                from api.websocket import broadcast

                await broadcast(self.EVENT_TYPE, payload_out)
            except Exception:
                logger.debug("group sync: cancelled event broadcast failed", exc_info=True)
            return True

        if event_type == "state_change" and (
            state in {item.value for item in DYNAMIC_STATES}
            or state == SimulationState.IDLE.value
        ):
            if not self.strict_sync:
                await self._maybe_reconcile_continue()
            else:
                await self._maybe_reconcile()
        elif event_type == "state_change" and state == SimulationState.IDLE.value:
            self._clear_frozen_if_idle()
        return True

    async def handle_location_health(self, udid: str, channel_state: str, *, reason: str | None = None) -> bool:
        """Bridge location-channel health into strict group recovery."""
        if self._shutting_down:
            return False
        state = str(channel_state or "").lower()
        if state == "recovering":
            return await self.member_degraded(udid, reason=reason)
        if state in {"healthy", "idle"}:
            key = _key(udid)
            # A channel can recover in place after the bounded window without
            # rebuilding its engine. Continue mode treats that callback like
            # the normal member-reconnected notification: if a live leader
            # exists, re-arm and attach to its latest position; if every
            # member is absent, keep the checkpoint behind explicit retry.
            if (
                not self.strict_sync
                and self._recovery is not None
                and self._recovery.terminal
            ):
                return await self.member_reconnected(udid)
            force_follower_attach = False
            async with self._lock:
                recovery = self._recovery
                if (
                    self._shutting_down
                    or recovery is None
                    or recovery.terminal
                    or recovery.cancelled
                    or key not in recovery.expected
                ):
                    return False
                engine = self._lookup_engine(udid)
                if engine is None or _state_value(getattr(engine, "state", None)) == SimulationState.DISCONNECTED.value:
                    return False
                was_degraded = key in recovery.degraded
                recovery.degraded.discard(key)
                if not self.strict_sync and was_degraded:
                    # A healthy callback is a rejoin acknowledgement for a
                    # resilient member. Its first follower ACK is still
                    # awaited by _maybe_reconcile_continue before the route
                    # is reported whole again.
                    recovery.rejoined.add(key)
                    force_follower_attach = True
                # A normal auto-sync writer has no group id until recovery
                # opens.  Its task is cancelled at that boundary, so a
                # transient recovering->healthy transition must not resume
                # the leader without first attaching a replacement writer
                # and receiving its bounded first ACK.
                if was_degraded and key in recovery.follower_attach_required:
                    recovery.rejoined.add(key)
                    force_follower_attach = True
            if not self.strict_sync:
                await self._maybe_reconcile_continue(force=True)
            else:
                await self._maybe_reconcile(force=force_follower_attach)
            return True
        return False

    def _select_leader_locked(self, recovery: _Recovery, available: dict[str, tuple[str, Any]]) -> tuple[str, Any] | None:
        preferred = _key(getattr(self.app_state, "_primary_udid", None))
        candidates = [recovery.primary_key, preferred]
        if recovery.primary_lost:
            candidates = [preferred]
        for candidate in candidates:
            if (
                candidate
                and candidate in available
                and candidate not in recovery.lost
                and candidate not in recovery.degraded
                # Once the original primary was lost, a rejoined replacement
                # must follow the surviving leader. Otherwise a stale
                # app_state._primary_udid can select the freshly rebuilt old
                # primary and make the survivor attach to the wrong engine.
                and not (recovery.primary_lost and candidate == recovery.primary_key)
            ):
                return candidate, available[candidate][1]
        for candidate, item in available.items():
            if (
                candidate in recovery.expected
                and candidate not in recovery.lost
                and candidate not in recovery.degraded
                and not (recovery.primary_lost and candidate == recovery.primary_key)
            ):
                return candidate, item[1]
        return None

    async def _await_follower_readiness(self, readiness: Any, follower_udid: str) -> None:
        """Wait for a follower's first successful location-write ACK.

        ``asyncio.Task`` returned by the starter is the route lifetime and is
        intentionally never awaited.  The starter may expose a separate
        ``ready``/``first_ack`` Future or Event; only that bounded signal is
        awaited here.
        """
        if readiness is None:
            return
        if isinstance(readiness, bool):
            if not readiness:
                raise FollowerAttachError(f"follower {follower_udid} did not become ready")
            return
        waiter = getattr(readiness, "wait", None)
        if callable(waiter):
            result = waiter()
        else:
            result = readiness
        try:
            if inspect.isawaitable(result):
                value = await asyncio.wait_for(result, timeout=self.follower_ack_timeout)
                if value is False or (
                    isinstance(value, dict)
                    and (value.get("accepted") is False or value.get("ready") is False)
                ):
                    raise FollowerAttachError(f"follower {follower_udid} first ACK was rejected")
            else:
                if result is False or (
                    isinstance(result, dict)
                    and (result.get("accepted") is False or result.get("ready") is False)
                ):
                    raise FollowerAttachError(f"follower {follower_udid} first ACK was rejected")
        except asyncio.TimeoutError as exc:
            raise FollowerAttachError(
                f"follower {follower_udid} first position ACK timed out"
            ) from exc

    @staticmethod
    def _follower_handle_parts(result: Any) -> tuple[Any, Any]:
        """Extract ``(route_task, readiness)`` from starter return values."""
        route_task = result if isinstance(result, asyncio.Future) else None
        readiness = None
        if isinstance(result, dict):
            route_task = result.get("task") or result.get("route_task") or route_task
            for name in ("ready", "first_ack", "first_ack_ready", "readiness", "startup"):
                if name in result:
                    readiness = result[name]
                    break
        else:
            for name in ("ready", "first_ack", "first_ack_ready", "readiness", "startup"):
                candidate = getattr(result, name, None)
                if candidate is not None:
                    readiness = candidate
                    break
        return route_task, readiness

    async def _attach_follower(
        self,
        follower_key: str,
        leader_key: str,
        *,
        group_id: str | None = None,
    ) -> None:
        starter = self._follower_starter or getattr(self.app_state, "_start_group_follower", None)
        if not callable(starter):
            return
        if group_id is not None and not await self._session_active(group_id):
            raise FollowerAttachError("group recovery was cancelled before follower attach")
        follower_udid = self._engines().get(follower_key, (follower_key, None))[0]
        leader_udid = self._engines().get(leader_key, (leader_key, None))[0]
        result: Any = None
        route_task: Any = None

        def cancel_route_task() -> None:
            candidates = [route_task, result]
            for candidate in candidates:
                if isinstance(candidate, asyncio.Future) and not candidate.done():
                    candidate.cancel()

        try:
            # New production starters accept the group id so cancellation can
            # stop exactly this task.  Fall back to the historical two-arg
            # callable used by embedders/tests.
            try:
                result = starter(follower_udid, leader_udid, group_id=group_id)
            except TypeError:
                result = starter(follower_udid, leader_udid)
            # A setup coroutine is bounded by the same readiness timeout.  A
            # returned Task/Future is the long-lived route and is never
            # awaited here.
            if inspect.isawaitable(result) and not isinstance(result, asyncio.Future):
                result = await asyncio.wait_for(result, timeout=self.follower_ack_timeout)
            route_task, readiness = self._follower_handle_parts(result)
            if route_task is not None and group_id is not None:
                self.register_follower_task(group_id, route_task)
            await self._await_follower_readiness(readiness, follower_udid)
            if route_task is not None and route_task.done():
                try:
                    route_task.result()
                except asyncio.CancelledError as exc:
                    raise FollowerAttachError(
                        f"follower {follower_udid} route task cancelled before readiness"
                    ) from exc
                except Exception as exc:
                    raise FollowerAttachError(
                        f"follower {follower_udid} route task failed: {exc}"
                    ) from exc
        except FollowerAttachError:
            cancel_route_task()
            raise
        except asyncio.TimeoutError as exc:
            cancel_route_task()
            raise FollowerAttachError(
                f"follower {follower_udid} setup timed out"
            ) from exc
        except Exception as exc:
            cancel_route_task()
            raise FollowerAttachError(
                f"follower {follower_udid} attach failed: {exc}"
            ) from exc

    def register_follower_task(self, group_id: str | None, task: asyncio.Future) -> None:
        """Register a long-lived follower route for terminal/cancel cleanup.

        ``main._start_group_follower`` owns the task's normal lifetime set,
        while this coordinator owns the strict recovery boundary.  Keeping a
        single registration helper avoids the recovery attach path and the
        normal starter drifting apart: an exhausted/cancelled group cancels
        every registered writer before any late position update can land.
        """
        group_key = str(group_id or "").strip()
        if self._shutting_down or not isinstance(task, asyncio.Future):
            return
        if task.done():
            return
        task_set = (
            self._follower_tasks.setdefault(group_key, set())
            if group_key
            else self._unscoped_follower_tasks
        )
        task_set.add(task)

        def discard(done_task: asyncio.Future, gid: str = group_key) -> None:
            if gid:
                scoped = self._follower_tasks.get(gid)
                if scoped is None:
                    return
                scoped.discard(done_task)
                if not scoped:
                    self._follower_tasks.pop(gid, None)
            else:
                self._unscoped_follower_tasks.discard(done_task)

        task.add_done_callback(discard)

    async def _session_active(self, group_id: str) -> bool:
        async with self._lock:
            return self._session_active_now(group_id)

    def _session_active_now(self, group_id: str) -> bool:
        """Non-awaiting session gate for follower/ACK callbacks."""
        recovery = self._recovery
        return bool(
            not self._shutting_down
            and recovery is not None
            and recovery.group_id == str(group_id)
            and not recovery.cancelled
            and not recovery.terminal
            and str(group_id) not in self._cancelled_groups
        )

    def _accepts_group_callback_now(self, group_id: str) -> bool:
        """Allow callbacks for an active or just-resumed route generation.

        Recovery follower tasks keep their group id after the coordinator
        publishes ``resumed``.  They remain valid route writers until the
        route changes, while terminal/cancelled generations must be rejected.
        """
        if self._session_active_now(group_id):
            return True
        # Continue-mode terminal recovery is not a route stop.  Preserve
        # writes for the already-healthy leader/followers while a missing
        # phone remains offline, so the bounded deadline cannot freeze or
        # kill the live route. A returning phone first passes
        # ``engine_created`` (which re-arms the recovery) before it can write.
        recovery = self._recovery
        if (
            not self.strict_sync
            and recovery is not None
            and recovery.group_id == str(group_id)
            and recovery.terminal
            and not recovery.cancelled
        ):
            available = self._available_engines()
            live_keys = set(available).intersection(recovery.expected)
            live_keys.difference_update(recovery.lost)
            live_keys.difference_update(recovery.degraded)
            leader_key = _key(getattr(self.app_state, "_primary_udid", None))
            if leader_key not in live_keys and live_keys:
                leader_key = sorted(live_keys)[0]
            leader = available.get(leader_key, (None, None))[1]
            return bool(
                leader_key in live_keys
                and leader is not None
                and (
                    _is_dynamic(getattr(leader, "state", None))
                    or _state_value(getattr(leader, "state", None))
                    == SimulationState.PAUSED.value
                )
            )
        return bool(
            not self._shutting_down
            and self._recovery is None
            and self._route_hold_group_id == str(group_id)
            and isinstance(self._last_payload, dict)
            and self._last_payload.get("status") == "resumed"
        )

    def _retain_resume_task(self, task: asyncio.Task, group_id: str | None = None) -> None:
        """Keep a handoff route task alive until it completes."""
        task_set = getattr(self.app_state, "_group_resume_tasks", None)
        if task_set is None:
            task_set = set()
            self.app_state._group_resume_tasks = task_set
        task_set.add(task)
        task.add_done_callback(task_set.discard)
        if group_id is not None:
            self._resume_tasks.setdefault(group_id, set()).add(task)
            task.add_done_callback(
                lambda done, gid=group_id: self._resume_tasks.get(gid, set()).discard(done)
            )

    async def _wait_for_leader_route(
        self,
        engine: Any,
        task: asyncio.Task,
        timeout: float = 15.0,
        group_id: str | None = None,
    ) -> bool:
        """Wait until snapshot handoff has entered a followable route state.

        ``resume_from_snapshot`` spans the route's entire lifetime, so it must
        remain a background task.  Followers may only be attached after its
        startup teleport has completed and the engine becomes dynamic.
        """
        deadline = asyncio.get_running_loop().time() + timeout
        # Let the newly-created handoff task execute its first startup turn
        # before inspecting the survivor. A former follower may still report
        # NAVIGATING while it has no route task; returning immediately on that
        # stale state would publish a handoff before ``resume_from_snapshot``
        # had even run once.
        await asyncio.sleep(0)
        while asyncio.get_running_loop().time() < deadline:
            if group_id is not None and not await self._session_active(group_id):
                return False
            if _is_dynamic(getattr(engine, "state", None)) or (
                _state_value(getattr(engine, "state", None)) == SimulationState.PAUSED.value
            ):
                return True
            if task.done():
                # Consume a startup exception so it does not surface later as
                # an unobserved task failure.
                try:
                    task.result()
                except Exception:
                    logger.debug("group sync: leader resume task failed", exc_info=True)
                return False
            await asyncio.sleep(0.05)
        return False

    def _schedule_retry(self, group_id: str, delay: float) -> None:
        """Schedule one bounded recovery retry for the current group."""
        if self._shutting_down:
            return
        existing = self._retry_task
        current = asyncio.current_task()
        if existing is not None and not existing.done() and existing is not current:
            return

        async def run_retry():
            try:
                await asyncio.sleep(delay)
                async with self._lock:
                    recovery = self._recovery
                    if (
                        recovery is None
                        or recovery.cancelled
                        or recovery.terminal
                        or recovery.group_id != group_id
                        or self._shutting_down
                    ):
                        return
                    payload = self._payload_locked(
                        "recovering",
                        reason="automatic_retry",
                    )
                    self._set_last_payload_locked(payload)
                try:
                    from api.websocket import broadcast

                    await broadcast(self.EVENT_TYPE, payload)
                except Exception:
                    logger.debug("group sync: retry event broadcast failed", exc_info=True)
                await self._maybe_reconcile(force=True)
            except asyncio.CancelledError:
                return

        task = asyncio.create_task(run_retry())
        self._retry_task = task

        def clear(done_task):
            if self._retry_task is done_task:
                self._retry_task = None

        task.add_done_callback(clear)

    async def _maybe_reconcile(self, *, force: bool = False) -> bool:
        """Sync rejoined members and resume the route when the group is whole."""
        async with self._lock:
            recovery = self._recovery
            if (
                self._shutting_down
                or recovery is None
                or recovery.cancelled
                or recovery.terminal
            ):
                return False
            available = self._available_engines()
            expected_keys = set(recovery.expected)
            ready = set(available).intersection(expected_keys)
            ready.difference_update(recovery.lost)
            ready.difference_update(recovery.degraded)
            if ready != expected_keys:
                return True
            if not force and recovery.rejoined:
                # A tunnel watchdog may already have scheduled
                # ``resume_from_snapshot`` on a newly-created engine.  Its
                # initial teleport emits idle/teleporting events before the
                # route handler enters NAVIGATING; wait for that dynamic
                # state event so reconciliation can safely stop the duplicate
                # task and convert the returning engine into a follower.
                rejoined_engines = [
                    self._engines().get(key, (key, None))[1]
                    for key in recovery.rejoined
                ]
                if rejoined_engines and all(
                    not _is_dynamic(getattr(engine, "state", None))
                    for engine in rejoined_engines
                    if engine is not None
                ):
                    return True
            if recovery.reconcile_inflight:
                return True
            leader_item = self._select_leader_locked(recovery, available)
            if leader_item is None:
                return True
            leader_key, leader = leader_item
            if recovery.primary_lost:
                # The selected surviving leader may already be paused. Keep
                # the process-wide primary in sync before follower tasks are
                # started; their guard intentionally stops tasks targeting a
                # stale primary and would otherwise leave first ACK pending.
                try:
                    self.app_state._primary_udid = available[leader_key][0]
                except Exception:
                    self.app_state._primary_udid = leader_key
            recovery.reconcile_inflight = True
            snapshot = dict(recovery.snapshot or {}) if recovery.snapshot else None
            rejoined = set(recovery.rejoined)
            primary_lost = recovery.primary_lost
            group_id = recovery.group_id

        # Cancellation may race this method after the bookkeeping lock is
        # released.  Recheck the session before every device operation below
        # so a late reconnect cannot resurrect a user-cancelled route.
        if not await self._session_active(group_id):
            return False

        target_pos = getattr(leader, "current_position", None)
        if target_pos is None and snapshot:
            target_pos = snapshot.get("current_pos")
        if hasattr(target_pos, "lat"):
            target_pos_tuple = (target_pos.lat, target_pos.lng)
        elif isinstance(target_pos, (tuple, list)) and len(target_pos) >= 2:
            target_pos_tuple = (float(target_pos[0]), float(target_pos[1]))
        else:
            target_pos_tuple = None

        # Rejoined engines are deliberately synced through their own
        # TeleportHandler before the surviving route resumes.  This keeps the
        # operation compatible with both USB and worker-backed WiFi engines.
        failures: list[dict[str, str]] = []
        leader_resume_task: asyncio.Task | None = None
        if target_pos_tuple is not None:
            for key in sorted(rejoined):
                if key == leader_key:
                    continue
                if not await self._session_active(group_id):
                    return False
                item = self._engines().get(key)
                if item is None:
                    failures.append({"udid": key, "reason": "engine_missing"})
                    continue
                try:
                    await item[1].teleport(*target_pos_tuple)
                except Exception as exc:
                    failures.append({"udid": item[0], "reason": str(exc) or type(exc).__name__})
        elif rejoined:
            failures.extend({"udid": key, "reason": "no_recovery_position"} for key in sorted(rejoined))

        if not await self._session_active(group_id):
            return False

        # For an in-place recovery the surviving leader is still paused.  A
        # follower that was retired at the recovery boundary (most notably a
        # normal auto-sync follower that had group_id=None) must be attached
        # and pass its first-write ACK while the leader is paused.  Resuming
        # first would briefly create a one-phone route and can publish
        # ``resumed`` even though the follower never became ready.
        follower_keys = set(rejoined)
        if primary_lost:
            follower_keys.update(expected_keys - {leader_key})
        attached_follower_keys: set[str] = set()
        if not primary_lost:
            for follower_key in sorted(follower_keys):
                if follower_key == leader_key:
                    continue
                if not await self._session_active(group_id):
                    return False
                try:
                    await self._attach_follower(
                        follower_key, leader_key, group_id=group_id,
                    )
                    attached_follower_keys.add(follower_key)
                except Exception as exc:
                    failures.append({
                        "udid": self._engines().get(follower_key, (follower_key, None))[0],
                        "reason": str(exc) or type(exc).__name__,
                        "kind": "follower_attach",
                    })

        if not failures:
            try:
                leader_state = _state_value(getattr(leader, "state", None))
                if leader_state == SimulationState.PAUSED.value:
                    if not await self._session_active(group_id):
                        return False
                    await leader.resume()
                elif primary_lost and snapshot and leader_state in {
                    SimulationState.IDLE.value,
                    SimulationState.DISCONNECTED.value,
                }:
                    # The old leader's snapshot is the only reliable route
                    # progress source when the surviving engine had been a
                    # follower (and therefore never owned a route handler).
                    # Start it in the background because resume_from_snapshot
                    # intentionally awaits the full route handler lifetime.
                    leader_resume_task = asyncio.create_task(leader.resume_from_snapshot(snapshot))
                    self._retain_resume_task(leader_resume_task, group_id)
                    try:
                        self.app_state._primary_udid = self._engines().get(
                            leader_key, (leader_key, None)
                        )[0]
                    except Exception:
                        pass
                # In-place channel recovery can park more than one engine
                # (for example, when both engines own dynamic handlers in a
                # strict test/group action).  The surviving primary's
                # ``resume`` above is not enough for those peers.  A primary
                # handoff is different: peers are followers and must remain
                # idle until the new leader is running.
                if not primary_lost:
                    for member_key in sorted(recovery.paused - {leader_key} - rejoined):
                        item = self._engines().get(member_key)
                        if item is None:
                            continue
                        if _state_value(getattr(item[1], "state", None)) == SimulationState.PAUSED.value:
                            if not await self._session_active(group_id):
                                return False
                            await item[1].resume()
                elif leader_resume_task is not None and not await self._wait_for_leader_route(
                    leader, leader_resume_task, group_id=group_id
                ):
                    failures.append({
                        "udid": self._engines().get(leader_key, (leader_key, None))[0],
                        "reason": "leader_resume_did_not_start",
                    })
            except Exception as exc:
                failures.append({
                    "udid": self._engines().get(leader_key, (leader_key, None))[0],
                    "reason": str(exc) or type(exc).__name__,
                })

        if failures:
            retry: tuple[str, float] | None = None
            async with self._lock:
                recovery = self._recovery
                if recovery is not None:
                    recovery.reconcile_inflight = False
                    recovery.last_failure = [dict(item) for item in failures]
                    failed_attempt = recovery.attempt
                    payload = self._payload_locked(
                        "recovery_failed",
                        failed=failures,
                        attempt=failed_attempt,
                    )
                    self._set_last_payload_locked(payload)
                    existing_retry = self._retry_task
                    retry_already_scheduled = (
                        existing_retry is not None
                        and not existing_retry.done()
                        and existing_retry is not asyncio.current_task()
                    )
                    if failed_attempt < recovery.max_attempts and not retry_already_scheduled:
                        recovery.attempt = failed_attempt + 1
                        delay_index = min(failed_attempt - 1, len(self.retry_delays) - 1)
                        retry = (recovery.group_id, self.retry_delays[delay_index])
                    else:
                        retry = None
                else:
                    return False
            await self._broadcast_payload(payload, "recovery failure")
            if retry is not None:
                self._schedule_retry(*retry)
            else:
                exhausted_reason = (
                    "follower_attach_failed"
                    if any(item.get("kind") == "follower_attach" for item in failures)
                    else "recovery_attempts_exhausted"
                )
                await self._mark_exhausted(group_id, reason=exhausted_reason)
            return True

        if not await self._session_active(group_id):
            return False

        # If the old primary disappeared, every surviving follower needs a
        # fresh follower task after _primary_udid changes.  If the old primary
        # survived, only newly rejoined members need one; existing followers
        # are still attached to the same leader task.
        for follower_key in sorted(follower_keys):
            if follower_key != leader_key and follower_key not in attached_follower_keys:
                if not await self._session_active(group_id):
                    return False
                try:
                    await self._attach_follower(
                        follower_key, leader_key, group_id=group_id,
                    )
                except Exception as exc:
                    failures.append({
                        "udid": self._engines().get(follower_key, (follower_key, None))[0],
                        "reason": str(exc) or type(exc).__name__,
                        "kind": "follower_attach",
                    })

        if failures:
            # The leader may have resumed before a returning follower failed
            # its first ACK. Re-enter strict parking before scheduling retry.
            for failure in failures:
                if failure.get("kind") == "follower_attach":
                    try:
                        await self.member_degraded(
                            str(failure.get("udid") or ""),
                            reason=failure.get("reason") or "follower_attach_failed",
                        )
                    except Exception:
                        logger.debug("group sync: failed to park attach failure", exc_info=True)
            retry: tuple[str, float] | None = None
            async with self._lock:
                recovery = self._recovery
                if recovery is None or recovery.cancelled or recovery.terminal:
                    return False
                recovery.reconcile_inflight = False
                recovery.last_failure = [dict(item) for item in failures]
                failed_attempt = recovery.attempt
                payload = self._payload_locked(
                    "recovery_failed", failed=failures, attempt=failed_attempt,
                )
                self._set_last_payload_locked(payload)
                existing_retry = self._retry_task
                retry_already_scheduled = (
                    existing_retry is not None
                    and not existing_retry.done()
                    and existing_retry is not asyncio.current_task()
                )
                if failed_attempt < recovery.max_attempts and not retry_already_scheduled:
                    recovery.attempt = failed_attempt + 1
                    delay_index = min(failed_attempt - 1, len(self.retry_delays) - 1)
                    retry = (recovery.group_id, self.retry_delays[delay_index])
            await self._broadcast_payload(payload, "follower attach failure")
            if retry is not None:
                self._schedule_retry(*retry)
            else:
                await self._mark_exhausted(group_id, reason="follower_attach_failed")
            return True

        async with self._lock:
            recovery = self._recovery
            if recovery is None or recovery.cancelled or recovery.terminal:
                return True
            recovery.reconcile_inflight = False
            payload = self._payload_locked(
                "resumed",
                reason="group_rejoined",
                leader_udid=self._engines().get(leader_key, (leader_key, None))[0],
            )
            self._set_last_payload_locked(payload)
            recovery.cancelled = True
            # The terminal event remains available through last_payload, but
            # active recovery state must be discarded so the next disconnect
            # creates a new group/session id and cannot short-circuit on the
            # old cancelled session.
            self._recovery = None
            retry_task = self._retry_task
            deadline_task = self._deadline_task
            self._retry_task = None
            self._deadline_task = None
            self._route_hold = bool(self._frozen_members)
            self._route_hold_group_id = payload.get("group_id") if self._route_hold else None
            self._resume_tasks.pop(payload.get("group_id"), None)
            self._follower_tasks.pop(payload.get("group_id"), None)
            reconnect_tasks = self._reconnect_tasks.pop(payload.get("group_id"), set())

        current_task = asyncio.current_task()
        reconnect_cleanup = [
            task for task in reconnect_tasks
            if task is not current_task
        ]
        for task in (retry_task, deadline_task, *reconnect_cleanup):
            if task is not None and task is not current_task:
                task.cancel()
        if reconnect_cleanup:
            await asyncio.gather(*reconnect_cleanup, return_exceptions=True)

        try:
            from api.websocket import broadcast

            await broadcast(self.EVENT_TYPE, payload)
        except Exception:
            logger.debug("group sync: resumed event broadcast failed", exc_info=True)
        logger.info(
            "group sync: group %s resumed with %d members (max ACK delta %.1f ms)",
            payload.get("group_id"), payload.get("ready_count", 0),
            payload.get("max_ack_delta_ms", 0.0),
        )
        return True

    async def report_follower_failure(
        self,
        udid: str,
        reason: str,
        *,
        consecutive: int = 1,
        group_id: str | None = None,
    ) -> bool:
        """Report repeated follower write failures to the strict coordinator.

        A single transient write error is left to the follower loop to retry.
        Once the bounded threshold is reached, the member is marked degraded
        and ``member_degraded`` pauses every dynamic member in the frozen
        group.  The strict recovery lifecycle then owns retries/exhaustion.
        """
        key = _key(udid)
        count = max(1, int(consecutive))
        self._follower_failure_counts[key] = count
        if count < self.follower_failure_threshold:
            return False
        if group_id is not None and not await self._session_active(group_id):
            return False
        handled = await self.member_degraded(
            udid,
            reason=(
                f"follower_write_failed:{reason};"
                f"consecutive={count}"
            ),
        )
        return bool(handled)

    def note_group_position_target(
        self,
        follower_udid: str,
        lat: float,
        lng: float,
        *,
        group_sequence: int | None = None,
        group_id: str | None = None,
    ) -> None:
        """Remember the coordinate/sequence a follower's next ACK must match."""
        key = _key(follower_udid)
        if not key or (
            group_id is not None
            and not self._accepts_group_callback_now(group_id)
        ):
            return
        self._expected_positions[key] = (
            float(lat), float(lng),
            int(group_sequence) if group_sequence is not None else None,
        )
        if group_sequence is not None:
            self._last_group_sequence = int(group_sequence)

    def record_follower_position_ack(
        self,
        follower_udid: str,
        leader_udid: str,
        group_sequence: int | None,
        lat: float,
        lng: float,
        requested_at: float,
        acknowledged_at: float,
        *,
        group_id: str | None = None,
        local_sequence: int | None = None,
    ) -> dict[str, float | int | bool]:
        """Record a follower ACK tied to the leader's logical observation.

        ``SimulationEngine._set_position`` already invokes the engine-level
        ACK callback before returning.  The follower loop also has the
        leader-sequence context only after that await, so it supplies the
        follower's local sequence here.  When both calls describe that exact
        write, make the second call idempotent; a different sequence,
        coordinate, or group observation still goes through the normal stale
        checks below.
        """
        key = _key(follower_udid)
        previous = self._acks.get(key)
        requested_group_sequence = (
            int(group_sequence) if group_sequence is not None else None
        )
        if (
            local_sequence is not None
            and previous is not None
            and previous.sequence == int(local_sequence)
            and previous.group_sequence == requested_group_sequence
            # The callback and wrapper receive the same float arguments. An
            # exact comparison is intentional here: the wider coordinate
            # tolerance belongs to group coherence, not duplicate identity.
            and previous.lat == float(lat)
            and previous.lng == float(lng)
            # The wrapper's timing window surrounds the engine callback's
            # precise write ACK. This excludes an old completion with a
            # coincident coordinate while retaining production's tiny timing
            # difference between the two bookkeeping calls.
            and float(requested_at) <= previous.requested_at <= float(acknowledged_at)
            and float(requested_at) <= previous.acknowledged_at <= float(acknowledged_at)
        ):
            if group_id is not None:
                if not self._accepts_group_callback_now(group_id):
                    return {
                        "position_sequence": int(local_sequence),
                        "ack_latency_ms": round(
                            max(0.0, (acknowledged_at - requested_at) * 1000.0), 1
                        ),
                        "group_ack_delta_ms": round(self._last_ack_delta_ms, 1),
                        "group_max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
                        "accepted": False,
                        "stale": True,
                    }
                previous.group_id = group_id
            return {
                "position_sequence": previous.sequence,
                "ack_latency_ms": round(previous.latency_ms, 1),
                "group_ack_delta_ms": round(self._last_ack_delta_ms, 1),
                "group_max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
                "accepted": bool(previous.accepted),
                "coherent": False,
            }
        return self.record_position_ack(
            follower_udid,
            sequence=int(local_sequence if local_sequence is not None else group_sequence or 0),
            lat=lat,
            lng=lng,
            requested_at=requested_at,
            acknowledged_at=acknowledged_at,
            group_sequence=group_sequence,
            group_id=group_id,
        )

    def record_position_ack(
        self,
        udid: str,
        sequence: int,
        lat: float,
        lng: float,
        requested_at: float,
        acknowledged_at: float,
        *,
        group_sequence: int | None = None,
        group_id: str | None = None,
    ) -> dict[str, float | int | bool]:
        """Record a successful location write and group ACK skew.

        A location write returning from ``LocationService.set`` is the
        backend's ACK boundary.  We compare recent ACKs only when their
        coordinates are near one another; this avoids reporting a fake group
        skew while two devices are intentionally in different single-device
        actions.
        """
        key = _key(udid)
        latency_ms = max(0.0, (acknowledged_at - requested_at) * 1000.0)
        if group_id is not None and not self._accepts_group_callback_now(group_id):
            return {
                "position_sequence": int(sequence),
                "ack_latency_ms": round(latency_ms, 1),
                "group_ack_delta_ms": round(self._last_ack_delta_ms, 1),
                "group_max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
                "accepted": False,
                "stale": True,
            }
        if group_sequence is None:
            expected_for_key = self._expected_positions.get(key)
            if expected_for_key is not None and expected_for_key[2] is not None:
                group_sequence = expected_for_key[2]
            elif self._frozen_members and key == _key(getattr(self.app_state, "_primary_udid", None)):
                # Primary-local sequence is the best available logical group
                # sequence when the caller is an older engine callback that
                # does not pass the optional keyword.
                group_sequence = int(sequence)
        previous = self._acks.get(key)
        requested_group_sequence = (
            int(group_sequence) if group_sequence is not None else None
        )
        # A delayed completion from an older route/write must never replace a
        # newer ACK for the same device.  This is particularly important when
        # a cancelled recovery's location write returns after a fresh route has
        # already started.
        if previous is not None:
            if int(sequence) <= previous.sequence:
                return {
                    "position_sequence": int(sequence),
                    "ack_latency_ms": round(latency_ms, 1),
                    "group_ack_delta_ms": round(self._last_ack_delta_ms, 1),
                    "group_max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
                    "accepted": False,
                    "stale": True,
                }
            if (
                requested_group_sequence is not None
                and previous.group_sequence is not None
                and requested_group_sequence <= previous.group_sequence
            ):
                return {
                    "position_sequence": int(sequence),
                    "ack_latency_ms": round(latency_ms, 1),
                    "group_ack_delta_ms": round(self._last_ack_delta_ms, 1),
                    "group_max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
                    "accepted": False,
                    "stale": True,
                }
        expected_target = self._expected_positions.get(key)
        if expected_target is not None:
            expected_lat, expected_lng, expected_sequence = expected_target
            if (
                abs(float(lat) - expected_lat) > 0.0004
                or abs(float(lng) - expected_lng) > 0.0004
                or (
                    expected_sequence is not None
                    and requested_group_sequence is not None
                    and requested_group_sequence < expected_sequence
                )
            ):
                # Keep the previous accepted ACK intact; this write belongs
                # to an old coordinate/route generation.
                return {
                    "position_sequence": int(sequence),
                    "ack_latency_ms": round(latency_ms, 1),
                    "group_ack_delta_ms": round(self._last_ack_delta_ms, 1),
                    "group_max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
                    "accepted": False,
                    "stale": True,
                }
        ack = _Ack(
            udid=str(udid), sequence=int(sequence), lat=float(lat), lng=float(lng),
            requested_at=float(requested_at), acknowledged_at=float(acknowledged_at),
            latency_ms=latency_ms,
            group_sequence=requested_group_sequence,
            group_id=group_id,
        )
        self._acks[key] = ack

        engines = self._engines()
        group_keys = set(self._frozen_members or engines)
        recovery = self._recovery
        if recovery is not None:
            group_keys = set(recovery.expected).intersection(group_keys)
        if len(group_keys) < 2:
            self._last_ack_delta_ms = 0.0
            return {
                "position_sequence": ack.sequence,
                "ack_latency_ms": round(latency_ms, 1),
                "group_ack_delta_ms": 0.0,
                "group_max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
                "accepted": True,
                "coherent": False,
            }

        recent = [self._acks.get(member_key) for member_key in group_keys]
        recent = [item for item in recent if item is not None]
        compatible = (
            len(recent) == len(group_keys)
            and max(item.acknowledged_at for item in recent)
            - min(item.acknowledged_at for item in recent) <= 2.0
            and max(item.lat for item in recent) - min(item.lat for item in recent) <= 0.0004
            and max(item.lng for item in recent) - min(item.lng for item in recent) <= 0.0004
        )
        group_sequences = {item.group_sequence for item in recent}
        coherent_sequence = (
            len(group_sequences) == 1
            and None not in group_sequences
        )
        # If every ACK carries the primary's logical sequence, compare it. If
        # older callers only provide local counters, coordinate/time checks
        # preserve their historical telemetry behavior.
        if any(item.group_sequence is not None for item in recent):
            compatible = compatible and coherent_sequence
        if compatible:
            delta_ms = (
                max(item.acknowledged_at for item in recent)
                - min(item.acknowledged_at for item in recent)
            ) * 1000.0
            self._last_ack_delta_ms = max(0.0, delta_ms)
            self._max_ack_delta_ms = max(self._max_ack_delta_ms, self._last_ack_delta_ms)
        return {
            "position_sequence": ack.sequence,
            "ack_latency_ms": round(latency_ms, 1),
            "group_ack_delta_ms": round(self._last_ack_delta_ms, 1),
            "group_max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
            "accepted": True,
            "coherent": bool(compatible),
        }

    def position_event_metadata(self, udid: str) -> dict[str, float | int | bool]:
        """Return ACK telemetry for a just-emitted position event."""
        ack = self._acks.get(_key(udid))
        if ack is None:
            return {}
        return {
            "position_sequence": ack.sequence,
            "ack_latency_ms": round(ack.latency_ms, 1),
            "group_ack_delta_ms": round(self._last_ack_delta_ms, 1),
            "group_max_ack_delta_ms": round(self._max_ack_delta_ms, 1),
            "accepted": bool(ack.accepted),
        }


__all__ = ["DYNAMIC_STATES", "FollowerAttachError", "GroupSyncCoordinator"]
