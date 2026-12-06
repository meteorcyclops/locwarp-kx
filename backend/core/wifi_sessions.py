"""Owned Wi-Fi connection sessions.

The legacy Wi-Fi endpoints in :mod:`api.device` pre-date a renderer that can
have more than one reconnect owner.  This module is a small orchestration
layer for the newer session API.  It deliberately does not know about
pymobiledevice3 objects: all transport, discovery, route, and repair actions
are injected callbacks.  That keeps the state machine deterministic in tests
and gives the application a single place to decide which operation owns a
UDID.

Important invariants:

* at most one connect/recovery task owns a UDID;
* an operation can publish a result only while its operation id, generation,
  and network epoch are still current;
* an endpoint is called ``verified`` only after the connector returns a
  successful identity handshake; saved addresses are hints, never proof;
* cancellation and network changes invalidate the operation before its task
  is cancelled, so a callback that ignores cancellation cannot publish late;
* only an exception explicitly marked ``verified_target`` may trigger USB
  pairing repair.  A pairing-looking error from an unknown LAN candidate is
  not evidence that the requested phone's pair record is broken.

The default persistence file is separate from ``settings.json``.  The main
application rewrites that file for unrelated settings, so keeping operational
Wi-Fi preferences in a small atomic store avoids losing ``enabled=false`` at
shutdown.  A custom ``persistence_path`` is accepted for tests and embedding.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import logging
import math
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from services.json_safe import safe_load_json, safe_write_json

logger = logging.getLogger("wifi_sessions")

WIFI_SESSION_PHASES = frozenset(
    {
        "idle",
        "checking",
        "discovering",
        "connecting",
        "verifying",
        "ready",
        "waiting_device",
        "action_required",
        "failed",
        "cancelled",
        "disabled",
    }
)
PREFERRED_TRANSPORTS = frozenset({"auto", "wifi", "usb"})
DEFAULT_PORT = 49152
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF = (5.0, 15.0, 30.0)
# A reconnect operation is deliberately a different budget from the number
# of endpoint candidates tried by one operation (``max_attempts`` above).
# Keeping these values explicit makes the circuit-breaker product contract
# easy to tune without changing endpoint discovery semantics.
DEFAULT_RECOVERY_MAX_ATTEMPTS = 3
DEFAULT_RECOVERY_WINDOW_SECONDS = 90.0
DEFAULT_RECENT_EVENT_LIMIT = 16
# These codes describe an outage observed by the health/recovery owner.  A
# later, successful health response may retire them while leaving explicit
# user/action states (disabled, cancelled, pairing, Developer Mode, etc.)
# untouched.
_TRANSIENT_HEALTH_ERROR_CODES = frozenset(
    {
        "health_probe_failed",
        "transport_lost",
        "reconnect_exhausted",
        "recovery_deadline",
        "waiting_device",
        "network_unreachable",
        "tunnel_spawn_failed",
        "connect_failed",
        "connector_unavailable",
        "channel_unhealthy",
    }
)
_TRANSIENT_HEALTH_WAITING_REASONS = frozenset(
    {
        "waiting_device",
        "transport_lost",
        "reconnect_exhausted",
        "recovery_deadline",
        "network_unreachable",
        "tunnel_spawn_failed",
        "connect_failed",
        "connector_unavailable",
    }
)
# ``asyncio.wait_for`` waits for a directly-awaited coroutine to acknowledge
# cancellation.  A third-party transport callback can (and some worker
# wrappers do) swallow ``CancelledError`` while they finish cleanup.  Recovery
# therefore gives a cancelled child only this small grace interval; an
# uncooperative child is retained as an orphan and fenced from publishing by
# the operation ownership tuple.
RECOVERY_CANCEL_GRACE_SECONDS = 0.05
DEFAULT_PERSISTENCE_PATH = Path.home() / ".locwarp" / "wifi_sessions.json"


def _key(value: object | None) -> str:
    """Normalize a UDID for ownership while retaining original UI spelling."""

    return str(value or "").strip().casefold()


def _short(value: object | None) -> str:
    text = str(value or "")
    return text if len(text) <= 10 else f"{text[:4]}…{text[-4:]}"


def _now(clock: Callable[[], float]) -> float:
    try:
        return float(clock())
    except Exception:
        return time.time()


def _valid_ip(value: object | None) -> str | None:
    """Normalize a routable IPv4 hint, preserving hostnames only at callers.

    Session transport callbacks may support an mDNS hostname, but the API's
    endpoint evidence is specifically an IPv4 address.  Invalid values are
    omitted from persisted hints rather than being reported as verified.
    """

    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return raw
    if not isinstance(address, ipaddress.IPv4Address):
        return None
    if address.is_loopback or address.is_link_local or address.is_multicast:
        return None
    return str(address)


def _valid_port(value: object | None) -> int | None:
    try:
        port = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _numeric_timestamp(value: object | None) -> float | None:
    """Return a finite client event timestamp, if one was supplied."""

    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _nonnegative_int(value: object | None) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _maybe_await(value: Any) -> Awaitable[Any] | None:
    return value if inspect.isawaitable(value) else None


class WifiSessionError(RuntimeError):
    """A connector failure with a stable UI code.

    ``verified_target`` is intentionally opt-in.  It must be set only after
    the connector has evidence that the endpoint belongs to the requested
    UDID; otherwise a wrong candidate could incorrectly trigger USB repair.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "connect_failed",
        verified_target: bool = False,
    ) -> None:
        self.code = str(code)
        self.verified_target = bool(verified_target)
        super().__init__(message)


@dataclass
class WifiSession:
    """Serializable state for one UDID's Wi-Fi preference and channel."""

    udid: str
    name: str = "iPhone"
    phase: str = "idle"
    operation_id: str | None = None
    generation: int = 0
    revision: int = 0
    server_instance_id: str = ""
    attempt: int = 0
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    code: str | None = None
    message: str | None = None
    enabled: bool = True
    auto_reconnect: bool = True
    preferred_transport: str = "auto"
    connected: bool = False
    transport: str | None = None
    verified_ip: str | None = None
    attempted_ip: str | None = None
    port: int | None = None
    gps_ready: bool | None = None
    last_success_unix: float | None = None
    connected_since_unix: float | None = None
    next_retry_at: float | None = None
    updated_at: float = field(default_factory=time.time)
    # Bounded automatic-recovery observability.  These are runtime fields on
    # purpose: durable user intent is persisted separately, while stale
    # outage counters must not make a fresh server look exhausted forever.
    recovery_started_at: float | None = None
    recovery_deadline: float | None = None
    recovery_attempts: int = 0
    recovery_max_attempts: int = DEFAULT_RECOVERY_MAX_ATTEMPTS
    waiting_reason: str | None = None
    next_probe_at: float | None = None
    loss_count: int = 0
    reconnect_success_count: int = 0
    reconnect_failure_count: int = 0
    # A non-mutating channel heartbeat.  This proves that LocWarp's owned
    # worker/transport command loop answered; it is deliberately separate
    # from ``last_success_unix``, which only advances after a real GPS ACK.
    heartbeat_state: str = "off"
    heartbeat_last_probe_unix: float | None = None
    heartbeat_last_success_unix: float | None = None
    heartbeat_latency_ms: float | None = None
    heartbeat_missed: int = 0
    heartbeat_interval_seconds: float = 5.0
    heartbeat_probe: str = "worker_ipc"
    heartbeat_transport_alive: bool | None = None
    heartbeat_error_cause: str | None = None
    recent_events: list[dict[str, Any]] = field(default_factory=list, repr=False)
    # This field is useful to a migrating renderer, but is deliberately not
    # used as proof of an endpoint or channel.
    preferences_configured: bool = False
    _network_signature: str | None = field(default=None, repr=False)
    _usb_present: bool = field(default=False, repr=False)
    # Monotonic recovery bookkeeping is not serialized.  The wall-clock
    # counterparts above are for UI telemetry; these fields make expiry
    # robust against a system clock adjustment and deterministic in tests.
    _recovery_started_mono: float | None = field(default=None, repr=False)
    _recovery_deadline_mono: float | None = field(default=None, repr=False)
    _recovery_attempts: int = field(default=0, repr=False)
    _recovery_open_latched: bool = field(default=False, repr=False)
    _recovery_success_mono: float | None = field(default=None, repr=False)
    _recovery_success_wall: float | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Return the stable session contract used by the API/WebSocket."""

        return {
            "udid": self.udid,
            "name": self.name,
            "phase": self.phase,
            "operation_id": self.operation_id,
            "generation": int(self.generation),
            "revision": int(self.revision),
            "server_instance_id": self.server_instance_id,
            "attempt": int(self.attempt),
            "max_attempts": int(self.max_attempts),
            "code": self.code,
            "message": self.message,
            "enabled": bool(self.enabled),
            "auto_reconnect": bool(self.auto_reconnect),
            "preferred_transport": self.preferred_transport,
            "connected": bool(self.connected),
            "transport": self.transport,
            "verified_ip": self.verified_ip,
            "attempted_ip": self.attempted_ip,
            "port": self.port,
            "gps_ready": self.gps_ready,
            "last_success_unix": self.last_success_unix,
            "connected_since_unix": self.connected_since_unix,
            "next_retry_at": self.next_retry_at,
            "updated_at": self.updated_at,
            "recovery_started_at": self.recovery_started_at,
            "recovery_deadline": self.recovery_deadline,
            "recovery_attempts": int(self.recovery_attempts),
            "recovery_max_attempts": int(self.recovery_max_attempts),
            "waiting_reason": self.waiting_reason,
            "next_probe_at": self.next_probe_at,
            "loss_count": int(self.loss_count),
            "reconnect_success_count": int(self.reconnect_success_count),
            "reconnect_failure_count": int(self.reconnect_failure_count),
            "heartbeat_state": self.heartbeat_state,
            "heartbeat_last_probe_unix": self.heartbeat_last_probe_unix,
            "heartbeat_last_success_unix": self.heartbeat_last_success_unix,
            "heartbeat_latency_ms": self.heartbeat_latency_ms,
            "heartbeat_missed": int(self.heartbeat_missed),
            "heartbeat_interval_seconds": float(self.heartbeat_interval_seconds),
            "heartbeat_probe": self.heartbeat_probe,
            "heartbeat_transport_alive": self.heartbeat_transport_alive,
            "heartbeat_error_cause": self.heartbeat_error_cause,
            "recent_events": [dict(event) for event in self.recent_events],
            "preferences_configured": bool(self.preferences_configured),
        }


def _callback_args(
    callback: Callable[..., Any],
    values: Mapping[str, Any],
    positional: Sequence[Any],
    aliases: Mapping[str, str] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Adapt canonical callback values to small test/embedder callbacks.

    Production callbacks use named parameters, while tests often use a
    one-argument lambda.  Inspecting the signature avoids catching a
    ``TypeError`` raised *inside* a callback and accidentally invoking a
    transport twice.
    """

    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return list(positional), {}

    params = list(signature.parameters.values())
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    if has_var_pos:
        return list(positional), dict(values) if has_var_kw else {}

    aliases = aliases or {}
    positional_params = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    used: set[str] = set()
    args: list[Any] = []
    fallback_index = 0
    for param in positional_params:
        name = param.name
        lookup = aliases.get(name, name)
        if lookup in values:
            args.append(values[lookup])
            used.add(lookup)
        elif fallback_index < len(positional):
            args.append(positional[fallback_index])
            fallback_index += 1
        elif param.default is inspect.Parameter.empty:
            # Let Python produce its ordinary, useful missing-argument error.
            break

    kwargs: dict[str, Any] = {}
    for param in params:
        if param.kind != inspect.Parameter.KEYWORD_ONLY:
            continue
        lookup = aliases.get(param.name, param.name)
        if lookup in values:
            kwargs[param.name] = values[lookup]
    if has_var_kw:
        kwargs.update({k: v for k, v in values.items() if k not in kwargs})
    return args, kwargs


async def _invoke(
    callback: Callable[..., Any] | None,
    values: Mapping[str, Any],
    positional: Sequence[Any] = (),
    aliases: Mapping[str, str] | None = None,
) -> Any:
    if callback is None:
        return None
    args, kwargs = _callback_args(callback, values, positional, aliases)
    result = callback(*args, **kwargs)
    awaitable = _maybe_await(result)
    return await awaitable if awaitable is not None else result


def _identity_from(value: Any) -> str | None:
    if isinstance(value, Mapping):
        raw = value.get("udid") or value.get("device_udid") or value.get("serial")
    else:
        raw = getattr(value, "udid", None) or getattr(value, "serial", None)
    text = str(raw or "").strip()
    return text or None


def _field(value: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(value, Mapping) and name in value:
            return value[name]
        if hasattr(value, name):
            return getattr(value, name)
    return default


class WifiSessionManager:
    """Own per-UDID Wi-Fi operations and publish race-safe session state.

    Callback signatures are intentionally permissive.  The canonical forms
    are:

    ``connect_callback(udid, endpoint, session)``
        Start a transport and perform the UDID handshake.  Returning a dict
        with ``udid``/``verified``/``ip``/``port`` is recommended.  A truthy
        result is accepted as a connector that already guarantees identity.
    ``discover_callback(session, network)``
        Return endpoint dicts or ``{"devices": [...]}``.
    ``discover_fallback_callback(session, network)``
        Optional slower discovery after advertised candidates fail, within
        the same operation ownership and attempt/recovery budget.
    ``health_callback(udid, session, result)``
        Return ``False`` to reject a channel; ``None`` means the connector's
        success is sufficient.
    ``gps_verify_callback(udid, session, result)``
        Read existing authorized state only.  It must not write coordinates.

    Optional route/repair callbacks let the application stage a USB→Wi-Fi
    handoff without coupling this module to SimulationEngine internals.
    """

    def __init__(
        self,
        *,
        connect_callback: Callable[..., Any] | None = None,
        connector: Callable[..., Any] | None = None,
        connect: Callable[..., Any] | None = None,
        discover_callback: Callable[..., Any] | None = None,
        discover_fallback_callback: Callable[..., Any] | None = None,
        discover: Callable[..., Any] | None = None,
        saved_endpoint_callback: Callable[..., Any] | None = None,
        health_callback: Callable[..., Any] | None = None,
        verify_callback: Callable[..., Any] | None = None,
        gps_verify_callback: Callable[..., Any] | None = None,
        disconnect_callback: Callable[..., Any] | None = None,
        route_active_callback: Callable[..., Any] | None = None,
        pause_route_callback: Callable[..., Any] | None = None,
        resume_route_callback: Callable[..., Any] | None = None,
        usb_repair_callback: Callable[..., Any] | None = None,
        ddi_mount_callback: Callable[..., Any] | None = None,
        reveal_developer_mode_callback: Callable[..., Any] | None = None,
        membership_coordinator: Any | None = None,
        server_instance_id: str | None = None,
        persistence_path: str | Path | None = DEFAULT_PERSISTENCE_PATH,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_backoff: Sequence[float] = DEFAULT_RETRY_BACKOFF,
        recovery_max_attempts: int = DEFAULT_RECOVERY_MAX_ATTEMPTS,
        recovery_window_seconds: float = DEFAULT_RECOVERY_WINDOW_SECONDS,
        disconnect_timeout: float = 2.0,
    ) -> None:
        self.connect_callback = connect_callback or connector or connect
        self.discover_callback = discover_callback or discover
        self.discover_fallback_callback = discover_fallback_callback
        self.saved_endpoint_callback = saved_endpoint_callback
        self.health_callback = health_callback or verify_callback
        self.gps_verify_callback = gps_verify_callback
        self.disconnect_callback = disconnect_callback
        self.route_active_callback = route_active_callback
        self.pause_route_callback = pause_route_callback
        self.resume_route_callback = resume_route_callback
        self.usb_repair_callback = usb_repair_callback
        self.ddi_mount_callback = ddi_mount_callback
        self.reveal_developer_mode_callback = reveal_developer_mode_callback
        # Group membership is deliberately consulted lazily.  The manager
        # owns the preference write, while the coordinator remains the
        # fail-closed authority for a frozen/active route.  Keeping this
        # injectable makes the boundary deterministic in tests and avoids a
        # module import cycle during app startup.
        self.membership_coordinator = membership_coordinator
        self.server_instance_id = str(server_instance_id or uuid.uuid4().hex)
        self.persistence_path = Path(persistence_path) if persistence_path is not None else None
        self._clock = clock
        self._monotonic = monotonic
        try:
            self.max_attempts = max(1, int(max_attempts))
        except (TypeError, ValueError):
            self.max_attempts = DEFAULT_MAX_ATTEMPTS
        self.retry_backoff = tuple(max(0.0, float(x)) for x in retry_backoff) or (0.0,)
        try:
            self.recovery_max_attempts = max(1, int(recovery_max_attempts))
        except (TypeError, ValueError):
            self.recovery_max_attempts = DEFAULT_RECOVERY_MAX_ATTEMPTS
        try:
            self.recovery_window_seconds = max(0.1, float(recovery_window_seconds))
        except (TypeError, ValueError):
            self.recovery_window_seconds = DEFAULT_RECOVERY_WINDOW_SECONDS
        try:
            self.disconnect_timeout = max(0.05, float(disconnect_timeout))
        except (TypeError, ValueError):
            self.disconnect_timeout = 2.0

        self._sessions: dict[str, WifiSession] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._operation_epochs: dict[str, int] = {}
        self._saved_hints: dict[str, list[dict[str, Any]]] = {}
        # Explicit user cancellation/resting is a durable intent boundary.
        # Network changes use a separate marker: the old operation is
        # invalidated, but an enabled, configured auto-reconnect session may
        # be retried against the new network epoch.
        self._cancelled_intents: set[str] = set()
        self._network_recovery_intents: set[str] = set()
        self._retry_counts: dict[str, int] = {}
        self._health_failures: dict[str, int] = {}
        # Cleanup is part of the per-UDID ownership transaction.  Keeping a
        # strong reference prevents a cancellation callback from being
        # garbage-collected, while the token lets the default application
        # adapter refuse to tear down a replacement channel that won the
        # handoff race.
        self._cleanup_tasks: dict[str, asyncio.Task] = {}
        self._cleanup_tokens: dict[str, str] = {}
        # A deadline-bounded callback may ignore cancellation.  Keep a strong
        # reference until it eventually finishes so Python does not destroy a
        # pending task, while its operation/generation fence prevents any
        # late result from changing the session.
        self._orphan_tasks: set[asyncio.Task] = set()
        self._state_lock = asyncio.Lock()
        self._network_epoch = 0
        self._network: dict[str, Any] = {}
        # Electron's NetworkContext notifications can arrive out of order
        # when the renderer/main process is restarting. Keep a per-source
        # client version so an older notification cannot cancel a newer
        # operation. ``changedAt`` remains the compatibility fallback for
        # clients that do not send a client epoch/source.
        self._network_versions: dict[str, tuple[int | None, float | None]] = {}
        self._started = False
        self._health_task: asyncio.Task | None = None
        self.health_interval = 1.5
        self.transport_heartbeat_interval = 5.0
        self.health_timeout = 2.0
        self.health_failure_threshold = 2
        self._network_wake = asyncio.Event()
        self._load_persisted()

    # ------------------------------------------------------------------
    # Persistence and snapshots
    # ------------------------------------------------------------------

    def _load_persisted(self) -> None:
        if self.persistence_path is None:
            return
        raw = safe_load_json(self.persistence_path)
        if not isinstance(raw, Mapping):
            return
        bucket = raw.get("sessions") or raw.get("wifi_sessions") or raw
        if not isinstance(bucket, Mapping):
            return
        for raw_key, record in bucket.items():
            if not isinstance(record, Mapping):
                continue
            udid = str(record.get("udid") or raw_key).strip()
            key = _key(udid)
            if not key:
                continue
            name = str(record.get("name") or "iPhone")
            enabled = bool(record.get("enabled", True))
            preferred = str(record.get("preferred_transport") or "auto")
            if preferred not in PREFERRED_TRANSPORTS:
                preferred = "auto"
            verified_ip = _valid_ip(record.get("verified_ip"))
            verified_port = _valid_port(record.get("port"))
            session = WifiSession(
                udid=udid,
                name=name,
                phase="idle" if enabled else "disabled",
                server_instance_id=self.server_instance_id,
                recovery_max_attempts=self.recovery_max_attempts,
                enabled=enabled,
                auto_reconnect=bool(record.get("auto_reconnect", True)),
                preferred_transport=preferred,
                verified_ip=verified_ip,
                port=verified_port,
                last_success_unix=(
                    float(record["last_success_unix"])
                    if record.get("last_success_unix") is not None
                    else None
                ),
                # Older preference records predate this migration marker and
                # are still explicit persisted intent.  Newer records carry
                # the marker so a discovered-but-unconfigured device does
                # not become an auto-connect owner after restart.
                preferences_configured=bool(record.get("preferences_configured", True)),
                updated_at=_now(self._clock),
                heartbeat_interval_seconds=self.transport_heartbeat_interval,
            )
            self._sessions[key] = session
            hints = record.get("endpoint_hints") or record.get("endpoint_hint")
            if hints:
                if isinstance(hints, Mapping):
                    hints = [hints]
                if isinstance(hints, Sequence) and not isinstance(hints, (str, bytes)):
                    self._saved_hints[key] = self._normalise_endpoints(hints, source="saved")
            elif verified_ip and verified_port:
                self._saved_hints[key] = [
                    {"ip": verified_ip, "port": verified_port, "source": "saved"}
                ]

    def _persist(self) -> bool:
        """Persist current preferences and report whether the write won.

        ``safe_write_json`` deliberately turns filesystem failures into a
        boolean so a transient permissions/disk error cannot tear down the
        application.  Preference mutations, however, must not report a
        successful user action when the durable intent was not written.  The
        callers that need that stronger contract inspect this return value;
        background telemetry remains best effort.
        """

        if self.persistence_path is None:
            return True
        records: dict[str, dict[str, Any]] = {}
        for key, session in self._sessions.items():
            # Only persist a verified endpoint or an explicit endpoint hint.
            # ``attempted_ip`` is diagnostic state and must never become a
            # claimed-good address after restart.
            record: dict[str, Any] = {
                "udid": session.udid,
                "name": session.name,
                "enabled": bool(session.enabled),
                "auto_reconnect": bool(session.auto_reconnect),
                "preferred_transport": session.preferred_transport,
                "preferences_configured": bool(session.preferences_configured),
            }
            if session.verified_ip and session.port:
                record.update(
                    {
                        "verified_ip": session.verified_ip,
                        "port": session.port,
                        "last_success_unix": session.last_success_unix,
                    }
                )
            hints = self._saved_hints.get(key)
            if hints:
                record["endpoint_hints"] = [
                    {k: v for k, v in item.items() if k in {"ip", "port", "ports", "udid", "source"}}
                    for item in hints
                ]
            records[key] = record
        return bool(safe_write_json(self.persistence_path, {"sessions": records}))

    def _ensure_session(self, udid: str, *, name: str | None = None) -> WifiSession:
        text = str(udid or "").strip()
        key = _key(text)
        if not key:
            raise ValueError("udid is required")
        session = self._sessions.get(key)
        if session is None:
            session = WifiSession(
                udid=text,
                name=str(name or "iPhone"),
                phase="idle",
                server_instance_id=self.server_instance_id,
                max_attempts=self.max_attempts,
                recovery_max_attempts=self.recovery_max_attempts,
                updated_at=_now(self._clock),
            )
            self._sessions[key] = session
        elif name and (not session.name or session.name == "iPhone"):
            self._touch(session, name=str(name))
        if session.max_attempts <= 0:
            session.max_attempts = self.max_attempts
        if session.recovery_max_attempts <= 0:
            session.recovery_max_attempts = self.recovery_max_attempts
        return session

    def _touch(self, session: WifiSession, **changes: Any) -> None:
        previous_phase = session.phase
        previous_code = session.code
        for name, value in changes.items():
            if hasattr(session, name):
                setattr(session, name, value)
        # ``updated_at`` is wall-clock telemetry and can move backwards on a
        # host clock adjustment.  The per-session revision is the ordering
        # primitive consumed by the renderer for this server instance.
        session.revision = max(0, int(session.revision)) + 1
        session.updated_at = _now(self._clock)
        if previous_phase != session.phase or previous_code != session.code:
            # State transitions are useful during incident review, but event
            # reasons must remain stable codes rather than callback messages
            # (which can contain addresses or other sensitive diagnostics).
            self._record_event(
                session,
                phase=session.phase,
                reason=changes.get("code") or session.code or session.phase,
            )

    @staticmethod
    def _stable_event_reason(reason: object | None) -> str:
        """Keep recent-event reasons bounded and free of callback payloads."""

        raw = str(reason or "state").strip().split(maxsplit=1)[0]
        if not raw:
            return "state"
        # Do not preserve URL/path-like or literal address tokens in the
        # bounded event stream even when an embedding watchdog passes a
        # free-form reason.  Normal manager codes never take this branch.
        if any(marker in raw for marker in ("://", "/", "=", "@")):
            return "event"
        try:
            ipaddress.ip_address(raw)
        except ValueError:
            pass
        else:
            return "event"
        # Error codes are intentionally ASCII identifiers.  If an embedding
        # callback supplies free-form text, retain only a short code-shaped
        # prefix so an IP, URL, or token is never copied into telemetry.
        cleaned = "".join(
            char if (char.isalnum() or char in {"_", ".", "-"}) else "_"
            for char in raw
        )
        return cleaned[:64] or "state"

    def _record_event(
        self,
        session: WifiSession,
        *,
        phase: str | None = None,
        reason: object | None = None,
    ) -> None:
        event = {
            "at": _now(self._clock),
            "phase": str(phase or session.phase),
            "reason": self._stable_event_reason(reason or session.code or session.phase),
        }
        # Assigning a fresh list avoids exposing a mutable internal list to a
        # callback that happens to retain a session object.
        session.recent_events = [*session.recent_events, event][-DEFAULT_RECENT_EVENT_LIMIT:]

    def _monotonic_now(self) -> float:
        try:
            return float(self._monotonic())
        except Exception:
            return time.monotonic()

    def _recovery_remaining_seconds(self, session: WifiSession) -> float | None:
        """Return the remaining wall/monotonic recovery budget, if active."""

        remaining: list[float] = []
        if session.recovery_deadline is not None:
            remaining.append(float(session.recovery_deadline) - _now(self._clock))
        if session._recovery_deadline_mono is not None:
            remaining.append(
                float(session._recovery_deadline_mono) - self._monotonic_now()
            )
        if not remaining:
            return None
        return max(0.0, min(remaining))

    def _fence_recovery_owner(
        self,
        request: Mapping[str, Any],
        session: WifiSession | None,
    ) -> None:
        """Invalidate a timed-out operation before its child is cancelled.

        Cancelling a task is cooperative.  If a callback catches
        ``CancelledError`` and later returns a successful channel, the child
        must already be stale before that return can reach ``_try_endpoint``.
        The private owner tuple is installed by :meth:`connect`; only the
        still-current owner may trip the circuit.  A replacement operation or
        explicit cancel is left untouched.
        """

        if session is None:
            return
        owner = request.get("_recovery_owner")
        if not isinstance(owner, (tuple, list)) or len(owner) != 4:
            return
        key, operation_id, generation, epoch = owner
        try:
            key = str(key)
            generation = int(generation)
            epoch = int(epoch)
        except (TypeError, ValueError):
            return
        if not self._owner_current(key, str(operation_id), generation, epoch):
            return
        # Publish the bounded/circuit-open state first, then advance the
        # generation.  The latter is the actual late-result fence; retaining
        # the old operation_id in the visible snapshot is consistent with
        # cancel/network invalidation and helps incident diagnostics.
        self._record_reconnect_failure(session, reason="recovery_deadline")
        self._trip_recovery_budget(session, reason="recovery_deadline")
        session.generation += 1

    def _retain_orphan_task(self, task: asyncio.Task) -> None:
        """Retain and consume a callback task that outlived cancellation."""

        self._orphan_tasks.add(task)

        def _finished(completed: asyncio.Task) -> None:
            self._orphan_tasks.discard(completed)
            # Retrieve a late exception so an intentionally fenced callback
            # cannot produce an unhandled-task warning during shutdown.
            with suppress(BaseException):
                completed.exception()

        task.add_done_callback(_finished)

    async def _cancel_deadline_child(self, task: asyncio.Task) -> None:
        """Cancel a child without allowing cancellation resistance to hang."""

        if task.done():
            with suppress(BaseException):
                task.exception()
            return
        task.cancel()
        try:
            await asyncio.wait_for(
                asyncio.shield(task),
                timeout=RECOVERY_CANCEL_GRACE_SECONDS,
            )
        except asyncio.TimeoutError:
            self._retain_orphan_task(task)
        except asyncio.CancelledError:
            # The manager itself is shutting down.  Keep the task strongly
            # referenced so its eventual completion remains fenced/consumed.
            self._retain_orphan_task(task)
            raise
        except BaseException:
            # The callback's exception is not relevant after a deadline, but
            # the task has completed and was safely consumed by this branch.
            return

    async def _await_with_recovery_deadline(
        self,
        awaitable: Awaitable[Any],
        request: Mapping[str, Any],
        *,
        session: WifiSession | None = None,
    ) -> Any:
        """Bound a potentially wedged callback to this operation's window."""

        deadline = request.get("_recovery_loop_deadline")
        if deadline is None:
            return await awaitable
        # Run the callback in a task we own. ``wait_for(awaitable)`` cancels
        # and then waits for a cancellation-resistant coroutine; shielding our
        # task lets the caller regain control at the hard deadline instead.
        task = asyncio.ensure_future(awaitable)
        if session is not None and self._recovery_expired(session):
            self._fence_recovery_owner(request, session)
            await self._cancel_deadline_child(task)
            raise WifiSessionError(
                "WiFi recovery deadline expired",
                code="recovery_deadline",
            )
        try:
            remaining = float(deadline) - asyncio.get_running_loop().time()
        except (TypeError, ValueError):
            remaining = 0.0
        if remaining <= 0.0:
            self._fence_recovery_owner(request, session)
            await self._cancel_deadline_child(task)
            raise WifiSessionError(
                "WiFi recovery deadline expired",
                code="recovery_deadline",
            )
        try:
            result = await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
        except asyncio.TimeoutError as exc:
            # If the child itself raised TimeoutError, preserve that callback
            # failure. Only an unfinished child means our recovery deadline
            # elapsed.
            if task.done():
                raise
            self._fence_recovery_owner(request, session)
            await self._cancel_deadline_child(task)
            raise WifiSessionError(
                "WiFi recovery deadline expired",
                code="recovery_deadline",
            ) from exc
        except asyncio.CancelledError:
            # Explicit cancel/network/shutdown still owns cancellation of the
            # child, but uses the same bounded grace so a worker wrapper that
            # swallows CancelledError cannot hold the owner lock forever.
            await self._cancel_deadline_child(task)
            raise
        if session is not None and self._recovery_expired(session):
            self._fence_recovery_owner(request, session)
            raise WifiSessionError(
                "WiFi recovery deadline expired",
                code="recovery_deadline",
            )
        return result

    def _recovery_expired(self, session: WifiSession) -> bool:
        """Whether this session's bounded recovery window has elapsed."""

        if session.recovery_deadline is None and session._recovery_deadline_mono is None:
            return False
        wall_expired = (
            session.recovery_deadline is not None
            and _now(self._clock) >= float(session.recovery_deadline)
        )
        monotonic_expired = (
            session._recovery_deadline_mono is not None
            and self._monotonic_now() >= float(session._recovery_deadline_mono)
        )
        return bool(wall_expired or monotonic_expired)

    def _clear_recovery_budget(
        self,
        session: WifiSession,
        *,
        reason: str | None = None,
    ) -> None:
        """Forget the current outage budget after an explicit fresh intent."""

        session._recovery_started_mono = None
        session._recovery_deadline_mono = None
        session._recovery_attempts = 0
        session._recovery_open_latched = False
        session._recovery_success_mono = None
        session._recovery_success_wall = None
        self._retry_counts.pop(_key(session.udid), None)
        self._touch(
            session,
            recovery_started_at=None,
            recovery_deadline=None,
            recovery_attempts=0,
            next_probe_at=None,
        )
        if reason:
            self._record_event(session, phase=session.phase, reason=reason)

    def _maybe_reset_stable_recovery(self, session: WifiSession) -> None:
        """Reset a non-open budget only after a full stable recovery window."""

        if (
            session._recovery_open_latched
            or not session.connected
            or session.phase != "ready"
            or session._recovery_success_mono is None
        ):
            return
        stable_for: list[float] = [
            self._monotonic_now() - float(session._recovery_success_mono)
        ]
        if session._recovery_success_wall is not None:
            stable_for.append(
                _now(self._clock) - float(session._recovery_success_wall)
            )
        if max(stable_for) >= self.recovery_window_seconds:
            self._clear_recovery_budget(session, reason="stable_recovery")

    def _start_recovery_budget(
        self,
        session: WifiSession,
        *,
        reason: str = "recovery_started",
    ) -> None:
        """Start one bounded automatic-recovery window if none is active."""

        if session._recovery_open_latched:
            return
        if (
            session._recovery_deadline_mono is not None
            or session.recovery_deadline is not None
        ) and not self._recovery_expired(session):
            return
        if session.recovery_deadline is not None or session._recovery_deadline_mono is not None:
            self._clear_recovery_budget(session, reason="recovery_window_expired")
        wall_started = _now(self._clock)
        mono_started = self._monotonic_now()
        wall_deadline = wall_started + self.recovery_window_seconds
        session._recovery_started_mono = mono_started
        session._recovery_deadline_mono = mono_started + self.recovery_window_seconds
        session._recovery_attempts = 0
        session._recovery_open_latched = False
        self._touch(
            session,
            recovery_started_at=wall_started,
            recovery_deadline=wall_deadline,
            recovery_attempts=0,
            next_probe_at=None,
        )
        self._record_event(session, phase=session.phase, reason=reason)

    def _recovery_exhausted(self, session: WifiSession) -> bool:
        """Return true only while an unexpired window has no slots left."""

        if session._recovery_open_latched:
            return True
        if self._recovery_expired(session):
            return False
        return bool(
            session._recovery_attempts >= self.recovery_max_attempts
            and (
                session.recovery_deadline is not None
                or session._recovery_deadline_mono is not None
            )
        )

    def _trip_recovery_budget(
        self,
        session: WifiSession,
        *,
        reason: str = "reconnect_exhausted",
    ) -> None:
        """Park an exhausted session; no high-frequency recovery is queued."""

        session._recovery_open_latched = True
        waiting_reason = self._waiting_reason_for(reason)
        self._touch(
            session,
            phase="waiting_device",
            code="reconnect_exhausted",
            message="Automatic Wi-Fi recovery attempts exhausted",
            connected=False,
            transport=None,
            waiting_reason=waiting_reason,
            recovery_attempts=session._recovery_attempts,
            next_retry_at=None,
            next_probe_at=None,
        )
        self._record_event(session, phase="waiting_device", reason="reconnect_exhausted")

    def _begin_auto_recovery_attempt(
        self,
        session: WifiSession,
        *,
        reason: str = "reconnect_attempt",
    ) -> bool:
        """Claim one automatic reconnect slot under the UDID lock."""

        if session._recovery_open_latched:
            self._trip_recovery_budget(session)
            return False
        if self._recovery_expired(session):
            self._clear_recovery_budget(session, reason="recovery_window_expired")
        self._start_recovery_budget(session, reason="recovery_started")
        if self._recovery_exhausted(session):
            self._trip_recovery_budget(session)
            return False
        session._recovery_attempts += 1
        self._retry_counts[_key(session.udid)] = session._recovery_attempts
        self._touch(session, recovery_attempts=session._recovery_attempts)
        self._record_event(session, phase="checking", reason=reason)
        return True

    def _record_transport_loss(
        self,
        session: WifiSession,
        *,
        reason: str = "transport_lost",
    ) -> None:
        """Record one transition out of a proven connected channel."""

        if session.connected:
            session.loss_count = max(0, int(session.loss_count)) + 1
            self._record_event(session, phase="waiting_device", reason=reason)

    def _record_reconnect_failure(
        self,
        session: WifiSession,
        *,
        reason: str = "connect_failed",
    ) -> None:
        session.reconnect_failure_count = max(0, int(session.reconnect_failure_count)) + 1
        self._record_event(session, phase="waiting_device", reason="reconnect_failure")
        # Keep the actual failure code as a separate bounded event; it is
        # useful to distinguish absent phones from a pairing action without
        # copying an exception message.
        if reason:
            self._record_event(session, phase="waiting_device", reason=reason)

    @staticmethod
    def _waiting_reason_for(reason: object | None) -> str | None:
        code = str(reason or "").strip().casefold()
        if code in {"pairing_invalid", "usb_pairing_required"}:
            return "usb_pairing_required"
        if code in {"developer_mode_required", "ddi_not_mounted"}:
            # Preserve the actionable USB reason so the UI can tell a
            # Developer Mode/DDI action from a generic pair-record repair.
            return code
        if code in {"gps_verification_pending", "gps_unverified"}:
            return "gps_verification_pending"
        if code in {
            "waiting_device",
            "transport_lost",
            "network_unreachable",
            "tunnel_spawn_failed",
            "connect_failed",
            "connector_unavailable",
            "reconnect_exhausted",
            "network_changed",
            "recovery_deadline",
        }:
            return "waiting_device"
        return code or None

    @staticmethod
    def _fresh_gps_ack_changes(result: Any) -> dict[str, Any]:
        """Return GPS fields backed by a fresh location ACK, if supplied.

        A worker/RSD heartbeat and the location channel are separate pieces of
        evidence.  The API adapter may therefore carry a fresh location ACK
        alongside a failed heartbeat probe.  The explicit marker prevents an
        old ``last_success_unix`` value from being treated as proof that the
        current channel is still alive.
        """

        if not isinstance(result, Mapping) or result.get("gps_ack_fresh") is not True:
            return {}
        changes: dict[str, Any] = {}
        gps = result.get("gps_ready")
        if isinstance(gps, bool):
            changes["gps_ready"] = gps
            changes["waiting_reason"] = None if gps else "gps_verification_pending"
        raw_last_success = result.get("last_success_unix")
        if raw_last_success is None:
            raw_last_success = result.get("last_location_success_unix")
        last_success = _numeric_timestamp(raw_last_success)
        if last_success is not None:
            changes["last_success_unix"] = last_success
        return changes

    @staticmethod
    def _clearable_health_state(session: WifiSession) -> dict[str, Any]:
        """Return stale health/reconnect fields that a real health success clears."""

        changes: dict[str, Any] = {}
        stale_code = session.code in _TRANSIENT_HEALTH_ERROR_CODES
        if stale_code:
            changes.update(code=None, message=None)
        # Do not rewrite a waiting reason attached to an explicit human/action
        # error merely because an unrelated heartbeat answered.
        can_clear_waiting = (
            session.code is None or session.code in _TRANSIENT_HEALTH_ERROR_CODES
        )
        if can_clear_waiting and session.waiting_reason in _TRANSIENT_HEALTH_WAITING_REASONS:
            changes["waiting_reason"] = (
                None if session.gps_ready is True else "gps_verification_pending"
            )
        if stale_code or "waiting_reason" in changes:
            changes.update(next_retry_at=None, next_probe_at=None)
        return changes

    def session(self, udid: str) -> dict[str, Any] | None:
        item = self._sessions.get(_key(udid))
        return item.to_dict() if item is not None else None

    def sessions(self) -> list[dict[str, Any]]:
        return [self._sessions[key].to_dict() for key in sorted(self._sessions)]

    async def get_sessions(self) -> list[dict[str, Any]]:
        return self.sessions()

    def observe_devices(self, devices: Iterable[Any]) -> list[dict[str, Any]]:
        """Merge read-only usbmux/device discovery into session inventory."""

        # Treat the supplied list as a complete point-in-time inventory.
        # USB presence informs transport preference; Network/Bonjour
        # presence alone is not an identity handshake.
        for existing in self._sessions.values():
            existing._usb_present = False
        for device in devices:
            udid = _field(device, "udid", "serial")
            if not udid:
                continue
            name = _field(device, "name", "device_name", default=None)
            session = self._ensure_session(str(udid), name=str(name) if name else None)
            connection_type = str(_field(device, "connection_type", default="") or "").casefold()
            is_connected = bool(_field(device, "is_connected", "connected", default=False))
            if connection_type == "usb":
                session._usb_present = True
                if (
                    is_connected
                    and session.enabled
                    and not self.has_pending_operation(session.udid)
                    and (
                        session.phase in {"idle", "ready"}
                        # A USB-preferred session parked by policy is not an
                        # outage: fresh physical USB inventory may adopt it.
                        or (
                            session.phase == "waiting_device"
                            and session.code == "usb_preferred"
                        )
                    )
                    and not self._recovery_exhausted(session)
                ):
                    # USB inventory + the DeviceManager connection is usable
                    # transport evidence, never GPS proof.
                    channel_changed = str(session.transport or "").casefold() != "usb"
                    self._touch(
                        session,
                        phase="ready",
                        connected=True,
                        transport="USB",
                        gps_ready=False if session.gps_ready is None else session.gps_ready,
                        connected_since_unix=(
                            session.connected_since_unix or _now(self._clock)
                        ),
                        next_retry_at=None,
                        next_probe_at=None,
                        waiting_reason=(
                            None
                            if session.gps_ready is True
                            else "gps_verification_pending"
                        ),
                        **(
                            {
                                "heartbeat_state": "checking",
                                "heartbeat_last_probe_unix": None,
                                "heartbeat_last_success_unix": None,
                                "heartbeat_latency_ms": None,
                                "heartbeat_missed": 0,
                                "heartbeat_transport_alive": None,
                                "heartbeat_error_cause": None,
                            }
                            if channel_changed
                            else {}
                        ),
                    )
            elif connection_type == "network":
                if (
                    is_connected
                    and session.enabled
                    and not self.has_pending_operation(session.udid)
                    and session.phase in {"idle", "ready"}
                    and not self._recovery_exhausted(session)
                ):
                    # DeviceManager's connection registry contains only
                    # channels that already completed its UDID handshake.
                    # Adopt that existing Network channel as a health-check
                    # target without starting another worker.  This is
                    # intentionally different from a Bonjour/usbmux row with
                    # ``is_connected=False``: presence alone remains idle.
                    # A registry adoption proves transport, not GPS.
                    previous_transport = str(session.transport or "").casefold()
                    channel_changed = previous_transport not in {"network", "wifi", "wireless"}
                    self._touch(
                        session,
                        phase="ready",
                        connected=True,
                        transport="Network",
                        connected_since_unix=(
                            _now(self._clock)
                            if channel_changed or session.connected_since_unix is None
                            else session.connected_since_unix
                        ),
                        gps_ready=False if channel_changed else session.gps_ready,
                        next_retry_at=None,
                        next_probe_at=None,
                        waiting_reason=(
                            None
                            if (session.gps_ready is True and not channel_changed)
                            else "gps_verification_pending"
                        ),
                        **(
                            {
                                "heartbeat_state": "checking",
                                "heartbeat_last_probe_unix": None,
                                "heartbeat_last_success_unix": None,
                                "heartbeat_latency_ms": None,
                                "heartbeat_missed": 0,
                                "heartbeat_transport_alive": None,
                                "heartbeat_error_cause": None,
                            }
                            if channel_changed
                            else {}
                        ),
                    )
                elif not is_connected and session.phase == "idle":
                    # Presence is not tunnel proof; keep it idle until a
                    # worker handshake is adopted.
                    self._touch(session, connected=False, transport=None)
        return self.sessions()

    # ------------------------------------------------------------------
    # Lifecycle / ownership helpers
    # ------------------------------------------------------------------

    async def startup(self) -> None:
        if self._started:
            return
        self._started = True
        # Re-arm only explicitly configured preferences.  A phone discovered
        # by usbmux/Bonjour without a persisted preference remains idle until
        # the user (or an embedding app) asks to connect.
        for session in list(self._sessions.values()):
            if not session.enabled or not session.auto_reconnect or not session.preferences_configured:
                continue
            if session.preferred_transport == "usb":
                # A USB-only preference must never start a Wi-Fi worker.  If
                # inventory already proved USB, retain that healthy channel;
                # otherwise leave a bounded waiting marker for the next USB
                # inventory/watchdog event.
                if not self._has_healthy_usb(session):
                    self._touch(
                        session,
                        phase="waiting_device",
                        code="usb_preferred",
                        message="USB transport is preferred",
                        connected=False,
                        transport=None,
                        waiting_reason="waiting_device",
                    )
                continue
            if session.preferred_transport == "auto" and self._has_healthy_usb(session):
                continue
            if (
                session.connected
                and str(session.transport or "").casefold()
                in {"network", "wifi", "wireless"}
            ):
                # An already-registered Network connection was adopted by
                # observe_devices.  Let the health loop validate it before
                # replacing a potentially usable worker with a duplicate.
                continue
            try:
                await self.connect({"udid": session.udid, "_auto_recovery": True})
            except Exception:
                logger.debug("startup WiFi session schedule failed for %s", _short(session.udid), exc_info=True)
        self._health_task = asyncio.create_task(self._health_loop())

    async def shutdown(self) -> None:
        self._started = False
        health_task = self._health_task
        self._health_task = None
        if health_task is not None and not health_task.done():
            health_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await health_task
        tasks = list(self._tasks.items())
        for key, task in tasks:
            self._invalidate(key, phase="cancelled", code="shutdown", message="WiFi session manager stopped")
            if not task.done():
                task.cancel()
        for key, task in tasks:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
            self._tasks.pop(key, None)
        self._cancel_events.clear()
        cleanup_tasks = list(self._cleanup_tasks.items())
        for key, task in cleanup_tasks:
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(task), timeout=self.disconnect_timeout)
            if self._cleanup_tasks.get(key) is task:
                self._cleanup_tasks.pop(key, None)
        self._cleanup_tokens.clear()
        # Deadline children are already fenced from publishing.  Give them a
        # short bounded cancellation grace during shutdown, retaining any
        # cancellation-resistant task until its done callback consumes it.
        orphan_tasks = list(self._orphan_tasks)
        for task in orphan_tasks:
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                await asyncio.wait_for(
                    asyncio.shield(task),
                    timeout=RECOVERY_CANCEL_GRACE_SECONDS,
                )
        self._orphan_tasks.difference_update(
            task for task in orphan_tasks if task.done()
        )

    def cleanup_is_current(self, udid: str, cleanup_token: str | None) -> bool:
        """Return whether a disconnect callback still owns this UDID.

        Application adapters should check this immediately before touching a
        DeviceManager connection.  A late best-effort cleanup from a cancel
        or stale callback must never remove a newer channel.
        """

        return bool(
            cleanup_token
            and self._cleanup_tokens.get(_key(udid)) == str(cleanup_token)
        )

    def _reserve_cleanup_token(self, key: str) -> str:
        """Invalidate any older cleanup and reserve one token for a cancel.

        Reserving happens before the operation task is cancelled.  Thus a
        connector that swallows ``CancelledError`` can still safely discard
        its late channel result, but a later ``connect`` can revoke the token
        before it installs a replacement.
        """

        token = uuid.uuid4().hex
        self._cleanup_tokens[key] = token
        return token

    async def _wait_previous_cleanup(self, key: str) -> None:
        previous = self._cleanup_tasks.get(key)
        if previous is None:
            return
        if previous.done():
            if self._cleanup_tasks.get(key) is previous:
                self._cleanup_tasks.pop(key, None)
            return
        try:
            await asyncio.wait_for(
                asyncio.shield(previous),
                timeout=self.disconnect_timeout,
            )
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            # A wedged worker must not block a new user connect forever.  The
            # previous token is revoked below before the replacement starts.
            pass
        if previous.done() and self._cleanup_tasks.get(key) is previous:
            self._cleanup_tasks.pop(key, None)

    async def _disconnect_owned(
        self,
        *,
        key: str,
        session: WifiSession,
        operation_id: str | None,
        generation: int,
        reason: str,
        endpoint: Mapping[str, Any] | None = None,
        result: Any = None,
    ) -> None:
        """Run one bounded, tokenised cleanup for a UDID.

        Callers invoke this while holding the per-UDID lock.  The old
        operation is invalidated before this method is entered, then the
        callback is awaited for a bounded interval.  If a callback outlives
        the interval, a subsequent ``connect`` revokes its token and the
        default adapter skips the replacement connection.
        """

        if self.disconnect_callback is None:
            return
        await self._wait_previous_cleanup(key)
        token = self._cleanup_tokens.get(key) or self._reserve_cleanup_token(key)
        snapshot = WifiSession(**{
            name: getattr(session, name)
            for name in (
                "udid", "name", "phase", "operation_id", "generation",
                "revision", "server_instance_id",
                "attempt", "max_attempts", "code", "message", "enabled",
                "auto_reconnect", "preferred_transport", "connected",
                "transport", "verified_ip", "attempted_ip", "port",
                "gps_ready", "last_success_unix", "connected_since_unix",
                "next_retry_at",
                "updated_at", "preferences_configured", "_network_signature",
            )
        })
        values = {
            "udid": session.udid,
            "session": snapshot,
            "endpoint": endpoint,
            "result": result,
            "operation_id": operation_id,
            "generation": generation,
            "cleanup_token": token,
            "reason": reason,
        }
        task = asyncio.create_task(
            _invoke(
                self.disconnect_callback,
                values,
                (session.udid, snapshot, result),
                aliases={
                    "device_id": "udid",
                    "state": "session",
                    "target": "endpoint",
                    "channel": "result",
                    "connection": "result",
                    "token": "cleanup_token",
                    "exc": "reason",
                },
            )
        )
        self._cleanup_tasks[key] = task
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=self.disconnect_timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "WiFi cleanup timed out for %s; replacement connect may revoke it",
                _short(session.udid),
            )
        except asyncio.CancelledError:
            # The owning API request itself may be shutting down.  Keep the
            # strong task reference and let shutdown/next operation finish it.
            raise
        except Exception:
            logger.debug("WiFi cleanup failed for %s", _short(session.udid), exc_info=True)
        finally:
            if task.done() and self._cleanup_tasks.get(key) is task:
                self._cleanup_tasks.pop(key, None)

    async def _health_loop(self) -> None:
        """Refresh current channel evidence and drive bounded reconnects."""

        try:
            while self._started:
                # A network event wakes recovery immediately; otherwise keep
                # the low-frequency poll that avoids hammering usbmux/worker.
                try:
                    await asyncio.wait_for(
                        self._network_wake.wait(),
                        timeout=self.health_interval,
                    )
                except asyncio.TimeoutError:
                    pass
                if self._network_wake.is_set():
                    self._network_wake.clear()
                if not self._started:
                    return
                # Each phone is isolated: one wedged health callback must not
                # terminate the monitor or delay a sibling's recovery.
                checks = [
                    asyncio.create_task(self._health_tick(key, session))
                    for key, session in list(self._sessions.items())
                ]
                if checks:
                    await asyncio.gather(*checks, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("WiFi session health loop stopped unexpectedly", exc_info=True)

    async def _health_tick(self, key: str, session: WifiSession) -> None:
        try:
            task = self._tasks.get(key)
            if task is not None and not task.done():
                return
            if session.phase == "ready" and session.connected:
                await self._refresh_health(key, session)
            elif (
                session.enabled
                and session.auto_reconnect
                and session.preferences_configured
                and key not in self._cancelled_intents
                and session.preferred_transport != "usb"
                and session.phase in {"idle", "waiting_device", "cancelled"}
                and (
                    session.phase != "cancelled"
                    or key in self._network_recovery_intents
                )
                and not self._recovery_exhausted(session)
                and session.next_retry_at is not None
                and _now(self._clock) >= session.next_retry_at
            ):
                self._touch(session, next_retry_at=None)
                await self.connect(
                    {"udid": session.udid, "_auto_recovery": True}
                )
            elif (
                session.enabled
                and session.auto_reconnect
                and session.preferences_configured
                and key not in self._cancelled_intents
                and session.preferred_transport != "usb"
                and session.phase in {"idle", "cancelled"}
                and (
                    session.phase != "cancelled"
                    or key in self._network_recovery_intents
                )
                and not self._recovery_exhausted(session)
                and session.next_retry_at is None
            ):
                # A migration/rejoin can change the durable intent while the
                # manager is already running.  Startup is not the only place
                # that owns the first automatic connect; the health loop must
                # also adopt an eligible idle session without a renderer
                # connect race.
                if session.preferred_transport == "auto" and self._has_healthy_usb(session):
                    return
                await self.connect(
                    {"udid": session.udid, "_auto_recovery": True}
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "WiFi health tick failed for %s",
                _short(session.udid),
                exc_info=True,
            )

    async def _refresh_health(self, key: str, session: WifiSession) -> None:
        # Health is a separate task from the per-UDID connector.  A probe may
        # outlive a network change, explicit rest, or a replacement connect;
        # capture the ownership tuple and refuse to publish its late answer.
        expected_generation = session.generation
        expected_operation_id = session.operation_id
        expected_network_epoch = self._network_epoch
        probe_started_mono = self._monotonic_now()
        probe_started_wall = _now(self._clock)
        try:
            result = await asyncio.wait_for(
                self._health(session, None),
                timeout=self.health_timeout,
            )
        except Exception as exc:
            result = False
            logger.debug("WiFi health refresh failed for %s: %s", _short(session.udid), exc)
        current = self._sessions.get(key)
        if not (
            current is session
            and current.generation == expected_generation
            and current.operation_id == expected_operation_id
            and self._network_epoch == expected_network_epoch
            and current.phase == "ready"
            and current.connected
        ):
            return
        terminal_result = bool(
            isinstance(result, Mapping)
            and (
                result.get("terminal")
                or result.get("transport_exited")
                or result.get("worker_exited")
            )
        )
        if isinstance(result, Mapping) and result.get("heartbeat_busy") is True:
            # A location write owns this phone's worker right now.  Busy is
            # positive process evidence, but not a transport success or miss.
            # The API may still have an independent fresh location ACK; merge
            # only that explicitly marked evidence and leave every heartbeat
            # field/failure counter untouched.
            if not terminal_result:
                gps_changes = self._fresh_gps_ack_changes(result)
                if gps_changes:
                    self._touch(session, **gps_changes)
                return
        failed = result is False or (
            isinstance(result, Mapping)
            and (
                result.get("connected") is False
                or result.get("heartbeat_transport_alive") is False
            )
        ) or terminal_result
        latency_ms = max(0.0, (self._monotonic_now() - probe_started_mono) * 1000.0)
        if failed:
            terminal = terminal_result
            failures = self._health_failures.get(key, 0) + 1
            self._health_failures[key] = failures
            gps_changes = self._fresh_gps_ack_changes(result)
            if gps_changes and not terminal:
                # A fresh location ACK proves the GPS service is still
                # accepting writes, but it does not repair a failed RSD/
                # worker heartbeat.  Keep the channel connected and expose
                # the probe failure as suspect; do not clear the failure
                # count or schedule a reconnect from this partial evidence.
                self._touch(
                    session,
                    **gps_changes,
                    code="health_probe_failed",
                    message="WiFi channel health probe failed; waiting for confirmation",
                    heartbeat_state="suspect",
                    heartbeat_last_probe_unix=probe_started_wall,
                    heartbeat_latency_ms=None,
                    heartbeat_missed=failures,
                    heartbeat_transport_alive=False,
                    heartbeat_error_cause=(
                        str(result.get("heartbeat_error_cause"))
                        if isinstance(result, Mapping) and result.get("heartbeat_error_cause")
                        else "probe_failed"
                    ),
                )
                return
            if not terminal and failures < self.health_failure_threshold:
                # A busy worker can time out one health command while still
                # serving location requests.  Require consecutive failures
                # before declaring the channel lost.
                self._touch(
                    session,
                    code="health_probe_failed",
                    message="WiFi channel health probe failed; waiting for confirmation",
                    heartbeat_state="suspect",
                    heartbeat_last_probe_unix=probe_started_wall,
                    heartbeat_latency_ms=None,
                    heartbeat_missed=failures,
                    heartbeat_transport_alive=False,
                    heartbeat_error_cause=(
                        str(result.get("heartbeat_error_cause"))
                        if isinstance(result, Mapping) and result.get("heartbeat_error_cause")
                        else "probe_failed"
                    ),
                )
                return
            self._health_failures.pop(key, None)
            self._record_transport_loss(session, reason="transport_lost")
            self._touch(
                session,
                phase="waiting_device",
                code="transport_lost",
                message="WiFi channel health check failed",
                connected=False,
                transport=None,
                waiting_reason="waiting_device",
                next_probe_at=None,
                heartbeat_state="lost",
                heartbeat_last_probe_unix=probe_started_wall,
                heartbeat_latency_ms=None,
                heartbeat_missed=failures,
                heartbeat_transport_alive=False,
                heartbeat_error_cause=(
                    str(result.get("heartbeat_error_cause"))
                    if isinstance(result, Mapping) and result.get("heartbeat_error_cause")
                    else "probe_failed"
                ),
            )
            if (
                session.enabled
                and session.auto_reconnect
                and session.preferences_configured
                and key not in self._cancelled_intents
            ):
                self._schedule_retry(session, reason="transport_lost")
            return
        if not isinstance(result, Mapping):
            # A boolean health callback is still useful evidence of a live
            # channel, but carries no GPS or transport metadata to claim.
            clearable = self._clearable_health_state(session)
            health_changes: dict[str, Any] = {
                "connected": True,
                "connected_since_unix": session.connected_since_unix or _now(self._clock),
                "heartbeat_state": "alive",
                "heartbeat_last_probe_unix": probe_started_wall,
                "heartbeat_last_success_unix": _now(self._clock),
                "heartbeat_latency_ms": latency_ms,
                "heartbeat_missed": 0,
                "heartbeat_transport_alive": True,
                "heartbeat_error_cause": None,
                "waiting_reason": (
                    "gps_verification_pending"
                    if session.gps_ready is not True
                    else None
                ),
            }
            for name, value in clearable.items():
                health_changes.setdefault(name, value)
            self._touch(
                session,
                **health_changes,
            )
            self._health_failures.pop(key, None)
            self._maybe_reset_stable_recovery(session)
            return
        transport = result.get("transport") or result.get("connection_type")
        if transport:
            value = str(transport).casefold()
            transport = "Network" if value in {"wifi", "network", "wireless"} else "USB" if value in {"usb", "wired"} else str(transport)
        gps = result.get("gps_ready")
        changes: dict[str, Any] = {
            "connected": result.get("connected", result.get("ready", True)) is not False,
            "heartbeat_state": "alive",
            "heartbeat_last_probe_unix": result.get("heartbeat_last_probe_unix") or probe_started_wall,
            "heartbeat_last_success_unix": result.get("heartbeat_last_success_unix") or _now(self._clock),
            "heartbeat_latency_ms": result.get("heartbeat_latency_ms") if result.get("heartbeat_latency_ms") is not None else latency_ms,
            "heartbeat_missed": 0,
            "heartbeat_probe": str(result.get("heartbeat_probe") or session.heartbeat_probe),
            "heartbeat_transport_alive": result.get("heartbeat_transport_alive") is not False,
            "heartbeat_error_cause": None,
        }
        if changes["connected"] and session.connected_since_unix is None:
            changes["connected_since_unix"] = _now(self._clock)
        # ``last_success_unix`` means a real location ACK, not a TCP/worker
        # health poll.  Leave it untouched when the channel is merely alive.
        health_last_success = result.get(
            "last_success_unix",
            result.get("last_location_success_unix"),
        )
        if health_last_success is not None:
            changes["last_success_unix"] = health_last_success
        if transport:
            changes["transport"] = transport
        if isinstance(gps, bool):
            changes["gps_ready"] = gps
            changes["waiting_reason"] = (
                None if gps else "gps_verification_pending"
            )
        # Only a complete successful health response may retire a stale
        # health/reconnect error.  Pairing, Developer Mode, disabled, and
        # other explicit action codes are intentionally outside this set.
        clearable = self._clearable_health_state(session)
        for name, value in clearable.items():
            changes.setdefault(name, value)
        self._touch(session, **changes)
        self._health_failures.pop(key, None)
        self._maybe_reset_stable_recovery(session)

    def _schedule_retry(
        self,
        session: WifiSession,
        *,
        reason: str,
        phase: str = "waiting_device",
    ) -> bool:
        """Queue one bounded retry, returning false when the circuit is open.

        The operation itself claims a recovery slot in ``connect``.  This
        method only schedules the next slot, so repeated health ticks cannot
        consume several attempts while a single backoff is pending.
        """

        key = _key(session.udid)
        self._start_recovery_budget(session, reason="recovery_started")
        if self._recovery_exhausted(session):
            self._trip_recovery_budget(session, reason="reconnect_exhausted")
            return False
        count = max(0, int(session._recovery_attempts))
        index = min(max(0, count - 1), len(self.retry_backoff) - 1)
        delay = max(0.0, float(self.retry_backoff[index]))
        # A zero-delay callback loop can starve the API when a phone is gone;
        # keep automatic retries bounded by at least one event-loop tick.
        delay = max(0.05, delay)
        remaining = self._recovery_remaining_seconds(session)
        if remaining is not None and remaining <= delay:
            # There is no safe time left for another operation in this
            # window.  Park it now instead of scheduling a retry that would
            # expire and silently open a fresh round.
            self._trip_recovery_budget(session, reason="recovery_deadline")
            return False
        self._touch(
            session,
            phase=phase if phase in WIFI_SESSION_PHASES else "waiting_device",
            code=reason,
            message=reason,
            connected=False,
            transport=None,
            waiting_reason=self._waiting_reason_for(reason),
            next_retry_at=_now(self._clock) + delay,
            next_probe_at=None,
            heartbeat_state="lost",
            heartbeat_latency_ms=None,
        )
        return True

    def _network_recovery_allowed(self, key: str, session: WifiSession) -> bool:
        """Whether a network event may re-arm this session automatically."""

        return bool(
            session.enabled
            and session.auto_reconnect
            and session.preferences_configured
            and session.preferred_transport != "usb"
            and key not in self._cancelled_intents
        )

    def has_pending_operation(self, udid: str) -> bool:
        task = self._tasks.get(_key(udid))
        return task is not None and not task.done()

    @staticmethod
    def _has_healthy_usb(session: WifiSession) -> bool:
        """Whether the current session/inventory proves a usable USB path."""

        return bool(
            session.enabled
            and session.connected
            and str(session.transport or "").casefold() == "usb"
        )

    def allows_legacy_recovery(self, udid: str) -> bool:
        """Return whether a legacy watchdog may start work for this UDID.

        New API integration can call this before running its historical
        reconnect loop.  A manager-owned operation or explicit cancellation
        blocks the old owner, preventing duplicate workers and resurrection
        after a user-disabled/cancelled session.
        """

        key = _key(udid)
        session = self._sessions.get(key)
        if session is None:
            return True
        if not session.enabled or not session.auto_reconnect or key in self._cancelled_intents:
            return False
        # A legacy watchdog must not turn an exhausted managed session into a
        # fourth reconnect loop.  ``request_managed_wifi_recovery`` still
        # owns the event and can deliberately park this state for the user.
        if self._recovery_exhausted(session):
            return False
        return not self.has_pending_operation(udid)

    def enabled_udids(self, udids: Iterable[str] | None = None) -> list[str]:
        """Filter a group target list using the persisted user intent."""

        values = udids if udids is not None else (item.udid for item in self._sessions.values())
        return [
            str(udid)
            for udid in values
            if (self._sessions.get(_key(udid)) is None or self._sessions[_key(udid)].enabled)
        ]

    # ------------------------------------------------------------------
    # Endpoint and callback adaptation
    # ------------------------------------------------------------------

    @staticmethod
    def _normalise_endpoint(raw: Any, *, source: str = "discovered") -> dict[str, Any] | None:
        if isinstance(raw, Mapping):
            ip = raw.get("ip") or raw.get("ipv4") or raw.get("address")
            port = raw.get("port")
            ports = raw.get("ports") or []
            candidate_udid = raw.get("udid") or raw.get("device_udid")
            values = dict(raw)
        elif isinstance(raw, (tuple, list)) and raw:
            ip = raw[0]
            port = raw[1] if len(raw) > 1 else None
            ports = raw[2] if len(raw) > 2 else []
            candidate_udid = None
            values = {}
        else:
            ip = raw
            port = None
            ports = []
            candidate_udid = None
            values = {}
        ip_text = str(ip or "").strip()
        if not ip_text:
            return None
        normal_ports: list[int] = []
        for value in [port, *(ports if isinstance(ports, Sequence) and not isinstance(ports, (str, bytes)) else [])]:
            valid = _valid_port(value)
            if valid is not None and valid not in normal_ports:
                normal_ports.append(valid)
        if not normal_ports:
            normal_ports = [DEFAULT_PORT]
        result: dict[str, Any] = {
            "ip": ip_text,
            "port": normal_ports[0],
            "ports": normal_ports,
            "source": str(values.get("source") or source),
        }
        if candidate_udid:
            result["udid"] = str(candidate_udid)
        return result

    @classmethod
    def _normalise_endpoints(cls, values: Any, *, source: str) -> list[dict[str, Any]]:
        if isinstance(values, Mapping):
            values = values.get("devices") or values.get("endpoints") or [values]
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            values = [values]
        result: list[dict[str, Any]] = []
        seen: set[tuple[str, tuple[int, ...]]] = set()
        for raw in values:
            endpoint = cls._normalise_endpoint(raw, source=source)
            if endpoint is None:
                continue
            identity = (
                endpoint["ip"],
                tuple(endpoint.get("ports") or [endpoint["port"]]),
            )
            if identity in seen:
                continue
            seen.add(identity)
            result.append(endpoint)
        return result

    def _remote_endpoints(self, endpoints: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """A saved phone address can become this Mac's address after DHCP.

        Filter against the current network context before charging an attempt.
        The transport adapter also checks OS addresses when context is absent.
        """
        local_ip = self._network.get("ipv4")
        if not local_ip:
            return endpoints
        return [endpoint for endpoint in endpoints if endpoint["ip"] != local_ip]

    def _request_endpoints(self, request: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
        values: list[Any] = []
        ip = request.get("ip") or request.get("ipv4")
        if ip:
            values.append(
                {
                    "ip": ip,
                    "port": request.get("port"),
                    "ports": request.get("ports") or [],
                    "source": "saved",
                }
            )
        values.extend(self._saved_hints.get(key, []))
        return self._normalise_endpoints(values, source="saved")

    async def _saved_callback_endpoints(self, session: WifiSession) -> list[dict[str, Any]]:
        if self.saved_endpoint_callback is None:
            return []
        result = await _invoke(
            self.saved_endpoint_callback,
            {"udid": session.udid, "session": session},
            (session.udid, session),
            aliases={"device_id": "udid", "target": "session"},
        )
        return self._normalise_endpoints(result, source="saved")

    async def _discover_endpoints(
        self, session: WifiSession, *, fallback: bool = False
    ) -> list[dict[str, Any]]:
        callback = self.discover_fallback_callback if fallback else self.discover_callback
        if callback is None:
            return []
        result = await _invoke(
            callback,
            {
                "udid": session.udid,
                "session": session,
                "network": dict(self._network),
            },
            (session, dict(self._network)),
            aliases={"device_id": "udid", "state": "session", "network_state": "network"},
        )
        return self._normalise_endpoints(result, source="discovered")

    async def _connect_endpoint(self, session: WifiSession, endpoint: dict[str, Any]) -> Any:
        if self.connect_callback is None:
            raise WifiSessionError(
                "WiFi connector is not configured",
                code="connector_unavailable",
            )
        return await _invoke(
            self.connect_callback,
            {
                "udid": session.udid,
                "endpoint": endpoint,
                "session": session,
                "network": dict(self._network),
            },
            (session.udid, endpoint, session),
            aliases={"device_id": "udid", "target": "endpoint", "candidate": "endpoint", "state": "session"},
        )

    async def _health(self, session: WifiSession, result: Any) -> Any:
        if self.health_callback is None:
            return None
        return await _invoke(
            self.health_callback,
            {"udid": session.udid, "session": session, "result": result, "channel": result},
            (session.udid, session, result),
            aliases={"device_id": "udid", "state": "session", "channel": "result", "connection": "result"},
        )

    @staticmethod
    def _is_success(result: Any) -> bool:
        if result is None or result is False:
            return False
        if isinstance(result, Mapping):
            if result.get("ok") is False or result.get("success") is False:
                return False
            if result.get("connected") is False and result.get("verified") is False:
                return False
        return True

    @staticmethod
    def _verified_result(result: Any) -> bool:
        if isinstance(result, Mapping):
            if result.get("verified") is False:
                return False
            return bool(result.get("verified", True))
        value = getattr(result, "verified", None)
        return value is not False

    def _failure(self, exc: BaseException, *, endpoint: Mapping[str, Any]) -> WifiSessionError:
        code = str(getattr(exc, "code", "") or "connect_failed")
        verified_target = bool(getattr(exc, "verified_target", False))
        if code == "connect_failed":
            text = str(exc).casefold()
            if "developer mode" in text or "amfi" in text:
                code = "developer_mode_required"
            elif "ddi" in text or "developer disk image" in text:
                code = "ddi_not_mounted"
            elif "pair record" in text or "pairing" in text or "trust this computer" in text:
                code = "pairing_invalid"
            elif "no device" in text or "not found" in text:
                code = "waiting_device"
        return WifiSessionError(
            str(exc) or "WiFi connection failed",
            code=code,
            verified_target=verified_target,
        )

    async def _discard_result(
        self,
        session: WifiSession,
        endpoint: Mapping[str, Any],
        result: Any,
        *,
        operation_id: str | None = None,
        generation: int | None = None,
    ) -> None:
        if self.disconnect_callback is None or result is None or result is False:
            return
        key = _key(session.udid)
        # No current cleanup token means a replacement operation has already
        # revoked the stale owner's authority.  Never fall back to a bare
        # UDID disconnect: that could remove the replacement channel.
        if not self._cleanup_tokens.get(key):
            return
        if self._cleanup_tasks.get(key) is not None:
            # cancel()/disable may already be draining this channel.  One
            # tokenised cleanup is enough and avoids racing two disconnects.
            return
        try:
            await self._disconnect_owned(
                key=key,
                session=session,
                operation_id=operation_id,
                generation=int(generation if generation is not None else session.generation),
                reason="stale_operation",
                endpoint=endpoint,
                result=result,
            )
        except Exception:
            logger.debug("failed to discard stale WiFi result for %s", _short(session.udid), exc_info=True)

    # ------------------------------------------------------------------
    # Operation state machine
    # ------------------------------------------------------------------

    def _owner_current(self, key: str, operation_id: str, generation: int, epoch: int) -> bool:
        session = self._sessions.get(key)
        return bool(
            session is not None
            and session.operation_id == operation_id
            and session.generation == generation
            and self._operation_epochs.get(key) == epoch
            and self._network_epoch == epoch
            and session.enabled
        )

    def _invalidate(
        self,
        key: str,
        *,
        phase: str,
        code: str,
        message: str,
    ) -> None:
        session = self._sessions.get(key)
        if session is None:
            return
        session.generation += 1
        self._operation_epochs[key] = self._network_epoch
        self._touch(
            session,
            phase=phase if phase in WIFI_SESSION_PHASES else "cancelled",
            code=code,
            message=message,
            connected=False,
            transport=None,
            connected_since_unix=None,
            next_retry_at=None,
            next_probe_at=None,
            waiting_reason=None,
            operation_id=session.operation_id,
            heartbeat_state="off" if phase == "disabled" else "lost",
            heartbeat_latency_ms=None,
        )

    async def _set_owned(
        self,
        key: str,
        operation_id: str,
        generation: int,
        epoch: int,
        **changes: Any,
    ) -> bool:
        if not self._owner_current(key, operation_id, generation, epoch):
            return False
        session = self._sessions[key]
        self._touch(session, **changes)
        return True

    async def _route_active(self, session: WifiSession) -> bool:
        if self.route_active_callback is None:
            return False
        value = await _invoke(
            self.route_active_callback,
            {"udid": session.udid, "session": session},
            (session.udid, session),
            aliases={"device_id": "udid", "state": "session"},
        )
        if isinstance(value, Mapping):
            return bool(value.get("active") or value.get("running"))
        return bool(value)

    async def _pause_route(self, session: WifiSession) -> Any:
        if self.pause_route_callback is None:
            return None
        return await _invoke(
            self.pause_route_callback,
            {"udid": session.udid, "session": session},
            (session.udid, session),
            aliases={"device_id": "udid", "state": "session"},
        )

    async def _resume_route(
        self,
        session: WifiSession,
        snapshot: Any,
        *,
        success: bool,
    ) -> None:
        if self.resume_route_callback is None:
            return
        await _invoke(
            self.resume_route_callback,
            {
                "udid": session.udid,
                "session": session,
                "snapshot": snapshot,
                "success": success,
            },
            (session.udid, snapshot, session),
            aliases={"device_id": "udid", "state": "session", "ok": "success"},
        )

    async def _repair_or_action(
        self,
        session: WifiSession,
        error: WifiSessionError,
    ) -> bool:
        """Return True when caller should retry after a repair."""

        if error.code == "pairing_invalid":
            if not error.verified_target:
                return False
            if self.usb_repair_callback is None:
                return False
            result = await _invoke(
                self.usb_repair_callback,
                {"udid": session.udid, "session": session, "error": error},
                (session.udid, session, error),
                aliases={"device_id": "udid", "state": "session", "exc": "error"},
            )
            return result is not False
        if error.code == "ddi_not_mounted" and self.ddi_mount_callback is not None:
            result = await _invoke(
                self.ddi_mount_callback,
                {"udid": session.udid, "session": session, "error": error},
                (session.udid, session, error),
                aliases={"device_id": "udid", "state": "session", "exc": "error"},
            )
            return result is not False
        if error.code == "developer_mode_required":
            # Revealing the toggle is safe and does not itself enable
            # Developer Mode.  The phone owner still has to confirm the
            # Settings action and reboot, so the caller remains
            # ``action_required`` after this callback returns.
            if self.reveal_developer_mode_callback is not None:
                await _invoke(
                    self.reveal_developer_mode_callback,
                    {"udid": session.udid, "session": session, "error": error},
                    (session.udid, session, error),
                    aliases={"device_id": "udid", "state": "session", "exc": "error"},
                )
            return False
        return False

    async def _try_endpoint(
        self,
        *,
        key: str,
        session: WifiSession,
        endpoint: dict[str, Any],
        operation_id: str,
        generation: int,
        epoch: int,
        attempt: int,
    ) -> tuple[bool, Any, WifiSessionError | None]:
        if not self._owner_current(key, operation_id, generation, epoch):
            return False, None, WifiSessionError("stale operation", code="stale_operation")
        await self._set_owned(
            key,
            operation_id,
            generation,
            epoch,
            phase="connecting",
            attempt=attempt,
            attempted_ip=endpoint.get("ip"),
            next_retry_at=None,
            code=None,
            message=None,
        )
        result: Any = None
        try:
            result = await self._connect_endpoint(session, endpoint)
            if not self._is_success(result) or not self._verified_result(result):
                raise WifiSessionError(
                    "WiFi channel did not provide verified identity",
                    code="channel_unverified",
                    verified_target=False,
                )
            returned_udid = _identity_from(result)
            if returned_udid and _key(returned_udid) != key:
                raise WifiSessionError(
                    "WiFi endpoint belongs to a different device",
                    code="identity_mismatch",
                    verified_target=False,
                )
            if not self._owner_current(key, operation_id, generation, epoch):
                await self._discard_result(
                    session,
                    endpoint,
                    result,
                    operation_id=operation_id,
                    generation=generation,
                )
                return False, None, WifiSessionError("stale operation", code="stale_operation")

            await self._set_owned(
                key,
                operation_id,
                generation,
                epoch,
                phase="verifying",
            )
            # Verification must terminate even if a worker command queue is
            # wedged.  A bounded timeout leaves the session failed/waiting
            # rather than permanently exposing ``verifying`` to the poller.
            health = await asyncio.wait_for(
                self._health(session, result),
                timeout=self.health_timeout,
            )
            if health is False or (isinstance(health, Mapping) and health.get("ready") is False):
                raise WifiSessionError(
                    "WiFi channel health verification failed",
                    code="channel_unhealthy",
                    verified_target=True,
                )
            if not self._owner_current(key, operation_id, generation, epoch):
                await self._discard_result(
                    session,
                    endpoint,
                    result,
                    operation_id=operation_id,
                    generation=generation,
                )
                return False, None, WifiSessionError("stale operation", code="stale_operation")
            if isinstance(result, Mapping) and isinstance(health, Mapping):
                # Keep health/GPS evidence alongside the connector identity
                # proof so the final state does not regress to
                # ``gps_ready=false`` merely because the connector response
                # did not carry telemetry fields.
                result = {**result, **dict(health)}
            return True, result, None
        except asyncio.CancelledError:
            # The cancellation invalidates ownership before this task is
            # cancelled.  Do not turn it into a user-visible failure.
            raise
        except BaseException as exc:
            if isinstance(exc, WifiSessionError):
                error = exc
            else:
                error = self._failure(exc, endpoint=endpoint)
            return False, result, error

    async def _run(
        self,
        *,
        key: str,
        operation_id: str,
        generation: int,
        epoch: int,
        request: Mapping[str, Any],
    ) -> None:
        session = self._sessions[key]
        paused_snapshot: Any = None
        route_paused = False
        handoff_succeeded = False
        last_error: WifiSessionError | None = None
        try:
            if not self._owner_current(key, operation_id, generation, epoch):
                return
            await self._set_owned(key, operation_id, generation, epoch, phase="checking")

            if await self._await_with_recovery_deadline(
                self._route_active(session), request, session=session
            ):
                if not bool(request.get("pause_route")):
                    await self._set_owned(
                        key,
                        operation_id,
                        generation,
                        epoch,
                        phase="action_required",
                        code="route_active",
                        message="route is active; pause_route is required before changing transport",
                        connected=False,
                    )
                    return
                paused_snapshot = await self._await_with_recovery_deadline(
                    self._pause_route(session), request, session=session
                )
                if isinstance(paused_snapshot, Mapping) and paused_snapshot.get("switch_blocked"):
                    blocked = paused_snapshot.get("group_switch") or {}
                    await self._set_owned(
                        key,
                        operation_id,
                        generation,
                        epoch,
                        phase="action_required",
                        code=str(blocked.get("code") or "transport_switch_blocked"),
                        message=str(
                            blocked.get("reason")
                            or "group transport switch is currently blocked"
                        ),
                        connected=False,
                    )
                    return
                route_paused = True

            endpoints = self._request_endpoints(request, key)
            callback_saved = await self._await_with_recovery_deadline(
                self._saved_callback_endpoints(session), request, session=session
            )
            endpoints.extend(callback_saved)
            endpoints = self._remote_endpoints(
                self._normalise_endpoints(endpoints, source="saved")
            )
            # A saved endpoint gets one bounded attempt before discovery.  A
            # stale DHCP address cannot consume every retry budget while a
            # current Bonjour candidate waits behind it.
            saved_limit = min(1, len(endpoints))
            attempt = 0
            attempted: set[tuple[str, tuple[int, ...]]] = set()
            for endpoint in endpoints[:saved_limit]:
                if attempt >= session.max_attempts:
                    break
                attempt += 1
                attempted.add((endpoint["ip"], tuple(endpoint.get("ports") or [])))
                ok, result, error = await self._await_with_recovery_deadline(
                    self._try_endpoint(
                        key=key,
                        session=session,
                        endpoint=endpoint,
                        operation_id=operation_id,
                        generation=generation,
                        epoch=epoch,
                        attempt=attempt,
                    ),
                    request,
                    session=session,
                )
                if ok:
                    await self._await_with_recovery_deadline(
                        self._finish_success(
                            key=key,
                            session=session,
                            operation_id=operation_id,
                            generation=generation,
                            epoch=epoch,
                            endpoint=endpoint,
                            result=result,
                            attempt=attempt,
                            auto_recovery=bool(request.get("_auto_recovery")),
                        ),
                        request,
                        session=session,
                    )
                    handoff_succeeded = True
                    return
                last_error = error
                if error is not None and await self._await_with_recovery_deadline(
                    self._repair_or_action(session, error), request, session=session
                ):
                    # Retry the same verified target after an explicit DDI /
                    # USB repair, subject to the operation budget.
                    continue

            if not self._owner_current(key, operation_id, generation, epoch):
                return
            # Try fresh advertisements before paying for subnet/port scanning.
            # A wrong-phone advertisement must not permanently hide fallback.
            # Deduplicate only attempted/queued candidates, not all saved hints.
            known = set(attempted)
            for fallback in (False, True):
                if fallback and (
                    self.discover_fallback_callback is None or attempt >= session.max_attempts
                ):
                    break
                if not self._owner_current(key, operation_id, generation, epoch):
                    return
                await self._set_owned(key, operation_id, generation, epoch, phase="discovering")
                discovered = await self._await_with_recovery_deadline(
                    self._discover_endpoints(session, fallback=fallback), request, session=session
                )
                candidates: list[dict[str, Any]] = []
                for endpoint in self._remote_endpoints(discovered):
                    identity = (endpoint["ip"], tuple(endpoint.get("ports") or []))
                    if identity not in known:
                        known.add(identity)
                        candidates.append(endpoint)

                for endpoint in candidates:
                    if attempt >= session.max_attempts:
                        break
                    attempt += 1
                    ok, result, error = await self._await_with_recovery_deadline(
                        self._try_endpoint(
                            key=key,
                            session=session,
                            endpoint=endpoint,
                            operation_id=operation_id,
                            generation=generation,
                            epoch=epoch,
                            attempt=attempt,
                        ),
                        request,
                        session=session,
                    )
                    if ok:
                        await self._await_with_recovery_deadline(
                            self._finish_success(
                                key=key,
                                session=session,
                                operation_id=operation_id,
                                generation=generation,
                                epoch=epoch,
                                endpoint=endpoint,
                                result=result,
                                attempt=attempt,
                                auto_recovery=bool(request.get("_auto_recovery")),
                            ),
                            request,
                            session=session,
                        )
                        handoff_succeeded = True
                        return
                    last_error = error
                    if error is not None and await self._await_with_recovery_deadline(
                        self._repair_or_action(session, error), request, session=session
                    ):
                        continue
                    if error is not None and error.code in {"developer_mode_required", "ddi_not_mounted"}:
                        await self._set_owned(
                            key,
                            operation_id,
                            generation,
                            epoch,
                            phase="action_required",
                            code=error.code,
                            message=str(error),
                            waiting_reason=self._waiting_reason_for(error.code),
                        )
                        return
            if not self._owner_current(key, operation_id, generation, epoch):
                return
            if last_error is None:
                last_error = WifiSessionError(
                    "No verified WiFi endpoint found",
                    code="waiting_device",
                )
            needs_action = last_error.code in {"developer_mode_required", "ddi_not_mounted"}
            # A verified target with an invalid pair record is actionable
            # even when no USB repair callback was injected (for example,
            # the read-only desktop adapter).  An unverified candidate with
            # the same error remains an ordinary failed attempt.
            if last_error.code == "pairing_invalid" and last_error.verified_target:
                needs_action = True
            phase = "action_required" if needs_action else "failed"
            auto_recovery = bool(request.get("_auto_recovery"))
            if auto_recovery and last_error.code != "stale_operation":
                self._record_reconnect_failure(session, reason=last_error.code)
            retry_scheduled = False
            if (
                not needs_action
                and session.enabled
                and session.auto_reconnect
                and session.preferences_configured
                and key not in self._cancelled_intents
                and last_error.code in {
                    "waiting_device",
                    "network_unreachable",
                    "tunnel_spawn_failed",
                    "connect_failed",
                    "connector_unavailable",
                }
            ):
                retry_scheduled = self._schedule_retry(session, reason=last_error.code)
                phase = "waiting_device"
            final_code = last_error.code
            final_message = str(last_error)
            if phase == "action_required":
                waiting_reason = self._waiting_reason_for(last_error.code)
            elif phase == "waiting_device":
                waiting_reason = self._waiting_reason_for(
                    "reconnect_exhausted" if not retry_scheduled else last_error.code
                )
                if not retry_scheduled:
                    final_code = "reconnect_exhausted"
                    final_message = "Automatic Wi-Fi recovery attempts exhausted"
            else:
                waiting_reason = None
            await self._set_owned(
                key,
                operation_id,
                generation,
                epoch,
                phase=phase,
                code=final_code,
                message=final_message,
                connected=False,
                transport=None,
                next_retry_at=session.next_retry_at if phase == "waiting_device" else None,
                next_probe_at=None,
                waiting_reason=waiting_reason,
            )
        except asyncio.CancelledError:
            # cancel()/network() has already committed the externally visible
            # cancelled state.  Never let a task cancellation revive it.
            return
        except Exception as exc:
            if str(getattr(exc, "code", "")) == "recovery_deadline":
                logger.debug(
                    "WiFi session %s recovery deadline expired",
                    _short(session.udid),
                )
            else:
                logger.warning(
                    "WiFi session %s operation failed: %s",
                    _short(session.udid),
                    exc,
                    exc_info=True,
                )
            if self._owner_current(key, operation_id, generation, epoch):
                error_code = str(getattr(exc, "code", "connect_failed"))
                blocked = error_code in {"route_pause_failed", "transport_switch_blocked"}
                auto_recovery = bool(request.get("_auto_recovery"))
                retry_scheduled = False
                if (
                    not blocked
                    and session.enabled
                    and session.auto_reconnect
                    and session.preferences_configured
                    and key not in self._cancelled_intents
                ):
                    if auto_recovery and error_code != "stale_operation":
                        self._record_reconnect_failure(session, reason=error_code)
                    retry_scheduled = self._schedule_retry(
                        session,
                        reason=error_code,
                    )
                phase = "action_required" if blocked else (
                    "waiting_device" if retry_scheduled else (
                        "waiting_device"
                        if auto_recovery and session.auto_reconnect and session.preferences_configured
                        else "failed"
                    )
                )
                final_code = error_code
                final_message = str(exc)
                if phase == "waiting_device" and not retry_scheduled:
                    self._trip_recovery_budget(session)
                    final_code = "reconnect_exhausted"
                    final_message = "Automatic Wi-Fi recovery attempts exhausted"
                await self._set_owned(
                    key,
                    operation_id,
                    generation,
                    epoch,
                    phase=phase,
                    code=final_code,
                    message=final_message,
                    connected=False,
                    transport=None,
                    next_retry_at=session.next_retry_at if phase == "waiting_device" else None,
                    next_probe_at=None,
                    waiting_reason=(
                        self._waiting_reason_for(final_code)
                        if phase in {"waiting_device", "action_required"}
                        else None
                    ),
                )
        finally:
            if route_paused:
                try:
                    await self._await_with_recovery_deadline(
                        self._resume_route(
                            session,
                            paused_snapshot,
                            success=handoff_succeeded,
                        ),
                        request,
                        session=session,
                    )
                except Exception:
                    logger.warning("route resume after WiFi handoff failed for %s", _short(session.udid), exc_info=True)
            current = self._tasks.get(key)
            if current is asyncio.current_task():
                self._tasks.pop(key, None)
                self._cancel_events.pop(key, None)

    async def _finish_success(
        self,
        *,
        key: str,
        session: WifiSession,
        operation_id: str,
        generation: int,
        epoch: int,
        endpoint: Mapping[str, Any],
        result: Any,
        attempt: int,
        auto_recovery: bool = False,
    ) -> None:
        if not self._owner_current(key, operation_id, generation, epoch):
            await self._discard_result(
                session,
                endpoint,
                result,
                operation_id=operation_id,
                generation=generation,
            )
            return
        result_ip = _field(result, "verified_ip", "ip", "address", default=None)
        result_port = _valid_port(_field(result, "port", "remote_port", default=None))
        if result_port is None:
            result_port = _valid_port(endpoint.get("port"))
        transport = str(_field(result, "transport", "connection_type", default="Network") or "Network").casefold()
        if transport in {"network", "wireless", "wifi"}:
            transport = "Network"
        elif transport in {"usb", "wired"}:
            transport = "USB"
        else:
            # Keep the transport explicit in the public contract.  A
            # connector may use an internal label, but an empty/unknown
            # value must not look like a verified USB or Network route.
            transport = str(_field(result, "transport", "connection_type", default="Network") or "Network")
        gps = _field(result, "gps_ready", "location_verified", default=None)
        if not isinstance(gps, bool) and self.gps_verify_callback is not None:
            gps = await _invoke(
                self.gps_verify_callback,
                {"udid": session.udid, "session": session, "result": result},
                (session.udid, session, result),
                aliases={"device_id": "udid", "state": "session", "channel": "result"},
            )
        last_success = _field(
            result,
            "last_success_unix",
            "last_location_success_unix",
            "gps_success_unix",
            default=None,
        )
        if not isinstance(last_success, (int, float)):
            last_success = None
        if not isinstance(gps, bool):
            # Connected transport is proven, but GPS readiness is not.  In
            # particular, never send an arbitrary coordinate as a probe.
            gps = False
        verified_ip = _valid_ip(result_ip) or _valid_ip(endpoint.get("ip"))
        await self._set_owned(
            key,
            operation_id,
            generation,
            epoch,
            phase="ready",
            attempt=attempt,
            connected=True,
            transport=transport,
            connected_since_unix=_now(self._clock),
            verified_ip=verified_ip,
            attempted_ip=session.attempted_ip or endpoint.get("ip"),
            port=result_port,
            gps_ready=gps,
            code=None,
            message=None,
            # A handshake is not a GPS write.  Only an explicit location ACK
            # timestamp may populate the frontend's "last GPS success" age.
            last_success_unix=float(last_success) if last_success is not None else None,
            next_retry_at=None,
            next_probe_at=None,
            waiting_reason=(
                None if gps is True else "gps_verification_pending"
            ),
            heartbeat_state="checking",
            heartbeat_last_probe_unix=None,
            heartbeat_last_success_unix=None,
            heartbeat_latency_ms=None,
            heartbeat_missed=0,
            heartbeat_interval_seconds=self.transport_heartbeat_interval,
            heartbeat_probe="rsd_get_date" if transport == "Network" else "worker_ipc",
            heartbeat_transport_alive=None,
            heartbeat_error_cause=None,
        )
        self._saved_hints[key] = [
            {
                "ip": verified_ip,
                "port": result_port,
                "source": "verified",
            }
        ] if verified_ip and result_port else self._saved_hints.get(key, [])
        self._health_failures.pop(key, None)
        self._cancelled_intents.discard(key)
        self._network_recovery_intents.discard(key)
        if auto_recovery:
            session._recovery_success_mono = self._monotonic_now()
            session._recovery_success_wall = _now(self._clock)
            session.reconnect_success_count = max(
                0, int(session.reconnect_success_count)
            ) + 1
            self._record_event(session, phase="ready", reason="reconnect_success")
        self._persist()

    # ------------------------------------------------------------------
    # Public API methods
    # ------------------------------------------------------------------

    async def connect(self, request: Mapping[str, Any] | Any) -> dict[str, Any]:
        """Schedule a connect/recovery operation and return immediately."""

        if isinstance(request, str):
            request = {"udid": request}
        elif hasattr(request, "model_dump"):
            request = request.model_dump(exclude_none=True)
        elif not isinstance(request, Mapping):
            request = dict(vars(request))
        request = dict(request)
        udid = str(request.get("udid") or "").strip()
        if not udid:
            raise ValueError("udid is required")
        key = _key(udid)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            # A prior cancel/disable may still be unwinding a bounded
            # disconnect callback.  Serialize the normal fast path with it,
            # then revoke its token before a replacement channel starts.
            await self._wait_previous_cleanup(key)
            self._cleanup_tokens.pop(key, None)
            session = self._ensure_session(udid, name=request.get("name"))
            if not session.enabled:
                self._touch(
                    session,
                    phase="disabled",
                    connected=False,
                    transport=None,
                    next_retry_at=None,
                    heartbeat_state="off",
                    heartbeat_latency_ms=None,
                )
                return session.to_dict()
            manual = bool(request.get("manual") or request.get("force_wifi"))
            if manual:
                # The user explicitly requested a Wi-Fi switch.  This is the
                # one path allowed to override ``auto`` preserving a healthy
                # USB channel; background startup/health retries omit this
                # marker and continue respecting the preference.
                # It is also an explicit user intent, so a newly discovered
                # phone becomes configured and can be retried by the common
                # owner if this first channel later drops.
                self._touch(
                    session,
                    preferred_transport="wifi",
                    preferences_configured=True,
                )
                self._persist()
            if session.preferred_transport == "usb" and not manual:
                if not self._has_healthy_usb(session):
                    self._touch(
                        session,
                        phase="waiting_device",
                        code="usb_preferred",
                        message="USB transport is preferred",
                        connected=False,
                        transport=None,
                        next_retry_at=None,
                    )
                return session.to_dict()
            if session.preferred_transport == "auto" and self._has_healthy_usb(session) and not manual:
                return session.to_dict()
            current = self._tasks.get(key)
            if current is not None and not current.done() and session.operation_id:
                # Same UDID means same owner, regardless of a duplicate click
                # carrying a different stale endpoint hint.
                return session.to_dict()
            auto_recovery = bool(request.get("_auto_recovery")) and not manual
            if auto_recovery and (
                key in self._cancelled_intents
                or not session.auto_reconnect
                or not session.preferences_configured
            ):
                # Internal scheduler/watchdog calls are never user intent.
                # A stale callback must not clear an explicit cancel, opt-out,
                # or the unconfigured-inventory fence by starting a task.
                self._touch(
                    session,
                    phase=("disabled" if not session.enabled else "cancelled"),
                    code=("disabled" if not session.enabled else "cancelled"),
                    message="WiFi automatic recovery is fenced by user intent",
                    connected=False,
                    transport=None,
                    next_retry_at=None,
                    next_probe_at=None,
                    waiting_reason=None,
                )
                return session.to_dict()
            if manual:
                # A user retry is the explicit circuit-breaker reset.  Keep
                # this after duplicate-owner detection so a double click
                # cannot silently grant another recovery round.
                self._clear_recovery_budget(session, reason="manual_retry")
            if auto_recovery and not self._begin_auto_recovery_attempt(
                session,
                reason=str(request.get("recovery_reason") or "reconnect_attempt"),
            ):
                return session.to_dict()
            if auto_recovery:
                # ``asyncio`` uses the loop's monotonic clock for cancellation
                # deadlines.  Keep a private per-operation deadline in the
                # request so a single connector/discovery callback cannot
                # hold the overall 90-second recovery window hostage.
                remaining = self._recovery_remaining_seconds(session)
                if remaining is not None:
                    loop_deadline = asyncio.get_running_loop().time() + remaining
                    prior_deadline = request.get("_recovery_loop_deadline")
                    if prior_deadline is None:
                        request["_recovery_loop_deadline"] = loop_deadline
                    else:
                        try:
                            request["_recovery_loop_deadline"] = min(
                                float(prior_deadline), loop_deadline
                            )
                        except (TypeError, ValueError):
                            request["_recovery_loop_deadline"] = loop_deadline
            operation_id = uuid.uuid4().hex
            session.generation += 1
            generation = session.generation
            epoch = self._network_epoch
            session.operation_id = operation_id
            self._operation_epochs[key] = epoch
            # Private ownership metadata used only to fence a callback that
            # outlives the recovery deadline.  It is intentionally kept out
            # of the public session payload and never passed to transports.
            request["_recovery_owner"] = (key, operation_id, generation, epoch)
            self._cancelled_intents.discard(key)
            self._network_recovery_intents.discard(key)
            self._touch(
                session,
                phase="checking",
                attempt=0,
                max_attempts=self.max_attempts,
                code=None,
                message=None,
                connected=False,
                transport=None,
                connected_since_unix=None,
                attempted_ip=None,
                # A verified endpoint remains a hint for this fresh op until
                # the new channel proves itself.
                verified_ip=None,
                port=None,
                gps_ready=None,
                next_retry_at=None,
                next_probe_at=None,
                waiting_reason=None,
                heartbeat_state="checking",
                heartbeat_last_probe_unix=None,
                heartbeat_last_success_unix=None,
                heartbeat_latency_ms=None,
                heartbeat_missed=0,
                heartbeat_interval_seconds=self.transport_heartbeat_interval,
                heartbeat_probe="rsd_get_date",
                heartbeat_transport_alive=None,
                heartbeat_error_cause=None,
            )
            if request.get("network_signature") is not None:
                session._network_signature = str(request.get("network_signature"))
            event = asyncio.Event()
            self._cancel_events[key] = event
            task = asyncio.create_task(
                self._run(
                    key=key,
                    operation_id=operation_id,
                    generation=generation,
                    epoch=epoch,
                    request=request,
                )
            )
            self._tasks[key] = task
            return session.to_dict()

    async def cancel(self, udid: str, operation_id: str | None = None) -> dict[str, Any] | None:
        key = _key(udid)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            session = self._sessions.get(key)
            if session is None:
                return None
            if operation_id and session.operation_id != operation_id:
                return session.to_dict()
            self._cancelled_intents.add(key)
            self._network_recovery_intents.discard(key)
            was_connected = bool(session.connected)
            old_operation_id = session.operation_id
            old_generation = session.generation
            self._reserve_cleanup_token(key)
            self._invalidate(
                key,
                phase="cancelled",
                code="cancelled",
                message="WiFi operation cancelled",
            )
            task = self._tasks.get(key)
            # Detach the owner immediately.  A follow-up connect in the same
            # event-loop turn must be able to obtain a fresh operation id;
            # the cancelled task's finally block checks identity and cannot
            # remove that replacement.
            self._tasks.pop(key, None)
            self._cancel_events.pop(key, None)
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(
                        asyncio.shield(task),
                        timeout=self.disconnect_timeout,
                    )
            if was_connected and self.disconnect_callback is not None:
                await self._disconnect_owned(
                    key=key,
                    session=session,
                    operation_id=old_operation_id,
                    generation=old_generation,
                    reason="cancelled",
                )
            return session.to_dict()

    def _resolve_membership_coordinator(self) -> Any | None:
        """Return the route coordinator without importing ``main`` early."""

        if self.membership_coordinator is not None:
            return self.membership_coordinator
        try:
            from main import app_state
        except (ImportError, AttributeError):
            return None
        return (
            getattr(app_state, "group_sync", None)
            or getattr(app_state, "group_sync_coordinator", None)
        )

    async def _guard_membership_preference(
        self,
        session: WifiSession,
        enabled: bool,
    ) -> None:
        """Authorize an enabled/rest change before mutating this session.

        The Wi-Fi session is the single write owner for the persisted intent.
        The coordinator validates/updates its process-local membership view;
        callers must not issue a second group-membership request. A refusal
        or an unavailable guard while it advertises an active/frozen route
        fails closed, preventing the two views from diverging mid-route.
        """

        coordinator = self._resolve_membership_coordinator()
        if coordinator is None:
            return
        setter = getattr(coordinator, "set_member_enabled", None)
        if callable(setter):
            try:
                result = setter(
                    session.udid,
                    bool(enabled),
                    resting=not bool(enabled),
                )
                if inspect.isawaitable(result):
                    result = await result
            except Exception as exc:
                raise WifiSessionError(
                    "Group membership could not authorize this preference",
                    code="group_membership_unavailable",
                ) from exc
            if result is False:
                raise WifiSessionError(
                    "Group membership is active; stop the route before changing this device",
                    code="group_active",
                )
            if isinstance(result, Mapping) and result.get("ok") is False:
                reason = str(result.get("reason") or "group_active")
                raise WifiSessionError(
                    str(
                        result.get("message")
                        or "Group membership is active; stop the route before changing this device"
                    ),
                    code=reason,
                )
            if result is None and any(
                bool(getattr(coordinator, name, False))
                for name in (
                    "is_recovering",
                    "has_frozen_group",
                    "holds_route",
                    "blocks_auto_resume",
                )
            ):
                # A coordinator that exposes a setter but returns no result
                # cannot prove that an active/frozen membership change was
                # accepted.  Treat that ambiguity as a refusal.
                raise WifiSessionError(
                    "Group membership is active; stop the route before changing this device",
                    code="group_active",
                )
            return

        # A lightweight embedding/test coordinator may expose only state
        # flags. Refuse the write if it cannot provide the membership CAS.
        if any(
            bool(getattr(coordinator, name, False))
            for name in (
                "is_recovering",
                "has_frozen_group",
                "holds_route",
                "blocks_auto_resume",
            )
        ):
            raise WifiSessionError(
                "Group membership is active; stop the route before changing this device",
                code="group_active",
            )

    async def set_preferences(
        self,
        udid: str,
        *,
        name: str | None = None,
        enabled: bool | None = None,
        auto_reconnect: bool | None = None,
        preferred_transport: str | None = None,
        endpoint_hint: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
        ip: str | None = None,
        port: int | None = None,
        only_if_unconfigured: bool = False,
    ) -> dict[str, Any]:
        """Persist one preference transaction for a UDID.

        ``only_if_unconfigured`` is a migration CAS: a stale renderer may
        seed legacy pin data only while the server still reports this UDID as
        unconfigured. When ``enabled`` is supplied, this method also updates
        the route coordinator's membership view in the same manager-owned
        operation. The renderer should not call the legacy group-membership
        endpoint separately.
        """

        key = _key(udid)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            session = self._ensure_session(udid)
            was_enabled = bool(session.enabled)
            was_auto_reconnect = bool(session.auto_reconnect)
            was_preferred_transport = str(session.preferred_transport or "auto").casefold()
            if only_if_unconfigured and session.preferences_configured:
                return session.to_dict()

            normalized_preferred = None
            if preferred_transport is not None:
                normalized_preferred = str(preferred_transport).casefold()
                if normalized_preferred not in PREFERRED_TRANSPORTS:
                    raise ValueError("preferred_transport must be auto, wifi, or usb")

            if enabled is not None:
                await self._guard_membership_preference(session, bool(enabled))

            changes: dict[str, Any] = {"preferences_configured": True}
            if name:
                changes["name"] = str(name)
            if enabled is not None:
                changes["enabled"] = bool(enabled)
            if auto_reconnect is not None:
                changes["auto_reconnect"] = bool(auto_reconnect)
            if normalized_preferred is not None:
                changes["preferred_transport"] = normalized_preferred
            self._touch(session, **changes)

            if endpoint_hint is not None:
                self._saved_hints[key] = self._normalise_endpoints(endpoint_hint, source="saved")
            elif ip:
                hints = self._normalise_endpoints(
                    [{"ip": ip, "port": port, "source": "saved"}],
                    source="saved",
                )
                if hints:
                    self._saved_hints[key] = hints

            # Commit the disabled intent synchronously before awaiting any
            # cancellation/disconnect work.  If the write fails, keep the
            # in-memory disabled/cancelled state and surface a structured
            # error; a caller must never mistake a best-effort filesystem
            # failure for a durable preference change.
            disable_task: asyncio.Task | None = None
            was_connected = False
            old_operation_id: str | None = None
            old_generation = session.generation
            # Selecting USB is an explicit transport boundary.  Persist the
            # intent and detach any in-flight/connected Wi-Fi owner before
            # returning, otherwise a worker that started a moment earlier
            # can still publish Network and replace the physical USB channel.
            # Keep the cancellation marker until the user explicitly selects
            # Auto or Wi-Fi again; health/startup loops must not re-arm it.
            selecting_usb = normalized_preferred == "usb"
            if selecting_usb:
                self._cancelled_intents.add(key)
                self._network_recovery_intents.discard(key)
                was_connected = bool(
                    session.connected
                    and str(session.transport or "").casefold()
                    in {"network", "wifi", "wireless"}
                )
                old_operation_id = session.operation_id
                old_generation = session.generation
                self._reserve_cleanup_token(key)
                self._invalidate(
                    key,
                    phase="waiting_device",
                    code="usb_preferred",
                    message="USB transport is preferred",
                )
                disable_task = self._tasks.get(key)
                self._tasks.pop(key, None)
                self._cancel_events.pop(key, None)
                if disable_task is not None and not disable_task.done():
                    disable_task.cancel()
            elif not session.enabled:
                self._cancelled_intents.add(key)
                self._network_recovery_intents.discard(key)
                was_connected = bool(session.connected)
                old_operation_id = session.operation_id
                old_generation = session.generation
                self._reserve_cleanup_token(key)
                self._invalidate(
                    key,
                    phase="disabled",
                    code="disabled",
                    message="WiFi auto-connect is disabled",
                )
                disable_task = self._tasks.get(key)
                self._tasks.pop(key, None)
                self._cancel_events.pop(key, None)
                if disable_task is not None and not disable_task.done():
                    # Do not await here: persistence must precede the slow
                    # child shutdown so a process crash cannot restart an
                    # old enabled preference while cleanup is in flight.
                    disable_task.cancel()

            persisted = self._persist()

            if disable_task is not None and not disable_task.done():
                with suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(
                        asyncio.shield(disable_task),
                        timeout=self.disconnect_timeout,
                    )
            if was_connected and self.disconnect_callback is not None:
                await self._disconnect_owned(
                    key=key,
                    session=session,
                    operation_id=old_operation_id,
                    generation=old_generation,
                    reason="usb_preferred" if selecting_usb else "disabled",
                )

            if not persisted:
                raise WifiSessionError(
                    "WiFi preferences could not be saved",
                    code="preferences_save_failed",
                )

            if selecting_usb:
                # Keep the durable USB fence visible even when this call was
                # made while a previous Network operation was still unwinding.
                # A subsequent USB inventory pass will promote the session to
                # ready without ever starting a Wi-Fi worker.
                self._touch(
                    session,
                    phase=("ready" if self._has_healthy_usb(session) else "waiting_device"),
                    code=None if self._has_healthy_usb(session) else "usb_preferred",
                    message=None if self._has_healthy_usb(session) else "USB transport is preferred",
                    connected=self._has_healthy_usb(session),
                    transport="USB" if self._has_healthy_usb(session) else None,
                    next_retry_at=None,
                    next_probe_at=None,
                    waiting_reason=None if self._has_healthy_usb(session) else "waiting_device",
                )
            elif normalized_preferred in {"auto", "wifi"} and was_preferred_transport == "usb":
                # Explicitly leaving USB is a new user intent.  Clear the
                # fence so a subsequent manual/automatic Wi-Fi connect can
                # be scheduled normally.
                self._cancelled_intents.discard(key)
                self._network_recovery_intents.discard(key)
            if session.enabled and session.phase == "disabled":
                # Keep this transition after the durable write.  A failed
                # re-enable remains parked behind the old cancellation
                # intent instead of accidentally reviving an operation.
                self._cancelled_intents.discard(key)
                self._network_recovery_intents.discard(key)
                self._clear_recovery_budget(session, reason="preference_reenabled")
                self._touch(session, phase="idle", code=None, message=None)
            elif (
                session.enabled
                and not was_enabled
            ):
                # Rejoining from a disabled preference is an explicit fresh
                # intent even if a caller restored the phase before this
                # transaction completed.
                self._clear_recovery_budget(session, reason="preference_reenabled")
            elif (
                session.auto_reconnect
                and not was_auto_reconnect
            ):
                # Turning automatic recovery back on is also an explicit
                # user re-arm; it must not inherit an exhausted circuit.
                self._clear_recovery_budget(session, reason="auto_reconnect_enabled")
                if (
                    session.enabled
                    and key not in self._cancelled_intents
                    and session.phase in {"waiting_device", "failed"}
                ):
                    self._touch(
                        session,
                        phase="idle",
                        code=None,
                        message=None,
                        waiting_reason=None,
                        next_retry_at=None,
                    )
            return session.to_dict()

    async def set_network(self, payload: Mapping[str, Any] | Any) -> dict[str, Any]:
        if hasattr(payload, "model_dump"):
            payload = payload.model_dump(exclude_none=True)
        elif not isinstance(payload, Mapping):
            payload = dict(vars(payload))
        payload = dict(payload)
        signature = payload.get("signature") or payload.get("network_signature")
        ipv4 = payload.get("ipv4") or payload.get("ip")
        interface = payload.get("interface") or payload.get("interfaceName")
        raw_cidr = payload.get("cidr")
        raw_subnet = payload.get("subnet")
        cidr: int | None = None
        subnet: str | None = None
        # Electron sends cidr as a number (24), while older clients sometimes
        # sent a string or embedded the prefix in subnet.  Canonicalise both
        # forms before comparing epochs; never build ``ipv4/192.../24``.
        try:
            if raw_cidr is not None and str(raw_cidr).strip().isdigit():
                cidr = int(raw_cidr)
            elif isinstance(raw_cidr, str) and "/" in raw_cidr:
                network = ipaddress.ip_network(raw_cidr, strict=False)
                cidr = int(network.prefixlen)
                subnet = str(network)
        except ValueError:
            cidr = None
        if raw_subnet:
            try:
                subnet_value = str(raw_subnet).strip()
                if "/" in subnet_value:
                    network = ipaddress.ip_network(subnet_value, strict=False)
                    subnet = str(network)
                    cidr = int(network.prefixlen)
                else:
                    subnet = subnet_value
            except ValueError:
                subnet = str(raw_subnet)
        if cidr is not None and not 0 <= cidr <= 32:
            cidr = None
        if cidr is not None and ipv4:
            try:
                network = ipaddress.ip_network(f"{str(ipv4).strip()}/{cidr}", strict=False)
                subnet = str(network)
            except ValueError:
                pass

        raw_changed_at = (
            payload["changedAt"]
            if "changedAt" in payload
            else payload.get("changed_at")
        )
        changed_at = _numeric_timestamp(raw_changed_at)
        client_epoch = _nonnegative_int(payload.get("client_epoch"))
        raw_source = (
            payload.get("source")
            or payload.get("client_id")
            or payload.get("clientId")
            or "default"
        )
        source = str(raw_source).strip() or "default"
        previous_epoch, previous_changed_at = self._network_versions.get(
            source,
            (None, None),
        )
        # Notifications are delivered over an eventually-ordered renderer
        # bridge. Reject an older event before it can invalidate pending
        # operations. A newer client_epoch explicitly permits changedAt to
        # move backwards when Electron has restarted and reset its clock.
        stale = False
        if client_epoch is not None and previous_epoch is not None:
            stale = client_epoch < previous_epoch
            if (
                not stale
                and client_epoch == previous_epoch
                and changed_at is not None
                and previous_changed_at is not None
            ):
                stale = changed_at < previous_changed_at
        elif (
            changed_at is not None
            and previous_changed_at is not None
        ):
            stale = changed_at < previous_changed_at

        if stale:
            return {
                "network_epoch": self._network_epoch,
                **self._network,
                "ignored": True,
                "ignored_reason": "stale_notification",
                "sessions": self.sessions(),
            }

        if client_epoch is not None or changed_at is not None:
            self._network_versions[source] = (
                client_epoch if client_epoch is not None else previous_epoch,
                changed_at if changed_at is not None else previous_changed_at,
            )
        new_network = {
            "signature": str(signature) if signature is not None else None,
            "ipv4": str(ipv4).strip() if ipv4 is not None else None,
            "subnet": subnet,
            "cidr": cidr,
            "interface": interface,
            "changed_at": changed_at if changed_at is not None else raw_changed_at,
            "source": source,
            "client_epoch": client_epoch,
        }
        # ``changedAt`` is telemetry, not network identity.  A new timestamp
        # for the same signature/interface must not cancel a live operation.
        identity_fields = ("signature", "ipv4", "subnet", "cidr", "interface")
        changed = any(new_network.get(field) != self._network.get(field) for field in identity_fields)
        if changed:
            self._network_epoch += 1
            self._network = new_network
            self._network_wake.set()
            # Invalidate before cancelling, making late callback success
            # unable to publish ready even if cancellation is swallowed.
            handled: set[str] = set()
            for key, task in list(self._tasks.items()):
                session = self._sessions.get(key)
                if session is None:
                    continue
                handled.add(key)
                auto_recovery = self._network_recovery_allowed(key, session)
                if auto_recovery:
                    self._network_recovery_intents.add(key)
                    # A network change is a new recovery context; do not
                    # inherit a long outage's retry slot from the old LAN.
                    self._clear_recovery_budget(session, reason="network_changed")
                else:
                    self._network_recovery_intents.discard(key)
                self._reserve_cleanup_token(key)
                self._invalidate(
                    key,
                    phase="cancelled",
                    code="network_changed",
                    message="network changed; pending WiFi operation was cancelled",
                )
                self._tasks.pop(key, None)
                self._cancel_events.pop(key, None)
                if not task.done():
                    task.cancel()
                if auto_recovery:
                    # Keep the externally visible cancellation marker while
                    # giving the health owner a bounded retry deadline.  This
                    # distinguishes a temporary network handoff from a user
                    # cancel without introducing a second operation owner.
                    self._schedule_retry(
                        session,
                        reason="network_changed",
                        phase="cancelled",
                    )
            # A previous failed attempt may already be in bounded waiting
            # backoff and therefore have no task entry.  A new network is a
            # fresh context for that owner too; reset its retry slot without
            # touching explicit user-cancelled/resting sessions.
            for key, session in list(self._sessions.items()):
                if key in handled or session.phase not in {"waiting_device", "cancelled"}:
                    continue
                if not self._network_recovery_allowed(key, session):
                    continue
                self._network_recovery_intents.add(key)
                self._clear_recovery_budget(session, reason="network_changed")
                self._schedule_retry(
                    session,
                    reason="network_changed",
                    phase="cancelled",
                )
            # A connected channel is kept in place until health evidence says
            # it is stale, but the explicit epoch still grants it a fresh
            # recovery round.  Otherwise three short-lived failures spread
            # across successive LANs could inherit an exhausted old budget.
            for key, session in list(self._sessions.items()):
                if key in handled or session.phase != "ready" or not session.connected:
                    continue
                if not self._network_recovery_allowed(key, session):
                    continue
                self._clear_recovery_budget(session, reason="network_changed")
        elif self._network:
            # Keep the newest accepted timestamp/version for subsequent CAS
            # checks even when the network identity itself is unchanged.
            self._network = {
                **self._network,
                "changed_at": new_network["changed_at"]
                if changed_at is not None
                else self._network.get("changed_at"),
                "source": source,
                "client_epoch": client_epoch
                if client_epoch is not None
                else self._network.get("client_epoch"),
            }
        return {
            "network_epoch": self._network_epoch,
            **self._network,
            "sessions": self.sessions(),
        }

    async def notify_transport_lost(
        self,
        udid: str,
        *,
        reason: str = "transport_lost",
        request: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Hand a watchdog event to the common owner.

        Disabled/cancelled sessions remain off.  When auto reconnect is
        enabled, a new operation is scheduled only if this manager does not
        already own one for the UDID.
        """

        key = _key(udid)
        session = self._sessions.get(key)
        if session is None:
            return None
        # Count the observed loss before policy gates so telemetry reflects
        # the physical event even when user intent deliberately parks the
        # device instead of reconnecting it.
        self._record_transport_loss(session, reason=reason)
        if key in self._cancelled_intents:
            # A watchdog event is not permission to undo an explicit user
            # cancel.  Keep the cancelled phase stable until a new explicit
            # connect or preference edit clears that intent.
            self._touch(
                session,
                phase="disabled" if not session.enabled else "cancelled",
                code="cancelled" if session.enabled else "disabled",
                message="WiFi auto-reconnect is disabled by user intent",
                connected=False,
                transport=None,
                next_retry_at=None,
                next_probe_at=None,
                waiting_reason=None,
                heartbeat_state="off" if not session.enabled else "lost",
                heartbeat_latency_ms=None,
            )
            return session.to_dict()
        if not session.enabled or not session.auto_reconnect:
            phase = "disabled" if not session.enabled else "waiting_device"
            self._touch(
                session,
                phase=phase,
                code=reason,
                message="automatic reconnect disabled",
                connected=False,
                transport=None,
                next_retry_at=None,
                next_probe_at=None,
                waiting_reason="waiting_device",
                heartbeat_state="off" if not session.enabled else "lost",
                heartbeat_latency_ms=None,
            )
            return session.to_dict()
        if session.preferred_transport == "usb":
            self._touch(
                session,
                phase="ready" if self._has_healthy_usb(session) else "waiting_device",
                code=None if self._has_healthy_usb(session) else "usb_preferred",
                message=None if self._has_healthy_usb(session) else "USB transport is preferred",
                connected=self._has_healthy_usb(session),
                transport="USB" if self._has_healthy_usb(session) else None,
                next_retry_at=None,
                next_probe_at=None,
                waiting_reason=(
                    None
                    if self._has_healthy_usb(session) and session.gps_ready is True
                    else "waiting_device"
                ),
                heartbeat_state="checking" if self._has_healthy_usb(session) else "lost",
                heartbeat_latency_ms=None,
            )
            return session.to_dict()
        if session.preferred_transport == "auto" and self._has_healthy_usb(session):
            return session.to_dict()
        if self.has_pending_operation(udid):
            return session.to_dict()
        if self._recovery_exhausted(session):
            self._trip_recovery_budget(session)
            return session.to_dict()
        self._touch(
            session,
            phase="waiting_device",
            code=reason,
            message=reason,
            connected=False,
            transport=None,
            waiting_reason=self._waiting_reason_for(reason),
            next_probe_at=None,
            heartbeat_state="lost",
            heartbeat_latency_ms=None,
        )
        recovery_request = dict(request or {})
        recovery_request.pop("udid", None)
        recovery_request.setdefault("_auto_recovery", True)
        recovery_request.setdefault("recovery_reason", reason)
        return await self.connect({"udid": session.udid, **recovery_request})


__all__ = [
    "DEFAULT_RECOVERY_MAX_ATTEMPTS",
    "DEFAULT_RECOVERY_WINDOW_SECONDS",
    "DEFAULT_PERSISTENCE_PATH",
    "WifiSession",
    "WifiSessionError",
    "WifiSessionManager",
    "WIFI_SESSION_PHASES",
]
