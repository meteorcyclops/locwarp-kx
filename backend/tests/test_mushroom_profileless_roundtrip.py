"""Real controller logic over fake images/device, never phone operations."""
import unittest

from tests import test_mushroom_controller as fixtures
from core.mushroom_controller import MushroomControllerError
from core.mushroom_navigation import DEFAULT_RETURN_POINT, profile_reason


class ProfilelessRoundTripTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.MushroomControllerTests.setUp
    _screen = fixtures.MushroomControllerTests._screen
    _controller = fixtures.MushroomControllerTests._controller

    async def test_draft_becomes_calibrated_only_after_guarded_return(self):
        controller, context, device = self._controller(
            [self.images[0], self.images[3], self.images[1],
             self.images[1], self.images[2], self.images[2]],
            [self._screen(), self._screen(), self._screen(details=True),
             self._screen(details=True), self._screen(), self._screen()],
            profile=None,
        )
        async with controller:
            mapping = await controller.prepare_frame()
            self.assertIsNone(controller.profile)
            details = await controller.probe_candidate(
                frame_hash=mapping["frame_hash"], candidate_index=0)
            self.assertFalse(controller.calibrated)
            self.assertIn("calibration_draft", controller.profile)
            with self.assertRaisesRegex(MushroomControllerError, "return_point_outside_trusted_region"):
                await controller.calibrate_return(frame_hash=details["frame_hash"], x=.9, y=.9)
            self.assertEqual(device.tap_normalized.await_count, 1)
            result = await controller.calibrate_return(
                frame_hash=details["frame_hash"],
                x=DEFAULT_RETURN_POINT[0], y=DEFAULT_RETURN_POINT[1])
            self.assertTrue(controller.calibrated)
            self.assertNotIn("calibration_draft", result["profile"])
            self.assertIsNone(profile_reason(result["profile"], udid=fixtures.TARGET_DEVICE,
                                             require_calibrated=True))
        self.assertEqual(device.tap_normalized.await_count, 2)
        self.assertEqual(context.exited, 1)


if __name__ == "__main__":
    unittest.main()
