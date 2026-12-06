"""Windows usbmux requests must not be named "pymobiledevice3".

The Windows Apple device process never answers a Connect from that ProgName,
so USB lockdown connections time out.  See core/usbmux_client_name.py.
"""
import asyncio
import plistlib
import unittest
from unittest.mock import patch

from pymobiledevice3 import usbmux

from core import usbmux_client_name
from core.usbmux_client_name import PROG_NAME, apply_usbmux_client_name


class UsbmuxClientNameTests(unittest.TestCase):
    def setUp(self):
        original = usbmux.PlistMuxConnection._send
        self.addCleanup(setattr, usbmux.PlistMuxConnection, "_send", original)
        # Start every test from pymobiledevice3's own _send even if the module
        # was already patched by an earlier import of main.py on Windows.
        usbmux.PlistMuxConnection._send = getattr(original, "__wrapped__", original)

    def _sent_request(self, message):
        captured = []

        async def capture(self, data):
            captured.append(data)

        connection = usbmux.PlistMuxConnection(sock=None)
        with patch.object(usbmux.BinaryMuxConnection, "_send", capture):
            asyncio.run(connection._send(message))
        self.assertEqual(len(captured), 1)
        return plistlib.loads(captured[0]["data"])

    def test_windows_connect_request_is_named_locwarp(self):
        with patch("sys.platform", "win32"):
            self.assertTrue(apply_usbmux_client_name())
        request = self._sent_request({"MessageType": "Connect", "DeviceID": 1, "PortNumber": 32498})
        self.assertEqual(request["ProgName"], PROG_NAME)
        self.assertEqual(request["MessageType"], "Connect")
        self.assertEqual(request["DeviceID"], 1)
        self.assertEqual(request["PortNumber"], 32498)
        # The other pymobiledevice3 defaults stay as they were.
        self.assertEqual(request["ClientVersionString"], "qt4i-usbmuxd")
        self.assertEqual(request["kLibUSBMuxVersion"], 3)

    def test_other_platforms_keep_the_default_name(self):
        for platform in ("darwin", "linux"):
            with patch("sys.platform", platform):
                self.assertFalse(apply_usbmux_client_name(), platform)
            request = self._sent_request({"MessageType": "ListDevices"})
            self.assertEqual(request["ProgName"], "pymobiledevice3", platform)

    def test_applying_twice_wraps_once(self):
        with patch("sys.platform", "win32"):
            self.assertTrue(apply_usbmux_client_name())
            first = usbmux.PlistMuxConnection._send
            self.assertTrue(apply_usbmux_client_name())
        self.assertIs(usbmux.PlistMuxConnection._send, first)
        self.assertTrue(getattr(first, usbmux_client_name._PATCH_MARKER))
        self.assertEqual(self._sent_request({"MessageType": "ReadBUID"})["ProgName"], PROG_NAME)

    def test_main_applies_the_patch_before_worker_dispatch(self):
        from pathlib import Path

        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        patch_at = source.index("apply_usbmux_client_name()")
        self.assertLess(patch_at, source.index('if "--wifi-worker" in sys.argv:'))
        self.assertLess(patch_at, source.index('if "--petal-watch-worker" in sys.argv:'))


if __name__ == "__main__":
    unittest.main()
