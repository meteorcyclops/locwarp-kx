"""Bounded telemetry contract for the conservative mushroom icon detector."""

from __future__ import annotations

import json
import os
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from core.mushroom_icons import (
    ENABLED_TYPES,
    MAX_DIAGNOSTIC_PROPOSAL_DETAILS,
    MODEL_VERSION,
    REFERENCE_ONLY,
    detect_element_icons,
)


REFERENCE_PATH = Path(
    os.environ.get("LOCWARP_MUSHROOM_REFERENCE_DIR", "/Users/USER/Downloads")
) / "S__32776197_0.jpg"


def _encode(image: Image.Image) -> bytes:
    output = BytesIO()
    image.save(output, format="JPEG", quality=90)
    return output.getvalue()


class MushroomIconDiagnosticsTests(unittest.TestCase):
    def test_invalid_input_still_has_closed_scope_diagnostics(self) -> None:
        result = detect_element_icons(b"not-an-image")
        diagnostics = result["diagnostics"]

        self.assertEqual(diagnostics["enabled_types"], list(ENABLED_TYPES))
        self.assertEqual(diagnostics["available_types"], list(ENABLED_TYPES))
        self.assertTrue(diagnostics["profiles_loaded"])
        self.assertEqual(diagnostics["model_version"], MODEL_VERSION)
        self.assertIs(diagnostics["reference_only"], REFERENCE_ONLY)
        self.assertIn("electric", diagnostics["enabled_types"])
        self.assertTrue(diagnostics["channels"]["electric"]["profiles_available"])
        self.assertEqual(diagnostics["component_count"], 0)
        self.assertEqual(diagnostics["proposal_count"], 0)
        self.assertEqual(diagnostics["proposal_details"], [])
        json.dumps(result)

    def test_map_gate_rejection_reports_no_proposals(self) -> None:
        result = detect_element_icons(_encode(Image.new("RGB", (869, 1884), (242, 242, 242))))
        diagnostics = result["diagnostics"]

        self.assertEqual(result["reason"], "not_a_portrait_map_frame")
        self.assertEqual(diagnostics["gates"]["map_frame"], "rejected")
        self.assertEqual(diagnostics["gates"]["reference_profiles"], "not_evaluated")
        self.assertEqual(diagnostics["component_count"], 0)
        self.assertEqual(diagnostics["proposal_count"], 0)

    @unittest.skipUnless(REFERENCE_PATH.exists(), "reference screenshot unavailable")
    def test_low_similarity_is_reported_without_creating_a_candidate(self) -> None:
        # Exercise the existing score filter in isolation.  The patch changes
        # only the similarity source for this test; thresholds and detector
        # scope remain those of the production implementation.
        with patch("core.mushroom_icons._similarity", return_value=0.10):
            result = detect_element_icons(REFERENCE_PATH.read_bytes(), model="reference")
        diagnostics = result["diagnostics"]

        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(diagnostics["candidate_count"], 0)
        self.assertGreater(diagnostics["scored_proposal_count"], 0)
        self.assertEqual(
            diagnostics["filter_rejections"]["score_below_minimum"],
            diagnostics["scored_proposal_count"],
        )
        self.assertEqual(diagnostics["filter_rejections"]["score_margin_below_minimum"], 0)
        scored_details = [
            detail for detail in diagnostics["proposal_details"] if "score" in detail
        ]
        self.assertTrue(scored_details)
        self.assertTrue(all(detail["score"] == 0.10 for detail in scored_details))

    @unittest.skipUnless(REFERENCE_PATH.exists(), "reference screenshot unavailable")
    def test_reference_reports_counts_filter_reasons_and_bounded_details(self) -> None:
        result = detect_element_icons(REFERENCE_PATH.read_bytes())
        diagnostics = result["diagnostics"]
        filters = diagnostics["filter_rejections"]

        self.assertEqual(result["outcome"], "candidates")
        self.assertEqual(diagnostics["gates"], {
            "map_frame": "accepted",
            "reference_profiles": "available",
        })
        self.assertGreater(diagnostics["component_count"], 0)
        self.assertGreater(diagnostics["proposal_count"], 0)
        self.assertEqual(
            diagnostics["scored_proposal_count"],
            diagnostics["accepted_proposal_count"],
        )
        self.assertEqual(diagnostics["candidate_count"], len(result["candidates"]))
        self.assertGreater(filters["foreground_below_minimum"], 0)
        self.assertGreater(filters["nms_overlap"], 0)
        self.assertLessEqual(
            len(diagnostics["proposal_details"]),
            MAX_DIAGNOSTIC_PROPOSAL_DETAILS,
        )
        for detail in diagnostics["proposal_details"]:
            self.assertIn("bbox", detail)
            if "best_type" in detail:
                self.assertIn(detail["best_type"], ENABLED_TYPES)
                self.assertIn("score", detail)
                self.assertGreaterEqual(detail["score"], 0.0)
                self.assertLessEqual(detail["score"], 1.0)
            self.assertTrue(
                "rejection_reason" in detail or detail.get("status") == "candidate"
            )
        json.dumps(result)

    @unittest.skipUnless(REFERENCE_PATH.exists(), "reference screenshot unavailable")
    def test_diagnostics_keep_best_type_counts_within_five_type_scope(self) -> None:
        # A valid reference frame is enough to verify that telemetry's support
        # and best-type fields stay within the five explicitly enabled types.
        result = detect_element_icons(REFERENCE_PATH.read_bytes())
        self.assertEqual(
            set(result["diagnostics"]["best_type_counts"]),
            set(ENABLED_TYPES),
        )
        self.assertEqual(
            set(result["diagnostics"]["accepted_type_counts"]),
            set(ENABLED_TYPES),
        )


if __name__ == "__main__":
    unittest.main()
