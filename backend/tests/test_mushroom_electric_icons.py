"""Offline electric-channel tests for the bounded mushroom icon detector."""

from __future__ import annotations

import io
import json
import unittest
from pathlib import Path

from PIL import Image

from core.mushroom_icons import (
    ELECTRIC_REFERENCE_BBOX_PX,
    MODEL_VERSION,
    REFERENCE_MODEL_VERSION,
    detect_element_icons as _detect_any,
)


def detect_element_icons(image_bytes):
    return _detect_any(image_bytes, model="reference")


MARKED_PATH = Path("/Users/USER/Downloads/S__32849922.jpg")
DESERTO_PATH = Path(
    "/Users/USER/locwarp-fixtures/"
    "work/deserto-diagnosis-9_s4nn1f/deserto-original.png"
)
PROFILE_PATH = Path(__file__).parents[1] / "data" / "mushroom_icons" / "profiles.json"
MAIN_REFERENCE_PATHS = {
    "fire": Path("/Users/USER/Downloads/S__32776197_0.jpg"),
    "crystal": Path("/Users/USER/Downloads/S__32776198_0.jpg"),
    "water": Path("/Users/USER/Downloads/S__32776195_0.jpg"),
    "poison": Path("/Users/USER/Downloads/S__32776196_0.jpg"),
}


def _encode(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=90)
    return output.getvalue()


def _electric_candidates(result: dict) -> list[dict]:
    return [candidate for candidate in result["candidates"] if candidate["type"] == "electric"]


@unittest.skipUnless(MARKED_PATH.exists(), "labelled electric reference unavailable")
class MushroomElectricReferenceTests(unittest.TestCase):
    def test_marked_large_electric_is_candidate_only(self) -> None:
        result = detect_element_icons(MARKED_PATH.read_bytes())
        electric = _electric_candidates(result)

        self.assertTrue(electric)
        self.assertEqual(result["outcome"], "candidates")
        self.assertNotEqual(result["outcome"], "found")
        self.assertNotEqual(result["outcome"], "large_verified")
        candidate = max(electric, key=lambda item: item["score"])
        self.assertGreaterEqual(candidate["score"], 0.80)
        self.assertFalse(candidate["size_verified"])
        self.assertAlmostEqual(
            candidate["bbox"]["x"], ELECTRIC_REFERENCE_BBOX_PX[0] / 869, delta=0.035
        )
        self.assertAlmostEqual(
            candidate["bbox"]["y"], ELECTRIC_REFERENCE_BBOX_PX[1] / 1884, delta=0.035
        )
        channel = result["diagnostics"]["channels"]["electric"]
        self.assertEqual(channel["candidate_count"], len(electric))
        self.assertGreater(channel["scored_proposal_count"], 0)

    @unittest.skipUnless(DESERTO_PATH.exists(), "Deserto replay unavailable")
    def test_deserto_replay_is_electric_candidate_only(self) -> None:
        result = detect_element_icons(DESERTO_PATH.read_bytes())
        electric = _electric_candidates(result)

        self.assertTrue(electric)
        self.assertEqual(result["outcome"], "candidates")
        self.assertTrue(all(not item["size_verified"] for item in electric))
        self.assertTrue(all(item["type"] == "electric" for item in result["candidates"]))
        self.assertGreaterEqual(max(item["score"] for item in electric), 0.47)
        channel = result["diagnostics"]["channels"]["electric"]
        self.assertGreater(channel["component_count"], 0)
        self.assertGreater(channel["proposal_count"], 0)

    def test_plain_ordinary_yellow_component_does_not_pass_large_gate(self) -> None:
        # Keep the ordinary yellow mushroom in the frame while masking only
        # the labelled electric target in memory.  No derived image is saved.
        image = Image.open(MARKED_PATH).convert("RGB")
        background = image.crop((500, 654, 661, 770))
        image.paste(background, ELECTRIC_REFERENCE_BBOX_PX[:2])
        result = detect_element_icons(_encode(image))

        self.assertFalse(_electric_candidates(result))
        channel = result["diagnostics"]["channels"]["electric"]
        self.assertEqual(channel["candidate_count"], 0)
        self.assertEqual(channel["proposal_count"], 0)
        self.assertGreater(channel["filter_rejections"]["component_below_large_minimum"], 0)

    def test_original_four_retain_type_mapping_without_electric_candidates(self) -> None:
        for expected, path in MAIN_REFERENCE_PATHS.items():
            with self.subTest(expected=expected):
                result = detect_element_icons(path.read_bytes())
                self.assertTrue(result["candidates"])
                self.assertEqual(
                    max(result["candidates"], key=lambda item: item["score"])["type"],
                    expected,
                )
                self.assertFalse(_electric_candidates(result))

    def test_electric_profile_is_compact_and_crop_guarded(self) -> None:
        payload = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
        # The compact asset schema and the classifier output model are
        # intentionally separate version fields.  The loader validates the
        # former; detector results report the latter.
        self.assertEqual(payload["model_version"], REFERENCE_MODEL_VERSION)
        electric = next(profile for profile in payload["profiles"] if profile["type"] == "electric")
        self.assertEqual(electric["source_crop"], list(ELECTRIC_REFERENCE_BBOX_PX))
        self.assertEqual(electric["source_dimensions"], [869, 1884])
        self.assertEqual(electric["patch_dimensions"], [24, 18])
        self.assertEqual(len(electric["patch"]), 24 * 18 * 4)
        self.assertNotIn("S__32849922.jpg", PROFILE_PATH.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
