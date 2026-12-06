#!/usr/bin/env python3
"""Read-only health check for a WDA HTTP port forward.

This module deliberately has no WebDriver session, touch, launch, GPS, or
device-control operation.  It only performs three bounded HTTP ``GET``
requests against the fixed local endpoint ``127.0.0.1:<port>``:

* ``/status`` must report ``value.ready is True``;
* ``/wda/locked`` must report the exact boolean ``False``; and
* ``/wda/activeAppInfo`` must report the exact expected ``value.bundleId``.

The caller must supply the target UDID explicitly, but HTTP on a local port
does not carry the device UDID.  Therefore this checker never marks device
identity as verified from the UDID argument.  A separate, explicit iPhone USB
forward/UDID check is required before any control action is allowed.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import socket
import sys
from dataclasses import dataclass
from typing import Any, Callable, Mapping


LOOPBACK_HOST = "127.0.0.1"
DEFAULT_WDA_PORT = 8100
DEFAULT_HTTP_TIMEOUT_SECONDS = 2.0
MAX_HTTP_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 1024 * 1024

_STATUS_PATH = "/status"
_LOCKED_PATH = "/wda/locked"
_ACTIVE_APP_PATH = "/wda/activeAppInfo"
_IDENTITY_NOTE = (
    "Loopback HTTP has no UDID binding; verify the explicit iPhone USB "
    "forward separately before treating this as device health."
)


class WdaHealthError(ValueError):
    """A deterministic, safe-to-report health-check failure."""


@dataclass(frozen=True)
class HttpResponse:
    """Small response value used by the real transport and mock tests."""

    status_code: int
    body: Any


@dataclass(frozen=True)
class WdaHealthResult:
    """The endpoint result and the separate identity gate."""

    ok: bool
    http_healthy: bool
    identity_verified: bool
    udid: str
    host: str
    port: int
    timeout_seconds: float
    expected_bundle_id: str
    checks: Mapping[str, Mapping[str, Any]]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe output without including response bodies."""

        return {
            "ok": self.ok,
            "http_healthy": self.http_healthy,
            "identity_verified": self.identity_verified,
            "identity_basis": "loopback_http_without_udid_binding",
            "identity_note": _IDENTITY_NOTE,
            "udid": self.udid,
            "endpoint": f"http://{self.host}:{self.port}",
            "timeout_seconds": self.timeout_seconds,
            "expected_bundle_id": self.expected_bundle_id,
            "checks": dict(self.checks),
            "reason": self.reason,
        }


HttpGet = Callable[[str, str, float], HttpResponse]


def _validate_udid(udid: str) -> str:
    if not isinstance(udid, str) or not udid.strip():
        raise ValueError("udid is required")
    if udid != udid.strip() or any(ord(char) < 0x20 for char in udid):
        raise ValueError("udid must not contain surrounding whitespace or controls")
    if len(udid) > 128:
        raise ValueError("udid is too long")
    return udid


def _validate_bundle_id(bundle_id: str) -> str:
    if not isinstance(bundle_id, str) or not bundle_id.strip():
        raise ValueError("expected bundle id is required")
    if bundle_id != bundle_id.strip() or any(ord(char) < 0x20 for char in bundle_id):
        raise ValueError("expected bundle id must not contain surrounding whitespace or controls")
    return bundle_id


def _validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be an integer between 1 and 65535")
    return port


def _validate_timeout(timeout: float) -> float:
    try:
        value = float(timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("timeout must be a finite positive number") from exc
    if not math.isfinite(value) or value <= 0 or value > MAX_HTTP_TIMEOUT_SECONDS:
        raise ValueError(
            f"timeout must be finite, positive, and <= {MAX_HTTP_TIMEOUT_SECONDS:g} seconds"
        )
    return value


def _decode_json(body: Any) -> Mapping[str, Any]:
    if isinstance(body, Mapping):
        payload = body
    elif isinstance(body, bytes):
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WdaHealthError("invalid_json") from exc
    elif isinstance(body, str):
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise WdaHealthError("invalid_json") from exc
    else:
        raise WdaHealthError("invalid_json")
    if not isinstance(payload, Mapping):
        raise WdaHealthError("json_root_not_object")
    return payload


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, WdaHealthError):
        return str(exc)
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, OSError):
        return "transport_error"
    return type(exc).__name__


class WdaHealthChecker:
    """Perform a bounded, GET-only health check on one local WDA forward.

    ``http_get`` is intentionally a narrow test seam.  It receives only a
    method, one of the fixed endpoint paths, and the finite timeout; it never
    receives a caller-provided host.  Production calls use ``HTTPConnection``
    to the fixed loopback host.  The checker does not and cannot verify that
    the local port is forwarded from ``udid``.
    """

    def __init__(
        self,
        *,
        udid: str,
        expected_bundle_id: str,
        port: int = DEFAULT_WDA_PORT,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        host: str = LOOPBACK_HOST,
        http_get: HttpGet | None = None,
    ) -> None:
        if host != LOOPBACK_HOST:
            raise ValueError(f"host must be fixed loopback {LOOPBACK_HOST}")
        self.udid = _validate_udid(udid)
        self.expected_bundle_id = _validate_bundle_id(expected_bundle_id)
        self.port = _validate_port(port)
        self.timeout_seconds = _validate_timeout(timeout_seconds)
        self.host = LOOPBACK_HOST
        self._http_get = http_get or self._request_http

    def _request_http(self, method: str, path: str, timeout: float) -> HttpResponse:
        if method != "GET" or path not in {_STATUS_PATH, _LOCKED_PATH, _ACTIVE_APP_PATH}:
            raise WdaHealthError("unsupported_request")
        connection = http.client.HTTPConnection(
            self.host, self.port, timeout=timeout
        )
        try:
            connection.request(
                "GET",
                path,
                headers={"Accept": "application/json", "Connection": "close"},
            )
            response = connection.getresponse()
            body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise WdaHealthError("response_too_large")
            return HttpResponse(response.status, body)
        finally:
            connection.close()

    def _endpoint_check(
        self,
        *,
        name: str,
        path: str,
        validator: Callable[[Mapping[str, Any]], None],
    ) -> dict[str, Any]:
        try:
            response = self._http_get("GET", path, self.timeout_seconds)
            if not isinstance(response, HttpResponse):
                raise WdaHealthError("invalid_http_response")
            detail: dict[str, Any] = {"ok": False, "http_status": response.status_code}
            if response.status_code != 200:
                detail["reason"] = "http_status"
                return detail
            payload = _decode_json(response.body)
            validator(payload)
            detail["ok"] = True
            return detail
        except Exception as exc:  # fail closed; output never contains body data
            return {"ok": False, "reason": _error_code(exc)}

    @staticmethod
    def _validate_status(payload: Mapping[str, Any]) -> None:
        value = payload.get("value")
        if not isinstance(value, Mapping) or value.get("ready") is not True:
            raise WdaHealthError("status_not_ready")

    @staticmethod
    def _validate_unlocked(payload: Mapping[str, Any]) -> None:
        if payload.get("value") is not False:
            raise WdaHealthError("device_locked_or_unknown")

    def _validate_active_app(self, payload: Mapping[str, Any]) -> None:
        value = payload.get("value")
        if not isinstance(value, Mapping) or value.get("bundleId") != self.expected_bundle_id:
            raise WdaHealthError("active_app_mismatch")

    def check(self) -> WdaHealthResult:
        checks: dict[str, Mapping[str, Any]] = {}
        checks["status"] = self._endpoint_check(
            name="status", path=_STATUS_PATH, validator=self._validate_status
        )
        if not checks["status"].get("ok", False):
            return self._result(checks, "status_failed")

        checks["locked"] = self._endpoint_check(
            name="locked", path=_LOCKED_PATH, validator=self._validate_unlocked
        )
        if not checks["locked"].get("ok", False):
            return self._result(checks, "locked_failed")

        checks["active_app"] = self._endpoint_check(
            name="active_app", path=_ACTIVE_APP_PATH, validator=self._validate_active_app
        )
        if not checks["active_app"].get("ok", False):
            return self._result(checks, "active_app_failed")
        return self._result(checks, "http_identity_unverified")

    def _result(
        self, checks: Mapping[str, Mapping[str, Any]], reason: str
    ) -> WdaHealthResult:
        http_healthy = all(detail.get("ok") is True for detail in checks.values()) and len(checks) == 3
        # Never infer USB identity from the explicit argument or from HTTP.
        identity_verified = False
        return WdaHealthResult(
            ok=http_healthy and identity_verified,
            http_healthy=http_healthy,
            identity_verified=identity_verified,
            udid=self.udid,
            host=self.host,
            port=self.port,
            timeout_seconds=self.timeout_seconds,
            expected_bundle_id=self.expected_bundle_id,
            checks=checks,
            reason=reason,
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--udid", required=True, help="explicit target UDID annotation")
    parser.add_argument("--bundle-id", required=True, dest="expected_bundle_id")
    parser.add_argument("--port", type=int, default=DEFAULT_WDA_PORT)
    parser.add_argument("--timeout", type=float, default=DEFAULT_HTTP_TIMEOUT_SECONDS)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        checker = WdaHealthChecker(
            udid=args.udid,
            expected_bundle_id=args.expected_bundle_id,
            port=args.port,
            timeout_seconds=args.timeout,
        )
        result = checker.check()
        print(json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True))
        return 0 if result.ok else 1
    except (ValueError, OSError) as exc:
        print(
            json.dumps(
                {"ok": False, "http_healthy": False, "identity_verified": False,
                 "reason": _error_code(exc)},
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
