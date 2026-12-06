"""Explicit per-phone authorization replaces the single hard-coded phone."""
import tempfile
import unittest
from pathlib import Path

from core import mushroom_device_auth as auth
from core.mushroom_controller import TARGET_DEVICE


class DeviceAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "mushrooms" / "authorized_devices.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_original_phone_stays_allowed_and_others_need_authorization(self):
        other = "00008000-0000000000000002"
        self.assertTrue(auth.is_authorized(TARGET_DEVICE, self.path))
        self.assertTrue(auth.is_authorized(TARGET_DEVICE.lower(), self.path))
        self.assertFalse(auth.is_authorized(other, self.path))
        auth.authorize(other, self.path)
        self.assertTrue(auth.is_authorized(other.lower(), self.path))
        auth.revoke(other, self.path)
        self.assertFalse(auth.is_authorized(other, self.path))
        self.assertTrue(auth.is_authorized(TARGET_DEVICE, self.path))

    def test_invalid_values_are_never_authorized(self):
        for value in (None, "", "short", "../../etc/passwd", 123, "a" * 65):
            self.assertFalse(auth.is_authorized(value, self.path))
        with self.assertRaises(ValueError):
            auth.authorize("../bad/udid", self.path)

    def test_corrupt_file_falls_back_to_original_phone_only(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(auth.authorized_udids(self.path), [TARGET_DEVICE])


if __name__ == "__main__":
    unittest.main()
