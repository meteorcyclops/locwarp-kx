"""The diagnostic report: a past evening explained without reading raw logs.

The inputs below deliberately contain an IP address, a device identifier and
coordinates; none of them may reach the report.
"""

import datetime as dt
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
from api import diagnostics
from core.diagnostic_report import build_report
from core.petal_service import DEVICE_UDID as UDID

BASE = dt.datetime(2026, 11, 2, 20, 0, 0)
NOW = time.mktime((BASE + dt.timedelta(hours=3)).timetuple())


def at(minutes, seconds=0):
    return time.mktime((BASE + dt.timedelta(minutes=minutes, seconds=seconds)).timetuple())


def backend_line(minutes, seconds, logger, level, message):
    stamp = (BASE + dt.timedelta(minutes=minutes, seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")
    return f"{stamp},123 [{logger}] {level}: {message}\n"


def petal_line(minutes, state, reason, seconds=0, **extra):
    return json.dumps({"at": at(minutes, seconds), "session_id": "s1", "state": state, "reason": reason,
                       "counts": {}, **extra}, ensure_ascii=False) + "\n"


class DiagnosticReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name) / "logs"
        self.data = Path(self.tmp.name) / "data"
        self.logs.mkdir()
        (self.data / "runner").mkdir(parents=True)
        (self.data / "runner" / "renewal.json").write_text(json.dumps({"team_id": "X", "last": {"expires_at": NOW + 2.5 * 86400}}))

    def write_logs(self):
        petals = [
            petal_line(-60 * 24 * 9, "watching", "planting"),   # older than the window
            petal_line(0, "starting", "checking_controller"),
            petal_line(1, "watching", "planting"),
            petal_line(20, "switching", "switch_verified"),
            petal_line(40, "switching", "switch_verified"),
            petal_line(50, "waiting", "controller_reconnecting", diagnostics={"controller_reconnect_attempt": 1}),
            petal_line(52, "watching", "planting"),
            petal_line(60, "needs_attention", "needs_attention", diagnostics={
                "controller_error": "runner_exited", "controller_last_error": "runner_signature_invalid"}),
            petal_line(60, "needs_attention", "diagnostics_changed", seconds=1),
            petal_line(61, "starting", "checking_controller"),
            petal_line(61, "needs_attention", "needs_attention", seconds=10, diagnostics={
                "controller_last_error": "runner_signature_invalid"}),
            petal_line(70, "watching", "planting"),
            petal_line(90, "needs_attention", "needs_attention", diagnostics={
                "controller_error": "timeout", "controller_last_error": "connection_refused",
                "controller_reconnect_attempt": 6}),
            petal_line(91, "off", "planting_rate_segment", planting_rate={"speed_mps": 18, "petals": 100, "seconds": 600}),
            petal_line(92, "off", "planting_rate_segment", planting_rate={"speed_mps": 18, "petals": 100, "seconds": 600}),
            petal_line(93, "off", "planting_rate_segment", planting_rate={"speed_mps": 12, "petals": 36, "seconds": 360}),
        ]
        (self.logs / "petals.log").write_text("".join(petals), encoding="utf-8")
        backend = [
            backend_line(-60 * 24 * 9, 0, "locwarp", "INFO", "LocWarp starting — waiting for stable USB device presence…"),
            backend_line(0, 0, "locwarp", "INFO", "LocWarp starting — waiting for stable USB device presence…"),
            backend_line(0, 3, "locwarp", "INFO", f"Simulation engine created for device {UDID} (no initial location pushed)"),
            backend_line(1, 0, "core.route_loop", "INFO", "Starting route loop with 1007 waypoints [walking]"),
            backend_line(1, 1, "services.location_service", "INFO", "DVT set: writes started"),
            backend_line(2, 1, "services.location_service", "INFO", "DVT set: 60 writes ok in 60s, longest gap 1.0s"),
            backend_line(6, 0, "services.location_service", "INFO", "DVT set: writes resumed after 120s"),
            backend_line(7, 0, "services.location_service", "INFO", "DVT set: 58 writes ok in 60s, longest gap 1.2s"),
            backend_line(7, 30, "core.route_loop", "INFO", "Loop: pausing 70.0s at stop 3"),
            backend_line(8, 40, "services.location_service", "INFO", "DVT set: writes resumed after 70s"),
            backend_line(9, 0, "core.simulation_engine", "INFO", "Simulation stopped"),
            backend_line(12, 0, "services.location_service", "INFO", "DVT set: writes resumed after 180s"),
            backend_line(12, 0, "core.teleport", "INFO", "Teleported"),
            backend_line(13, 0, "wifi_worker", "WARNING", "WiFi worker 00008030…dddd error: ConnectionResetError: [Errno 54] Connection reset by peer"),
            backend_line(13, 5, "wifi_worker", "WARNING", "WiFi worker 00008030…dddd error: OSError: [Errno 64] Host is down"),
            backend_line(13, 9, "wifi_tunnel", "INFO", f"Trying WiFi tunnel with udid={UDID} ip=198.51.100.7 port=49152"),
            backend_line(13, 10, "wifi_worker", "WARNING", "WiFi worker 00008030…dddd tunnel_lost: underlying tunnel socket closed"),
            backend_line(14, 0, "core.device_manager", "ERROR", f"Cannot connect to {UDID} via USB"),
            backend_line(14, 1, "core.simulation_engine", "ERROR", "Giving up on this route after repeated push failures"),
            backend_line(14, 2, "core.navigator", "ERROR", "failed near (25.033964, 121.564468)"),
            "garbage line without a timestamp\n",
        ]
        (self.logs / "backend.log").write_text("".join(backend), encoding="utf-8")

    def test_the_report_explains_the_evening(self):
        self.write_logs()
        report = build_report(self.logs, self.data, now=NOW, days=7, app_version="0.2.196-kx.26.41")
        petals, backend, text = report["petals"], report["backend"], report["text"]
        self.assertEqual((petals["sessions"], petals["switches"], petals["stop_count"]), (1, 2, 3))
        self.assertEqual(petals["reconnects"], {"episodes": 1, "recovered": 1})
        self.assertIn("控制程式簽章過期（連續 2 次）", text)
        self.assertIn("連不上控制程式（連線被拒絕）（已重試 6 次）", text)
        self.assertEqual([row["speed_mps"] for row in petals["by_speed"]], [12, 18])
        self.assertIn("18 m/s（65 km/h）：每分鐘 10.0 朵（實測 20 分鐘） ← 最多", text)
        self.assertEqual((backend["app_starts"], backend["connect_seconds_median"]), (1, 3))
        self.assertEqual([s["seconds"] for s in backend["gps_stalls"]], [120],
                         "a planned stop and the idle time before a teleport are not stalls")
        self.assertEqual(backend["connection"]["route_failed"]["count"], 1)
        self.assertEqual(backend["wifi_error_types"], {"ConnectionResetError": 1, "Host is down": 1})
        self.assertIn("Wi-Fi 連線錯誤 2 次：連線被重置 1、手機不在網路上 1", text)
        self.assertIn("路線因 GPS 送不出去而停止 1 次", text)
        self.assertIn("剩 2.5 天", text)
        self.assertEqual(backend["errors_by_logger"], {"core.device_manager": 1, "core.simulation_engine": 1,
                                                       "core.navigator": 1})

    def test_no_identifier_address_or_coordinate_reaches_the_report(self):
        self.write_logs()
        blob = json.dumps(build_report(self.logs, self.data, now=NOW), ensure_ascii=False)
        self.assertNotRegex(blob, r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")
        self.assertNotIn(UDID[9:], blob)
        self.assertNotIn("dddd", blob)
        self.assertIsNone(re.search(r"25\.0339|121\.5644", blob))

    def test_missing_logs_still_give_a_readable_report(self):
        report = build_report(self.logs, self.data, now=NOW)
        self.assertIn("使用 0 次", report["text"])
        self.assertIn("每天送 GPS：沒有紀錄", report["text"])


class DiagnosticReportApiTests(unittest.TestCase):
    def test_save_writes_the_text_under_the_data_folder(self):
        app = FastAPI()
        app.include_router(diagnostics.router)

        async def fake_report(days):
            return {"text": f"LocWarp 診斷報告（最近 {days} 天）"}

        with tempfile.TemporaryDirectory() as tmp, patch.object(diagnostics, "_report", fake_report), \
                patch.object(config, "DATA_DIR", Path(tmp)):
            body = TestClient(app).post("/api/diagnostics/report/save?days=3").json()
            saved = list((Path(tmp) / "diag").glob("report-*.txt"))
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].read_text(encoding="utf-8"), "LocWarp 診斷報告（最近 3 天）\n")
            self.assertTrue(body["file"].endswith(saved[0].name))
        self.assertEqual(TestClient(app).get("/api/diagnostics/report?days=99").status_code, 422)


if __name__ == "__main__":
    unittest.main()
