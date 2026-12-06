"""Hardware-free regressions for controller cancellation and cleanup safety."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.mushroom_controller import (
    ManagedMushroomController,
    MushroomControllerError,
    TARGET_DEVICE,
)


class _FailOnceContext:
    """An owned context whose first close attempt is uncertain."""

    def __init__(self) -> None:
        self.exit_calls = 0

    async def __aexit__(self, *_args):
        self.exit_calls += 1
        if self.exit_calls == 1:
            raise RuntimeError("simulated close failure")


class MushroomControllerSafetyRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_inspect_cancellation_is_not_converted_to_unknown(self):
        controller = ManagedMushroomController(
            TARGET_DEVICE,
            SimpleNamespace(),
            clock=lambda: 1.0,
        )

        async def cancelled_capture(*_args, **_kwargs):
            raise asyncio.CancelledError()

        # The cancellation may represent the scan deadline rather than an
        # explicit stop event.  It must escape to the owner so no next point
        # or location write can be scheduled after the cancellation.
        controller._capture = cancelled_capture
        with self.assertRaises(asyncio.CancelledError):
            await controller.inspect_candidates(
                point={"id": "point-1"},
                epoch=1,
                gps_ack_at=1.0,
            )

    async def test_failed_cleanup_retains_context_for_a_retry(self):
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace())
        context = _FailOnceContext()
        controller._context = context
        controller._device = object()
        controller._entered = True
        controller.cleanup_verified = False

        with self.assertRaisesRegex(
            MushroomControllerError,
            "controller_cleanup_unverified",
        ):
            await controller.__aexit__(None, None, None)

        self.assertFalse(controller.cleanup_verified)
        self.assertIs(controller._context, context)

        # A later owner/stop retry must not turn an uncertain close into a
        # false success.  The owner keeps the lease for explicit recovery.
        with self.assertRaisesRegex(
            MushroomControllerError,
            "controller_cleanup_unverified",
        ):
            await controller.__aexit__(None, None, None)
        self.assertEqual(context.exit_calls, 1)
        self.assertIs(controller._context, context)
        self.assertFalse(controller.cleanup_verified)

    async def test_details_failure_after_tap_blocks_any_replay(self):
        controller = ManagedMushroomController(
            TARGET_DEVICE,
            SimpleNamespace(),
            clock=lambda: 1.0,
        )
        device = SimpleNamespace(
            check=AsyncMock(),
            tap_normalized=AsyncMock(),
        )
        controller._entered = True
        controller._device = device

        frame = {
            "frame_hash": "f" * 64,
            "image_bytes": b"owned-map",
            "captured_at": 1.0,
            "icon_detection": {
                "candidates": [{
                    "type": "fire",
                    "score": 0.91,
                    "bbox": {"x": 0.30, "y": 0.30, "width": 0.10, "height": 0.08},
                }],
            },
            "context": {},
        }
        candidate = {"tap": {"x": 0.35, "y": 0.34}}

        async def fresh_map(*_args, **_kwargs):
            if controller._action_blocked:
                raise MushroomControllerError("action_blocked")
            return frame, candidate

        async def details_failure(*_args, **_kwargs):
            raise MushroomControllerError("screenshot_failed")

        controller._fresh_map_frame = fresh_map
        controller._capture = details_failure

        with patch("core.mushroom_controller.run_image_ocr", new=AsyncMock(return_value={"ocr": {"lines": []}})), self.assertRaisesRegex(MushroomControllerError, "screenshot_failed"):
            await controller.probe_candidate(
                frame_hash=frame["frame_hash"],
                candidate_index=0,
            )
        self.assertEqual(device.tap_normalized.await_count, 1)
        self.assertTrue(controller._action_blocked)

        # The successful tap has an unknown post-tap screen; never send it a
        # second time merely because details evidence was unavailable.
        with self.assertRaisesRegex(MushroomControllerError, "action_blocked"):
            await controller.probe_candidate(
                frame_hash=frame["frame_hash"],
                candidate_index=0,
            )
        self.assertEqual(device.tap_normalized.await_count, 1)


if __name__ == "__main__":
    unittest.main()
