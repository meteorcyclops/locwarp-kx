import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

import api.device as device_api
from core.device_manager import DDIMountError, DeviceManager, _ActiveConnection


class DeveloperModeApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_reveal_opens_fresh_usb_lockdown_for_exact_device(self):
        conn = SimpleNamespace(
            udid="PHONE-A",
            ios_version="26.6.1",
            connection_type="USB",
            lockdown=object(),
            usbmux_lockdown=None,
        )
        dm = SimpleNamespace(_connection_for=MagicMock(return_value=conn))
        fresh = SimpleNamespace(
            get_developer_mode_status=AsyncMock(side_effect=[False, False]),
            close=AsyncMock(),
        )
        reveal = AsyncMock()
        amfi = MagicMock(return_value=SimpleNamespace(
            reveal_developer_mode_option_in_ui=reveal,
        ))

        with (
            patch.object(device_api, "_dm", return_value=dm),
            patch("pymobiledevice3.lockdown.create_using_usbmux", AsyncMock(return_value=fresh)) as create_usb,
            patch("pymobiledevice3.services.amfi.AmfiService", amfi),
        ):
            result = await device_api.amfi_reveal_developer_mode("phone-a")

        dm._connection_for.assert_called_once_with("phone-a")
        create_usb.assert_awaited_once_with(
            serial="PHONE-A",
            connection_type="USB",
            autopair=True,
            pair_timeout=10,
        )
        reveal.assert_awaited_once()
        fresh.close.assert_awaited_once()
        self.assertEqual(result["status"], "revealed")
        self.assertEqual(result["next_step"], "enable_on_device")

    async def test_reveal_rejects_wifi_even_if_rsd_is_connected(self):
        conn = SimpleNamespace(
            udid="PHONE-A",
            ios_version="26.6.1",
            connection_type="Network",
            lockdown=object(),
        )
        dm = SimpleNamespace(_connection_for=MagicMock(return_value=conn))

        with patch.object(device_api, "_dm", return_value=dm):
            with self.assertRaises(HTTPException) as raised:
                await device_api.amfi_reveal_developer_mode("PHONE-A")

        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(raised.exception.detail["code"], "amfi_needs_usb")


class DeveloperPrerequisiteTests(unittest.IsolatedAsyncioTestCase):
    async def _connection(self, developer_mode: bool):
        lockdown = SimpleNamespace(
            get_developer_mode_status=AsyncMock(return_value=developer_mode),
        )
        return _ActiveConnection(
            udid="PHONE-A",
            lockdown=lockdown,
            ios_version="26.6.1",
            connection_type="USB",
        )

    async def test_dvt_failure_reports_developer_mode_instead_of_fake_legacy_ready(self):
        manager = DeviceManager()
        conn = await self._connection(False)

        with (
            patch.object(manager, "_ensure_personalized_ddi_mounted", AsyncMock(return_value=False)),
            patch("core.device_manager.DvtProvider", side_effect=RuntimeError("dtservicehub unavailable")),
        ):
            with self.assertRaises(DDIMountError) as raised:
                await manager._create_dvt_location_service(conn)

        self.assertEqual(raised.exception.code, "developer_mode_required")

    async def test_dvt_failure_reports_missing_ddi_after_developer_mode_is_enabled(self):
        manager = DeviceManager()
        conn = await self._connection(True)

        with (
            patch.object(manager, "_ensure_personalized_ddi_mounted", AsyncMock(return_value=False)),
            patch("core.device_manager.DvtProvider", side_effect=RuntimeError("dtservicehub unavailable")),
        ):
            with self.assertRaises(DDIMountError) as raised:
                await manager._create_dvt_location_service(conn)

        self.assertEqual(raised.exception.code, "ddi_not_mounted")


if __name__ == "__main__":
    unittest.main()
