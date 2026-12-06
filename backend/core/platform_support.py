"""Which iPhone transport each desktop OS uses.

macOS and Windows both run iOS 17+ tunnels on pymobiledevice3's root-free
userspace stack (PyTCP) inside a per-device worker process: macOS because a
kernel utun needs root, Windows because the kernel path needs wintun and
Administrator.  pymobiledevice3 relays the userspace tunnel over loopback TCP
where AF_UNIX is unavailable, so the same code path serves both.  Any other
platform keeps the legacy kernel tunnel.

``sys.platform`` is read on every call so tests can patch it.
"""
from __future__ import annotations

import sys

USERSPACE_TUNNEL_PLATFORMS = frozenset({"darwin", "win32"})


def uses_userspace_tunnel() -> bool:
    """True where iOS 17+ tunnels use the root-free userspace stack."""
    return sys.platform in USERSPACE_TUNNEL_PLATFORMS


__all__ = ["USERSPACE_TUNNEL_PLATFORMS", "uses_userspace_tunnel"]
