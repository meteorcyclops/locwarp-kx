import io
import unittest
from PIL import Image
from core.mushroom_controller import _map_signature, _cached_map_signature


def png(color):
    data = io.BytesIO()
    Image.new('RGB', (300, 650), color).save(data, 'PNG')
    return data.getvalue()


class SignatureCacheTests(unittest.TestCase):
    def setUp(self):
        _cached_map_signature.cache_clear()

    def tearDown(self):
        _cached_map_signature.cache_clear()

    def test_only_identical_image_bytes_reuse_calculation(self):
        first, second = png('green'), png('blue')
        signature = _map_signature(first)
        self.assertEqual(_map_signature(first), signature)
        self.assertNotEqual(_map_signature(second), signature)
        self.assertEqual(_cached_map_signature.cache_info().hits, 1)
        self.assertEqual(_cached_map_signature.cache_info().misses, 2)

    def test_cache_has_fixed_four_image_memory_bound(self):
        for n in range(7):
            _map_signature(png((n * 20, 100, 50)))
        self.assertEqual(_cached_map_signature.cache_info().currsize, 4)

    def test_non_image_or_mutable_input_is_not_trusted(self):
        self.assertIsNone(_map_signature(bytearray(b'not-image')))
        self.assertIsNone(_map_signature(b'not-image'))
