"""Reference-fit and conservative negative tests for mushroom_icons.

These tests intentionally exercise the four original supplied screenshots and a small
number of derived placements.  They are a reference-fit smoke suite, not an
independent accuracy evaluation: unseen game maps still require new labelled
data and human review.
"""

from __future__ import annotations

import inspect
import json
import os
import time
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

from core.mushroom_icons import (
    MAX_IMAGE_BYTES,
    MAX_IMAGE_PIXELS,
    LEGACY_MODEL_VERSION,
    REFERENCE_MODEL_VERSION,
    REFERENCE_BBOX_PX,
    detect_element_icons as _detect_any,
)


def detect_element_icons(image_bytes):
    """These are reference-window regression tests; see test_mushroom_marker_model."""
    return _detect_any(image_bytes, model="reference")


REFERENCE_DIR = Path(os.environ.get("LOCWARP_MUSHROOM_REFERENCE_DIR", "/Users/USER/Downloads"))
REFERENCE_PATHS = {
    "fire": REFERENCE_DIR / "S__32776197_0.jpg",
    "crystal": REFERENCE_DIR / "S__32776198_0.jpg",
    "water": REFERENCE_DIR / "S__32776195_0.jpg",
    "poison": REFERENCE_DIR / "S__32776196_0.jpg",
}
REFERENCE_AVAILABLE = all(path.exists() for path in REFERENCE_PATHS.values())
requires_reference = unittest.skipUnless(
    REFERENCE_AVAILABLE,
    "reference screenshots unavailable; set LOCWARP_MUSHROOM_REFERENCE_DIR",
)


def _encode(image: Image.Image, *, format: str = "JPEG") -> bytes:
    output = BytesIO()
    image.save(output, format=format, quality=90 if format == "JPEG" else None)
    return output.getvalue()


def _reference_image(kind: str) -> Image.Image:
    return Image.open(REFERENCE_PATHS[kind]).convert("RGB")


def _blank_centre(kind: str) -> Image.Image:
    image = _reference_image(kind)
    # A quiet map tile removes the labelled target while leaving ordinary
    # nearby mushrooms and the rest of the UI in place.
    background = image.crop((100, 700, 261, 816)).resize((161, 116), Image.Resampling.BILINEAR)
    image.paste(background, REFERENCE_BBOX_PX[:2])
    return image


def _relocated_target(base_kind: str, target_kind: str, x: int, y: int) -> Image.Image:
    image = _blank_centre(base_kind)
    target = _reference_image(target_kind).crop((350, 842, 511, 958))
    mask = Image.new("L", target.size, 0)
    ImageDraw.Draw(mask).rectangle((0, 0, target.width - 1, 96), fill=255)
    image.paste(target, (x, y), mask)
    return image


class MushroomIconContractTests(unittest.TestCase):
    """Portable contract, UI-negative, and resource-guard checks."""

    def test_public_signature_is_bytes_only(self) -> None:
        parameters = list(inspect.signature(_detect_any).parameters.values())
        positional = [p.name for p in parameters if p.kind is not inspect.Parameter.KEYWORD_ONLY]
        self.assertEqual(positional, ["image_bytes"])
        self.assertEqual([p.name for p in parameters if p.kind is inspect.Parameter.KEYWORD_ONLY], ["model", "legacy", "edge_candidates"])
        self.assertEqual(detect_element_icons("/tmp/not-an-image")["reason"], "invalid_image_bytes")

    def test_ui_only_white_frame_is_unknown(self) -> None:
        image = Image.new("RGB", (869, 1884), (242, 242, 242))
        result = detect_element_icons(_encode(image))
        self.assertEqual(result["screen_state"], "unknown")
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["candidates"], [])

    def test_uniform_green_nonmap_is_unknown(self) -> None:
        image = Image.new("RGB", (869, 1884), (80, 176, 80))
        result = detect_element_icons(_encode(image))
        self.assertEqual(result["screen_state"], "unknown")
        self.assertEqual(result["outcome"], "unknown")

    def test_landscape_dimension_is_unknown(self) -> None:
        image = Image.new("RGB", (1884, 869), (80, 176, 80))
        result = detect_element_icons(_encode(image))
        self.assertEqual(result["screen_state"], "unknown")

    def test_tiny_dimension_is_unknown(self) -> None:
        image = Image.new("RGB", (100, 100), (80, 176, 80))
        result = detect_element_icons(_encode(image))
        self.assertEqual(result["screen_state"], "unknown")

    def test_corrupt_bytes_are_unknown(self) -> None:
        result = detect_element_icons(b"not-a-jpeg")
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["candidates"], [])

    def test_oversized_byte_payload_is_rejected_before_decode(self) -> None:
        result = detect_element_icons(b"x" * (MAX_IMAGE_BYTES + 1))
        self.assertEqual(result["reason"], "image_bytes_too_large")
        self.assertEqual(result["candidates"], [])

    def test_oversized_pixel_header_is_rejected(self) -> None:
        image = Image.new("RGB", (5000, 5000), (80, 176, 80))
        result = detect_element_icons(_encode(image))
        self.assertEqual(result["reason"], "image_pixels_too_large")
        self.assertEqual(result["candidates"], [])
        self.assertGreater(5000 * 5000, MAX_IMAGE_PIXELS)

    def test_reference_profiles_are_compact_and_path_free(self) -> None:
        profile_path = Path(__file__).parents[1] / "data" / "mushroom_icons" / "profiles.json"
        payload = json.loads(profile_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["model_version"], REFERENCE_MODEL_VERSION)
        self.assertTrue(payload["reference_only"])
        self.assertEqual(
            {profile["type"] for profile in payload["profiles"]},
            set(REFERENCE_PATHS) | {"electric"},
        )
        self.assertTrue(all(len(profile["patch"]) == 24 * 18 * 4 for profile in payload["profiles"]))
        self.assertNotIn("/Users/USER/Downloads", profile_path.read_text(encoding="utf-8"))


class MushroomIconReferenceFitTests(unittest.TestCase):
    """Tests requiring the four original labelled screenshots.

    These are intentionally reference-fit checks, not an independent
    accuracy evaluation.  The contract/guard suite below always runs.
    """

    @classmethod
    def setUpClass(cls) -> None:
        if not REFERENCE_AVAILABLE:
            raise unittest.SkipTest(
                "reference screenshots unavailable; set LOCWARP_MUSHROOM_REFERENCE_DIR"
            )

    @requires_reference
    def test_fire_reference_candidate(self) -> None:
        self._assert_reference("fire")

    @requires_reference
    def test_crystal_reference_candidate(self) -> None:
        self._assert_reference("crystal")

    @requires_reference
    def test_water_reference_candidate(self) -> None:
        self._assert_reference("water")

    @requires_reference
    def test_poison_reference_candidate(self) -> None:
        self._assert_reference("poison")

    def _assert_reference(self, expected: str) -> None:
        result = detect_element_icons(REFERENCE_PATHS[expected].read_bytes())
        self.assertEqual(result["screen_state"], "map")
        self.assertEqual(result["outcome"], "candidates")
        self.assertTrue(result["reference_only"])
        self.assertIn("size_unverified", result["reason"])
        self.assertTrue(result["candidates"])
        candidate = max(result["candidates"], key=lambda item: item["score"])
        self.assertEqual(candidate["type"], expected)
        self.assertGreaterEqual(candidate["score"], 0.80)
        self.assertFalse(candidate["size_verified"])
        self.assertAlmostEqual(candidate["bbox"]["x"], REFERENCE_BBOX_PX[0] / 869, places=5)
        self.assertAlmostEqual(candidate["bbox"]["y"], REFERENCE_BBOX_PX[1] / 1884, places=5)

    @requires_reference
    def test_reference_candidate_fields_are_json_safe(self) -> None:
        result = detect_element_icons(REFERENCE_PATHS["fire"].read_bytes())
        json.dumps(result)
        for candidate in result["candidates"]:
            self.assertEqual(set(candidate), {"type", "score", "bbox", "size_verified", "template_id", "object_evidence"})
            self.assertGreaterEqual(candidate["score"], 0.0)
            self.assertLessEqual(candidate["score"], 1.0)

    @requires_reference
    def test_all_reference_boxes_are_normalized(self) -> None:
        for kind, path in REFERENCE_PATHS.items():
            with self.subTest(kind=kind):
                result = detect_element_icons(path.read_bytes())
                for candidate in result["candidates"]:
                    box = candidate["bbox"]
                    self.assertGreaterEqual(box["x"], 0.0)
                    self.assertGreaterEqual(box["y"], 0.0)
                    self.assertGreater(box["width"], 0.0)
                    self.assertGreater(box["height"], 0.0)
                    self.assertLessEqual(box["x"] + box["width"], 1.000001)
                    self.assertLessEqual(box["y"] + box["height"], 1.000001)

    @requires_reference
    def test_resized_half_fire(self) -> None:
        self._assert_resized("fire", 0.5)

    @requires_reference
    def test_resized_half_crystal(self) -> None:
        self._assert_resized("crystal", 0.5)

    @requires_reference
    def test_resized_half_water(self) -> None:
        self._assert_resized("water", 0.5)

    @requires_reference
    def test_resized_half_poison(self) -> None:
        self._assert_resized("poison", 0.5)

    @requires_reference
    def test_resized_large_fire(self) -> None:
        self._assert_resized("fire", 1.5)

    @requires_reference
    def test_resized_large_crystal(self) -> None:
        self._assert_resized("crystal", 1.5)

    @requires_reference
    def test_resized_large_water(self) -> None:
        self._assert_resized("water", 1.5)

    @requires_reference
    def test_resized_large_poison(self) -> None:
        self._assert_resized("poison", 1.5)

    def _assert_resized(self, expected: str, factor: float) -> None:
        image = _reference_image(expected)
        image = image.resize((round(image.width * factor), round(image.height * factor)), Image.Resampling.BILINEAR)
        result = detect_element_icons(_encode(image))
        self.assertEqual(result["outcome"], "candidates")
        self.assertEqual(max(result["candidates"], key=lambda item: item["score"])["type"], expected)

    @requires_reference
    def test_blank_centre_rejects_nearby_ordinary_mushrooms(self) -> None:
        for kind in REFERENCE_PATHS:
            with self.subTest(kind=kind):
                result = detect_element_icons(_encode(_blank_centre(kind)))
                self.assertEqual(result["screen_state"], "map")
                self.assertEqual(result["outcome"], "unknown")
                self.assertEqual(result["candidates"], [])

    @requires_reference
    def test_avatar_only_centre_is_rejected(self) -> None:
        image = _blank_centre("fire")
        original = _reference_image("fire").crop(REFERENCE_BBOX_PX)
        mask = Image.new("L", original.size, 0)
        ImageDraw.Draw(mask).rectangle((0, 58, original.width - 1, original.height - 1), fill=255)
        image.paste(original, REFERENCE_BBOX_PX[:2], mask)
        result = detect_element_icons(_encode(image))
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["candidates"], [])

    @requires_reference
    def test_off_center_fire_is_a_candidate(self) -> None:
        result = detect_element_icons(_encode(_relocated_target("crystal", "fire", 180, 1030)))
        self.assertEqual(result["outcome"], "candidates")
        fire = [candidate for candidate in result["candidates"] if candidate["type"] == "fire"]
        self.assertTrue(fire)
        self.assertAlmostEqual(fire[0]["bbox"]["x"], 180 / 869, delta=0.05)
        self.assertAlmostEqual(fire[0]["bbox"]["y"], 1030 / 1884, delta=0.05)

    @requires_reference
    def test_multi_target_spatial_candidates(self) -> None:
        image = _relocated_target("crystal", "fire", 180, 1030)
        target = _reference_image("crystal").crop(REFERENCE_BBOX_PX)
        mask = Image.new("L", target.size, 0)
        ImageDraw.Draw(mask).rectangle((0, 0, target.width - 1, 96), fill=255)
        image.paste(target, (550, 1150), mask)
        result = detect_element_icons(_encode(image))
        types = {candidate["type"] for candidate in result["candidates"]}
        self.assertIn("fire", types)
        self.assertIn("crystal", types)
        self.assertLessEqual(len(result["candidates"]), 20)

    @requires_reference
    def test_no_candidate_claims_found_or_large_verified(self) -> None:
        for path in REFERENCE_PATHS.values():
            result = detect_element_icons(path.read_bytes())
            self.assertNotEqual(result["outcome"], "found")
            self.assertNotEqual(result["outcome"], "large_verified")
            self.assertTrue(all(not candidate["size_verified"] for candidate in result["candidates"]))

    @requires_reference
    def test_reference_only_model_version_is_stable(self) -> None:
        result = detect_element_icons(REFERENCE_PATHS["poison"].read_bytes())
        self.assertEqual(result["model_version"], LEGACY_MODEL_VERSION)
        self.assertIs(result["reference_only"], True)

    @requires_reference
    def test_benchmark_each_reference_under_one_second(self) -> None:
        elapsed = []
        for path in REFERENCE_PATHS.values():
            started = time.perf_counter()
            result = detect_element_icons(path.read_bytes())
            elapsed.append((time.perf_counter() - started) * 1000.0)
            self.assertIn(result["outcome"], {"candidates", "unknown"})
        self.assertLess(max(elapsed), 1000.0)


if __name__ == "__main__":
    unittest.main()
