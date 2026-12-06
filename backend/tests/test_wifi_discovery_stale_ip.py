import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import api.device as device_api
from api.device import (
    WifiTunnelStartRequest,
    _default_wifi_session_discover,
    _default_wifi_session_discover_fallback,
    _discover_tunnel_reconnect_endpoints,
    wifi_tunnel_start,
)


class WifiDiscoveryStaleIpTests(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_mdns_is_returned_without_waiting_for_subnet_scan(self):
        mdns = SimpleNamespace(
            addresses=["192.168.1.104"],
            port=56654,
            host="iphone.local",
            instance="iphone",
        )
        subnet_scan = AsyncMock(side_effect=AssertionError("fallback scan was not expected"))

        with (
            patch(
                "pymobiledevice3.bonjour.browse_remotepairing",
                new=AsyncMock(return_value=[mdns]),
            ),
            patch.object(
                device_api,
                "_get_local_ipv4_addresses",
                return_value={"192.168.1.125"},
            ),
            patch.object(device_api, "_scan_subnet_for_port", new=subnet_scan),
        ):
            result = await _default_wifi_session_discover(None, {})

        self.assertEqual(
            result["devices"],
            [
                {
                    "ip": "192.168.1.104",
                    "port": 56654,
                    "host": "iphone.local",
                    "name": "iphone",
                    "method": "mdns",
                }
            ],
        )
        subnet_scan.assert_not_awaited()

    async def test_mdns_self_ip_is_filtered_even_when_network_context_is_empty(self):
        stale_mac = SimpleNamespace(
            addresses=["192.168.1.125"],
            port=52000,
            host="stale.local",
            instance="stale",
        )
        phone = SimpleNamespace(
            addresses=["192.168.1.104"],
            port=56654,
            host="iphone.local",
            instance="iphone",
        )

        with (
            patch(
                "pymobiledevice3.bonjour.browse_remotepairing",
                new=AsyncMock(return_value=[stale_mac, phone]),
            ),
            patch.object(
                device_api,
                "_get_local_ipv4_addresses",
                return_value={"192.168.1.125"},
            ),
        ):
            result = await device_api._wifi_tunnel_discover_impl(
                include_fallback=False,
            )

        self.assertEqual(
            {(item["ip"], item["port"]) for item in result["devices"]},
            {("192.168.1.104", 56654)},
        )

    async def test_bounded_fallback_keeps_fast_scan_result_when_other_host_hangs(self):
        hung_cancelled = asyncio.Event()

        async def port_scan(ip, **_kwargs):
            if ip == "192.168.1.104":
                return [56654]
            try:
                await asyncio.sleep(60)
            finally:
                hung_cancelled.set()
            return [57777]

        subnet_scan = AsyncMock(
            side_effect=[["192.168.1.104", "192.168.1.105"], []]
        )
        port_scan_mock = AsyncMock(side_effect=port_scan)

        with (
            patch.object(device_api, "WIFI_DISCOVERY_BUDGET", 0.03),
            patch.object(device_api, "_get_primary_local_ip", return_value="192.168.1.125"),
            patch.object(device_api, "_has_active_simulation", return_value=False),
            patch.object(
                device_api,
                "_get_local_ipv4_addresses",
                return_value={"192.168.1.125"},
            ),
            patch.object(device_api, "_scan_subnet_for_port", new=subnet_scan),
            patch.object(device_api, "_scan_ports_for_ip", new=port_scan_mock),
        ):
            result = await _default_wifi_session_discover_fallback(None, {})

        self.assertIn(
            ("192.168.1.104", 56654),
            {(item["ip"], item["port"]) for item in result["devices"]},
        )
        scanned_ips = [call.args[0] for call in port_scan_mock.await_args_list]
        self.assertIn("192.168.1.104", scanned_ips)
        self.assertTrue(hung_cancelled.is_set())

    async def test_reconnect_discovery_rejects_local_ip_without_exclude_hint(self):
        payload = {
            "devices": [
                {"ip": "192.168.1.125", "port": 52000},
                {"ip": "192.168.1.104", "port": 56654},
            ]
        }
        with (
            patch.object(
                device_api,
                "_wifi_tunnel_discover_impl",
                new=AsyncMock(return_value=payload),
            ),
            patch.object(
                device_api,
                "_get_local_ipv4_addresses",
                return_value={"192.168.1.125"},
            ),
        ):
            endpoints = await _discover_tunnel_reconnect_endpoints(
                "phone-a",
                exclude_ip=None,
                exclude_port=None,
                deadline=asyncio.get_running_loop().time() + 1.0,
            )

        self.assertEqual(endpoints, [("192.168.1.104", [56654])])

    async def test_direct_tunnel_start_rejects_local_ip_before_runner(self):
        request = WifiTunnelStartRequest(
            ip="192.168.1.125",
            port=56654,
            udid="phone-a",
        )
        with (
            patch.object(
                device_api,
                "_get_local_ipv4_addresses",
                return_value={"192.168.1.125"},
            ),
            patch.object(
                device_api,
                "_new_tunnel_runner",
                side_effect=AssertionError("local endpoint must not start a runner"),
            ),
        ):
            with self.assertRaises(HTTPException) as caught:
                await wifi_tunnel_start(request)

        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(caught.exception.detail["code"], "local_ip_rejected")

    async def test_cancel_discovery_cleans_up_active_host_scans(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def port_scan(ip, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with (
            patch.object(device_api, '_get_primary_local_ip', return_value='192.168.1.125'),
            patch.object(device_api, '_get_local_ipv4_addresses', return_value={'192.168.1.125'}),
            patch.object(device_api, '_has_active_simulation', return_value=False),
            patch.object(device_api, '_scan_subnet_for_port', new=AsyncMock(return_value=['192.168.1.104'])),
            patch.object(device_api, '_scan_ports_for_ip', new=port_scan),
        ):
            task = asyncio.create_task(_default_wifi_session_discover_fallback(None, {}))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(cancelled.is_set())

    async def test_subnet_probe_cannot_exceed_fallback_deadline(self):
        cancelled = asyncio.Event()

        async def subnet_probe(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with (
            patch.object(device_api, 'WIFI_DISCOVERY_BUDGET', 0.03),
            patch.object(device_api, '_get_primary_local_ip', return_value='192.168.1.125'),
            patch.object(device_api, '_get_local_ipv4_addresses', return_value={'192.168.1.125'}),
            patch.object(device_api, '_has_active_simulation', return_value=False),
            patch.object(device_api, '_scan_subnet_for_port', new=subnet_probe),
        ):
            result = await asyncio.wait_for(_default_wifi_session_discover_fallback(None, {}), 1)
        self.assertEqual(result, {'devices': []})
        self.assertTrue(cancelled.is_set())
