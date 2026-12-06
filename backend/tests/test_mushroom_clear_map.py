"""Hardware-independent regressions for the post-tap clear-map evidence gate."""

from __future__ import annotations

import io
import os
from pathlib import Path
import unittest

from PIL import Image, ImageDraw

from core.mushroom_clear_map import clear_map_evidence
from core.mushroom_map_view import map_view_evidence


ARTIFACT_ROOT = Path(os.environ.get(
    "LOCWARP_MUSHROOM_CLEAR_MAP_ARTIFACT_DIR",
    "/Users/USER/locwarp-fixtures/work",
))
CLEAR_MAP_IMAGE = ARTIFACT_ROOT / "mushroom-kx26.16-installed-user-run" / (
    "15508793a204211e01f9bedfdc458128.png"
)
BAGNOLO_CARD_IMAGE = ARTIFACT_ROOT / "mushroom-kx26.15-installed-user-retry" / (
    "717a5a59a0a630d5bf0c04c9c5c93bdd.png"
)


def _png_bytes(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _frame(
    image_bytes: bytes,
    *,
    mode: str = "birdseye",
    screen_state: str = "map",
    lines: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "image_bytes": image_bytes,
        "screen_state": screen_state,
        "map_view_evidence": {"mode": mode},
        "ocr": {"lines": [] if lines is None else lines},
    }


def _plain_map_bytes() -> bytes:
    image = Image.new("RGB", (1179, 2556), (50, 140, 90))
    return _png_bytes(image)


class MushroomClearMapTests(unittest.TestCase):
    @unittest.skipUnless(CLEAR_MAP_IMAGE.exists(), "installed .16 clear-map capture unavailable")
    def test_real_installed_clear_map_passes_without_ocr(self) -> None:
        image_bytes = CLEAR_MAP_IMAGE.read_bytes()
        with Image.open(io.BytesIO(image_bytes)) as image:
            map_view = map_view_evidence(image)
        result = clear_map_evidence(_frame(
            image_bytes,
            mode=map_view["mode"],
        ))

        self.assertTrue(result["valid"])
        self.assertEqual(result["reason"], "clear_birdseye_map")
        self.assertEqual(result["image_size"], [1179, 2556])

    @unittest.skipUnless(BAGNOLO_CARD_IMAGE.exists(), "installed .15 Bagnolo capture unavailable")
    def test_real_bagnolo_callout_card_rejects_even_without_ocr(self) -> None:
        image_bytes = BAGNOLO_CARD_IMAGE.read_bytes()
        result = clear_map_evidence(_frame(image_bytes))

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "dark_map_card_detected")
        self.assertGreaterEqual(result["dark_component"]["width"], .14)
        self.assertGreaterEqual(result["dark_component"]["height"], .018)
        self.assertGreaterEqual(result["dark_component"]["area"], .0015)
        self.assertGreaterEqual(result["dark_component"]["fill"], .30)

    def test_synthetic_black_map_card_rejects_without_ocr(self) -> None:
        image = Image.new("RGB", (1179, 2556), (50, 140, 90))
        ImageDraw.Draw(image).rectangle((150, 900, 800, 1100), fill=(20, 25, 20))

        result = clear_map_evidence(_frame(_png_bytes(image)))

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "dark_map_card_detected")

    def test_visible_mushroom_and_result_text_rejects_even_at_low_confidence(self) -> None:
        image_bytes = _plain_map_bytes()
        for text in ("大 電蘑菇", "參加", "領獎", "挑戰結果", "challenge result"):
            with self.subTest(text=text):
                result = clear_map_evidence(_frame(
                    image_bytes,
                    lines=[{"text": text, "confidence": .10}],
                ))

                self.assertFalse(result["valid"])
                self.assertEqual(result["reason"], "ocr_overlay_visible")

    def test_walking_view_is_not_clear_birdseye_map(self) -> None:
        result = clear_map_evidence(_frame(_plain_map_bytes(), mode="walking"))

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "map_view_not_birdseye")

    def test_invalid_bytes_and_wrong_dimensions_reject(self) -> None:
        invalid = clear_map_evidence(_frame(b"not-an-image"))
        self.assertFalse(invalid["valid"])
        self.assertEqual(invalid["reason"], "invalid_image_bytes")

        wrong_size = _png_bytes(Image.new("RGB", (800, 1200), (50, 140, 90)))
        result = clear_map_evidence(_frame(wrong_size))
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "invalid_image_dimensions")

    def test_malformed_ocr_fails_closed(self) -> None:
        result = clear_map_evidence({
            **_frame(_plain_map_bytes()),
            "ocr": {"lines": [{"confidence": .9}]},
        })

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "ocr_overlay_visible")
        self.assertEqual(result["ocr"]["reason"], "ocr_line_invalid")


if __name__ == "__main__":
    unittest.main()
