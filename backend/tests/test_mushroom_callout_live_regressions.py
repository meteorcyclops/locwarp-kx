"""Live-image regressions for the black mushroom callout evidence gate.

The optional artifacts are read-only acceptance captures.  The synthetic cases
keep the safety guards portable when those captures are not present in CI.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import unittest

from PIL import Image, ImageDraw

from core.mushroom_callout import callout_evidence


ARTIFACT_ROOT = Path(os.environ.get(
    "LOCWARP_MUSHROOM_LIVE_ARTIFACT_DIR",
    "/Users/USER/locwarp-fixtures/work",
))
FIRE_DIR = ARTIFACT_ROOT / "target_device-city-scan-01"
GRAY_DIR = ARTIFACT_ROOT / "target_device-mushroom-calibration-08"
LIVE_FIRE_AVAILABLE = all((FIRE_DIR / f"frame-{index:03d}.{suffix}").exists()
                          for index in (7, 8, 9, 10) for suffix in ("json", "png"))
LIVE_GRAY_AVAILABLE = (GRAY_DIR / "frame-01.json").exists() and (GRAY_DIR / "frame-01.png").exists()


def _png_bytes(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _synthetic_frame(
    *,
    arrow: bool = True,
    dark: bool = True,
    forbidden: bool = False,
    title: bool = True,
    arrow_text: bool = False,
) -> dict[str, object]:
    image = Image.new("RGB", (1179, 2556), (70, 170, 60))
    draw = ImageDraw.Draw(image)
    card_colour = (25, 35, 20) if dark else (225, 225, 225)
    draw.rectangle((109, 980, 470, 1120), fill=card_colour)
    # This is a chevron shape, not a hard-coded tap point.  The production
    # helper must recover its rendered pixels and compute the centre.
    if arrow:
        draw.line([(430, 1030), (450, 1045), (430, 1060)], fill=(255, 255, 255), width=4, joint="curve")
    lines: list[dict[str, object]] = []
    if title:
        lines.append({
            "text": "一般 灰色蘑菇",
            "confidence": 0.50,
            "x": 0.1194,
            "y": 0.3908,
            "width": 0.2108,
            "height": 0.0178,
        })
    lines.append({
        "text": "測試地點名稱",
        "confidence": 1.0,
        "x": 0.1069,
        "y": 0.4084,
        "width": 0.2327,
        "height": 0.0176,
    })
    if arrow_text:
        lines.append({
            "text": ">",
            "confidence": 0.30,
            "x": 0.3459,
            "y": 0.4026,
            "width": 0.0377,
            "height": 0.0145,
        })
    if forbidden:
        lines.append({
            "text": "參加",
            "confidence": 0.99,
            "x": 0.12,
            "y": 0.421,
            "width": 0.08,
            "height": 0.012,
        })
    return {"image_bytes": _png_bytes(image), "ocr": {"lines": lines}}


def _live_frame(directory: Path, index: int, *, padding: int = 3) -> dict[str, object]:
    stem = f"frame-{index:0{padding}d}"
    frame = json.loads((directory / f"{stem}.json").read_text(encoding="utf-8"))
    frame["image_bytes"] = (directory / f"{stem}.png").read_bytes()
    return frame


def _top_edge_frame() -> dict[str, object]:
    """Synthetic equivalent of the live Ca' di David top-edge callout."""
    image = Image.new("RGB", (1179, 2556), (70, 170, 60))
    draw = ImageDraw.Draw(image)
    draw.rectangle((330, 135, 820, 310), fill=(20, 28, 18))
    lines = [
        {"text": "9:52", "confidence": 1.0, "x": .09, "y": .025,
         "width": .10, "height": .019},
        {"text": "小紫色蘑菇", "confidence": 1.0, "x": .393, "y": .068,
         "width": .176, "height": .018},
        {"text": "Mysterious Playground", "confidence": 1.0, "x": .314, "y": .089,
         "width": .330, "height": .019},
        {"text": ">", "confidence": .30, "x": .651, "y": .078,
         "width": .025, "height": .020},
    ]
    return {"image_bytes": _png_bytes(image), "ocr": {"lines": lines}}


def _fire_selected_point() -> dict[str, float]:
    frame = json.loads((FIRE_DIR / "frame-007.json").read_text(encoding="utf-8"))
    box = frame["icon_candidates"][0]["bbox"]
    return {"x": box["x"] + box["width"] / 2.0, "y": box["y"] + box["height"] / 2.0}


class MushroomCalloutLiveRegressionTests(unittest.TestCase):
    @unittest.skipUnless(LIVE_FIRE_AVAILABLE, "target_device city callout artifacts unavailable")
    def test_live_fire_callout_uses_rendered_arrow_when_ocr_drops_it(self) -> None:
        result = callout_evidence(_live_frame(FIRE_DIR, 10), selected_point=_fire_selected_point())

        self.assertTrue(result["valid"])
        self.assertEqual(result["reason"], "callout_verified")
        self.assertGreater(result["tap"]["x"], 0.83)
        self.assertLess(result["tap"]["x"], 0.86)
        self.assertGreater(result["tap"]["y"], 0.49)
        self.assertLess(result["tap"]["y"], 0.51)

    @unittest.skipUnless(LIVE_FIRE_AVAILABLE, "target_device city callout artifacts unavailable")
    def test_live_fire_repeated_details_frames_keep_the_same_arrow_geometry(self) -> None:
        selected_point = _fire_selected_point()
        results = [callout_evidence(_live_frame(FIRE_DIR, index), selected_point=selected_point)
                   for index in (8, 9, 10)]

        self.assertTrue(all(result["valid"] for result in results))
        taps = [result["tap"] for result in results]
        self.assertLess(max(tap["x"] for tap in taps) - min(tap["x"] for tap in taps), 0.002)
        self.assertLess(max(tap["y"] for tap in taps) - min(tap["y"] for tap in taps), 0.002)

    def test_gray_callout_without_arrow_ocr_uses_pixel_geometry(self) -> None:
        frame = _synthetic_frame(arrow=True, arrow_text=False)
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertTrue(result["valid"])
        self.assertEqual(result["reason"], "callout_verified")
        self.assertGreater(result["tap"]["x"], 0.35)
        self.assertLess(result["tap"]["x"], 0.40)

    def test_existing_ocr_arrow_path_remains_valid(self) -> None:
        frame = _synthetic_frame(arrow=False, arrow_text=True)
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertTrue(result["valid"])
        self.assertEqual(result["reason"], "callout_verified")

    def test_top_edge_callout_remains_bound_to_selected_mushroom(self) -> None:
        result = callout_evidence(
            _top_edge_frame(),
            selected_point={"x": .482, "y": .145},
        )

        self.assertTrue(result["valid"])
        self.assertEqual(result["title"], "小紫色蘑菇")
        self.assertEqual(result["reason"], "callout_verified")

    def test_top_edge_callout_still_rejects_unrelated_selected_point(self) -> None:
        result = callout_evidence(
            _top_edge_frame(),
            selected_point={"x": .85, "y": .40},
        )

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "callout_selected_point_mismatch")

    def test_missing_chevron_does_not_guess_a_fixed_tap(self) -> None:
        frame = _synthetic_frame(arrow=False)
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "callout_arrow_missing")
        self.assertIsNone(result["tap"])

    def test_non_chevron_white_component_does_not_become_a_tap(self) -> None:
        frame = _synthetic_frame(arrow=False)
        image = Image.open(io.BytesIO(frame["image_bytes"])).convert("RGB")
        ImageDraw.Draw(image).rectangle((438, 1028, 444, 1062), fill=(255, 255, 255))
        frame["image_bytes"] = _png_bytes(image)

        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "callout_arrow_missing")

    def test_selected_point_binding_is_still_required_for_pixel_arrow(self) -> None:
        result = callout_evidence(_synthetic_frame(), selected_point={"x": 0.80, "y": 0.20})

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "callout_selected_point_mismatch")

    def test_dark_background_guard_is_still_required_for_pixel_arrow(self) -> None:
        result = callout_evidence(
            _synthetic_frame(dark=False, arrow=False, arrow_text=True),
            selected_point={"x": 0.24, "y": 0.481},
        )

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "callout_background_not_dark")

    def test_forbidden_label_guard_is_still_required_for_pixel_arrow(self) -> None:
        result = callout_evidence(
            _synthetic_frame(forbidden=True),
            selected_point={"x": 0.24, "y": 0.481},
        )

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "mushroom_label_forbidden")

    def test_title_guard_is_still_required_for_pixel_arrow(self) -> None:
        result = callout_evidence(
            _synthetic_frame(title=False),
            selected_point={"x": 0.24, "y": 0.481},
        )

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "mushroom_label_missing")

    @unittest.skipUnless(LIVE_GRAY_AVAILABLE, "calibration08 artifacts unavailable")
    def test_calibration08_preceding_gray_frame_does_not_invent_missing_ocr(self) -> None:
        frame = _live_frame(GRAY_DIR, 1, padding=2)
        result = callout_evidence(frame, selected_point={"x": 0.24, "y": 0.481})

        # The screenshot visibly contains a card, but its supplied OCR has no
        # title.  Pixel arrow evidence alone must not bypass the title guard.
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "mushroom_label_missing")


if __name__ == "__main__":
    unittest.main()
