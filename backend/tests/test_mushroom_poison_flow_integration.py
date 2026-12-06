"""Pure-mock integration coverage for ordinary-poison map cards.

The controller's card path is intentionally exercised end to end here.  Only
the capture/OCR/device boundary is replaced; candidate inspection, card
classification, dismissal, and candidate-loop continuation remain real.
"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
import hashlib
import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from core.mushroom_controller import ManagedMushroomController, TARGET_DEVICE
from core.mushroom_navigation import PROFILE_VERSION
from tests.test_mushroom_soft_callout import card_frame


def _map_frame(captured: float, candidates: list[dict]) -> dict:
    """Return an owned, clear birdseye map fixture with stable image pixels."""

    frame = card_frame(captured=captured)
    stream = io.BytesIO()
    Image.new("RGB", (1179, 2556), (70, 170, 60)).save(stream, "PNG")
    frame.update(
        image_bytes=stream.getvalue(),
        screen_state="map",
        capture_mode="map",
        map_callout={},
        icon_candidates=deepcopy(candidates),
        icon_detection={
            "screen_state": "map",
            "candidates": deepcopy(candidates),
            "model_version": "mock-icons",
        },
    )
    frame["ocr"]["lines"] = []
    frame["frame_hash"] = frame["screenshot_hash"] = hashlib.sha256(frame["image_bytes"]).hexdigest()
    frame["capture_started_at"] = captured
    frame["analysis_finished_at"] = captured + .05
    frame["context"].update(captured_at=captured, location_epoch=1, expected_epoch=1, gps_ack_at=90.)
    return frame


def _card(captured: float, candidate: dict, title: str, confidence: float) -> dict:
    frame = card_frame(confidence=confidence, captured=captured)
    frame["ocr"]["lines"][3].update(text=title, confidence=confidence)
    frame["candidate"] = deepcopy(candidate)
    frame["map_callout"] = {}
    frame["context"].update(captured_at=captured, location_epoch=1, expected_epoch=1, gps_ack_at=90.)
    frame["frame_hash"] = frame["screenshot_hash"] = hashlib.sha256(frame["image_bytes"]).hexdigest()
    frame["capture_started_at"] = captured
    return frame


class OrdinaryPoisonFlowIntegrationTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _profile() -> dict:
        return {
            "profile_version": PROFILE_VERSION,
            "device_udid": TARGET_DEVICE,
            "logical_size": {"width": 393, "height": 852},
            "map": {"screen_state": "map", "candidate_region": (.02, .08, .96, .78)},
            "details": {
                "required_anchors": {"workload": ["總工作量"], "join": ["參加"]},
                "back_region": (.02, .875, .18, .08),
                "back_action": "back_only",
                "participation_safe": True,
                "return_point": [.10, .915],
            },
            "candidate": {"min_score": .47, "max_candidates": 3},
            "calibration": {
                "map_frame_hash": "map-frame",
                "details_frame_hash": "details-frame",
                "return_frame_hash": "return-frame",
                "return_point": [.10, .915],
            },
        }

    def _controller(self, frames: list[dict], now: list[float]) -> tuple[ManagedMushroomController, deque]:
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), profile=self._profile(), clock=lambda: now[0])
        controller._entered = True
        controller._device = SimpleNamespace(
            check=AsyncMock(),
            tap_normalized=AsyncMock(),
        )
        queue = deque(frames)

        async def capture(**_kwargs):
            self.assertTrue(queue, "mock capture queue exhausted")
            frame = queue.popleft()
            now[0] = frame["captured_at"] + .2
            controller._last_frame = frame
            if frame.get("screen_state") == "map":
                controller._last_map_frame = frame
            if frame.get("capture_mode") == "details":
                controller._last_details_frame = frame
            return frame

        controller._capture = AsyncMock(side_effect=capture)
        # The device foreground/lock check is the WDA boundary.  The
        # controller's navigation and classification methods remain real.
        controller.check = AsyncMock()
        return controller, queue

    @staticmethod
    def _candidates() -> tuple[dict, dict]:
        first = {
            "type": "poison",
            "score": .90,
            "bbox": {"x": .15, "y": .45, "width": .18, "height": .06},
        }
        second = {
            "type": "fire",
            "score": .90,
            "bbox": {"x": .34, "y": .45, "width": .12, "height": .06},
        }
        return first, second

    async def _inspect(self, *, first_confidence: float, second_title: str | None = None):
        first_raw, second_raw = self._candidates()
        candidates = [first_raw, second_raw] if second_title is not None else [first_raw]
        now = [100.2]
        frames = [
            _map_frame(100., candidates),
            _map_frame(101., candidates),
            _map_frame(102., candidates),
            _card(103., {**first_raw, "index": 0, "tap": {"x": .24, "y": .48}},
                "一般 毒蘑菇", first_confidence),
            _card(104., {**first_raw, "index": 0, "tap": {"x": .24, "y": .48}},
                "一般 毒蘑菇", first_confidence),
            _map_frame(105., candidates),
            _map_frame(106., candidates),
        ]
        if second_title is not None:
            second = {**second_raw, "index": 1, "tap": {"x": .40, "y": .48}}
            frames.extend([
                _map_frame(107., candidates),
                _card(108., second, second_title, .99),
                _card(109., second, second_title, .99),
                _map_frame(110., candidates),
                _map_frame(111., candidates),
            ])
        controller, queue = self._controller(frames, now)
        with patch("core.mushroom_controller.asyncio.sleep", new=AsyncMock()), \
                patch("core.mushroom_controller.run_image_ocr", new=AsyncMock(return_value={"ocr": {"lines": []}})):
            report = await controller.inspect_candidates(point={"id": "point-1"}, epoch=1, gps_ack_at=90.)
        self.assertEqual([], [frame["captured_at"] for frame in queue],
            "all expected mock captures should be consumed")
        return controller, report

    async def test_high_confidence_ordinary_poison_is_no_target_without_details(self):
        controller, report = await self._inspect(first_confidence=.99)

        result = report["result"]
        self.assertEqual(result["outcome"], "no_target")
        self.assertEqual(result["reason"], "verified_non_target_map_card")
        self.assertEqual(result["items"][0]["type"], "poison")
        self.assertEqual(result["items"][0]["size"], "normal")
        self.assertFalse(result["items"][0]["target"])
        self.assertTrue(result["map_callout_binding_verified"])
        self.assertFalse(result["map_detail_binding_verified"])
        entry = report["evidence"]["candidate_inspections"][0]
        self.assertFalse(entry["details_evidence"]["valid"])
        # Opening and dismissing the card both use the selected icon center;
        # the callout arrow is never an action target.
        self.assertEqual(
            controller._device.tap_normalized.await_args_list,
            [((.24, .48), {}), ((.24, .48), {})],
        )

    async def test_low_confidence_poison_is_pending_then_second_candidate_continues(self):
        controller, report = await self._inspect(first_confidence=.30, second_title="大 火蘑菇")

        result = report["result"]
        self.assertEqual(result["outcome"], "found")
        self.assertEqual(len(report["evidence"]["candidate_inspections"]), 2)
        first_entry, second_entry = report["evidence"]["candidate_inspections"]
        self.assertEqual(first_entry["result"]["outcome"], "unknown")
        self.assertEqual(first_entry["result"]["reason"], "callout_label_low_confidence")
        self.assertEqual(first_entry["result"]["pending_candidates"][0]["ocr_confidence"], .30)
        self.assertFalse(first_entry["details_evidence"]["valid"])
        self.assertEqual(second_entry["result"]["outcome"], "found")
        self.assertFalse(second_entry["details_evidence"]["valid"])
        self.assertTrue(report["evidence"]["navigation_roundtrip_verified"])
        self.assertEqual(
            controller._device.tap_normalized.await_args_list,
            [
                ((.24, .48), {}), ((.24, .48), {}),
                ((.40, .48), {}), ((.40, .48), {}),
            ],
        )

    async def test_verified_ordinary_poison_also_continues_to_second_candidate(self):
        controller, report = await self._inspect(first_confidence=.99, second_title="大 火蘑菇")
        first_entry, second_entry = report["evidence"]["candidate_inspections"]
        self.assertEqual(first_entry["result"]["outcome"], "no_target")
        self.assertEqual(first_entry["result"]["items"][0]["label"], "一般 毒蘑菇")
        self.assertTrue(first_entry["navigation_roundtrip_verified"])
        self.assertEqual(second_entry["result"]["outcome"], "found")
        self.assertEqual(report["result"]["items"][0]["label"], "大 火蘑菇")
        self.assertFalse(controller._action_blocked)
        self.assertEqual(controller._device.tap_normalized.await_args_list,
            [((.24, .48), {}), ((.24, .48), {}), ((.40, .48), {}), ((.40, .48), {})])


if __name__ == "__main__":
    unittest.main()
