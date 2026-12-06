"""Mock-only regression tests for the read-only WDA health gate."""

import importlib.util
from pathlib import Path
import sys
import unittest


MODULE_PATH = Path(__file__).parents[2] / "scripts" / "petal_wda_health.py"
SPEC = importlib.util.spec_from_file_location("petal_wda_health", MODULE_PATH)
HEALTH = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = HEALTH
SPEC.loader.exec_module(HEALTH)


class MockHttp:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, method, path, timeout):
        self.calls.append((method, path, timeout))
        response = self.responses[path]
        if isinstance(response, BaseException):
            raise response
        return response


def response(value, status=200):
    return HEALTH.HttpResponse(status, {"value": value})


class PetalWdaHealthTests(unittest.TestCase):
    UDID = "00008000-0000000000000001"
    BUNDLE = "com.nianticlabs.pokemongo"

    def checker(self, responses):
        http = MockHttp(responses)
        checker = HEALTH.WdaHealthChecker(
            udid=self.UDID,
            expected_bundle_id=self.BUNDLE,
            port=18100,
            timeout_seconds=1.25,
            http_get=http,
        )
        return checker, http

    def good_responses(self):
        return {
            "/status": response({"ready": True}),
            "/wda/locked": response(False),
            "/wda/activeAppInfo": response({"bundleId": self.BUNDLE}),
        }

    def test_all_required_gets_pass_http_but_not_identity_gate(self):
        checker, http = self.checker(self.good_responses())

        result = checker.check()

        self.assertTrue(result.http_healthy)
        self.assertFalse(result.ok)
        self.assertFalse(result.identity_verified)
        self.assertEqual(result.reason, "http_identity_unverified")
        self.assertEqual(result.udid, self.UDID)
        self.assertEqual(result.host, "127.0.0.1")
        self.assertEqual(
            http.calls,
            [
                ("GET", "/status", 1.25),
                ("GET", "/wda/locked", 1.25),
                ("GET", "/wda/activeAppInfo", 1.25),
            ],
        )
        output = result.to_dict()
        self.assertEqual(output["identity_basis"], "loopback_http_without_udid_binding")
        self.assertIn("USB", output["identity_note"])

    def test_status_must_be_ready_and_stops_before_other_endpoints(self):
        responses = self.good_responses()
        responses["/status"] = response({"ready": False})
        checker, http = self.checker(responses)

        result = checker.check()

        self.assertFalse(result.http_healthy)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "status_failed")
        self.assertEqual(http.calls, [("GET", "/status", 1.25)])
        self.assertEqual(result.checks["status"]["reason"], "status_not_ready")

    def test_locked_true_fails_closed_and_does_not_read_active_app(self):
        responses = self.good_responses()
        responses["/wda/locked"] = response(True)
        checker, http = self.checker(responses)

        result = checker.check()

        self.assertFalse(result.http_healthy)
        self.assertEqual(result.reason, "locked_failed")
        self.assertEqual(
            http.calls,
            [("GET", "/status", 1.25), ("GET", "/wda/locked", 1.25)],
        )
        self.assertEqual(result.checks["locked"]["reason"], "device_locked_or_unknown")

    def test_active_app_requires_exact_bundle_id(self):
        responses = self.good_responses()
        responses["/wda/activeAppInfo"] = response(
            {"bundleId": self.BUNDLE + ".other"}
        )
        checker, _ = self.checker(responses)

        result = checker.check()

        self.assertFalse(result.http_healthy)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "active_app_failed")
        self.assertEqual(result.checks["active_app"]["reason"], "active_app_mismatch")

    def test_http_status_and_json_shape_are_required(self):
        responses = self.good_responses()
        responses["/status"] = response({"ready": True}, status=500)
        checker, _ = self.checker(responses)
        result = checker.check()
        self.assertEqual(result.checks["status"], {"ok": False, "http_status": 500, "reason": "http_status"})

        responses = self.good_responses()
        responses["/status"] = HEALTH.HttpResponse(200, b"not-json")
        checker, _ = self.checker(responses)
        result = checker.check()
        self.assertEqual(result.checks["status"]["reason"], "invalid_json")

        responses = self.good_responses()
        responses["/status"] = HEALTH.HttpResponse(200, {"value": {"ready": 1}})
        checker, _ = self.checker(responses)
        result = checker.check()
        self.assertEqual(result.checks["status"]["reason"], "status_not_ready")

    def test_transport_failure_is_bounded_and_fail_closed(self):
        responses = self.good_responses()
        responses["/status"] = TimeoutError()
        checker, http = self.checker(responses)

        result = checker.check()

        self.assertFalse(result.http_healthy)
        self.assertEqual(result.checks["status"]["reason"], "timeout")
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.calls[0][2], 1.25)

    def test_remote_host_is_rejected_before_any_http_call(self):
        http = MockHttp(self.good_responses())
        with self.assertRaisesRegex(ValueError, "fixed loopback"):
            HEALTH.WdaHealthChecker(
                udid=self.UDID,
                expected_bundle_id=self.BUNDLE,
                host="192.0.2.10",
                http_get=http,
            )
        self.assertEqual(http.calls, [])

    def test_invalid_identity_inputs_and_unbounded_timeout_are_rejected(self):
        with self.assertRaises(ValueError):
            HEALTH.WdaHealthChecker(udid="", expected_bundle_id=self.BUNDLE)
        with self.assertRaises(ValueError):
            HEALTH.WdaHealthChecker(udid=self.UDID, expected_bundle_id=self.BUNDLE, timeout_seconds=0)
        with self.assertRaises(ValueError):
            HEALTH.WdaHealthChecker(udid=self.UDID, expected_bundle_id=self.BUNDLE, timeout_seconds=float("inf"))
        with self.assertRaises(ValueError):
            HEALTH.WdaHealthChecker(udid=self.UDID, expected_bundle_id=self.BUNDLE, timeout_seconds=11)

    def test_checker_has_no_control_endpoint_or_session_request(self):
        checker, http = self.checker(self.good_responses())
        checker.check()
        self.assertTrue(all(method == "GET" for method, _, _ in http.calls))
        self.assertNotIn("/session", [path for _, path, _ in http.calls])
        self.assertNotIn("/wda/touch", [path for _, path, _ in http.calls])
        self.assertNotIn("/wda/launch", [path for _, path, _ in http.calls])


if __name__ == "__main__":
    unittest.main()
