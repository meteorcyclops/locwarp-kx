"""A privacy-safe summary of the last days, built from LocWarp's own logs.

Written for the player: what stopped and why, connection drops, GPS stalls,
app starts and measured planting rates, so a past evening can be understood
without reading raw logs (or asking an AI to).  Only counts, times, closed
reason codes and numbers are reported -- never coordinates, IP addresses,
device identifiers, raw OCR or free-text error messages.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Iterator

MAX_LIST = 20
STALL_REPORT_SECONDS = 60
_CODE = re.compile(r"^[a-z0-9][a-z0-9_]{0,63}$")
_BACKEND_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ \[([A-Za-z0-9_.]+)\] ([A-Z]+): (.*)$")
_WRITES_OK = re.compile(r"^(?:DVT set|Legacy location set): (\d+) writes ok in (\d+)s")
_WRITES_RESUMED = re.compile(r"^(?:DVT set|Legacy location set): writes resumed after (\d+)s")
_WIFI_ERROR = re.compile(r"WiFi worker \S+ error: ([A-Za-z]+Error|OSError)\b")
_HOST_DOWN = re.compile(r"\[Errno \d+\] (Host is down|No route to host)")
# A GPS pause is a stall only while a route runs and not at a planned stop.
_ROUTE_START = ("Starting route loop", "Navigating", "Random walk started", "Random walk leg", "Multi-stop lap",
                "Simulation resumed")
_ROUTE_END = ("Simulation stopped", "Simulation paused", "LocWarp shut down", "LocWarp starting",
              "Navigation finished", "Route loop stopped", "Multi-stop finished", "Random walk finished", "Teleported")
_PLANNED_PAUSE = ("Loop: pausing", "Multi-stop: pausing", "Random walk pausing")

# Short Chinese labels for the closed codes the report prints.
CAUSE_LABELS = {
    "runner_signature_invalid": "控制程式簽章過期",
    "controller_lost": "控制連線一直斷",
    "unexpected_selection_change": "選中的花和預期不同",
    "switch_unconfirmed": "換花點擊結果無法確認",
    "switch_delivery_unverified": "換花點擊結果無法確認",
    "switch_verification_failed": "換花點擊結果無法確認",
    "post_tap_capture_unavailable": "換花後讀不到畫面",
    "scroll_delivery_unverified": "捲動結果無法確認",
    "selected_flower_offscreen": "選單裡找不到目前的花",
    "catalog_target_not_found": "選單裡找不到要換的花",
    "worker_exited": "助手程式意外停止",
    "worker_stalled": "助手程式沒有回應",
    "stop_timeout": "停止助手逾時",
    "existing_session_do_not_replace": "手機上有不認得的控制程式",
}
ERROR_LABELS = {
    "timeout": "逾時", "connection_refused": "連線被拒絕", "connection_lost": "連線中斷",
    "device_not_found": "找不到裝置", "runner_missing": "控制程式未安裝", "runner_exited": "控制程式結束",
    "relay_unavailable": "Wi-Fi 控制連線未就緒", "testmanagerd_unavailable": "測試服務無法使用",
    "permission_denied": "權限被拒絕", "unknown": "原因不明",
}
WIFI_ERROR_LABELS = {
    "ConnectionResetError": "連線被重置", "TimeoutError": "逾時", "Host is down": "手機不在網路上",
    "No route to host": "找不到手機網路", "ConnectionRefusedError": "連線被拒絕", "OSError": "網路錯誤",
}


def default_log_dir() -> Path:
    """Same rule as main.py's backend.log location."""
    return Path(os.environ.get("LOCWARP_LOG_DIR", str(Path.home() / ".locwarp" / "logs")))


def read_rotated(directory: Path, name: str) -> Iterator[str]:
    """Lines of ``name`` and its rotations, oldest file first."""
    for suffix in (".3", ".2", ".1", ""):
        path = directory / f"{name}{suffix}"
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    yield line.replace("\x00", "")
        except OSError:
            continue


def _code(value: Any) -> str | None:
    return value if isinstance(value, str) and _CODE.match(value) else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def summarize_petals(lines: Iterable[str], *, since: float) -> dict[str, Any]:
    sessions: dict[str, dict[str, Any]] = {}
    stops: list[dict[str, Any]] = []
    reconnects = {"episodes": 0, "recovered": 0}
    pending_reconnect: dict[str, bool] = {}
    rates: dict[float, list[float]] = defaultdict(lambda: [0.0, 0.0])
    previous_state: dict[str, str] = {}
    first = last = None
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        at = _number(event.get("at")) if isinstance(event, dict) else None
        if at is None or at < since:
            continue
        first = at if first is None else first
        last = at
        state, reason = _code(event.get("state")), _code(event.get("reason"))
        session_id = event.get("session_id") if isinstance(event.get("session_id"), str) else "none"
        diagnostics = event.get("diagnostics") if isinstance(event.get("diagnostics"), dict) else {}
        if reason == "planting_rate_segment":
            segment = event.get("planting_rate") if isinstance(event.get("planting_rate"), dict) else {}
            speed, petals, seconds = (_number(segment.get(k)) for k in ("speed_mps", "petals", "seconds"))
            if speed is not None and petals is not None and seconds:
                rates[speed][0] += petals
                rates[speed][1] += seconds
            continue
        if state in ("watching", "waiting", "switching", "verifying"):
            record = sessions.setdefault(session_id, {"started_at": at, "ended_at": at, "switches": 0, "end": None})
            record["ended_at"] = at
        record = sessions.get(session_id)
        if record is not None and reason == "switch_verified":
            record["switches"] += 1
        if reason == "controller_reconnecting" and _number(diagnostics.get("controller_reconnect_attempt")) == 1 \
                and not pending_reconnect.get(session_id):
            reconnects["episodes"] += 1
            pending_reconnect[session_id] = True
        if state == "watching" and pending_reconnect.get(session_id):
            reconnects["recovered"] += 1
            pending_reconnect[session_id] = False
        if state == "needs_attention" and previous_state.get(session_id) != "needs_attention" \
                and reason not in ("diagnostics_changed", "diagnostics_summary"):
            pending_reconnect[session_id] = False
            stop = {"at": at, "reason": reason}
            for key in ("controller_error", "controller_last_error", "controller_stage"):
                if _code(diagnostics.get(key)):
                    stop[key] = diagnostics[key]
            attempt = _number(diagnostics.get("controller_reconnect_attempt"))
            if attempt:
                stop["reconnect_attempt"] = int(attempt)
            stops.append(stop)
            if record is not None:
                record["end"] = stop
        if state and reason not in ("diagnostics_changed", "diagnostics_summary"):
            previous_state[session_id] = state
    used = [s for s in sessions.values() if s["ended_at"] > s["started_at"]]
    return {
        "period": [first, last],
        "sessions": len(used),
        "hours": round(sum(s["ended_at"] - s["started_at"] for s in used) / 3600, 1),
        "switches": sum(s["switches"] for s in used),
        "stops": stops[-MAX_LIST:],
        "stop_count": len(stops),
        "reconnects": reconnects,
        "by_speed": [{"speed_mps": speed, "per_minute": round(petals / seconds * 60, 1), "minutes": round(seconds / 60)}
                     for speed, (petals, seconds) in sorted(rates.items()) if seconds >= 60],
    }


def _parse_backend_time(text: str) -> float | None:
    try:
        return time.mktime(dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timetuple())
    except (ValueError, OverflowError):
        return None


def summarize_backend(lines: Iterable[str], *, since: float) -> dict[str, Any]:
    starts: list[dict[str, Any]] = []
    pending_start: float | None = None
    counts: Counter[str] = Counter()
    last_at: dict[str, float] = {}
    wifi_errors: Counter[str] = Counter()
    errors_by_logger: Counter[str] = Counter()
    gps_seconds: dict[str, float] = defaultdict(float)
    previous_old_write: float | None = None
    stalls: list[dict[str, Any]] = []
    route_active = planned_pause = False
    routes = 0
    first = last = None

    def count(name: str, at: float) -> None:
        counts[name] += 1
        last_at[name] = at

    for line in lines:
        match = _BACKEND_LINE.match(line.rstrip("\n"))
        if not match:
            continue
        at = _parse_backend_time(match.group(1))
        if at is None or at < since:
            continue
        first = at if first is None else first
        last = at
        logger_name, level, message = match.group(2), match.group(3), match.group(4)
        day = dt.datetime.fromtimestamp(at).strftime("%m/%d")
        if level in ("ERROR", "CRITICAL"):
            errors_by_logger[logger_name] += 1
        if message.startswith("LocWarp starting"):
            pending_start = at
            starts.append({"at": at, "connect_seconds": None})
        elif message.startswith("Simulation engine created") and pending_start is not None:
            starts[-1]["connect_seconds"] = round(at - pending_start)
            pending_start = None
        if message.startswith(("Starting route loop", "Navigating", "Random walk started")):
            routes += 1
        if message.startswith(_ROUTE_START):
            route_active = True
        elif message.startswith(_ROUTE_END):
            route_active = False
        if message.startswith(_PLANNED_PAUSE):
            planned_pause = True
        written = _WRITES_OK.match(message)
        if written:
            gps_seconds[day] += int(written.group(2))
        resumed = _WRITES_RESUMED.match(message)
        if resumed:
            seconds = int(resumed.group(1))
            if route_active and not planned_pause and seconds >= STALL_REPORT_SECONDS:
                stalls.append({"at": at - seconds, "seconds": seconds})
            planned_pause = False
        if "DVT set phase=initial to (" in message:   # pre-2026-11-03 per-write lines; time only
            if previous_old_write is not None and 0 < at - previous_old_write <= 30:
                gps_seconds[day] += at - previous_old_write
            previous_old_write = at
        if "tunnel_lost" in message or "userspace tunnel transport closed" in message:
            count("wifi_tunnel_lost", at)
        error = _WIFI_ERROR.search(message)
        if error:
            host = _HOST_DOWN.search(message)
            wifi_errors[host.group(1) if host else error.group(1)] += 1
            count("wifi_errors", at)
        if ("Cannot connect to" in message and "via USB" in message) or "USB reconnect failed" in message:
            count("usb_failed", at)
        if "device(s) gone" in message or "DeviceLostError on" in message:
            count("device_gone", at)
        if message.startswith(("DVT set phase=initial dropped", "DVT set phase=initial saw stale service")):
            count("gps_write_retry", at)
        if message.startswith("Giving up on this route"):
            count("route_failed", at)
    connected = [s["connect_seconds"] for s in starts if s["connect_seconds"] is not None]
    slowest = max((s for s in starts if s["connect_seconds"] is not None), key=lambda s: s["connect_seconds"],
                  default=None)
    return {
        "period": [first, last],
        "app_starts": len(starts),
        "connect_seconds_median": sorted(connected)[len(connected) // 2] if connected else None,
        "slowest_connect": slowest,
        "connection": {name: {"count": counts[name], "last_at": last_at.get(name)} for name in
                       ("wifi_tunnel_lost", "wifi_errors", "usb_failed", "device_gone", "gps_write_retry",
                        "route_failed")},
        "wifi_error_types": dict(wifi_errors.most_common(6)),
        "errors_by_logger": dict(errors_by_logger.most_common(8)),
        "gps_minutes_by_day": {day: round(seconds / 60) for day, seconds in sorted(gps_seconds.items())},
        "gps_stalls": sorted(stalls, key=lambda s: -s["seconds"])[:MAX_LIST],
        "route_starts": routes,
    }


def _runner_record(data_dir: Path) -> float | None:
    try:
        record = json.loads((data_dir / "runner" / "renewal.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    last = record.get("last") if isinstance(record, dict) else None
    return _number(last.get("expires_at")) if isinstance(last, dict) else None


def build_report(log_dir: Path, data_dir: Path, *, now: float, days: int = 7,
                 app_version: str | None = None) -> dict[str, Any]:
    since = now - days * 86400
    report = {
        "generated_at": now,
        "days": days,
        "app_version": app_version if isinstance(app_version, str) else None,
        "petals": summarize_petals(read_rotated(log_dir, "petals.log"), since=since),
        "backend": summarize_backend(read_rotated(log_dir, "backend.log"), since=since),
        "runner_expires_at": _runner_record(data_dir),
    }
    report["text"] = render_text(report)
    return report


def _when(at: float | None) -> str:
    return dt.datetime.fromtimestamp(at).strftime("%m/%d %H:%M") if at else "—"


def _stop_cause(stop: dict[str, Any]) -> str:
    last_error = stop.get("controller_last_error")
    if "runner_signature_invalid" in (last_error, stop.get("controller_error")):
        return CAUSE_LABELS["runner_signature_invalid"]
    if stop.get("reason") in CAUSE_LABELS:
        return CAUSE_LABELS[stop["reason"]]
    error = last_error or stop.get("controller_error")
    if error:
        return f"連不上控制程式（{ERROR_LABELS.get(error, error)}）"
    return stop.get("reason") or "原因不明"


def render_text(report: dict[str, Any]) -> str:
    petals, backend = report["petals"], report["backend"]
    starts = [p for p in (petals["period"][0], backend["period"][0]) if p]
    ends = [p for p in (petals["period"][1], backend["period"][1]) if p]
    lines = [
        f"LocWarp 診斷報告（最近 {report['days']} 天）",
        f"產生時間：{_when(report['generated_at'])} · 涵蓋：{_when(min(starts) if starts else None)} – "
        f"{_when(max(ends) if ends else None)}",
        f"後端版本：{report['app_version'] or '—'}",
        "",
        "【換花助手】",
        f"使用 {petals['sessions']} 次，共 {petals['hours']} 小時，成功換花 {petals['switches']} 次",
    ]
    reconnects = petals["reconnects"]
    if reconnects["episodes"]:
        lines.append(f"自動重連 {reconnects['episodes']} 次，接回 {reconnects['recovered']} 次")
    lines.append(f"停下 {petals['stop_count']} 次" + ("：" if petals["stops"] else ""))
    grouped: list[list[Any]] = []   # [first stop, cause, repeats]; same cause within 10 minutes merges
    for stop in petals["stops"]:
        cause = _stop_cause(stop)
        if grouped and grouped[-1][1] == cause and stop["at"] - grouped[-1][3] <= 600:
            grouped[-1][2] += 1
            grouped[-1][3] = stop["at"]
        else:
            grouped.append([stop, cause, 1, stop["at"]])
    for stop, cause, repeats, _ in grouped:
        retried = f"（已重試 {stop['reconnect_attempt']} 次）" if stop.get("reconnect_attempt", 0) > 1 else ""
        repeated = f"（連續 {repeats} 次）" if repeats > 1 else ""
        lines.append(f"- {_when(stop['at'])} {cause}{retried}{repeated}")
    if petals["by_speed"]:
        lines += ["", "【種花速度（實測）】"]
        best = max(row["per_minute"] for row in petals["by_speed"])
        for row in petals["by_speed"]:
            mark = " ← 最多" if len(petals["by_speed"]) > 1 and row["per_minute"] == best else ""
            lines.append(f"- {row['speed_mps']:.0f} m/s（{row['speed_mps'] * 3.6:.0f} km/h）：每分鐘 "
                         f"{row['per_minute']} 朵（實測 {row['minutes']} 分鐘）{mark}")
    lines += ["", "【連線】"]
    median = backend["connect_seconds_median"]
    slowest = backend["slowest_connect"]
    lines.append(f"App 啟動 {backend['app_starts']} 次" + (f"，通常 {median} 秒連上手機" if median is not None else "")
                 + (f"（最慢 {slowest['connect_seconds']} 秒，{_when(slowest['at'])}）"
                    if slowest and slowest["connect_seconds"] > 30 else ""))
    names = {"wifi_tunnel_lost": "Wi-Fi 通道中斷", "usb_failed": "USB 連線失敗", "device_gone": "手機連線消失",
             "gps_write_retry": "GPS 寫入重試"}
    for key, label in names.items():
        item = backend["connection"][key]
        if item["count"]:
            lines.append(f"{label} {item['count']} 次（最近 {_when(item['last_at'])}）")
    wifi = backend["connection"]["wifi_errors"]
    if wifi["count"]:
        detail = "、".join(f"{WIFI_ERROR_LABELS.get(k, k)} {v}" for k, v in backend["wifi_error_types"].items())
        lines.append(f"Wi-Fi 連線錯誤 {wifi['count']} 次：{detail}")
    lines += ["", "【GPS】"]
    by_day = backend["gps_minutes_by_day"]
    lines.append("每天送 GPS：" + ("、".join(f"{day} {minutes} 分" for day, minutes in by_day.items()) or "沒有紀錄"))
    lines.append(f"開始路線 {backend['route_starts']} 次")
    failed = backend["connection"]["route_failed"]
    if failed["count"]:
        lines.append(f"路線因 GPS 送不出去而停止 {failed['count']} 次（最近 {_when(failed['last_at'])}）")
    if backend["gps_stalls"]:
        lines.append("路線中 GPS 停頓 1 分鐘以上：")
        lines += [f"- {_when(s['at'])} 停了 {round(s['seconds'] / 60)} 分鐘" for s in backend["gps_stalls"]]
    lines += ["", "【控制程式簽章】"]
    expires = report["runner_expires_at"]
    if expires:
        left = (expires - report["generated_at"]) / 86400
        lines.append(f"到期：{_when(expires)}（{'已過期' if left <= 0 else f'剩 {left:.1f} 天'}）")
    else:
        lines.append("沒有重簽紀錄")
    return "\n".join(lines)


__all__ = ["build_report", "default_log_dir", "render_text", "summarize_backend", "summarize_petals"]
