"""Old failed requests must never tear down a replacement Wi-Fi session."""
import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from api import location
from services.location_service import DeviceLostError


class LocationRecoveryOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.old = SimpleNamespace(connection_type='Network')
        self.old_engine = object()
        self.new = SimpleNamespace(connection_type='Network')
        self.new_engine = object()
        self.dm = SimpleNamespace(
            _connections={"sab": self.old, "target_device": object()},
            full_reconnect=AsyncMock(return_value=False),
            disconnect=AsyncMock(),
        )
        self.state = SimpleNamespace(
            device_manager=self.dm,
            simulation_engines={"sab": self.old_engine},
            _primary_udid="sab",
        )
        self.main = patch.dict(sys.modules, {"main": SimpleNamespace(app_state=self.state)})
        self.main.start()
        self.addCleanup(self.main.stop)
        self.managed = patch('api.device.request_managed_wifi_recovery', new_callable=AsyncMock)
        self.managed_callback = self.managed.start()
        self.managed_callback.return_value = False
        self.addCleanup(self.managed.stop)

    def replace(self):
        self.dm._connections["sab"] = self.new
        self.state.simulation_engines["sab"] = self.new_engine

    async def failure(self):
        raise DeviceLostError("old worker gone")

    async def test_replacement_during_write_is_not_restarted_or_cleaned(self):
        async def old_write():
            self.replace()
            await self.failure()

        with self.assertRaises(DeviceLostError) as caught:
            await location._try_with_recovery_retry("SAB", old_write)
        self.dm.full_reconnect.assert_not_awaited()
        with patch('api.websocket.broadcast', new_callable=AsyncMock) as broadcast:
            response = await location._handle_device_lost(caught.exception, "SAB")
            broadcast.assert_not_awaited()
        self.assertEqual(response.status_code, 503)
        self.dm.disconnect.assert_not_awaited()
        self.assertIs(self.dm._connections["sab"], self.new)

    async def test_late_failed_recovery_cannot_remove_watchdog_replacement(self):
        async def recover(_):
            self.replace()
            return False
        self.dm.full_reconnect.side_effect = recover
        with self.assertRaises(DeviceLostError) as caught:
            await location._try_with_recovery_retry("sab", self.failure)
        await location._handle_device_lost(caught.exception, "sab")
        self.dm.disconnect.assert_not_awaited()
        self.assertIs(self.state.simulation_engines["sab"], self.new_engine)
        self.assertIn("target_device", self.dm._connections)

    async def test_retry_captures_its_own_new_session(self):
        async def recover(_):
            self.replace()
            return True
        self.dm.full_reconnect.side_effect = recover
        with self.assertRaises(DeviceLostError) as caught:
            await location._try_with_recovery_retry("sab", self.failure)
        self.assertIs(caught.exception._locwarp_failed_owner[0], self.new)
        self.assertIs(caught.exception._locwarp_failed_owner[1], self.new_engine)

    async def test_wrapped_failure_preserves_owner_on_cause(self):
        async def wrapped():
            try:
                await self.failure()
            except DeviceLostError as exc:
                self.replace()
                raise RuntimeError('wrapper') from exc
        with self.assertRaises(RuntimeError) as caught:
            await location._try_with_recovery_retry("sab", wrapped)
        await location._handle_device_lost(caught.exception.__cause__, "sab")
        self.dm.disconnect.assert_not_awaited()

    async def test_managed_failure_has_one_owner_without_replay_or_teardown(self):
        self.managed_callback.return_value = True
        write = AsyncMock(side_effect=DeviceLostError('dead channel'))
        with self.assertRaises(DeviceLostError) as caught:
            await location._try_with_recovery_retry('SAB', write)
        await location._handle_device_lost(caught.exception, 'SAB')
        write.assert_awaited_once()
        self.managed_callback.assert_awaited_once_with('SAB', reason='location_write_failed')
        self.dm.full_reconnect.assert_not_awaited()
        self.dm.disconnect.assert_not_awaited()

    async def test_saved_wifi_preferences_do_not_disable_actual_usb_recovery(self):
        self.old.connection_type = 'USB'
        self.managed_callback.return_value = True
        self.dm.full_reconnect.return_value = True
        write = AsyncMock(side_effect=[DeviceLostError('USB blip'), None])
        await location._try_with_recovery_retry('sab', write)
        self.assertEqual(write.await_count, 2)
        self.dm.full_reconnect.assert_awaited_once_with('sab')
        self.managed_callback.assert_not_awaited()

    async def test_guarded_disconnect_checks_owner_after_waiting_for_lock(self):
        from core.device_manager import DeviceManager
        manager = DeviceManager()
        manager._connections['sab'] = self.old
        await manager._lock.acquire()
        pending = asyncio.create_task(manager.disconnect('SAB', expected_connection=self.old))
        await asyncio.sleep(0)
        manager._connections['sab'] = self.new
        manager._lock.release()
        await asyncio.wait_for(pending, .5)
        self.assertIs(manager._connections['sab'], self.new)

    async def test_guarded_tunnel_cleanup_keeps_new_runner_and_watchdog(self):
        import api.device as device
        old = SimpleNamespace(stop=AsyncMock())
        new = SimpleNamespace(stop=AsyncMock())
        watchdog = asyncio.create_task(asyncio.sleep(60))
        try:
            with patch.dict(device._tunnels, {'sab': old}, clear=True), patch.dict(
                device._tunnel_watchdogs, {'sab': watchdog}, clear=True,
            ):
                await device._tunnels_lock.acquire()
                pending = asyncio.create_task(device._tear_down_tunnel(
                    'SAB', caller='test', expected_runner=old,
                ))
                await asyncio.sleep(0)
                device._tunnels['sab'] = new
                device._tunnels_lock.release()
                await asyncio.wait_for(pending, .5)
                self.assertIs(device._tunnels['sab'], new)
                self.assertIs(device._tunnel_watchdogs['sab'], watchdog)
                new.stop.assert_not_awaited()
        finally:
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)


if __name__ == '__main__':
    unittest.main()
