"""Offline regressions for the separately materialized radar fixture.

The authorized screenshots stay outside the source tree.  Set
``LOCWARP_RADAR_FIXTURE_DIR`` to their directory when running this optional
test; ordinary cloud/build runs skip it when the private fixture is absent.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import unittest

from PIL import Image

from core.mushroom_clear_map import clear_map_evidence
from core.mushroom_icons import detect_element_icons
from core.mushroom_map_view import map_view_evidence


FIXTURE_DIR = Path(os.environ.get("LOCWARP_RADAR_FIXTURE_DIR", ""))
FIXTURE_AVAILABLE = all(
    (FIXTURE_DIR / "images" / name).exists()
    for name in ("sample-01.png", "sample-02.png")
)


@unittest.skipUnless(FIXTURE_AVAILABLE, "authorized radar fixture not supplied")
class MushroomRadarFixtureRC6Tests(unittest.TestCase):
    def test_false_grid_is_unknown_and_localized_review_is_non_actionable(self) -> None:
        for name in ("sample-01.png", "sample-02.png"):
            with self.subTest(name=name):
                image_path = FIXTURE_DIR / "images" / name
                raw = image_path.read_bytes()
                detection = detect_element_icons(raw)
                self.assertEqual(detection["screen_state"], "map")
                self.assertEqual(detection["outcome"], "unknown")
                self.assertEqual(detection["candidates"], [])
                archive = detection["diagnostics"]["archived_candidates"]
                self.assertTrue(
                    any(
                        item.get("rejection_reason") == "localized_object_unclassified"
                        for item in archive
                    )
                )
                self.assertTrue(all(item["tap_allowed"] is False for item in archive))
                json.dumps(detection)

                with Image.open(io.BytesIO(raw)) as opened:
                    image = opened.convert("RGB")
                    map_view = map_view_evidence(image)
                clear = clear_map_evidence(
                    {
                        "image_bytes": raw,
                        "screen_state": "map",
                        "icon_detection": detection,
                        "map_view_evidence": map_view,
                        "ocr": {"lines": []},
                    }
                )
                self.assertTrue(clear["valid"], clear)
                self.assertEqual(clear["reason"], "clear_birdseye_map")


if __name__ == "__main__":
    unittest.main()
