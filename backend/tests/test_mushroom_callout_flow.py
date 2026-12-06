"""A card transition is a distinct guarded action, never an icon retry."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE


class CalloutFlowTests(unittest.IsolatedAsyncioTestCase):
    def controller(self):
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 100.)
        controller._entered = True
        controller._device = SimpleNamespace(check=AsyncMock(), tap_normalized=AsyncMock())
        return controller

    def frame(self, valid=False):
        return {"frame_hash": "f" * 64, "captured_at": 100., "context": {},
                "details_evidence": {"valid": valid}}

    async def test_verified_card_then_details_sends_only_one_additional_tap(self):
        controller = self.controller()
        first, details = self.frame(), self.frame(True)
        controller._capture = AsyncMock(side_effect=[first, details])
        await controller._post_tap(first, {"x": .24, "y": .48})
        with patch("core.mushroom_callout.callout_evidence", return_value={
            "valid": True, "tap": {"x": .24, "y": .40}}):
            result = await controller._details_after_candidate(first, {"x": .24, "y": .48})
        self.assertEqual(controller._device.tap_normalized.await_count, 2)
        self.assertEqual(controller._device.tap_normalized.await_args.args, (.24, .40))
        self.assertEqual(result["callout_evidence"]["frame_hash"], first["frame_hash"])

    async def test_unverified_card_never_replays_icon_or_opens_card(self):
        controller = self.controller()
        first = self.frame()
        controller._capture = AsyncMock(return_value=first)
        await controller._post_tap(first, {"x": .24, "y": .48})
        with patch("core.mushroom_callout.callout_evidence", return_value={"valid": False}):
            with self.assertRaisesRegex(MushroomControllerError, "details_frame_unverified"):
                await controller._details_after_candidate(first, {"x": .24, "y": .48})
        self.assertEqual(controller._device.tap_normalized.await_count, 1)
        self.assertTrue(controller._action_blocked)

    async def test_card_capture_cancellation_keeps_action_barrier(self):
        controller = self.controller()
        first = self.frame()
        controller._capture = AsyncMock(side_effect=[first, asyncio.CancelledError()])
        await controller._post_tap(first, {"x": .24, "y": .48})
        with patch("core.mushroom_callout.callout_evidence", return_value={
            "valid": True, "tap": {"x": .24, "y": .40}}):
            with self.assertRaises(asyncio.CancelledError):
                await controller._details_after_candidate(first, {"x": .24, "y": .48})
        self.assertEqual(controller._device.tap_normalized.await_count, 2)
        self.assertTrue(controller._action_blocked)

    async def test_full_details_does_not_need_a_second_tap(self):
        controller = self.controller()
        details = self.frame(True)
        controller._capture = AsyncMock(return_value=details)
        result = await controller._details_after_candidate(details, {"x": .24, "y": .48})
        self.assertIs(result, details)
        controller._device.tap_normalized.assert_not_awaited()

    async def test_existing_card_is_not_dismissed_by_repeating_icon_tap(self):
        controller = self.controller()
        frame = {**self.frame(), "image_bytes": b"owned-map"}
        controller._details_after_candidate = AsyncMock(return_value=self.frame(True))
        with patch("core.mushroom_controller.run_image_ocr", new=AsyncMock(return_value={"ocr": {"lines": []}})), \
                patch("core.mushroom_callout.callout_evidence", return_value={"valid": True}):
            await controller._open_candidate(frame, {"tap": {"x": .7, "y": .58}})
        controller._device.tap_normalized.assert_not_awaited()
        controller._details_after_candidate.assert_awaited_once()

    async def test_unselected_icon_is_tapped_once(self):
        controller = self.controller()
        frame = {**self.frame(), "image_bytes": b"owned-map"}
        controller._details_after_candidate = AsyncMock(return_value=self.frame(True))
        with patch("core.mushroom_controller.run_image_ocr", new=AsyncMock(return_value={"ocr": {"lines": []}})), \
                patch("core.mushroom_callout.callout_evidence", return_value={"valid": False}):
            await controller._open_candidate(frame, {"tap": {"x": .7, "y": .58}})
        controller._device.tap_normalized.assert_awaited_once_with(.7, .58)

    async def test_failed_card_ocr_does_not_send_any_tap(self):
        controller = self.controller()
        with patch("core.mushroom_controller.run_image_ocr", new=AsyncMock(side_effect=RuntimeError("ocr_failed"))):
            with self.assertRaisesRegex(RuntimeError, "ocr_failed"):
                await controller._open_candidate({**self.frame(), "image_bytes": b"owned-map"}, {"tap": {"x": .7, "y": .58}})
        controller._device.tap_normalized.assert_not_awaited()
