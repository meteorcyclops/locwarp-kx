"""Bounded title-ROI refinement tests; no phone, WDA, GPS or network."""

from __future__ import annotations

from io import BytesIO
import hashlib
from unittest.mock import AsyncMock, patch
import unittest

from PIL import Image

from core.mushroom_observer import (
    ObservationError,
    refine_details_title_ocr,
    inspect_screen,
    run_image_ocr,
)


WIDTH, HEIGHT = 1179, 2556
TITLE_BBOX = (0.24213836835766778, 0.5683139533164607,
              0.46855344610699157, 0.03197674460254363)
ROI_BBOX_1 = (0.2802507993146341, 0.5680175044688396,
              0.4335911663830358, 0.031601816685190944)
ROI_BBOX_2 = (0.27442329825916145, 0.5681078846100437,
              0.43880841194753817, 0.031058385402813728)


def _png_bytes() -> bytes:
    image = Image.new("RGB", (WIDTH, HEIGHT), "white")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _line(text, confidence, bbox):
    x, y, width, height = bbox
    return {
        "text": text,
        "confidence": confidence,
        "x": x,
        "y": y,
        "width": width,
        "height": height,
    }


def _full_ocr(title="一般 灰色蘑菇", *, title_confidence=0.5):
    return {
        "width": WIDTH,
        "height": HEIGHT,
        "method": "accurate",
        "compute": "cpu",
        "lines": [
            _line(title, title_confidence, TITLE_BBOX),
            _line("大家的合計工作力", 1.0, (0.75, 0.45, 0.22, 0.02)),
            _line("參加", 1.0, (0.49, 0.63, 0.10, 0.02)),
        ],
    }


def _roi_ocr(text="一般 灰色蘑菇", bbox=ROI_BBOX_1, confidence=1.0):
    return {
        "width": WIDTH,
        "height": HEIGHT,
        "method": "accurate",
        "compute": "cpu",
        "lines": [_line(text, confidence, bbox)],
    }


class MushroomTitleROITests(unittest.IsolatedAsyncioTestCase):
    async def test_consensus_replaces_low_title_and_preserves_hash_anchors_and_bbox(self):
        data = _png_bytes()
        full = _full_ocr()
        roi_runner = AsyncMock(side_effect=[
            _roi_ocr(bbox=ROI_BBOX_1),
            _roi_ocr(bbox=ROI_BBOX_2),
        ])

        with patch("core.mushroom_observer._run_ocr_helper", roi_runner):
            result = await refine_details_title_ocr(
                data,
                full,
                helper="/app-owned/locwarp-petal-ocr",
                anchors_verified=True,
            )

        self.assertEqual(result["screenshot_hash"], hashlib.sha256(data).hexdigest())
        self.assertEqual((result["width"], result["height"]), (WIDTH, HEIGHT))
        self.assertEqual(result["title_refinement"]["status"], "refined")
        self.assertEqual(result["title_refinement"]["parsed_title"],
                         {"size": "normal", "type": "gray"})
        title = result["ocr"]["lines"][0]
        self.assertEqual(title["text"], "一般 灰色蘑菇")
        self.assertEqual(title["confidence"], 1.0)
        self.assertEqual(tuple(title[key] for key in ("x", "y", "width", "height")), ROI_BBOX_1)
        self.assertEqual(result["ocr"]["lines"][1]["text"], "大家的合計工作力")
        self.assertEqual(result["ocr"]["lines"][2]["text"], "參加")
        self.assertEqual(roi_runner.await_count, 2)
        self.assertEqual(
            roi_runner.await_args_list[0].kwargs["arguments"],
            ("--roi", "0.10", "0.48", "0.80", "0.20"),
        )
        self.assertEqual(
            roi_runner.await_args_list[1].kwargs["arguments"],
            ("--roi", "0.12", "0.48", "0.76", "0.20"),
        )

    async def test_conflicting_parsed_titles_stay_low_and_expose_diagnostics(self):
        data = _png_bytes()
        full = {
            "width": WIDTH,
            "height": HEIGHT,
            "lines": [
                _line("大型火焰蘑菇", 0.5, TITLE_BBOX),
                _line("大型水晶蘑菇", 0.5, TITLE_BBOX),
                _line("大家的合計工作力", 1.0, (0.75, 0.45, 0.22, 0.02)),
                _line("參加", 1.0, (0.49, 0.63, 0.10, 0.02)),
            ],
        }
        roi_runner = AsyncMock(side_effect=[
            _roi_ocr("大型火焰蘑菇", ROI_BBOX_1),
            _roi_ocr("大型水晶蘑菇", ROI_BBOX_2),
        ])

        with patch("core.mushroom_observer._run_ocr_helper", roi_runner):
            result = await refine_details_title_ocr(
                data, full, helper="/app-owned/locwarp-petal-ocr", anchors_verified=True
            )

        self.assertEqual(result["title_refinement"]["status"], "conflict")
        self.assertEqual(result["title_refinement"]["reason"], "roi_parsed_title_conflict")
        self.assertEqual(result["ocr"]["lines"], full["lines"])
        self.assertTrue(all(entry["status"] == "candidate"
                            for entry in result["title_refinement"]["rois"]))

    async def test_helper_exception_fails_closed_and_keeps_roi_error_diagnostics(self):
        data = _png_bytes()
        full = _full_ocr()
        roi_runner = AsyncMock(side_effect=[
            ObservationError("ocr_timeout"),
            ObservationError("ocr_failed"),
        ])

        with patch("core.mushroom_observer._run_ocr_helper", roi_runner):
            result = await refine_details_title_ocr(
                data, full, helper="/app-owned/locwarp-petal-ocr", anchors_verified=True
            )

        self.assertEqual(result["title_refinement"]["status"], "not_refined")
        self.assertEqual(result["title_refinement"]["reason"], "roi_consensus_missing")
        self.assertEqual(result["ocr"]["lines"], full["lines"])
        self.assertEqual(
            [entry["reason"] for entry in result["title_refinement"]["rois"]],
            ["ocr_timeout", "ocr_failed"],
        )

    async def test_unverified_anchors_skips_helper_and_preserves_full_frame(self):
        data = _png_bytes()
        full = _full_ocr()
        roi_runner = AsyncMock()

        with patch("core.mushroom_observer._run_ocr_helper", roi_runner):
            result = await refine_details_title_ocr(
                data, full, helper="/app-owned/locwarp-petal-ocr", anchors_verified=False
            )

        self.assertEqual(result["title_refinement"]["status"], "skipped")
        self.assertEqual(result["title_refinement"]["reason"], "details_anchors_unverified")
        self.assertEqual(result["ocr"], full)
        roi_runner.assert_not_awaited()

    async def test_non_details_path_does_not_refine(self):
        data = _png_bytes()
        full = _full_ocr()
        helper_runner = AsyncMock(return_value=full)

        with patch("core.mushroom_observer._run_ocr_helper", helper_runner):
            result = await run_image_ocr(
                data, helper="/app-owned/locwarp-petal-ocr", refine_details=False
            )

        self.assertNotIn("title_refinement", result)
        self.assertEqual(result["ocr"], full)
        helper_runner.assert_awaited_once()
        self.assertEqual(helper_runner.await_args.kwargs.get("arguments", ()), ())

    async def test_inspect_auto_forwards_refine_false(self):
        data = _png_bytes()
        expected = {"ocr": _full_ocr(), "width": WIDTH, "height": HEIGHT}
        run = AsyncMock(return_value=expected)
        with patch("core.mushroom_observer.asyncio.to_thread",
                   new=AsyncMock(return_value={"screen_state": "details"})), \
                patch("core.mushroom_observer.run_image_ocr", run):
            result = await inspect_screen(data, mode="auto")

        self.assertIs(result, expected)
        run.assert_awaited_once_with(data, refine_details=False, refine_callout=False)
