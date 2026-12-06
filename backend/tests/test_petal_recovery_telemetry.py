"""Focused contract tests for the low-stock recovery telemetry boundary."""

import unittest

from core.petal_service import _sanitize_diagnostics


class PetalRecoveryTelemetryTests(unittest.TestCase):
    def test_count_read_retry_issue_codes_survive_service_allowlist(self):
        payload = {
            "issues": [
                {"code": "source_count_unreadable", "flower": "白色花瓣"},
                {"code": "low_stock_read_retry", "flower": "黃色花瓣"},
                {"code": "arbitrary_worker_text", "flower": "紅色花瓣"},
            ],
            "recovery_attempt": 1,
            "max_recovery_attempts": 3,
            "retry_in_seconds": 2,
            # These fields are intentionally not part of the contract.
            "raw_ocr": "private screen text",
            "retry_detail": {"path": "/private/screenshot.png"},
        }

        result = _sanitize_diagnostics(payload)

        self.assertEqual(
            result,
            {
                "issues": [
                    {"code": "source_count_unreadable", "flower": "白色花瓣"},
                    {"code": "low_stock_read_retry", "flower": "黃色花瓣"},
                ],
                "recovery_attempt": 1,
                "max_recovery_attempts": 3,
                "retry_in_seconds": 2,
            },
        )
        self.assertNotIn("raw_ocr", result)
        self.assertNotIn("retry_detail", result)

    def test_allowlist_does_not_turn_unknown_count_into_zero_or_new_fields(self):
        result = _sanitize_diagnostics({
            "issues": [{"code": "source_count_unreadable", "flower": "白色花瓣", "count": None}],
            "header_remaining": None,
            "remaining": None,
            "attempt": 2,
            "next_retry": 4,
        })

        self.assertEqual(result["issues"], [{
            "code": "source_count_unreadable",
            "flower": "白色花瓣",
            "count": None,
        }])
        self.assertIsNone(result["header_remaining"])
        self.assertNotIn("remaining", result)
        self.assertNotIn("attempt", result)
        self.assertNotIn("next_retry", result)


if __name__ == "__main__":
    unittest.main()
