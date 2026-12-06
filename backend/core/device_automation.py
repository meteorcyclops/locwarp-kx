"""Process-local per-device reservation for bounded Mushroom Finder work.

No device I/O, persistent settings or public owner tokens. The private context
allows only the scanner's own location write; other desktop/phone actions are
rejected while the reservation is held.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import secrets

_write_owner = ContextVar("mushroom_write_owner", default=None)


class AutomationBusyError(RuntimeError):
    pass


class DeviceAutomationRegistry:
    def __init__(self):
        self._leases = {}
        self._mutations = {}

    @staticmethod
    def key(udid):
        if not isinstance(udid, str) or not udid.strip() or len(udid) > 128:
            raise ValueError("device_target_required")
        if any(ord(c) < 32 for c in udid):
            raise ValueError("invalid_device_target")
        return udid.strip().casefold()

    def acquire(self, udid, owner="mushroom"):
        key = self.key(udid)
        if key in self._leases or self._mutations.get(key, 0):
            raise AutomationBusyError("device_automation_busy")
        token = secrets.token_urlsafe(24)
        self._leases[key] = (owner, token)
        return token

    def release(self, udid, token):
        key = self.key(udid)
        lease = self._leases.get(key)
        if lease is not None and secrets.compare_digest(lease[1], token):
            del self._leases[key]
            return True
        return False

    def assert_available(self, udid):
        key = self.key(udid)
        lease = self._leases.get(key)
        context = _write_owner.get()
        if context is not None and (context[0] != key or lease is None or context[1] != lease[1]):
            raise AutomationBusyError("automation_write_scope_changed")
        if lease is not None and context != (key, lease[1]):
            raise AutomationBusyError("device_automation_busy")

    def status(self):
        return [{"udid": key, "owner": lease[0]} for key, lease in self._leases.items()]

    @contextmanager
    def mutation_context(self, udid):
        """Fence a writer already in flight before a scanner acquires a lease.

        Entry/check/count are synchronous on the backend event loop. Nested
        engine operations are supported; cancellation also removes the count.
        This is not a lock for arbitrary embedders or separate processes.
        """
        key = self.key(udid)
        self.assert_available(udid)
        self._mutations[key] = self._mutations.get(key, 0) + 1
        try:
            yield
        finally:
            count = self._mutations.get(key, 0)
            if count > 1:
                self._mutations[key] = count - 1
            else:
                self._mutations.pop(key, None)

    @contextmanager
    def write_context(self, udid, token):
        key = self.key(udid)
        if self._leases.get(key) != ("mushroom", token):
            raise AutomationBusyError("automation_owner_changed")
        marker = _write_owner.set((key, token))
        try:
            yield
        finally:
            _write_owner.reset(marker)


automation_registry = DeviceAutomationRegistry()
