"""Radar ignores sparse dark patches but still rejects filled dark cards."""
import unittest

from PIL import Image, ImageDraw

from core.mushroom_clear_map import _dark_component, _decode_image


def _map(size=(1179, 2556)):
    return Image.new("RGB", size, (128, 178, 140))


def _sparse_dark_patch(image):
    # A label/terrain-like patch: ~21% wide, ~6% tall, thin strokes (fill<0.6).
    draw = ImageDraw.Draw(image)
    width, height = image.size
    x0, y0 = int(width * .16), int(height * .55)
    x1, y1 = x0 + int(width * .21), y0 + int(height * .056)
    for offset in range(0, y1 - y0, 28):
        draw.rectangle((x0, y0 + offset, x1, y0 + offset + 10), fill=(20, 40, 38))
    draw.rectangle((x0, y0, x0 + 10, y1), fill=(20, 40, 38))
    return image


def _filled_card(image):
    draw = ImageDraw.Draw(image)
    width, height = image.size
    draw.rounded_rectangle((int(width * .1), int(height * .4), int(width * .9), int(height * .55)),
                           radius=40, fill=(30, 30, 34))
    return image


class RadarCardShapeTests(unittest.TestCase):
    def test_sparse_dark_patch_is_not_a_card_in_radar(self):
        image = _sparse_dark_patch(_map())
        self.assertIsNotNone(_dark_component(image))  # strict post-tap gate unchanged
        self.assertIsNone(_dark_component(image, radar_card_shape=True))

    def test_filled_dark_card_is_still_rejected_in_radar(self):
        image = _filled_card(_sparse_dark_patch(_map()))
        component = _dark_component(image, radar_card_shape=True)
        self.assertIsNotNone(component)
        self.assertGreaterEqual(component["fill"], .6)

    def test_other_iphone_portrait_sizes_decode(self):
        import io
        for size in ((1170, 2532), (1290, 2796), (1206, 2622)):
            buffer = io.BytesIO()
            _map(size).save(buffer, format="PNG")
            image, error = _decode_image({"image_bytes": buffer.getvalue()})
            self.assertIsNone(error, size)
            self.assertEqual(image.size, size)
        buffer = io.BytesIO()
        _map((800, 1200)).save(buffer, format="PNG")
        _image, error = _decode_image({"image_bytes": buffer.getvalue()})
        self.assertEqual(error["reason"], "invalid_image_dimensions")


if __name__ == "__main__":
    unittest.main()
