"""Black capture regression with real PNG decoding and a transport double."""
import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageDraw

from core.mushroom_controller import ManagedMushroomController, MushroomControllerError, TARGET_DEVICE, _blank_screenshot


def png(*, dark_map=False):
    image = Image.new('RGB', (1179, 2556), (0, 0, 0))
    if dark_map:
        ImageDraw.Draw(image).rectangle((1000, 210, 1040, 300), fill=(255, 255, 255))
    data = io.BytesIO()
    image.save(data, format='PNG')
    return data.getvalue()


class CaptureHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_black_rpc_success_is_not_sent_to_map_classifier(self):
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace())
        controller._entered = True
        controller._device = SimpleNamespace(
            check=AsyncMock(), screen=SimpleNamespace(get_screenshot=AsyncMock(return_value=png())),
            tap_normalized=AsyncMock(), client=SimpleNamespace(get_screenshot=AsyncMock()))
        with patch('core.mushroom_controller.inspect_screen', new_callable=AsyncMock) as inspect:
            with self.assertRaisesRegex(MushroomControllerError, '^screenshot_blank$'):
                await controller._capture(point=None, epoch=None, gps_ack_at=None, mode='map')
        inspect.assert_not_awaited()
        controller._device.tap_normalized.assert_not_awaited()
        controller._device.client.get_screenshot.assert_not_awaited()
        self.assertEqual({key: controller.diagnostics['capture'][key] for key in ('width','height','source','blank')},
                         {'width': 1179, 'height': 2556, 'source': 'dvt', 'blank': True})
        self.assertEqual(controller.diagnostics['capture']['reason'], 'screenshot_blank')
        self.assertIn('screenshot_hash', controller.diagnostics['capture'])
        self.assertEqual(controller._last_capture_bytes, png())
        self.assertIsNone(controller._last_frame)

    def test_dark_frame_with_visible_pixels_is_not_called_black(self):
        self.assertTrue(_blank_screenshot(png()))
        self.assertFalse(_blank_screenshot(png(dark_map=True)))

    async def test_locked_phone_is_rejected_before_capture(self):
        controller = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace())
        controller._entered = True
        controller._device = SimpleNamespace(
            check=AsyncMock(side_effect=RuntimeError('device_locked_or_unknown')),
            screen=SimpleNamespace(get_screenshot=AsyncMock()))
        with self.assertRaisesRegex(MushroomControllerError, '^device_locked_or_unknown$'):
            await controller._capture(point=None, epoch=None, gps_ack_at=None, mode='map')
        controller._device.screen.get_screenshot.assert_not_awaited()
