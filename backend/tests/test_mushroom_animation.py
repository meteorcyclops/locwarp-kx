"""Perceptual gates accept local animation, reject movement and blank patches."""
import io
import unittest

from PIL import Image, ImageChops, ImageDraw
from core.mushroom_controller import _map_distance, _manual_patch_distance, _manual_patch_signature


def scene(animation=0):
    image = Image.new("RGB", (393, 852), (75, 156, 60))
    draw = ImageDraw.Draw(image)
    for offset in range(-400, 600, 85):
        draw.line((offset, 0, offset + 300, 852), fill=(220, 217, 171), width=7)
    for row in range(140, 800, 140):
        draw.line((0, row, 393, row-50), fill=(220, 217, 171), width=6)
    draw.ellipse((143, 340+animation, 181, 376+animation), fill=(240, 73, 80))
    draw.ellipse((150, 347+animation, 157, 354+animation), fill=(250, 247, 220))
    return image


def data(image):
    output = io.BytesIO(); image.save(output, "PNG"); return output.getvalue()


class AnimationTests(unittest.TestCase):
    def test_stationary_map_with_bobbing_sprite_is_stable(self):
        a, b = data(scene()), data(scene(3))
        self.assertLess(_map_distance({"image_bytes": a}, {"image_bytes": b}), .025)
        self.assertLess(_manual_patch_distance(_manual_patch_signature(a, .41, .43),
                                              _manual_patch_signature(b, .41, .43)), .075)

    def test_shifted_map_is_not_a_safe_manual_tap_frame(self):
        a, b = data(scene()), data(ImageChops.offset(scene(), 80, 45))
        self.assertGreater(_map_distance({"image_bytes": a}, {"image_bytes": b}), .025)

    def test_blank_loading_image_does_not_match_map(self):
        a, b = data(scene()), data(Image.new("RGB", (393, 852), "black"))
        self.assertGreater(_map_distance({"image_bytes": a}, {"image_bytes": b}), .025)

    def test_flat_colour_cannot_be_manually_confirmed_as_a_mushroom_patch(self):
        blank = data(Image.new("RGB", (393, 852), (75, 156, 60)))
        self.assertIsNone(_manual_patch_signature(blank, .41, .43))


if __name__ == "__main__":
    unittest.main()
