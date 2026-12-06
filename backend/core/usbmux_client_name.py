"""Name LocWarp to the Windows Apple device process when talking usbmux.

On Windows, Apple's device process (``AppleMobileDeviceProcess`` from the
Microsoft Store "Apple Devices" app, and the older Apple Mobile Device
Service as well) answers ``ListDevices`` but never answers a ``Connect``
whose ``ProgName`` is ``pymobiledevice3``: the request just hangs, so every
USB lockdown connection times out and the iPhone never even shows its
"Trust This Computer" prompt.  The identical request with any other
``ProgName`` returns ``Result 0`` immediately.

pymobiledevice3 builds each plist request from its defaults and then applies
the caller's fields on top, so passing ``ProgName`` through the original
``_send`` is enough; the rest of the request is unchanged.  macOS usbmuxd
accepts the default name, so other platforms keep it.

``sys.platform`` is read on every call so tests can patch it.
"""
from __future__ import annotations

import sys
from typing import Any

PROG_NAME = "LocWarp"
WINDOWS_PLATFORMS = frozenset({"win32"})
_PATCH_MARKER = "_locwarp_prog_name"


def apply_usbmux_client_name() -> bool:
    """Make pymobiledevice3's plist usbmux requests carry ``ProgName=LocWarp`` on Windows.

    Returns True when the patch is installed (now or already), False on other
    platforms or when pymobiledevice3 is unavailable.  Safe to call repeatedly.
    """
    if sys.platform not in WINDOWS_PLATFORMS:
        return False
    try:
        from pymobiledevice3.usbmux import PlistMuxConnection
    except ImportError:
        return False

    original = PlistMuxConnection._send
    if getattr(original, _PATCH_MARKER, False):
        return True

    async def _send(self, data: dict[str, Any]):
        return await original(self, {"ProgName": PROG_NAME, **data})

    setattr(_send, _PATCH_MARKER, True)
    _send.__wrapped__ = original  # type: ignore[attr-defined]
    PlistMuxConnection._send = _send
    return True


__all__ = ["PROG_NAME", "apply_usbmux_client_name"]
