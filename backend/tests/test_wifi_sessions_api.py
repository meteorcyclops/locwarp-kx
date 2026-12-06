"""Real HTTP schema checks for the renderer/session-manager boundary."""
import unittest
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import api.device as device_api


class WifiSessionApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = FastAPI()
        self.app.include_router(device_api.router)
        self.manager = SimpleNamespace(
            set_preferences=AsyncMock(return_value={"udid": "sab", "enabled": False}),
            set_network=AsyncMock(return_value={"epoch": 2}),
            connect=AsyncMock(return_value={"udid": "sab", "phase": "checking", "operation_id": "op1"}),
            cancel=AsyncMock(return_value={"udid": "sab", "phase": "cancelled"}),
            sessions=MagicMock(return_value=[]),
            observe_devices=MagicMock(),
            server_instance_id="server-test",
        )
        self.dm = SimpleNamespace(_connections={}, discover_devices=AsyncMock(return_value=[]))
        self.owner = patch.object(device_api, "get_wifi_session_manager", return_value=self.manager)
        self.devices = patch.object(device_api, "_dm", return_value=self.dm)
        self.owner.start()
        self.devices.start()
        self.client = AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.devices.stop()
        self.owner.stop()

    async def test_preferences_patch_does_not_enable_resting_phone(self):
        response = await self.client.post('/api/device/wifi/session/preferences', json={"udid": "sab", "auto_reconnect": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("enabled", self.manager.set_preferences.call_args.kwargs)
        self.assertFalse(self.manager.set_preferences.call_args.kwargs['auto_reconnect'])

    async def test_real_electron_numeric_network_prefix_is_accepted(self):
        payload = {"signature": "en0:192.168.2.12/24", "interfaceName": "en0", "ipv4": "192.168.2.12", "cidr": 24, "subnet": "192.168.2.0/24", "changedAt": 1000}
        response = await self.client.post('/api/device/wifi/session/network', json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        passed = self.manager.set_network.call_args.args[0]
        self.assertEqual(passed['cidr'], 24)
        self.assertEqual(passed.get('interfaceName', passed.get('interface')), 'en0')

    async def test_connect_returns_operation_without_waiting_for_device(self):
        response = await self.client.post('/api/device/wifi/session/connect', json={"udid": "sab", "pause_route": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['operation_id'], 'op1')
        self.assertTrue(self.manager.connect.call_args.args[0]['pause_route'])
        self.assertTrue(self.manager.connect.call_args.args[0]['manual'])

    async def test_cancel_carries_operation_identity(self):
        response = await self.client.post('/api/device/wifi/session/cancel', json={"udid": "sab", "operation_id": "op1"})
        self.assertEqual(response.status_code, 200, response.text)
        self.manager.cancel.assert_awaited_once_with('sab', 'op1')

    async def test_invalid_transport_is_rejected_before_mutation(self):
        response = await self.client.post('/api/device/wifi/session/preferences', json={"udid": "sab", "preferred_transport": "guess"})
        self.assertEqual(response.status_code, 422)
        self.manager.set_preferences.assert_not_awaited()

    async def test_status_poll_never_scans_usb(self):
        response = await self.client.get('/api/device/wifi/sessions')
        self.assertEqual(response.status_code, 200, response.text)
        self.dm.discover_devices.assert_not_awaited()
        self.assertEqual(response.json()["server_instance_id"], "server-test")

    async def test_migration_compare_and_set_is_forwarded(self):
        response = await self.client.post(
            '/api/device/wifi/session/preferences',
            json={
                "udid": "sab",
                "enabled": False,
                "only_if_unconfigured": True,
                "ip": "192.168.1.20",
                "port": 50123,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(self.manager.set_preferences.call_args.kwargs["only_if_unconfigured"])
        self.assertEqual(self.manager.set_preferences.call_args.kwargs["ip"], "192.168.1.20")

    async def test_preferences_save_failure_is_reported_as_conflict(self):
        from core.wifi_sessions import WifiSessionError

        self.manager.set_preferences.side_effect = WifiSessionError(
            "WiFi preferences could not be saved",
            code="preferences_save_failed",
        )
        response = await self.client.post(
            '/api/device/wifi/session/preferences',
            json={"udid": "sab", "enabled": False},
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "preferences_save_failed")

    async def test_old_ack_does_not_mark_recovering_gps_ready(self):
        conn = SimpleNamespace(connection_type='Network')
        state = SimpleNamespace(
            device_manager=SimpleNamespace(_connection_for=lambda _: conn),
            connection_health=SimpleNamespace(get_device=lambda _: {
                'location_channel_state': 'recovering',
                'last_location_success_unix': 100,
                'location_active': True,
                'last_location_success_age_seconds': 60,
            }),
        )
        with patch.dict(sys.modules, {'main': SimpleNamespace(app_state=state)}), patch.object(device_api, '_network_connection_is_healthy', AsyncMock(return_value=True)):
            health = await device_api._default_wifi_session_health('sab', None, None)
        self.assertFalse(health.get('gps_ready', False))

    async def test_closed_native_tunnel_is_not_reused_based_on_old_rsd(self):
        conn = SimpleNamespace(
            connection_type='Network', worker=None, rsd=object(), lockdown=object(),
            userspace_tunnel=SimpleNamespace(rsd=None, tun=None, _exit_stack=None, _transport_watcher=None),
        )
        with patch.object(device_api, '_registered_tunnel', return_value=None):
            self.assertFalse(await device_api._network_connection_is_healthy('sab', conn))

    async def test_idle_teleport_ack_is_verified_only_for_its_own_connection(self):
        conn = SimpleNamespace(connection_type='Network')
        state = SimpleNamespace(
            device_manager=SimpleNamespace(_connection_for=lambda _: conn),
            connection_health=SimpleNamespace(get_device=lambda _: {
                'location_channel_state': 'idle', 'location_active': False,
                'last_location_success_unix': 100, 'connected_since_unix': 90,
            }),
        )
        with patch.dict(sys.modules, {'main': SimpleNamespace(app_state=state)}), patch.object(device_api, '_network_connection_is_healthy', AsyncMock(return_value=True)):
            current = await device_api._default_wifi_session_health('sab', SimpleNamespace(connected_since_unix=90), None)
            replaced = await device_api._default_wifi_session_health('sab', SimpleNamespace(connected_since_unix=110), None)
        self.assertTrue(current['gps_ready'])
        self.assertFalse(replaced['gps_ready'])
        self.assertEqual(replaced['last_success_unix'], 100)

    async def test_case_insensitive_pause_targets_requested_device(self):
        engine = SimpleNamespace(pause=AsyncMock(), capture_resumable_snapshot=lambda **_: {'kind': 'start_loop'})
        peer = SimpleNamespace(pause=AsyncMock())
        state = SimpleNamespace(simulation_engines={'SAB': engine, 'TARGET_DEVICE': peer}, group_sync=None)
        with patch.dict(sys.modules, {'main': SimpleNamespace(app_state=state)}):
            result = await device_api._default_wifi_session_pause_route('sab')
        self.assertEqual(result['route_snapshot']['kind'], 'start_loop')
        engine.pause.assert_awaited_once()
        peer.pause.assert_not_awaited()

    async def test_failed_control_probe_preserves_only_fresh_owned_gps_evidence(self):
        for last_success, active, running, expected in (
            (199.6, True, True, True),
            (190, True, True, False),
            (201, True, True, False),
            (199.6, False, True, False),
            (199.6, True, False, False),
            (float('nan'), True, True, False),
        ):
            with self.subTest(last_success=last_success, active=active, running=running):
                worker = SimpleNamespace(is_running=lambda: running, last_health_result={
                    'heartbeat_transport_alive': False, 'heartbeat_error_cause': 'worker_error',
                })
                conn = SimpleNamespace(connection_type='Network', worker=worker)
                state = SimpleNamespace(
                    device_manager=SimpleNamespace(_connection_for=lambda _: conn),
                    connection_health=SimpleNamespace(get_device=lambda _: {
                        'location_channel_state': 'healthy', 'location_active': active,
                        'last_location_success_unix': last_success, 'connected_since_unix': 195,
                    }),
                )
                with patch.dict(sys.modules, {'main': SimpleNamespace(app_state=state)}), patch.object(
                    device_api, '_network_connection_is_healthy', AsyncMock(return_value=False)
                ), patch.object(device_api.time, 'time', return_value=200):
                    result = await device_api._default_wifi_session_health('target_device', SimpleNamespace(connected_since_unix=195), None)
                self.assertEqual(result['gps_ack_fresh'], expected)
                self.assertEqual(result['gps_ready'], expected)
                self.assertEqual(result['connected'], expected)
                self.assertFalse(result['heartbeat_transport_alive'], 'GPS proof must not forge heartbeat success')
                if expected:
                    self.assertEqual(result['last_success_unix'], last_success)

    async def test_busy_worker_still_reports_fresh_gps_ack(self):
        worker = SimpleNamespace(is_running=lambda: True, last_health_result={'heartbeat_busy': True})
        conn = SimpleNamespace(connection_type='Network', worker=worker)
        state = SimpleNamespace(
            device_manager=SimpleNamespace(_connection_for=lambda _: conn),
            connection_health=SimpleNamespace(get_device=lambda _: {
                'location_channel_state': 'healthy', 'location_active': True,
                'last_location_success_unix': 199.6, 'connected_since_unix': 195,
            }),
        )
        with patch.dict(sys.modules, {'main': SimpleNamespace(app_state=state)}), patch.object(
            device_api, '_network_connection_is_healthy', AsyncMock(return_value=True)
        ), patch.object(device_api.time, 'time', return_value=200):
            result = await device_api._default_wifi_session_health('target_device', SimpleNamespace(connected_since_unix=195), None)
        self.assertTrue(result['heartbeat_busy'])
        self.assertTrue(result['gps_ready'])
        self.assertTrue(result['gps_ack_fresh'])
        self.assertEqual(result['last_success_unix'], 199.6)

    async def test_replaced_connection_drops_late_probe_even_with_recent_ack(self):
        conn = SimpleNamespace(connection_type='Network')
        current = [conn]
        async def probe(*args):
            current[0] = object()
            return True
        state = SimpleNamespace(
            device_manager=SimpleNamespace(_connection_for=lambda _: current[0]),
            connection_health=SimpleNamespace(get_device=lambda _: {
                'location_channel_state': 'healthy', 'location_active': True,
                'last_location_success_unix': 199.6, 'connected_since_unix': 195,
            }),
        )
        with patch.dict(sys.modules, {'main': SimpleNamespace(app_state=state)}), patch.object(
            device_api, '_network_connection_is_healthy', side_effect=probe
        ), patch.object(device_api.time, 'time', return_value=200):
            result = await device_api._default_wifi_session_health('target_device', SimpleNamespace(connected_since_unix=195), None)
        self.assertTrue(result['terminal'])
        self.assertFalse(result['gps_ready'])
        self.assertFalse(result['gps_ack_fresh'])
        self.assertFalse(result['connected'])

    async def test_group_pause_failure_never_falls_back_to_one_phone(self):
        engine = SimpleNamespace(pause=AsyncMock(), capture_resumable_snapshot=lambda **_: {'kind': 'start_loop'})
        group = SimpleNamespace(begin_transport_switch=AsyncMock(side_effect=RuntimeError('coordinator failed')))
        state = SimpleNamespace(simulation_engines={'SAB': engine}, group_sync=group)
        with patch.dict(sys.modules, {'main': SimpleNamespace(app_state=state)}):
            with self.assertRaises(Exception):
                await device_api._default_wifi_session_pause_route('sab')
        engine.pause.assert_not_awaited()
