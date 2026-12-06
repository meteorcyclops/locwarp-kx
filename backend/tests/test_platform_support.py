"""Windows takes the same root-free userspace tunnel and worker as macOS."""
import unittest
from unittest.mock import patch

from core.platform_support import uses_userspace_tunnel


class PlatformSupportTests(unittest.TestCase):
    def test_userspace_tunnel_platforms(self):
        for platform, expected in (("darwin", True), ("win32", True), ("linux", False)):
            with patch("sys.platform", platform):
                self.assertEqual(uses_userspace_tunnel(), expected, platform)

    def test_windows_wifi_runner_uses_the_per_device_worker(self):
        from api import device as device_api

        for platform, expected in (("win32", True), ("darwin", True), ("linux", False)):
            enabled = []

            class Runner:
                def enable_worker(self):
                    enabled.append(True)

            with patch("sys.platform", platform), patch.object(device_api, "TunnelRunner", Runner):
                device_api._new_tunnel_runner()
            self.assertEqual(bool(enabled), expected, platform)


if __name__ == "__main__":
    unittest.main()
