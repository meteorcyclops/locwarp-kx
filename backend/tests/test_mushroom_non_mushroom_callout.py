"""Contract tests for safe dismissal of non-mushroom map callouts.

The Zevio ``花苞`` card is a map object, not a mushroom.  These tests use a
sanitized Pillow fixture so the parser and controller contract can be checked
without a phone, OCR helper, GPS write, or user data.
"""

from __future__ import annotations

from copy import deepcopy
import io
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw

from core.mushroom_callout import non_mushroom_callout_dismissal_evidence
from core.mushroom_controller import ManagedMushroomController, TARGET_DEVICE


SCREEN_SIZE = (1179, 2556)
SELECTED_POINT = {"x": .24, "y": .481}
CALLOUT_KIND = "non_mushroom_map_object"


def _png_bytes(*, dark: bool) -> bytes:
    image = Image.new("RGB", SCREEN_SIZE, (70, 170, 60))
    if dark:
        # Same normalized card band as the supervised Zevio observation.
        ImageDraw.Draw(image).rectangle((109, 980, 470, 1120), fill=(25, 35, 20))
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def non_mushroom_frame(
    *,
    title: str = "花苞",
    title_confidence: float = 1.0,
    dark: bool = True,
    arrow: bool = True,
    cta: bool = False,
    captured_at: float = 100.0,
    frame_hash: str = "a" * 64,
) -> dict[str, object]:
    """Build one owned-looking map card frame with no device I/O."""
    lines: list[dict[str, object]] = [
        {
            "text": title,
            "confidence": title_confidence,
            "x": .1194,
            "y": .3908,
            "width": .10,
            "height": .0178,
        },
        {
            "text": "Piera del Pesse",
            "confidence": .5,
            "x": .1069,
            "y": .4084,
            "width": .2327,
            "height": .0176,
        },
    ]
    if arrow:
        lines.append({
            "text": ">",
            "confidence": .3,
            "x": .3459,
            "y": .4026,
            "width": .0377,
            "height": .0145,
        })
    if cta:
        lines.append({
            "text": "參加",
            "confidence": .99,
            "x": .12,
            "y": .421,
            "width": .08,
            "height": .012,
        })
    return {
        "image_bytes": _png_bytes(dark=dark),
        "ocr": {"width": SCREEN_SIZE[0], "height": SCREEN_SIZE[1], "lines": lines},
    }


def controller_card_frame(
    *,
    captured_at: float = 100.0,
    frame_hash: str = "a" * 64,
    title: str = "花苞",
) -> dict[str, object]:
    frame = non_mushroom_frame(
        title=title,
        captured_at=captured_at,
        frame_hash=frame_hash,
    )
    frame.update(
        frame_hash=frame_hash,
        screenshot_hash=frame_hash,
        captured_at=captured_at,
        capture_started_at=captured_at,
        analysis_finished_at=captured_at + .1,
        capture_mode="details",
        screen_state="unknown",
        details_evidence={"valid": False},
        map_view_evidence={"mode": "birdseye"},
        map_callout={"callout_kind": CALLOUT_KIND},
        candidate={
            "index": 0,
            "type": "crystal",
            "score": .8,
            "bbox": {"x": .15, "y": .45, "width": .18, "height": .06},
            "tap": deepcopy(SELECTED_POINT),
        },
        context={
            "source": "phone",
            "device_udid": TARGET_DEVICE,
            "expected_udid": TARGET_DEVICE,
            "app_verified": True,
            "location_epoch": 1,
            "expected_epoch": 1,
            "gps_ack_at": 90.0,
            "captured_at": captured_at,
        },
    )
    return frame


class NonMushroomCalloutEvidenceTests(unittest.TestCase):
    def test_exact_bud_card_is_dismissible_but_never_actionable_as_mushroom(self):
        result = non_mushroom_callout_dismissal_evidence(
            non_mushroom_frame(), selected_point=SELECTED_POINT
        )

        self.assertTrue(result["dismissal_eligible"])
        self.assertFalse(result["valid"])
        self.assertIsNone(result["tap"])
        self.assertEqual(result["callout_kind"], CALLOUT_KIND)

    def test_only_exact_bud_title_is_eligible(self):
        for title in ("花苞菇", "花芽", "疑似花苞", "花苞候選"):
            with self.subTest(title=title):
                result = non_mushroom_callout_dismissal_evidence(
                    non_mushroom_frame(title=title), selected_point=SELECTED_POINT
                )
                self.assertFalse(result.get("dismissal_eligible", False))
                self.assertFalse(result["valid"])
                self.assertIsNone(result["tap"])

    def test_low_confidence_title_is_not_dismissible(self):
        result = non_mushroom_callout_dismissal_evidence(
            non_mushroom_frame(title_confidence=.89), selected_point=SELECTED_POINT
        )

        self.assertFalse(result.get("dismissal_eligible", False))
        self.assertFalse(result["valid"])
        self.assertIsNone(result["tap"])

    def test_non_mushroom_dismissal_keeps_background_arrow_and_point_gates(self):
        cases = [
            (non_mushroom_frame(dark=False), SELECTED_POINT, "bright background"),
            (non_mushroom_frame(arrow=False), SELECTED_POINT, "missing arrow"),
            (non_mushroom_frame(), {"x": .80, "y": .20}, "wrong selected point"),
            (non_mushroom_frame(cta=True), SELECTED_POINT, "participation CTA"),
        ]
        for frame, selected_point, label in cases:
            with self.subTest(case=label):
                result = non_mushroom_callout_dismissal_evidence(
                    frame, selected_point=selected_point
                )
                self.assertFalse(result.get("dismissal_eligible", False))
                self.assertFalse(result["valid"])
                self.assertIsNone(result["tap"])


class NonMushroomCalloutControllerTests(unittest.IsolatedAsyncioTestCase):
    def controller(self):
        self.now = 100.2
        controller = ManagedMushroomController(
            TARGET_DEVICE, SimpleNamespace(), clock=lambda: self.now
        )
        controller._entered = True
        controller._device = SimpleNamespace(
            check=AsyncMock(), tap_normalized=AsyncMock()
        )
        return controller

    async def test_two_frames_reject_bud_candidate_then_dismiss_once_and_continue(self):
        controller = self.controller()
        first = controller_card_frame(frame_hash="a" * 64)
        second = controller_card_frame(captured_at=101.0, frame_hash="b" * 64)

        async def capture(**_kwargs):
            self.now = second["captured_at"] + .2
            return second

        controller._capture = AsyncMock(side_effect=capture)
        confirmed, result = await controller._confirmed_map_callout(first)

        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["reason"], "candidate_rejected_non_mushroom_overlay")
        self.assertEqual(result["pending_candidates"], [])
        self.assertTrue(result["map_callout_binding_verified"])
        self.assertEqual(confirmed["map_callout"]["callout_kind"], CALLOUT_KIND)
        self.assertTrue(confirmed["map_callout"]["dismissal_verified"])
        self.assertFalse(controller._action_blocked)

        after = controller_card_frame(captured_at=102.0, frame_hash="c" * 64)
        after["image_bytes"] = _png_bytes(dark=False)
        after["screen_state"] = "map"
        after.pop("map_callout", None)

        async def stable_after(_frame):
            # This mirrors the real stable-map proof: the barrier is cleared
            # only after two fresh birdseye reads show the card is gone.
            controller._action_blocked = False
            return after, [after, deepcopy(after)]

        controller._stable_map_after = AsyncMock(side_effect=stable_after)
        dismissed = await controller._dismiss_map_callout(confirmed)

        self.assertTrue(dismissed["callout_dismissal_verified"])
        self.assertFalse(controller._action_blocked)
        controller._device.tap_normalized.assert_awaited_once_with(.24, .481)

        # A verified, card-free birdseye frame must release the controller for
        # the next observation point.  This is read-only preparation; no GPS
        # write or second tap is needed to prove the continuation gate.
        next_map = deepcopy(after)
        next_map.update(frame_hash="d" * 64, screenshot_hash="d" * 64, captured_at=103.0,
            capture_started_at=103.0, analysis_finished_at=103.1,
            context={**next_map["context"], "captured_at": 103.0},
            icon_detection={"screen_state": "map", "candidates": []})
        controller._capture = AsyncMock(return_value=next_map)
        controller._map_fingerprint = lambda _frame: "next-map-fingerprint"
        self.now = 103.2
        prepared = await controller.before_move(point={"lat": 1., "lon": 2.}, epoch=1, gps_ack_at=90.)
        self.assertEqual(prepared["prepare_reason"], "pre_move_map_fingerprint_saved")
        self.assertFalse(controller._action_blocked)


if __name__ == "__main__":
    unittest.main()
