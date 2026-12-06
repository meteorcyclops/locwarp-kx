#!/usr/bin/env python3
"""Bounded, read-only WDA runner lifecycle experiment.

The runner is an already-installed XCUITest runner (for example a signed WDA
``.xctrunner``).  This script deliberately does not create a WebDriver
session, launch a game, touch the screen, request a screenshot/source tree,
send GPS, or perform any flower operation.  It starts the runner only so its
read-only WDA endpoints can be checked, keeps the XCTest task alive for a
bounded interval, and then cancels it.

The device identity gate is intentionally separate from HTTP: the requested
UDID is passed to ``NativeRemotedTunnel(serial=...)``, the resulting RSD UDID
is compared before ``TestConfig.create_for`` or ``XCUITestService.run`` is
called, and ``WdaServiceClient`` uses its RSD-backed usbmux connection for
each GET.  The expected foreground app is supplied separately from the
runner; this script never launches that app.  The JSON output does not
contain response bodies or private screen content.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping

from pymobiledevice3.remote.native_tunnel import NativeRemotedTunnel
from pymobiledevice3.services.dvt.testmanaged.xcuitest import TestConfig, XCUITestService
from pymobiledevice3.services.wda import WdaServiceClient
from petal_controller_transport import error_code


DEFAULT_WDA_PORT = 8100
DEFAULT_DURATION_SECONDS = 120.0
MAX_DURATION_SECONDS = 600.0
STARTUP_TIMEOUT_SECONDS = 35.0
HTTP_TIMEOUT_SECONDS = 3.0
CLEANUP_TIMEOUT_SECONDS = 5.0
POLL_INTERVAL_SECONDS = 0.2
READ_ONLY_PATHS = frozenset({"/status", "/wda/locked", "/wda/activeAppInfo"})
IDENTITY_NOTE = (
    "WDA HTTP responses do not contain a UDID; identity is bound only by "
    "the matched RSD UDID and WdaServiceClient's direct usbmux transport."
)


class RunnerBootstrapError(RuntimeError):
    """A bounded, non-sensitive lifecycle failure code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class IdentityMismatchError(RunnerBootstrapError):
    def __init__(self) -> None:
        super().__init__("identity_mismatch")


class RunnerExitedError(RunnerBootstrapError):
    def __init__(self) -> None:
        super().__init__("runner_exited")


class HealthCheckError(RunnerBootstrapError):
    pass


@dataclass(frozen=True)
class RunnerResult:
    """Machine-readable lifecycle result without WDA response bodies."""

    state: str
    reason: str
    udid: str
    runner: str
    expected_app: str
    identity_verified: bool
    http_udid_evidence: bool
    checks: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    startup_seconds: float | None = None
    held_seconds: float | None = None
    cleanup: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "reason": self.reason,
            "udid": self.udid,
            "runner": self.runner,
            "expected_app": self.expected_app,
            "identity_verified": self.identity_verified,
            "http_udid_evidence": self.http_udid_evidence,
            "identity_note": IDENTITY_NOTE,
            "checks": dict(self.checks),
            "startup_seconds": self.startup_seconds,
            "held_seconds": self.held_seconds,
            "cleanup": dict(self.cleanup),
        }


TunnelFactory = Callable[..., Any]
ConfigFactory = Callable[[Any, str], Awaitable[Any]]
ServiceFactory = Callable[[Any], Any]
ClientFactory = Callable[..., Any]
Clock = Callable[[], float]


def _validate_udid(udid: str) -> str:
    if not isinstance(udid, str) or not udid.strip():
        raise ValueError("udid is required")
    if udid != udid.strip() or any(ord(char) < 0x20 for char in udid):
        raise ValueError("udid must not contain surrounding whitespace or controls")
    if len(udid) > 128:
        raise ValueError("udid is too long")
    return udid


def _validate_runner(runner: str) -> str:
    if not isinstance(runner, str) or not runner.strip():
        raise ValueError("runner is required")
    if runner != runner.strip() or any(ord(char) < 0x20 for char in runner):
        raise ValueError("runner must not contain surrounding whitespace or controls")
    if not runner.endswith(".xctrunner"):
        raise ValueError("runner must be an installed .xctrunner bundle")
    if len(runner) > 255:
        raise ValueError("runner is too long")
    return runner


def _validate_bundle_id(bundle_id: str, field_name: str) -> str:
    if not isinstance(bundle_id, str) or not bundle_id.strip():
        raise ValueError(f"{field_name} is required")
    if bundle_id != bundle_id.strip() or any(ord(char) < 0x20 for char in bundle_id):
        raise ValueError(f"{field_name} must not contain surrounding whitespace or controls")
    if len(bundle_id) > 255:
        raise ValueError(f"{field_name} is too long")
    return bundle_id


def _validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be an integer between 1 and 65535")
    return port


def _validate_duration(duration: float) -> float:
    try:
        value = float(duration)
    except (TypeError, ValueError) as exc:
        raise ValueError("duration must be finite and positive") from exc
    if not math.isfinite(value) or value <= 0 or value > MAX_DURATION_SECONDS:
        raise ValueError(f"duration must be finite, positive, and <= {MAX_DURATION_SECONDS:g} seconds")
    return value


def _validate_startup_timeout(timeout: float) -> float:
    try:
        value = float(timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("startup timeout must be finite and positive") from exc
    if not math.isfinite(value) or value <= 0 or value > STARTUP_TIMEOUT_SECONDS:
        raise ValueError(f"startup timeout must be finite, positive, and <= {STARTUP_TIMEOUT_SECONDS:g} seconds")
    return value


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, RunnerBootstrapError):
        return exc.code
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    return type(exc).__name__.lower()


def _remaining(deadline: float, clock: Clock) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise RunnerBootstrapError("startup_timeout")
    return remaining


async def _bounded(awaitable: Awaitable[Any], timeout: float) -> Any:
    """Apply a real outer timeout to every library await used by this script."""

    return await asyncio.wait_for(awaitable, timeout=max(0.001, timeout))


async def _wda_get(client: Any, path: str, timeout: float) -> Mapping[str, Any]:
    """Perform one WDA GET through the RSD-bound client, never a POST/session call."""

    if path not in READ_ONLY_PATHS:
        raise RunnerBootstrapError("unsupported_wda_path")
    request_json = getattr(client, "_request_json", None)
    if not callable(request_json):
        raise RunnerBootstrapError("wda_get_unavailable")
    response = await _bounded(request_json("GET", path, None), timeout)
    if not isinstance(response, Mapping):
        raise HealthCheckError("invalid_wda_response")
    return response


def _value_object(response: Mapping[str, Any]) -> Any:
    value = response.get("value")
    if not isinstance(value, Mapping):
        raise HealthCheckError("invalid_wda_value")
    return value


def _check_ready(response: Mapping[str, Any]) -> None:
    value = _value_object(response)
    if value.get("ready") is not True:
        raise HealthCheckError("status_not_ready")


def _check_unlocked(response: Mapping[str, Any]) -> None:
    if response.get("value") is not False:
        raise HealthCheckError("device_locked_or_unknown")


def _check_active_bundle(response: Mapping[str, Any], expected_app: str) -> None:
    value = _value_object(response)
    if value.get("bundleId") != expected_app:
        raise HealthCheckError("active_app_mismatch")


def _runner_done_error(task: asyncio.Task[Any]) -> RunnerBootstrapError:
    if task.cancelled():
        return RunnerExitedError()
    try:
        cause = task.exception()
    except BaseException:
        return RunnerExitedError()
    error = RunnerExitedError()
    if cause is not None:
        error.last_error = error_code(cause)
    return error


async def _wait_for_ready(
    client: Any,
    runner_task: asyncio.Task[Any],
    *,
    deadline: float,
    clock: Clock,
) -> dict[str, Any]:
    """Poll only `/status` until ready, with runner-exit and deadline guards."""
    last_error = None
    def remaining_time():
        try:
            return _remaining(deadline, clock)
        except RunnerBootstrapError as exc:
            exc.last_error = last_error
            raise
    while True:
        if runner_task.done():
            raise _runner_done_error(runner_task)
        remaining = remaining_time()
        try:
            response = await _wda_get(client, "/status", min(HTTP_TIMEOUT_SECONDS, remaining))
            _check_ready(response)
        except HealthCheckError as exc:
            if exc.code != "status_not_ready":
                raise
            last_error = error_code(exc)
        except Exception as exc:
            # WDA can refuse the port briefly while XCTest finishes setup.  Do
            # not expose the exception body; retry within the startup budget.
            last_error = error_code(exc)
        else:
            return dict(response)

        remaining = remaining_time()
        try:
            await _bounded(asyncio.sleep(min(POLL_INTERVAL_SECONDS, remaining)), remaining)
        except TimeoutError as exc:
            exc.last_error = last_error
            raise


async def _hold_until_duration(
    runner_task: asyncio.Task[Any], duration: float
) -> None:
    timer = asyncio.create_task(asyncio.sleep(duration), name="petal-wda-duration")
    try:
        try:
            done, _ = await _bounded(
                asyncio.wait({runner_task, timer}, return_when=asyncio.FIRST_COMPLETED),
                duration + 1.0,
            )
        except TimeoutError as exc:
            raise RunnerBootstrapError("duration_timeout") from exc
    finally:
        if not timer.done():
            timer.cancel()
            try:
                await _bounded(asyncio.shield(timer), CLEANUP_TIMEOUT_SECONDS)
            except (asyncio.CancelledError, TimeoutError):
                pass
    if runner_task in done:
        raise _runner_done_error(runner_task)


async def _cleanup(
    runner_task: asyncio.Task[Any] | None,
    tunnel: Any | None,
) -> dict[str, Any]:
    """Cancel XCTest first, then close the native tunnel with bounded waits."""

    report: dict[str, Any] = {
        "runner": "not_started",
        "tunnel": "not_opened",
    }
    if runner_task is not None:
        if not runner_task.done():
            runner_task.cancel()
            report["runner_cancel_requested"] = True
        try:
            await _bounded(asyncio.shield(runner_task), CLEANUP_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            report["runner"] = "cancelled"
        except TimeoutError:
            report["runner"] = "cleanup_timeout"
        except Exception:
            # The exception is consumed without echoing a potentially verbose
            # library payload to stdout.
            report["runner"] = "exited_with_error"
        else:
            report["runner"] = "stopped"

    if tunnel is not None:
        try:
            await _bounded(tunnel.aclose(), CLEANUP_TIMEOUT_SECONDS)
        except TimeoutError:
            report["tunnel"] = "cleanup_timeout"
        except Exception:
            report["tunnel"] = "close_error"
        else:
            report["tunnel"] = "closed"
    return report


def _cleanup_failed(report: Mapping[str, Any]) -> bool:
    return any(value in {"cleanup_timeout", "close_error"} for value in report.values())


def _default_tunnel_factory(*, serial: str) -> Any:
    return NativeRemotedTunnel(serial=serial)


async def _default_config_factory(provider: Any, runner: str) -> Any:
    return await TestConfig.create_for(provider, runner_bundle_id=runner)


def _default_service_factory(provider: Any) -> Any:
    return XCUITestService(provider)


def _default_client_factory(*, service_provider: Any, port: int, timeout: float) -> Any:
    return WdaServiceClient(service_provider=service_provider, port=port, timeout=timeout)


async def run_bootstrap(
    *,
    udid: str,
    runner: str,
    expected_app: str,
    duration: float = DEFAULT_DURATION_SECONDS,
    port: int = DEFAULT_WDA_PORT,
    startup_timeout: float = STARTUP_TIMEOUT_SECONDS,
    clock: Clock | None = None,
    tunnel_factory: TunnelFactory | None = None,
    config_factory: ConfigFactory | None = None,
    service_factory: ServiceFactory | None = None,
    client_factory: ClientFactory | None = None,
) -> RunnerResult:
    """Start, health-check, hold, and boundedly clean up one installed runner."""

    udid = _validate_udid(udid)
    runner = _validate_runner(runner)
    expected_app = _validate_bundle_id(expected_app, "expected app bundle id")
    duration = _validate_duration(duration)
    port = _validate_port(port)
    startup_timeout = _validate_startup_timeout(startup_timeout)
    clock = clock or asyncio.get_running_loop().time
    tunnel_factory = tunnel_factory or _default_tunnel_factory
    config_factory = config_factory or _default_config_factory
    service_factory = service_factory or _default_service_factory
    client_factory = client_factory or _default_client_factory

    started_at = clock()
    deadline = started_at + startup_timeout
    tunnel: Any | None = None
    runner_task: asyncio.Task[Any] | None = None
    checks: dict[str, Mapping[str, Any]] = {}
    identity_verified = False
    startup_seconds: float | None = None
    held_seconds: float | None = None
    state = "bootstrap_failed"
    reason = "bootstrap_failed"

    try:
        tunnel = tunnel_factory(serial=udid)
        rsd = await _bounded(tunnel.aopen(), _remaining(deadline, clock))
        actual_udid = getattr(rsd, "udid", None)
        if not isinstance(actual_udid, str) or actual_udid.casefold() != udid.casefold():
            raise IdentityMismatchError()
        identity_verified = True

        # This is intentionally before task creation.  A mismatch can never
        # reach TestConfig.create_for or XCUITestService.run.
        config = await _bounded(
            config_factory(rsd, runner), _remaining(deadline, clock)
        )
        service = service_factory(rsd)
        runner_task = asyncio.create_task(service.run(config), name="petal-wda-xctest")
        client = client_factory(
            service_provider=rsd,
            port=port,
            timeout=HTTP_TIMEOUT_SECONDS,
        )

        await _wait_for_ready(client, runner_task, deadline=deadline, clock=clock)
        checks["status"] = {"ok": True, "ready": True}

        locked_response = await _wda_get(
            client, "/wda/locked", min(HTTP_TIMEOUT_SECONDS, _remaining(deadline, clock))
        )
        _check_unlocked(locked_response)
        checks["locked"] = {"ok": True, "locked": False}

        active_response = await _wda_get(
            client,
            "/wda/activeAppInfo",
            min(HTTP_TIMEOUT_SECONDS, _remaining(deadline, clock)),
        )
        _check_active_bundle(active_response, expected_app)
        checks["active_app"] = {"ok": True, "bundle_id_match": True}

        startup_seconds = max(0.0, clock() - started_at)
        await _hold_until_duration(runner_task, duration)
        held_seconds = duration
        state = "duration_elapsed"
        reason = "bounded_duration_complete"
    except IdentityMismatchError as exc:
        state = exc.code
        reason = exc.code
    except RunnerBootstrapError as exc:
        state = exc.code
        reason = exc.code
    except asyncio.CancelledError:
        state = "cancelled"
        reason = "cancelled"
    except TimeoutError:
        state = "startup_timeout"
        reason = "startup_timeout"
    except Exception as exc:
        state = "bootstrap_failed"
        reason = _error_code(exc)
    finally:
        cleanup = await _cleanup(runner_task, tunnel)
        if _cleanup_failed(cleanup):
            state = "cleanup_failed"
            reason = "cleanup_failed"

    return RunnerResult(
        state=state,
        reason=reason,
        udid=udid,
        runner=runner,
        expected_app=expected_app,
        identity_verified=identity_verified,
        http_udid_evidence=False,
        checks=checks,
        startup_seconds=startup_seconds,
        held_seconds=held_seconds,
        cleanup=cleanup,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--udid", required=True)
    parser.add_argument("--runner", required=True, help="installed .xctrunner bundle id")
    parser.add_argument("--expected-app", required=True, help="foreground app bundle id to verify")
    parser.add_argument("--duration", type=float, default=DEFAULT_DURATION_SECONDS)
    parser.add_argument("--port", type=int, default=DEFAULT_WDA_PORT)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        result = asyncio.run(
            run_bootstrap(
                udid=args.udid,
                runner=args.runner,
                expected_app=args.expected_app,
                duration=args.duration,
                port=args.port,
            )
        )
        print(json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True))
        return 0 if result.state == "duration_elapsed" else 1
    except KeyboardInterrupt:
        print(
            json.dumps(
                {"state": "cancelled", "reason": "keyboard_interrupt"},
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 130
    except (ValueError, OSError) as exc:
        print(
            json.dumps(
                {"state": "invalid_arguments", "reason": _error_code(exc)},
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
