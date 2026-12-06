"""Simulation engine -- central orchestrator for all movement modes."""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

from models.schemas import (
    Coordinate,
    JoystickInput,
    MovementMode,
    SimulationState,
    SimulationStatus,
)
from services.interpolator import RouteInterpolator
from services.route_service import RouteService
from services.route_checkpoint import (
    RouteCheckpointStore,
    get_route_checkpoint_store,
    make_checkpoint,
)
from config import SPEED_PROFILES, SpeedProfile

from core.teleport import TeleportHandler
from core.navigator import Navigator
from core.route_loop import RouteLooper
from core.joystick import JoystickHandler
from core.multi_stop import MultiStopNavigator
from core.random_walk import RandomWalkHandler
from core.restore import RestoreHandler
from core.goldditto import GoldDittoHandler

logger = logging.getLogger(__name__)


# ── ETA Tracker ──────────────────────────────────────────────────────────

class EtaTracker:
    """Tracks progress and estimates time of arrival for route-based movement."""

    def __init__(self) -> None:
        self.total_distance: float = 0.0
        self.traveled: float = 0.0
        self.speed_mps: float = 0.0
        self.start_time: float = 0.0

    def start(self, total_distance: float, speed_mps: float) -> None:
        """Initialise the tracker at the beginning of a route."""
        self.total_distance = total_distance
        self.traveled = 0.0
        self.speed_mps = max(speed_mps, 0.001)  # avoid division by zero
        self.start_time = time.monotonic()

    def update(self, traveled: float) -> None:
        """Update the distance traveled so far."""
        self.traveled = traveled

    @property
    def progress(self) -> float:
        """Return completion as a fraction 0.0 .. 1.0."""
        if self.total_distance <= 0:
            return 1.0
        return min(self.traveled / self.total_distance, 1.0)

    @property
    def eta_seconds(self) -> float:
        """Estimated seconds remaining."""
        remaining = self.distance_remaining
        if self.speed_mps <= 0:
            return 0.0
        return remaining / self.speed_mps

    @property
    def eta_arrival(self) -> str:
        """ISO-8601 estimated arrival time."""
        secs = self.eta_seconds
        if secs <= 0:
            return ""
        arrival = datetime.now(timezone.utc) + timedelta(seconds=secs)
        return arrival.isoformat(timespec="seconds")

    @property
    def distance_remaining(self) -> float:
        """Meters still to travel."""
        return max(self.total_distance - self.traveled, 0.0)


# ── Simulation Engine ───────────────────────────────────────────────────

class SimulationEngine:
    """Central controller that orchestrates all movement modes.

    Manages state transitions, task lifecycle, pause/resume, and provides
    a unified status object for the UI.

    Parameters
    ----------
    location_service
        A ``LocationService`` instance (DVT or legacy) for the target device.
    event_callback
        Optional async callable ``(event_type: str, data: dict) -> None``
        used to push realtime events over WebSocket.
    """

    def __init__(self, location_service, event_callback=None, *, udid: str | None = None,
                 checkpoint_store: RouteCheckpointStore | None = None) -> None:
        self.location_service = location_service
        # The device identity is part of the durable checkpoint key.  Keep it
        # optional for older embedders/tests; production AppState passes the
        # real UDID when constructing an engine.
        self.udid = str(udid or getattr(location_service, "udid", "") or "")
        self._checkpoint_store = checkpoint_store or get_route_checkpoint_store()
        self.state: SimulationState = SimulationState.IDLE
        self.current_position: Coordinate | None = None
        self.event_callback = event_callback

        # Task management
        self._active_task: asyncio.Task | None = None
        self._paused_from: SimulationState | None = None
        self._pause_event = asyncio.Event()
        self._pause_event.set()  # set = running, clear = paused
        self._stop_event = asyncio.Event()

        # Sub-handlers
        self.route_service = RouteService()
        self.eta_tracker = EtaTracker()
        self._teleport_handler = TeleportHandler(self)
        self._navigator = Navigator(self)
        self._looper = RouteLooper(self)
        self._joystick = JoystickHandler(self)
        self._multi_stop = MultiStopNavigator(self)
        self._random_walk = RandomWalkHandler(self)
        self._restore_handler = RestoreHandler(self)
        self._goldditto_handler = GoldDittoHandler(self)

        # Status tracking
        self.distance_traveled: float = 0.0
        self.distance_remaining: float = 0.0
        self.lap_count: int = 0
        self.segment_index: int = 0
        self.total_segments: int = 0
        self._current_speed_mps: float = 0.0
        # Hot-swap speed support (see apply_speed + _move_along_route).
        self._active_route_coords: list[Coordinate] = []
        self._active_speed_profile: "SpeedProfile | None" = None
        self._pending_speed_profile: "SpeedProfile | None" = None
        # User-facing waypoints used for waypoint_progress emission.
        # Set by route_loop / multi_stop / navigator before each call to
        # _move_along_route, so highlight events refer to the named
        # waypoints rather than OSRM-densified polyline points.
        self._user_waypoints: list[Coordinate] = []
        self._user_waypoint_next: int = 0
        # Most recent route polyline (list of {lat, lng}) captured from
        # `route_path` emissions. Polled by the phone-control HTTP
        # endpoint so the phone map can draw the same path the desktop
        # WebSocket subscribers see.
        self._last_route_path: list[dict] | None = None
        # Set by apply_speed so route_loop / multi_stop know to reuse the
        # applied profile on the next lap instead of re-resolving from the
        # original request (which would revert speed every lap).
        self._speed_was_applied: bool = False
        # Extra meters to add to every emitted distance_remaining / ETA while
        # _move_along_route is running. Multi-stop sets this to the sum of
        # future legs' distances so the UI shows total-trip ETA, not just
        # current-leg ETA. Reset to 0 outside multi-stop.
        self._route_offset_remaining: float = 0.0
        # Remember the last action kind + kwargs so a newly-plugged second
        # device can auto-join and replay the same simulation on itself.
        # Set by navigate / start_loop / multi_stop / random_walk below.
        self._last_sim_kind: str | None = None
        self._last_sim_args: dict | None = None
        # Snapshot consumed by sim handlers (start_loop / multi_stop /
        # random_walk) when this engine is taking over a sim from a
        # disconnected peer. When set, the handler skips its
        # "from beginning" preamble and continues from segment_index /
        # lap_count / random_walk_count captured by the dying engine.
        self._resume_snapshot: dict | None = None
        # Random-walk progress counter exposed on the engine so a
        # disconnect-promotion can capture it and restore on the new
        # leader. The handler increments this after each completed leg.
        self._random_walk_count: int = 0
        # Location-write telemetry.  ``LocationService.set`` returning is the
        # backend ACK boundary; the group coordinator uses these values to
        # report per-device write latency and inter-device ACK skew without
        # changing the public SimulationStatus schema.
        self._position_sequence: int = 0
        self._last_position_request_monotonic: float | None = None
        self._last_position_ack_monotonic: float | None = None
        self._last_position_ack_latency_ms: float | None = None
        self.position_ack_callback = None
        # Holds the live-insert-waypoint splice/resume task so the
        # event loop's weak-reference task tracking doesn't garbage
        # collect it mid-execution. Cleared by the task itself when it
        # finishes (success or exception).
        self._splice_resume_task: asyncio.Task | None = None
        # Durable route-session metadata.  A new session id makes a delayed
        # write from an old task unable to overwrite a newly-started route.
        self._route_session_id: str | None = None
        self._route_checkpoint_id: str | None = None
        self._route_checkpoint_created_at: str | None = None
        self._checkpoint_revision: int = 0
        self._checkpoint_members: list[str] = []
        self._checkpoint_last_write_monotonic: float | None = None
        # Position ACKs can arrive faster than the disk should be touched.
        # State boundaries use force=True; regular movement writes coalesce
        # to the latest snapshot at most once per interval.
        self._checkpoint_min_write_interval = 2.0

    # ── Public API ───────────────────────────────────────────

    def _begin_route_session(self) -> None:
        """Start a new durable route-session candidate.

        This is called after a public route method has captured its exact
        arguments but before the async route fetch begins.  Persisting the
        ``starting`` candidate means a process crash during routing still
        leaves the user a safe preview; it never starts anything by itself.
        """
        self._assert_automation_available()
        self._route_session_id = uuid.uuid4().hex
        self._route_checkpoint_id = uuid.uuid4().hex
        self._route_checkpoint_created_at = datetime.now(timezone.utc).isoformat(
            timespec="milliseconds"
        )
        self._checkpoint_revision = 0
        self._persist_checkpoint(state="starting", allow_pending=True, force=True)

    def set_checkpoint_members(self, members: list[str] | None) -> None:
        """Set the group member identities included in future checkpoints.

        Group coordination may call this opportunistically; a single-device
        engine remains represented by its own UDID when no list is supplied.
        """
        self._checkpoint_members = [
            str(member).strip() for member in (members or []) if str(member).strip()
        ]
        if self._route_session_id:
            self._persist_checkpoint(state=self.state.value, force=True)

    def _inferred_checkpoint_members(self) -> list[str] | None:
        """Best-effort group membership for a durable route candidate."""
        configured = [
            str(member).strip() for member in getattr(self, "_checkpoint_members", [])
            if str(member).strip()
        ]
        if configured:
            return configured
        # Keep this late import out of module initialisation.  It is only
        # consulted after an explicit route has started, when AppState is
        # already constructed in production.
        try:
            # Never import ``main`` from a library/test context just to infer
            # optional group metadata: importing it constructs the complete
            # application state and reads the user's stores.  Production has
            # already loaded the module before an engine can move.
            main_module = sys.modules.get("main")
            if main_module is None:
                return None
            app_state = getattr(main_module, "app_state", None)
            if app_state is None:
                return None
            engines = getattr(app_state, "simulation_engines", {})
            members = []
            for member_udid, member_engine in engines.items():
                member_state = getattr(member_engine, "state", None)
                member_state = getattr(member_state, "value", member_state)
                if member_state == SimulationState.DISCONNECTED.value:
                    continue
                members.append(str(member_udid))
            if len(members) >= 2:
                return members
        except Exception:
            logger.debug("Could not infer route checkpoint group members", exc_info=True)
        return None

    def _build_snapshot(
        self,
        *,
        allow_pending: bool = False,
        allow_disconnected: bool = False,
    ) -> dict | None:
        """Build a stable in-memory route snapshot for persistence/recovery."""
        resumable_states = (
            SimulationState.NAVIGATING,
            SimulationState.LOOPING,
            SimulationState.MULTI_STOP,
            SimulationState.RANDOM_WALK,
        )
        paused_route = (
            self.state == SimulationState.PAUSED
            and self._paused_from in resumable_states
        )
        if (
            self.state not in resumable_states
            and not paused_route
            and not allow_pending
            and not (allow_disconnected and self.state == SimulationState.DISCONNECTED)
        ):
            return None
        if not self._last_sim_kind or not self._last_sim_args:
            return None
        cur = self.current_position
        if self._last_sim_kind in ("multi_stop", "start_loop"):
            seg_for_resume = max(0, int(self._user_waypoint_next) - 1)
        else:
            seg_for_resume = int(self.segment_index)
        try:
            args = copy.deepcopy(self._last_sim_args)
        except Exception:
            args = dict(self._last_sim_args)
        snapshot = {
            "kind": self._last_sim_kind,
            "args": args,
            "current_pos": (cur.lat, cur.lng) if cur else None,
            "segment_index": seg_for_resume,
            "total_segments": int(self.total_segments),
            "lap_count": int(self.lap_count),
            "user_waypoint_next": int(self._user_waypoint_next),
            "distance_traveled": float(self.distance_traveled),
            "distance_remaining": float(self.distance_remaining),
            "speed_was_applied": bool(self._speed_was_applied),
            "position_sequence": int(self._position_sequence),
            "state": self.state.value,
            "paused": bool(paused_route),
            "paused_from": self._paused_from.value if self._paused_from else None,
        }
        if self._active_speed_profile:
            snapshot["active_speed_profile"] = dict(self._active_speed_profile)
        if self._route_session_id:
            snapshot["session_id"] = self._route_session_id
            snapshot["checkpoint_id"] = self._route_checkpoint_id
            snapshot["checkpoint_created_at"] = self._route_checkpoint_created_at
            snapshot["checkpoint_revision"] = int(self._checkpoint_revision)
        members = self._inferred_checkpoint_members()
        if members:
            snapshot["members"] = list(members)
        return snapshot

    def _persist_checkpoint(
        self,
        *,
        state: str | None = None,
        allow_pending: bool = False,
        reason: str | None = None,
        force: bool = False,
    ) -> dict | None:
        """Persist the current route candidate, swallowing I/O failures.

        A checkpoint is observability/recovery support and must never make a
        successful location write fail.  Writes are intentionally synchronous
        but the payload is tiny and only occurs at route state/position
        boundaries (normally no more than once per movement tick).
        """
        if not self.udid or not self._route_session_id:
            return None
        now_monotonic = time.monotonic()
        if (
            not force
            and self._checkpoint_last_write_monotonic is not None
            and now_monotonic - self._checkpoint_last_write_monotonic
            < self._checkpoint_min_write_interval
        ):
            return None
        snapshot = self._build_snapshot(
            allow_pending=allow_pending,
            allow_disconnected=self.state == SimulationState.DISCONNECTED,
        )
        if snapshot is None:
            return None
        self._checkpoint_revision += 1
        snapshot["checkpoint_revision"] = int(self._checkpoint_revision)
        checkpoint = make_checkpoint(
            self.udid,
            snapshot,
            state=state or self.state.value,
            paused_from=self._paused_from.value if self._paused_from else None,
            members=self._inferred_checkpoint_members(),
            reason=reason,
        )
        if checkpoint is None:
            return None
        try:
            if self._checkpoint_store.save(checkpoint):
                self._checkpoint_last_write_monotonic = now_monotonic
                return checkpoint
        except Exception:
            logger.warning("Failed to persist route checkpoint for %s", self.udid, exc_info=True)
        return None

    def _clear_checkpoint(self) -> None:
        if self.udid and self._route_session_id:
            try:
                self._checkpoint_store.delete(
                    self.udid, session_id=self._route_session_id
                )
            except Exception:
                logger.warning("Failed to clear route checkpoint for %s", self.udid, exc_info=True)
        self._route_session_id = None
        self._route_checkpoint_id = None
        self._route_checkpoint_created_at = None
        self._checkpoint_revision = 0
        self._checkpoint_last_write_monotonic = None

    def get_route_checkpoint(self) -> dict | None:
        """Return this engine's persisted candidate without any side effect."""
        if not self.udid:
            return None
        try:
            return self._checkpoint_store.get(self.udid)
        except Exception:
            logger.warning("Failed to read route checkpoint for %s", self.udid, exc_info=True)
            return None

    def _assert_automation_available(self) -> None:
        from core.device_automation import automation_registry
        if self.udid:
            automation_registry.assert_available(self.udid)

    def _automation_mutation_context(self):
        from contextlib import nullcontext
        from core.device_automation import automation_registry
        return automation_registry.mutation_context(self.udid) if self.udid else nullcontext()

    async def teleport(self, lat: float, lng: float) -> Coordinate:
        """Instantly move to a coordinate."""
        self._assert_automation_available()
        # A manual teleport supersedes a stopped/failed route candidate.  The
        # explicit checkpoint resume path calls this method first as well,
        # so clearing here also prevents the old session from leaking into
        # the newly-created route session.
        if self.state == SimulationState.IDLE and self._route_session_id:
            self._clear_checkpoint()
        with self._automation_mutation_context():
            return await self._teleport_handler.teleport(lat, lng)

    async def _run_handler(self, coro, label: str) -> None:
        """Run a simulation handler coroutine with uniform cleanup.
        Any exception or cancellation forces the engine back to IDLE and
        notifies the frontend, preventing UI desync after a crash / drop."""
        try:
            self._assert_automation_available()
        except Exception:
            coro.close()
            raise
        self._active_task = asyncio.create_task(coro)
        handler_failed = False
        handler_cancelled = False
        try:
            await self._active_task
        except asyncio.CancelledError:
            logger.info("%s cancelled", label)
            handler_failed = True
            handler_cancelled = True
        except Exception:
            logger.exception("%s failed unexpectedly", label)
            handler_failed = True
        finally:
            self._active_task = None
            failed_state = self.state.value
            if handler_failed:
                # Persist before the UI-facing cleanup changes a dynamic
                # state to IDLE. Otherwise a route-fetch/push failure would
                # erase the very candidate needed for an explicit resume.
                self._persist_checkpoint(
                    state=failed_state,
                    allow_pending=True,
                    reason="handler_cancelled" if self.state == SimulationState.DISCONNECTED
                    else "handler_failed",
                    force=True,
                )
            # Force state back to IDLE if a handler crashed / was cancelled
            # mid-flight so the UI doesn't stay stuck showing "navigating".
            # Even a handler that failed before entering a dynamic state must
            # emit its failure marker: the group coordinator uses it to
            # release a startup membership freeze once all members are idle.
            # Internal route preparation cancels an old handler too. Only a
            # real exception can force-release a new startup membership;
            # explicit user stop is marked by the API after engine.stop().
            if handler_failed and not handler_cancelled and self.state != SimulationState.DISCONNECTED:
                if self.state != SimulationState.IDLE:
                    self.state = SimulationState.IDLE
                try:
                    await self._emit(
                        "state_change",
                        {"state": self.state.value, "route_failed": True},
                    )
                except Exception:
                    logger.exception("Failed to emit failed idle state_change after %s", label)
            elif self.state not in (SimulationState.IDLE, SimulationState.DISCONNECTED):
                self.state = SimulationState.IDLE
                try:
                    await self._emit("state_change", {"state": self.state.value})
                except Exception:
                    logger.exception("Failed to emit idle state_change after %s", label)
            if not handler_failed and self.state == SimulationState.IDLE:
                # Natural completion is not resumable; remove the candidate.
                self._clear_checkpoint()

    async def navigate(
        self, dest: Coordinate, mode: MovementMode,
        speed_kmh: float | None = None,
        speed_min_kmh: float | None = None,
        speed_max_kmh: float | None = None,
        straight_line: bool = False,
        route_engine: str | None = None,
    ) -> None:
        """Navigate from current position to *dest*."""
        self._assert_automation_available()
        await self._ensure_stopped()
        self._stop_event.clear()
        self._pause_event.set()
        self._last_sim_kind = "navigate"
        self._last_sim_args = dict(
            dest=dest, mode=mode, speed_kmh=speed_kmh,
            speed_min_kmh=speed_min_kmh, speed_max_kmh=speed_max_kmh,
            straight_line=straight_line, route_engine=route_engine,
        )
        self._begin_route_session()
        await self._run_handler(
            self._navigator.navigate_to(
                dest, mode, speed_kmh=speed_kmh,
                speed_min_kmh=speed_min_kmh, speed_max_kmh=speed_max_kmh,
                straight_line=straight_line,
                route_engine=route_engine,
            ),
            "Navigate",
        )

    async def start_loop(
        self,
        waypoints: list[Coordinate],
        mode: MovementMode,
        speed_kmh: float | None = None,
        speed_min_kmh: float | None = None,
        speed_max_kmh: float | None = None,
        pause_enabled: bool = True,
        pause_min: float = 5.0,
        pause_max: float = 20.0,
        straight_line: bool = False,
        route_engine: str | None = None,
        lap_count: int | None = None,
        jump_mode: bool = False,
        jump_pre_delay: float = 2.0,
        jump_post_delay: float = 4.0,
    ) -> None:
        """Start looping through a closed route."""
        await self._ensure_stopped()
        self._stop_event.clear()
        self._pause_event.set()
        self._last_sim_kind = "start_loop"
        self._last_sim_args = dict(
            waypoints=waypoints, mode=mode, speed_kmh=speed_kmh,
            speed_min_kmh=speed_min_kmh, speed_max_kmh=speed_max_kmh,
            pause_enabled=pause_enabled, pause_min=pause_min, pause_max=pause_max,
            straight_line=straight_line, route_engine=route_engine,
            lap_count=lap_count,
            jump_mode=jump_mode, jump_pre_delay=jump_pre_delay, jump_post_delay=jump_post_delay,
        )
        self._begin_route_session()
        await self._run_handler(
            self._looper.start_loop(
                waypoints, mode, speed_kmh=speed_kmh,
                speed_min_kmh=speed_min_kmh, speed_max_kmh=speed_max_kmh,
                pause_enabled=pause_enabled, pause_min=pause_min, pause_max=pause_max,
                straight_line=straight_line, route_engine=route_engine,
                lap_count=lap_count,
                jump_mode=jump_mode, jump_pre_delay=jump_pre_delay, jump_post_delay=jump_post_delay,
            ),
            "Loop",
        )

    async def joystick_start(self, mode: MovementMode) -> None:
        """Activate joystick mode."""
        self._assert_automation_available()
        await self._joystick.start(mode)

    def joystick_move(self, joystick_input: JoystickInput) -> None:
        """Update the joystick direction/intensity (non-blocking)."""
        self._assert_automation_available()
        self._joystick.update_input(joystick_input)

    async def joystick_stop(self) -> None:
        """Deactivate joystick mode."""
        await self._joystick.stop()
        if self.state == SimulationState.JOYSTICK:
            self.state = SimulationState.IDLE
            await self._emit("state_change", {"state": self.state.value})

    async def multi_stop(
        self,
        waypoints: list[Coordinate],
        mode: MovementMode,
        stop_duration: float = 0,
        loop: bool = False,
        speed_kmh: float | None = None,
        speed_min_kmh: float | None = None,
        speed_max_kmh: float | None = None,
        pause_enabled: bool = True,
        pause_min: float = 5.0,
        pause_max: float = 20.0,
        straight_line: bool = False,
        route_engine: str | None = None,
        jump_mode: bool = False,
        jump_pre_delay: float = 2.0,
        jump_post_delay: float = 4.0,
    ) -> None:
        """Navigate through waypoints with optional stops."""
        await self._ensure_stopped()
        self._stop_event.clear()
        self._pause_event.set()
        self._last_sim_kind = "multi_stop"
        self._last_sim_args = dict(
            waypoints=waypoints, mode=mode, stop_duration=stop_duration, loop=loop,
            speed_kmh=speed_kmh, speed_min_kmh=speed_min_kmh, speed_max_kmh=speed_max_kmh,
            pause_enabled=pause_enabled, pause_min=pause_min, pause_max=pause_max,
            straight_line=straight_line, route_engine=route_engine,
            jump_mode=jump_mode, jump_pre_delay=jump_pre_delay, jump_post_delay=jump_post_delay,
        )
        self._begin_route_session()
        await self._run_handler(
            self._multi_stop.start(
                waypoints, mode, stop_duration, loop, speed_kmh=speed_kmh,
                speed_min_kmh=speed_min_kmh, speed_max_kmh=speed_max_kmh,
                pause_enabled=pause_enabled, pause_min=pause_min, pause_max=pause_max,
                straight_line=straight_line, route_engine=route_engine,
                jump_mode=jump_mode, jump_pre_delay=jump_pre_delay, jump_post_delay=jump_post_delay,
            ),
            "Multi-stop",
        )

    async def random_walk(
        self,
        center: Coordinate,
        radius_m: float,
        mode: MovementMode,
        speed_kmh: float | None = None,
        speed_min_kmh: float | None = None,
        speed_max_kmh: float | None = None,
        pause_enabled: bool = True,
        pause_min: float = 5.0,
        pause_max: float = 20.0,
        seed: int | None = None,
        straight_line: bool = False,
        route_engine: str | None = None,
        center_mode: str = "fixed",
        forward_enabled: bool = False,
        forward_turn_deg: float = 35.0,
    ) -> None:
        """Begin a random walk within a radius."""
        await self._ensure_stopped()
        self._stop_event.clear()
        self._pause_event.set()
        # Auto-generate a seed so a newly-joined second device can get the
        # same random destination sequence. (The caller may override.)
        import random as _random
        effective_seed = seed if seed is not None else _random.randint(1, 2**31 - 1)
        self._last_sim_kind = "random_walk"
        self._last_sim_args = dict(
            center=center, radius_m=radius_m, mode=mode,
            speed_kmh=speed_kmh, speed_min_kmh=speed_min_kmh, speed_max_kmh=speed_max_kmh,
            pause_enabled=pause_enabled, pause_min=pause_min, pause_max=pause_max,
            seed=effective_seed, straight_line=straight_line, route_engine=route_engine,
            center_mode=center_mode, forward_enabled=forward_enabled,
            forward_turn_deg=forward_turn_deg,
        )
        self._begin_route_session()
        seed = effective_seed
        await self._run_handler(
            self._random_walk.start(
                center, radius_m, mode,
                speed_kmh=speed_kmh,
                speed_min_kmh=speed_min_kmh, speed_max_kmh=speed_max_kmh,
                pause_enabled=pause_enabled, pause_min=pause_min, pause_max=pause_max,
                seed=seed,
                straight_line=straight_line, route_engine=route_engine,
                center_mode=center_mode, forward_enabled=forward_enabled,
                forward_turn_deg=forward_turn_deg,
            ),
            "Random walk",
        )

    async def pause(self) -> None:
        """Pause the active movement.

        Clears the pause event so the movement loop blocks until resumed.
        """
        if self.state == SimulationState.PAUSED:
            return
        if self.state == SimulationState.IDLE:
            return

        self._paused_from = self.state
        self.state = SimulationState.PAUSED
        self._pause_event.clear()

        await self._emit("state_change", {
            "state": self.state.value,
            "paused_from": self._paused_from.value if self._paused_from else None,
        })
        self._persist_checkpoint(state=self.state.value, force=True)
        logger.info("Simulation paused (was %s)", self._paused_from)

    async def resume(self) -> None:
        """Resume a paused movement."""
        self._assert_automation_available()
        if self.state != SimulationState.PAUSED:
            return

        prev = self._paused_from or SimulationState.IDLE
        self.state = prev
        self._paused_from = None
        self._pause_event.set()

        await self._emit("state_change", {"state": self.state.value})
        self._persist_checkpoint(state=self.state.value, force=True)
        logger.info("Simulation resumed to %s", self.state.value)

    async def restore(self) -> None:
        """Stop everything and clear the simulated location."""
        self._assert_automation_available()
        with self._automation_mutation_context():
            await self._restore_handler.restore()
            self._clear_checkpoint()

    async def goldditto_cycle(self, lat: float, lng: float, hold_ms: int = 500) -> None:
        """Pikmin-Bloom 拉金盆: teleport to A, hold briefly, then restore."""
        self._assert_automation_available()
        with self._automation_mutation_context():
            await self._goldditto_handler.cycle(lat, lng, hold_ms)

    async def live_insert_waypoint(
        self, after_index: int, lat: float, lng: float,
    ) -> dict:
        """Splice a new waypoint into the current route at index after_index+1.

        Three behaviours depending on engine state:

        1. Currently running multi_stop / start_loop AND the splice is
           in a future leg → snapshot the engine, mutate the captured
           waypoints, restart the sim from the iPhone's current
           position. iPhone briefly pauses (~200-500ms) then walks
           through the new waypoint as part of the route.
        2. Currently running AND the splice is in a past or current leg
           → splice into the route list for display and future runs,
           but do NOT make the iPhone backtrack. User is presumed to be
           planning the route ahead, not redirecting in real time. The
           rest of the route continues from the iPhone's current pos.
        3. Not currently running → splice into _last_sim_args so the
           next manual Start picks up the new list. Equivalent to
           editing the waypoint list before running.

        Returns ``{ok, mode, splice_in_past, reason?}``. ``mode`` is
        one of ``"live"``, ``"deferred"``, or absent when ``ok=False``.
        """
        kind = self._last_sim_kind
        if kind not in ("multi_stop", "start_loop"):
            return {"ok": False, "reason": "not_route_mode"}
        args = dict(self._last_sim_args or {})
        wps = list(args.get("waypoints") or [])
        if not wps:
            return {"ok": False, "reason": "no_waypoints"}

        target = max(0, min(int(after_index) + 1, len(wps)))
        new_wp = Coordinate(lat=float(lat), lng=float(lng))
        wps.insert(target, new_wp)
        args["waypoints"] = wps

        is_running = self.state in (
            SimulationState.MULTI_STOP,
            SimulationState.LOOPING,
        )

        # Defer: just persist for the next Start.
        if not is_running:
            self._last_sim_args = args
            try:
                self._user_waypoints = list(wps)
            except Exception:
                pass
            self._persist_checkpoint(state=self.state.value, force=True)
            return {"ok": True, "mode": "deferred", "splice_in_past": False}

        # IMPORTANT: do NOT read self.segment_index here. multi_stop /
        # start_loop set engine.segment_index = i ONCE per leg, then
        # _move_along_route overwrites it with the densified coord
        # index inside the per-step interpolation loop. So 99% of the
        # time it's NOT the leg index — it's a coord index that gets
        # clamped to len(wps) - 2 on resume and sends the iPhone to
        # the last leg (endpoint) or some random middle leg.
        # _user_waypoint_next IS stable: it's incremented once per
        # named user wp passed, so leg_index = _user_waypoint_next - 1.
        cur_uwn = int(self._user_waypoint_next)
        cur_seg = max(0, cur_uwn - 1)
        # "Past" splice = the inserted wp lands in or before the leg
        # we're currently walking (target ≤ cur_seg + 1). The iPhone
        # has either already finished those legs or is mid-flight on
        # the leg that would now contain the new wp; backtracking to
        # visit the new wp would surprise the user, so we just record
        # it for the route list and skip past it on resume.
        splice_in_past = target <= cur_seg + 1

        snap = self.capture_resumable_snapshot()
        if snap is None:
            # Engine state raced to IDLE between the check and snapshot
            # capture. Fall back to deferred.
            self._last_sim_args = args
            self._persist_checkpoint(state=self.state.value, force=True)
            return {"ok": True, "mode": "deferred", "splice_in_past": splice_in_past}

        snap["args"] = args
        # Both multi_stop AND start_loop walk leg-by-leg through the
        # waypoint list (route_loop densifies the route via OSRM only
        # for display; movement still iterates user wps), so the same
        # segment_index math works for both.
        #
        # Resume leg = the leg whose wp_b is the SAME wp_b the iPhone
        # was already heading toward (so the in-flight current_pos →
        # wp_b movement keeps its destination). After splicing at
        # `target`, all old indices ≥ target shifted by +1. Where wp_b
        # (originally at cur_seg + 1) now lives:
        #   • target > cur_seg + 1 (future splice)  → wp_b stays at
        #     cur_seg + 1, leg_start = cur_seg.
        #   • target ≤ cur_seg + 1 (past or current) → wp_b shifted to
        #     cur_seg + 2, leg_start = cur_seg + 1. The inserted wp
        #     (now at cur_seg + 1) is recorded for the route list /
        #     polyline but the iPhone walks current_pos → wp_b
        #     directly, no backtrack.
        # Earlier code used cur_seg + 2 for the past case which jumped
        # the leg loop two ahead and made the iPhone walk straight to
        # a much later waypoint or the endpoint.
        snap["segment_index"] = cur_seg + 1 if splice_in_past else cur_seg
        snap["user_waypoint_next"] = cur_uwn + (1 if target <= cur_uwn else 0)

        # Fire-and-forget the stop + resume so the API call returns
        # quickly. The new sim starts as soon as the in-flight task
        # cancellation completes. Hold a reference on the engine so
        # asyncio's weak-ref task tracking can't garbage-collect the
        # coroutine mid-execution — without this the new sim was
        # being collected and the iPhone never moved past the splice
        # point even though the route polyline had updated.
        async def _splice_and_resume():
            try:
                await self.stop()
                await self.resume_from_snapshot(snap)
            except Exception:
                logger.exception("live_insert_waypoint splice/resume failed")
            finally:
                # Only clear the slot if we're still the registered
                # task. A reentrant live_insert (user clicks insert
                # twice in quick succession) would have replaced the
                # slot with a newer task; clearing it here would drop
                # the only reference and let asyncio GC the new task
                # mid-execution — same bug as the original missing
                # reference.
                if self._splice_resume_task is asyncio.current_task():
                    self._splice_resume_task = None

        self._splice_resume_task = asyncio.create_task(_splice_and_resume())
        return {"ok": True, "mode": "live", "splice_in_past": splice_in_past}

    async def stop(self) -> None:
        """Stop the current movement gracefully.

        Sets the stop event so the movement loop exits, then waits for
        the active task to finish.
        """
        self._stop_event.set()
        self._pause_event.set()  # unblock if paused

        # Stop joystick if active
        if self._joystick.is_active:
            await self._joystick.stop()

        # Cancel and await the active task
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()
            try:
                await self._active_task
            except asyncio.CancelledError:
                pass
            self._active_task = None

        if self.state not in (SimulationState.IDLE, SimulationState.DISCONNECTED):
            self.state = SimulationState.IDLE
            await self._emit("state_change", {"state": self.state.value})

        self._paused_from = None
        self._last_route_path = None
        # An explicit Stop is a user decision to discard the resumable route
        # candidate. Device-loss code does not call this method; it marks
        # DISCONNECTED and preserves the candidate for group recovery.
        self._clear_checkpoint()
        logger.info("Simulation stopped")

    def capture_resumable_snapshot(self, *, allow_disconnected: bool = False) -> dict | None:
        """Snapshot enough state for another engine to continue this
        sim from the current position. Used by the watchdog when the
        primary device disconnects and a follower needs to be promoted
        to leader without restarting the simulation from scratch.

        Returns None when there's nothing meaningful to resume (idle,
        joystick, etc).  Paused route sessions remain resumable candidates.
        ``allow_disconnected`` is used only by the
        strict multi-device coordinator after a transport watchdog has marked
        this engine disconnected but before its last route state is removed.
        The normal callers keep the dynamic-state guard.
        """
        return self._build_snapshot(allow_disconnected=allow_disconnected)

    async def resume_from_snapshot(self, snap: dict) -> None:
        """Pick up a sim where another engine left off. Teleports to
        the captured position so the iPhone doesn't visibly jump on
        the new device, then re-enters the original sim handler with
        ``_resume_snapshot`` set so it skips the "from beginning"
        preamble.
        """
        if not isinstance(snap, dict):
            logger.warning("resume_from_snapshot: invalid snapshot type")
            return

        pos = snap.get("current_pos")
        if pos:
            try:
                if isinstance(pos, dict):
                    pos_lat, pos_lng = pos.get("lat"), pos.get("lng")
                else:
                    pos_lat, pos_lng = pos[0], pos[1]
                await self.teleport(float(pos_lat), float(pos_lng))
            except Exception:
                logger.exception("resume_from_snapshot: initial teleport failed")
                return

        # Inherit applied-speed flag so the resumed handler honors any
        # mid-flight speed change instead of reverting to the original
        # spec'd profile from the request.
        self._speed_was_applied = bool(snap.get("speed_was_applied", False))
        if "active_speed_profile" in snap:
            self._active_speed_profile = dict(snap["active_speed_profile"])

        self._resume_snapshot = snap

        kind = snap.get("kind")
        args = self._normalise_resume_args(kind, snap.get("args") or {})
        if not kind:
            return
        method = getattr(self, kind, None)
        if method is None:
            logger.warning("resume_from_snapshot: no method '%s' on engine", kind)
            return
        try:
            await method(**args)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("resume_from_snapshot: %s raised", kind)

    async def resume_from_checkpoint(self, checkpoint: dict) -> None:
        """Resume a persisted candidate after explicit API confirmation.

        This method intentionally has no startup caller.  The caller must
        retrieve the candidate and confirm it first; malformed candidates are
        rejected without touching the device.
        """
        if not isinstance(checkpoint, dict):
            raise ValueError("Invalid route checkpoint")
        snap = checkpoint.get("snapshot")
        if not isinstance(snap, dict):
            raise ValueError("Route checkpoint has no resumable snapshot")
        if str(snap.get("kind") or "") not in {
            "navigate", "start_loop", "multi_stop", "random_walk",
        }:
            raise ValueError("Route checkpoint mode is not resumable")
        await self.resume_from_snapshot(snap)

    @staticmethod
    def _normalise_resume_args(kind: str | None, args: dict) -> dict:
        """Convert JSON-loaded route arguments to the handler model types."""
        if not isinstance(args, dict):
            return {}
        result = dict(args)

        def coord(value):
            if isinstance(value, Coordinate):
                return value
            if isinstance(value, dict) and "lat" in value and "lng" in value:
                return Coordinate(lat=float(value["lat"]), lng=float(value["lng"]))
            if isinstance(value, (list, tuple)) and len(value) >= 2:
                return Coordinate(lat=float(value[0]), lng=float(value[1]))
            return value

        if kind == "navigate":
            if "dest" in result:
                result["dest"] = coord(result["dest"])
        elif kind in ("start_loop", "multi_stop"):
            if isinstance(result.get("waypoints"), list):
                result["waypoints"] = [coord(item) for item in result["waypoints"]]
        elif kind == "random_walk":
            if "center" in result:
                result["center"] = coord(result["center"])

        if "mode" in result and not isinstance(result["mode"], MovementMode):
            try:
                result["mode"] = MovementMode(str(result["mode"]))
            except ValueError:
                # Let the handler produce its normal validation/error path.
                pass
        return result

    def get_status(self) -> SimulationStatus:
        """Build a snapshot of the current simulation status."""
        return SimulationStatus(
            state=self.state,
            current_position=self.current_position,
            progress=self.eta_tracker.progress,
            speed_mps=self._current_speed_mps,
            eta_seconds=self.eta_tracker.eta_seconds,
            eta_arrival=self.eta_tracker.eta_arrival,
            distance_remaining=self.eta_tracker.distance_remaining,
            distance_traveled=self.distance_traveled,
            lap_count=self.lap_count,
            segment_index=self.segment_index,
            total_segments=self.total_segments,
            is_paused=self.state == SimulationState.PAUSED,
        )

    # ── Internal helpers ─────────────────────────────────────

    async def _emit(self, event_type: str, data: dict) -> None:
        """Send an event to the WebSocket callback, if one is registered."""
        # Cache the most recent route polyline so HTTP-only consumers
        # (the phone control page polls /api/phone/status without a WS
        # subscription) can render the same line the desktop UI shows.
        # Cleared by stop / restore so the cached polyline doesn't outlive
        # the simulation it belongs to.
        if event_type == "route_path":
            coords = data.get("coords") if isinstance(data, dict) else None
            if isinstance(coords, list):
                self._last_route_path = [
                    {"lat": float(c["lat"]), "lng": float(c["lng"])}
                    for c in coords
                    if isinstance(c, dict) and "lat" in c and "lng" in c
                ]
        if self.event_callback is not None:
            try:
                await self.event_callback(event_type, data)
            except Exception:
                logger.exception("Event callback error for '%s'", event_type)

    async def _set_position(self, lat: float, lng: float) -> None:
        """Push a coordinate to the device and update internal state."""
        self._assert_automation_available()
        requested_at = time.monotonic()
        self._last_position_request_monotonic = requested_at
        with self._automation_mutation_context():
            await self.location_service.set(lat, lng)
        acknowledged_at = time.monotonic()
        self._position_sequence += 1
        self._last_position_ack_monotonic = acknowledged_at
        self._last_position_ack_latency_ms = max(
            0.0, (acknowledged_at - requested_at) * 1000.0
        )
        callback = self.position_ack_callback
        if callback is not None:
            try:
                result = callback(
                    self._position_sequence,
                    float(lat),
                    float(lng),
                    requested_at,
                    acknowledged_at,
                )
                if inspect.isawaitable(result):
                    await result
            except Exception:
                # Telemetry must never turn a successful location write into
                # a simulation failure.  The coordinator is observational.
                logger.debug("Position ACK telemetry callback failed", exc_info=True)
        self.current_position = Coordinate(lat=lat, lng=lng)
        self._persist_checkpoint(state=self.state.value)

    def apply_speed(
        self,
        speed_profile: "SpeedProfile",
    ) -> bool:
        """Hot-swap the active speed profile. Works in two modes:

        * Route-based handlers (navigate / loop / multi-stop / random-walk):
          queue the profile; the running ``_move_along_route`` loop notices
          and re-interpolates the remaining coords from the current position.
        * Joystick mode: swap the joystick handler's own speed_profile so
          the next tick computes distance with the new value.

        Returns True if the change was queued/applied, False if nothing is
        running to apply it to.
        """
        if self.state in (SimulationState.IDLE, SimulationState.DISCONNECTED):
            return False
        # Joystick uses its own independent speed profile attribute.
        if self.state == SimulationState.JOYSTICK and self._joystick.is_active:
            self._joystick.speed_profile = dict(speed_profile)
            self._speed_was_applied = True
            return True
        if not self._active_route_coords:
            # During an inter-leg pause or route fetch there is no live
            # movement loop to hot-swap. Preserve the requested profile so
            # the next leg starts at the new speed instead of restoring the
            # profile captured when the route began (upstream issue #40).
            if self.state in (
                SimulationState.NAVIGATING,
                SimulationState.LOOPING,
                SimulationState.MULTI_STOP,
                SimulationState.RANDOM_WALK,
            ):
                self._active_speed_profile = dict(speed_profile)
                self._speed_was_applied = True
                self._persist_checkpoint(state=self.state.value, force=True)
                return True
            return False
        self._pending_speed_profile = dict(speed_profile)
        self._speed_was_applied = True
        self._persist_checkpoint(state=self.state.value, force=True)
        return True

    async def _move_along_route(
        self,
        coords: list[Coordinate],
        speed_profile: "SpeedProfile",
    ) -> None:
        """Core movement loop shared by navigate, loop, multi-stop, and
        random walk modes.

        1. Interpolates the route into evenly-timed points.
        2. Iterates through each point, updating the device position.
        3. Respects pause/stop events between each step.
        4. Tracks distance, ETA, and emits position updates.

        Parameters
        ----------
        coords
            Ordered list of route coordinates.
        speed_profile
            Dict with keys ``speed_mps``, ``jitter``, ``update_interval``.
        """
        # Expose these as instance state so apply_speed can read/swap them
        # mid-flight without racing the handler's local variables.
        self._active_route_coords = list(coords)
        if not (self._speed_was_applied and self._active_speed_profile is not None):
            self._active_speed_profile = dict(speed_profile)
        self._pending_speed_profile = None
        self.total_segments = max(len(coords) - 1, 0)

        # Outer loop: each iteration plans a fresh interpolation of the
        # remaining route. Re-entered on apply_speed to absorb a new speed.
        planned_coords = self._active_route_coords

        # Waypoint-progress detection runs against the user's named
        # waypoints (set by the calling handler), not the OSRM-densified
        # polyline points. The next-target index lives on the engine so
        # multi-leg handlers (multi_stop, loop) can persist progress
        # across consecutive _move_along_route calls.
        #
        # OSRM snaps off-road taps to the nearest road, so the routed path
        # rarely passes within a strict radius of the user's literal click.
        # We therefore track the minimum distance seen toward the next
        # target and consider it "passed" when either we got *close enough*
        # OR we got reasonably close and have started moving away.
        # Waypoint-progress detection uses deterministic seg-index math
        # (not distance thresholds). We precompute which coord index along
        # planned_coords each remaining user waypoint corresponds to, then
        # advance _user_waypoint_next whenever the current interpolation
        # point's seg_idx reaches that index. Handles off-road waypoints
        # (OSRM snaps them to the nearest road, so "nearest coord" is a
        # sharp, reliable anchor) and high-speed travel (seg_idx is a
        # monotonically-increasing integer so no point can skip over a
        # waypoint's trigger).
        user_wps = list(self._user_waypoints)
        if user_wps:
            await self._emit("waypoint_progress", {
                "current_index": max(self._user_waypoint_next - 1, 0),
                "next_index": min(self._user_waypoint_next, len(user_wps) - 1),
                "total": len(user_wps),
            })

        while True:
            speed_mps = self._active_speed_profile["speed_mps"]
            jitter = self._active_speed_profile.get("jitter", 0.3)
            update_interval = self._active_speed_profile.get("update_interval", 1.0)

            self._current_speed_mps = speed_mps

            # Total distance of the planned coord list
            total_distance = 0.0
            for i in range(len(planned_coords) - 1):
                total_distance += RouteInterpolator.haversine(
                    planned_coords[i].lat, planned_coords[i].lng,
                    planned_coords[i + 1].lat, planned_coords[i + 1].lng,
                )

            self.eta_tracker.start(total_distance, speed_mps)
            self.distance_remaining = total_distance

            timed_points = RouteInterpolator.interpolate(
                planned_coords, speed_mps, update_interval,
            )

            if not timed_points:
                return

            # Precompute: for each remaining user waypoint, find the nearest
            # planned_coord index (monotonic forward scan). Stops as soon as
            # a waypoint can't be matched further along than the previous
            # one, meaning it belongs to a later leg (multi_stop) or isn't
            # on this planned_coords at all.
            wp_seg_idx: list[int] = []
            last_ci = -1
            for wi in range(self._user_waypoint_next, len(user_wps)):
                wp = user_wps[wi]
                start_ci = max(last_ci + 1, 0)
                best_ci = -1
                best_d = float("inf")
                for ci in range(start_ci, len(planned_coords)):
                    d = RouteInterpolator.haversine(
                        wp.lat, wp.lng,
                        planned_coords[ci].lat, planned_coords[ci].lng,
                    )
                    if d < best_d:
                        best_d = d
                        best_ci = ci
                if best_ci < 0:
                    break
                wp_seg_idx.append(best_ci)
                last_ci = best_ci
            wp_hit_ptr = 0

            accumulated_distance = 0.0
            prev_lat = timed_points[0]["lat"]
            prev_lng = timed_points[0]["lng"]

            reinterpolate_from_point: int | None = None

            for idx, point in enumerate(timed_points):
                # ── Check stop ──
                if self._stop_event.is_set():
                    logger.debug("Stop event detected at point %d/%d", idx, len(timed_points))
                    break

                # ── Check pause ──
                if not self._pause_event.is_set():
                    logger.debug("Paused at point %d/%d", idx, len(timed_points))
                    await self._pause_event.wait()
                    if self._stop_event.is_set():
                        break

                # ── Check hot-swap speed ──
                if self._pending_speed_profile is not None:
                    reinterpolate_from_point = idx
                    break

                lat = point["lat"]
                lng = point["lng"]
                bearing = point.get("bearing", 0.0)

                # Anchor wall-clock for this tick BEFORE the position push so
                # the inter-tick sleep below can subtract whatever push +
                # emit cost. Without this, every tick took
                # update_interval + push_latency, so the iPhone-side
                # CoreLocation speedometer measured ~75% of the requested
                # speed over WiFi tunnel (issue #22).
                tick_start = time.monotonic()

                # Calculate distance from previous point
                step_dist = RouteInterpolator.haversine(prev_lat, prev_lng, lat, lng)
                accumulated_distance += step_dist

                # Add GPS jitter for realism
                jittered_lat, jittered_lng = RouteInterpolator.add_jitter(lat, lng, jitter)

                pushed = False
                push_error: Exception | None = None
                for attempt in range(3):
                    try:
                        await self._set_position(jittered_lat, jittered_lng)
                        pushed = True
                        break
                    except (ConnectionError, OSError) as exc:
                        push_error = exc
                        logger.warning(
                            "position push failed (attempt %d/3): %s", attempt + 1, exc,
                        )
                        await asyncio.sleep(0.5 * (attempt + 1))
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        push_error = exc
                        logger.exception("Unexpected error pushing position")
                        break
                if not pushed:
                    logger.error("Giving up on this route after repeated push failures")
                    # Returning normally made _run_handler classify a dead
                    # location channel as natural route completion: the UI
                    # could stay stale until cleanup and the resumable
                    # checkpoint was deleted. Propagate the transport error so
                    # the uniform handler cleanup records handler_failed,
                    # exits the running state, and preserves the checkpoint.
                    if push_error is not None:
                        raise push_error
                    raise RuntimeError("Location position push failed without an error")

                # Update tracking
                self.distance_traveled += step_dist
                self.distance_remaining = max(total_distance - accumulated_distance, 0.0)
                self.eta_tracker.update(accumulated_distance)
                self.segment_index = min(idx, self.total_segments)

                leg_remaining = self.distance_remaining
                combined_remaining = leg_remaining + self._route_offset_remaining
                inv_speed = 1.0 / max(speed_mps, 0.001)
                leg_eta = leg_remaining * inv_speed
                combined_eta = combined_remaining * inv_speed
                await self._emit("position_update", {
                    "lat": jittered_lat,
                    "lng": jittered_lng,
                    "bearing": bearing,
                    "speed_mps": speed_mps,
                    "progress": self.eta_tracker.progress,
                    "distance_remaining": combined_remaining,
                    "distance_traveled": self.distance_traveled,
                    "eta_seconds": combined_eta,
                    # Per-leg countdown so the EtaBar can show both "next stop"
                    # and "whole lap/trip" simultaneously during multi_stop /
                    # route_loop. Equal to the combined values when no offset
                    # is active (navigate / random_walk).
                    "leg_distance_remaining": leg_remaining,
                    "leg_eta_seconds": leg_eta,
                })

                prev_lat, prev_lng = lat, lng

                # Waypoint hit detection (seg-index based, deterministic).
                # Advance past every waypoint whose precomputed coord index
                # is <= the interpolation point's current seg_idx. Uses a
                # while loop so two user waypoints placed very close
                # together (or a fast-moving simulation that crosses
                # multiple seg boundaries in one tick) still emit one
                # progress event per waypoint, in order.
                cur_seg = point.get("seg_idx", 0)
                while (
                    wp_hit_ptr < len(wp_seg_idx)
                    and cur_seg >= wp_seg_idx[wp_hit_ptr]
                    and self._user_waypoint_next < len(user_wps)
                ):
                    self._user_waypoint_next += 1
                    wp_hit_ptr += 1
                    await self._emit("waypoint_progress", {
                        "current_index": self._user_waypoint_next - 1,
                        "next_index": min(self._user_waypoint_next, len(user_wps) - 1),
                        "total": len(user_wps),
                    })

                # Wait for the next tick (unless this is the last point).
                # Subtract the time already spent pushing + emitting so the
                # tick rate matches update_interval, not
                # update_interval + push_latency.
                if idx < len(timed_points) - 1:
                    next_point = timed_points[idx + 1]
                    wait_time = next_point["timestamp_offset"] - point["timestamp_offset"]
                    elapsed = time.monotonic() - tick_start
                    sleep_for = max(wait_time - elapsed, 0.0)
                    if sleep_for > 0:
                        try:
                            await asyncio.wait_for(
                                self._stop_event.wait(),
                                timeout=sleep_for,
                            )
                            break
                        except asyncio.TimeoutError:
                            pass

            # Did we break out to re-interpolate with a new speed?
            if reinterpolate_from_point is not None and self._pending_speed_profile is not None:
                # New plan: current position + the remaining original waypoints
                # starting *after* the segment we were just traversing.
                cutoff_seg = timed_points[reinterpolate_from_point].get("seg_idx", 0)
                tail_waypoints = self._active_route_coords[cutoff_seg + 1:]
                cur_pos = self.current_position
                if cur_pos is not None and tail_waypoints:
                    planned_coords = [Coordinate(lat=cur_pos.lat, lng=cur_pos.lng)] + list(tail_waypoints)
                else:
                    # Nothing ahead — just let the loop exit naturally.
                    planned_coords = []

                self._active_speed_profile = self._pending_speed_profile
                self._pending_speed_profile = None
                # Critical: also sync _active_route_coords to the new plan so
                # a *subsequent* apply_speed slices against the right list.
                # Otherwise the next cutoff_seg (relative to the now-shorter
                # planned_coords) would index back into the original full leg
                # and the device would jump back toward the leg's start.
                self._active_route_coords = list(planned_coords)
                logger.info(
                    "Hot-swapped speed to %.2f m/s; replanning %d remaining waypoints (cur=%s, cutoff_seg=%d)",
                    self._active_speed_profile["speed_mps"],
                    len(planned_coords),
                    f"{cur_pos.lat:.6f},{cur_pos.lng:.6f}" if cur_pos else "None",
                    cutoff_seg,
                )
                if planned_coords:
                    continue  # outer while — build a fresh plan
            break  # outer while: done (stopped, completed, or push-failure)

        # Safety net: if we exited the route normally and there are still
        # waypoints in this leg's wp_seg_idx that the tick loop didn't
        # advance past (extreme edge case, e.g. a hot-swap cutoff that
        # left tail waypoints beyond the new planned_coords boundary),
        # consume them now so the UI doesn't leave them stuck in an
        # "approaching" highlight.
        if (
            user_wps
            and not self._stop_event.is_set()
            and self._user_waypoint_next < len(user_wps)
            and wp_hit_ptr < len(wp_seg_idx)
        ):
            while (
                wp_hit_ptr < len(wp_seg_idx)
                and self._user_waypoint_next < len(user_wps)
            ):
                self._user_waypoint_next += 1
                wp_hit_ptr += 1
                await self._emit("waypoint_progress", {
                    "current_index": self._user_waypoint_next - 1,
                    "next_index": min(self._user_waypoint_next, len(user_wps) - 1),
                    "total": len(user_wps),
                })

        # A speed change can land after the final movement tick. Promote it
        # here so the following leg retains the user's newly selected speed.
        if self._pending_speed_profile is not None:
            self._active_speed_profile = self._pending_speed_profile
            self._pending_speed_profile = None
        self._active_route_coords = []
        self._current_speed_mps = 0.0

    async def _ensure_stopped(self) -> None:
        """Make sure no movement is active before starting a new one."""
        if self.state not in (SimulationState.IDLE, SimulationState.DISCONNECTED):
            await self.stop()
        self._stop_event.clear()
        # Fresh session — let the next handler resolve speed from its own
        # request, not from a stale apply_speed from a previous session.
        # Resume entries (handoff between devices, live waypoint insert)
        # set _resume_snapshot BEFORE calling the handler — preserve any
        # mid-flight applied speed in that case so the iPhone keeps the
        # speed the user just set instead of falling back to the slowest
        # mode default.
        if self._resume_snapshot is None:
            self._speed_was_applied = False
            self._active_speed_profile = None
