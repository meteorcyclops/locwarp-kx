"""Explicit user stops release startup holds; internal route prep does not."""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from api import location, phone_control


class GroupStopEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_desktop_stop_restore_and_legacy_release_pending_start(self):
        for endpoint in (location.stop_movement, location.restore, location.stop_simulation):
            with self.subTest(endpoint=endpoint.__name__):
                engine = SimpleNamespace(stop=AsyncMock(), restore=AsyncMock())
                coordinator = SimpleNamespace(
                    cancel_recovery=AsyncMock(), cancel_pending_route_start=Mock()
                )
                state = SimpleNamespace(_primary_udid="SAB", group_sync=coordinator)

                async def run_operation(_udid, operation):
                    return await operation()

                with (
                    patch.dict(sys.modules, {"main": SimpleNamespace(app_state=state)}),
                    patch.object(location, "_engine", AsyncMock(return_value=engine)),
                    patch.object(location, "_try_with_recovery_retry", run_operation),
                ):
                    await endpoint()
                coordinator.cancel_recovery.assert_awaited_once()
                coordinator.cancel_pending_route_start.assert_called_once_with("SAB")

    async def test_phone_stop_and_restore_release_pending_start(self):
        for endpoint in (phone_control.phone_stop, phone_control.phone_restore):
            with self.subTest(endpoint=endpoint.__name__):
                coordinator = SimpleNamespace(
                    cancel_recovery=AsyncMock(), cancel_pending_route_start=Mock()
                )
                with (
                    patch.dict(sys.modules, {"main": SimpleNamespace(
                        app_state=SimpleNamespace(group_sync=coordinator)
                    )}),
                    patch.object(phone_control, "_resolve_token", return_value="test"),
                    patch.object(phone_control, "_check_token"),
                    patch.object(phone_control, "_fanout", AsyncMock()),
                ):
                    await endpoint(SimpleNamespace())
                coordinator.cancel_recovery.assert_awaited_once()
                coordinator.cancel_pending_route_start.assert_called_once_with()
