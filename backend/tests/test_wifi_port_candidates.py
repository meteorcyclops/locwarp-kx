import asyncio
import ipaddress
import socket
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

import api.device as device_api

from api.device import (
    WifiTunnelFindPortRequest,
    WifiTunnelStartRequest,
    _build_tunnel_udid_candidates,
    _build_tunnel_port_candidates,
    _discover_tunnel_reconnect_endpoints,
    _known_endpoint_owner,
    _filter_remotepairing_ports,
    _wifi_start_failure_code,
    _usable_reconnect_ip,
    wifi_tunnel_find_port,
    wifi_tunnel_start,
)


class _FakeRunner:
    attempts = []
    timeout_ports = set()

    def __init__(self):
        self.target_ip = None
        self.target_port = None
        self.info = None
        self._running = False

    def is_running(self):
        return self._running

    async def start(self, udid, ip, port, timeout):
        type(self).attempts.append((udid, port, timeout))
        self.target_ip = ip
        self.target_port = port
        if port in type(self).timeout_ports:
            raise asyncio.TimeoutError()
        self._running = True
        self.info = {"rsd_address": "fd00::1", "rsd_port": 12345}
        return self.info


class WifiPortCandidateTests(unittest.TestCase):
    def setUp(self):
        for registry in (
            device_api._tunnels,
            device_api._tunnel_watchdogs,
            device_api._tunnel_start_runners,
        ):
            registry.clear()

    def tearDown(self):
        for registry in (
            device_api._tunnels,
            device_api._tunnel_watchdogs,
            device_api._tunnel_start_runners,
        ):
            registry.clear()

    def test_filters_lockdownd_port_without_reordering_candidates(self):
        self.assertEqual(
            _filter_remotepairing_ports([62078, 49152, 54321, 62078]),
            [49152, 54321],
        )

    def test_builds_unique_valid_candidates_with_requested_port_first(self):
        request = WifiTunnelStartRequest(
            ip="192.0.2.10",
            port=55000,
            ports=[62078, 55000, 56000, 0, 65536],
        )

        self.assertEqual(_build_tunnel_port_candidates(request), [55000, 56000])

    def test_known_wrong_primary_can_fall_back_to_discovered_ports(self):
        request = WifiTunnelStartRequest(
            ip="192.0.2.10",
            port=62078,
            ports=[62078, 57000],
        )

        self.assertEqual(_build_tunnel_port_candidates(request), [57000])

    def test_only_explicit_unreachable_transport_errors_skip_rescan(self):
        self.assertTrue(device_api._is_host_unreachable_error(OSError(64, "Host is down")))
        self.assertTrue(device_api._is_host_unreachable_error(RuntimeError("No route to host")))
        self.assertFalse(device_api._is_host_unreachable_error(RuntimeError("RemotePairing identity mismatch")))
        self.assertFalse(device_api._is_host_unreachable_error(asyncio.TimeoutError()))

    def test_reconnect_ip_filter_rejects_stale_or_non_routable_addresses(self):
        self.assertEqual(_usable_reconnect_ip("192.168.1.116"), "192.168.1.116")
        self.assertIsNone(_usable_reconnect_ip("169.254.205.55"))
        self.assertIsNone(_usable_reconnect_ip("127.0.0.1"))
        self.assertIsNone(_usable_reconnect_ip("224.0.0.1"))
        self.assertIsNone(_usable_reconnect_ip("192.168.1.116", exclude="192.168.1.116"))

    def test_wifi_failure_classifier_only_marks_explicit_pairing_as_usb_repair(self):
        class RemotePairingError(RuntimeError):
            pass

        class PairingError(RuntimeError):
            pass

        self.assertEqual(_wifi_start_failure_code(RuntimeError("RemotePairing timeout")), "tunnel_spawn_failed")
        self.assertEqual(_wifi_start_failure_code(RemotePairingError("socket closed")), "tunnel_spawn_failed")
        self.assertEqual(_wifi_start_failure_code(PairingError("pairing failed")), "pairing_invalid")
        self.assertEqual(_wifi_start_failure_code(RuntimeError("pair record is invalid")), "pairing_invalid")
        self.assertEqual(_wifi_start_failure_code(RuntimeError("Developer Mode is disabled")), "developer_mode_required")
        self.assertEqual(_wifi_start_failure_code(RuntimeError("Personalized DDI is not mounted")), "ddi_not_mounted")
        self.assertEqual(_wifi_start_failure_code(OSError(64, "Host is down")), "network_unreachable")

    def test_explicit_udid_is_strict_and_does_not_try_other_pair_records(self):
        """A pinned identity must never be silently replaced after an IP rebind."""
        request = WifiTunnelStartRequest(
            ip="192.0.2.10",
            port=55000,
            udid="phone-requested",
        )

        # The helper returns before consulting DeviceManager/pair-record
        # discovery. This patch makes the test fail if a future refactor
        # accidentally starts probing other cached identities again.
        with patch.object(device_api, "_dm", side_effect=AssertionError("strict UDID must not enumerate fallbacks")):
            self.assertEqual(
                _build_tunnel_udid_candidates(request),
                ["phone-requested"],
            )

    def test_active_other_owner_reserves_exact_endpoint(self):
        runner = SimpleNamespace(
            target_ip="192.0.2.10",
            target_port=49152,
            info={"udid": "PHONE-B"},
            is_running=lambda: True,
        )
        device_api._tunnels["phone-b"] = runner

        self.assertEqual(
            _known_endpoint_owner("phone-a", "192.0.2.10", 49152),
            "PHONE-B",
        )

    def test_same_owner_endpoint_is_not_rejected(self):
        runner = SimpleNamespace(
            target_ip="192.0.2.10",
            target_port=49152,
            info={"udid": "PHONE-A"},
            is_running=lambda: True,
        )
        device_api._tunnels["phone-a"] = runner

        self.assertIsNone(_known_endpoint_owner("phone-a", "192.0.2.10", 49152))

    def test_stale_row_without_active_owner_marker_does_not_hide_endpoint(self):
        runner = SimpleNamespace(
            target_ip="192.0.2.10",
            target_port=49152,
            info={"udid": "PHONE-B"},
            is_running=lambda: False,
        )
        device_api._tunnels["phone-b"] = runner

        self.assertIsNone(_known_endpoint_owner("phone-a", "192.0.2.10", 49152))

    def test_inflight_other_owner_reserves_endpoint_before_publish(self):
        runner = SimpleNamespace(
            target_ip="192.0.2.10",
            target_port=49152,
            info={"udid": "PHONE-B"},
        )
        device_api._tunnel_start_runners["udid:phone-b"] = runner

        self.assertEqual(
            _known_endpoint_owner("phone-a", "192.0.2.10", 49152),
            "PHONE-B",
        )

    def test_unknown_endpoint_remains_a_candidate(self):
        runner = SimpleNamespace(
            target_ip="192.0.2.11",
            target_port=49152,
            info={"udid": "PHONE-B"},
            is_running=lambda: True,
        )
        device_api._tunnels["phone-b"] = runner

        self.assertIsNone(_known_endpoint_owner("phone-a", "192.0.2.10", 49152))


class WifiPortFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        device_api.begin_wifi_tunnel_lifecycle()
        device_api._tunnels.clear()
        device_api._tunnel_watchdogs.clear()
        device_api._tunnel_target_locks.clear()
        device_api._tunnel_start_cancellations.clear()
        device_api._tunnel_start_runners.clear()
        _FakeRunner.attempts = []
        _FakeRunner.timeout_ports = set()

    def tearDown(self):
        device_api._tunnels.clear()
        device_api._tunnel_watchdogs.clear()
        device_api._tunnel_target_locks.clear()
        device_api._tunnel_start_cancellations.clear()
        device_api._tunnel_start_runners.clear()

    async def test_timeout_moves_to_next_port_without_retrying_every_udid(self):
        _FakeRunner.timeout_ports = {51000}
        scan = AsyncMock(return_value=[])
        request = WifiTunnelStartRequest(
            ip="192.0.2.10",
            port=51000,
            ports=[52000],
        )

        with (
            patch.object(device_api, "TunnelRunner", _FakeRunner),
            patch.object(device_api, "_build_tunnel_udid_candidates", return_value=["phone-a", "phone-b"]),
            patch.object(device_api, "_scan_ports_for_ip", scan),
            patch.object(device_api, "_per_tunnel_watchdog", new=lambda *args: None),
            patch.object(device_api.asyncio, "create_task", return_value=object()),
        ):
            result = await wifi_tunnel_start(request)

        self.assertEqual(result["port"], 52000)
        self.assertEqual(
            [(udid, port) for udid, port, _ in _FakeRunner.attempts],
            [("phone-a", 51000), ("phone-a", 52000)],
        )
        scan.assert_not_awaited()

    async def test_start_skips_endpoint_reserved_by_inflight_other_owner(self):
        device_api._tunnel_start_runners["udid:phone-b"] = SimpleNamespace(
            target_ip="192.0.2.10",
            target_port=51000,
            info={"udid": "phone-b"},
        )
        request = WifiTunnelStartRequest(
            ip="192.0.2.10",
            port=51000,
            udid="phone-a",
            rescan=False,
        )

        with (
            patch.object(device_api, "TunnelRunner", _FakeRunner),
            patch.object(device_api, "_build_tunnel_udid_candidates", return_value=["phone-a"]),
        ):
            with self.assertRaises(HTTPException) as caught:
                await wifi_tunnel_start(request)

        self.assertEqual(caught.exception.status_code, 500)
        self.assertEqual(_FakeRunner.attempts, [])

    async def test_concurrent_distinct_owners_claim_one_exact_endpoint(self):
        class RaceRunner(_FakeRunner):
            started = asyncio.Event()
            release = asyncio.Event()

            async def start(self, udid, ip, port, timeout):
                type(self).attempts.append((udid, port, timeout))
                self.target_ip = ip
                self.target_port = port
                type(self).started.set()
                await type(self).release.wait()
                self._running = True
                self.info = {
                    "udid": udid,
                    "rsd_address": "fd00::1",
                    "rsd_port": 12345,
                }
                return self.info

        requests = [
            WifiTunnelStartRequest(
                ip="192.0.2.10",
                port=51000,
                udid="phone-a",
                rescan=False,
            ),
            WifiTunnelStartRequest(
                ip="192.0.2.10",
                port=51000,
                udid="phone-b",
                rescan=False,
            ),
        ]

        async def noop_watchdog(*_args):
            return None

        with (
            patch.object(device_api, "TunnelRunner", RaceRunner),
            patch.object(
                device_api,
                "_build_tunnel_udid_candidates",
                side_effect=lambda request: [request.udid],
            ),
            patch.object(device_api, "_per_tunnel_watchdog", new=noop_watchdog),
        ):
            tasks = [asyncio.create_task(wifi_tunnel_start(request)) for request in requests]
            await asyncio.wait_for(RaceRunner.started.wait(), timeout=0.5)
            await asyncio.sleep(0)
            RaceRunner.release.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)

        self.assertEqual(len(RaceRunner.attempts), 1)
        self.assertEqual(
            {result["status"] for result in results if isinstance(result, dict)},
            {"started"},
        )
        self.assertEqual(
            sum(isinstance(result, HTTPException) for result in results),
            1,
        )

    async def test_exhausted_known_ports_rescans_and_uses_fresh_port(self):
        _FakeRunner.timeout_ports = {51000}
        scan = AsyncMock(return_value=[62078, 53000])
        request = WifiTunnelStartRequest(ip="192.0.2.10", port=51000)

        with (
            patch.object(device_api, "TunnelRunner", _FakeRunner),
            patch.object(device_api, "_build_tunnel_udid_candidates", return_value=["phone"]),
            patch.object(device_api, "_scan_ports_for_ip", scan),
            patch.object(device_api, "_per_tunnel_watchdog", new=lambda *args: None),
            patch.object(device_api.asyncio, "create_task", return_value=object()),
        ):
            result = await wifi_tunnel_start(request)

        self.assertEqual(result["port"], 53000)
        self.assertEqual([port for _, port, _ in _FakeRunner.attempts], [51000, 53000])
        scan.assert_awaited_once_with("192.0.2.10", stop_after_hits=8)

    async def test_fresh_port_is_tried_after_scan_finishes_past_start_budget(self):
        """A slow scan must not discard the port it just discovered."""
        _FakeRunner.timeout_ports = {51000}

        async def slow_scan(_ip, **_kwargs):
            await asyncio.sleep(0.02)
            return [53000]

        scan = AsyncMock(side_effect=slow_scan)
        request = WifiTunnelStartRequest(ip="192.0.2.10", port=51000)

        with (
            patch.object(device_api, "TUNNEL_START_BUDGET", 0.005),
            patch.object(device_api, "TunnelRunner", _FakeRunner),
            patch.object(device_api, "_build_tunnel_udid_candidates", return_value=["phone"]),
            patch.object(device_api, "_scan_ports_for_ip", scan),
            patch.object(device_api, "_per_tunnel_watchdog", new=lambda *args: None),
            patch.object(device_api.asyncio, "create_task", return_value=object()),
        ):
            result = await wifi_tunnel_start(request)

        self.assertEqual(result["port"], 53000)
        self.assertEqual([port for _, port, _ in _FakeRunner.attempts], [51000, 53000])
        scan.assert_awaited_once_with("192.0.2.10", stop_after_hits=8)

    async def test_active_simulation_start_does_not_launch_full_port_rescan(self):
        _FakeRunner.timeout_ports = {51000}
        scan = AsyncMock(return_value=[53000])
        request = WifiTunnelStartRequest(ip="192.0.2.10", port=51000)

        with (
            patch.object(device_api, "_has_active_simulation", return_value=True),
            patch.object(device_api, "TunnelRunner", _FakeRunner),
            patch.object(device_api, "_build_tunnel_udid_candidates", return_value=["phone"]),
            patch.object(device_api, "_scan_ports_for_ip", scan),
        ):
            with self.assertRaises(HTTPException):
                await wifi_tunnel_start(request)

        scan.assert_not_awaited()

    async def test_discovery_endpoint_failure_skips_redundant_full_rescan(self):
        _FakeRunner.timeout_ports = {51000}
        scan = AsyncMock(return_value=[53000])
        request = WifiTunnelStartRequest(
            ip="192.0.2.10",
            port=51000,
            udid="phone",
            rescan=False,
        )

        with (
            patch.object(device_api, "TunnelRunner", _FakeRunner),
            patch.object(device_api, "_scan_ports_for_ip", scan),
        ):
            with self.assertRaises(HTTPException):
                await wifi_tunnel_start(request)

        scan.assert_not_awaited()

    async def test_network_recovery_discovery_filters_identity_and_link_local(self):
        payload = {
            "devices": [
                {"ip": "169.254.205.55", "port": 51000, "udid": "PHONE-A"},
                {"ip": "192.168.1.117", "port": 51001, "udid": "PHONE-B"},
                {"ip": "192.168.1.118", "port": 51002, "ports": [51003], "udid": "PHONE-A"},
                {"ip": "192.168.1.119", "port": 62078, "udid": "PHONE-A"},
                # Older Bonjour results are IP-only; worker identity
                # verification is the authoritative check for those.
                {"ip": "192.168.1.120", "port": 51004},
            ],
        }
        with patch.object(device_api, "_wifi_tunnel_discover_impl", AsyncMock(return_value=payload)):
            endpoints = await _discover_tunnel_reconnect_endpoints(
                "phone-a",
                exclude_ip="192.168.1.116",
                exclude_port=50000,
                deadline=asyncio.get_running_loop().time() + 1.0,
            )

        self.assertEqual(
            endpoints,
            [
                ("192.168.1.118", [51002, 51003]),
                ("192.168.1.120", [51004]),
            ],
        )

    async def test_partial_mdns_result_is_augmented_for_second_phone(self):
        mdns_phone = SimpleNamespace(
            addresses=["192.168.1.116"],
            port=50268,
            host="target_device.local",
            instance="target_device",
        )
        subnet_scan = AsyncMock(side_effect=[["192.168.1.102"], []])
        port_scan = AsyncMock(return_value=[49152])

        with (
            patch("pymobiledevice3.bonjour.browse_remotepairing", new=AsyncMock(return_value=[mdns_phone])),
            patch.object(device_api, "_get_primary_local_ip", return_value="192.168.1.125"),
            patch.object(device_api, "_scan_subnet_for_port", subnet_scan),
            patch.object(device_api, "_scan_ports_for_ip", port_scan),
        ):
            result = await device_api._wifi_tunnel_discover_impl()

        self.assertEqual(
            {(item["ip"], item["port"]) for item in result["devices"]},
            {("192.168.1.116", 50268), ("192.168.1.102", 49152)},
        )
        port_scan.assert_awaited_once_with("192.168.1.102", stop_after_hits=8)

    def test_primary_network_uses_real_netmask_and_bounds_large_lans(self):
        address = SimpleNamespace(
            family=socket.AF_INET,
            address="172.21.40.68",
            netmask="255.255.252.0",
        )
        with (
            patch.object(device_api, "_get_primary_local_ip", return_value="172.21.40.68"),
            patch("psutil.net_if_addrs", return_value={"en4": [address]}),
        ):
            local_ip, network = device_api._get_primary_local_network()

        self.assertEqual(local_ip, "172.21.40.68")
        self.assertEqual(network, ipaddress.ip_network("172.21.40.0/22"))

        address.netmask = "255.255.0.0"
        with (
            patch.object(device_api, "_get_primary_local_ip", return_value="172.21.40.68"),
            patch("psutil.net_if_addrs", return_value={"en4": [address]}),
        ):
            _, bounded = device_api._get_primary_local_network()

        self.assertEqual(bounded, ipaddress.ip_network("172.21.40.0/22"))

    async def test_subnet_scan_reaches_the_far_edge_of_a_slash_22(self):
        probes: list[str] = []

        async def probe(ip, _port, _timeout):
            probes.append(ip)
            return ip == "172.21.43.200"

        with (
            patch.object(
                device_api,
                "_get_primary_local_network",
                return_value=("172.21.40.68", ipaddress.ip_network("172.21.40.0/22")),
            ),
            patch.object(device_api, "_tcp_probe", side_effect=probe),
        ):
            hits = await device_api._scan_subnet_for_port(62078)

        self.assertEqual(hits, ["172.21.43.200"])
        self.assertIn("172.21.43.200", probes)
        self.assertNotIn("172.21.40.68", probes)

    async def test_subnet_scan_bounds_probe_concurrency(self):
        active = 0
        maximum = 0

        async def probe(_ip, _port, _timeout):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0)
            active -= 1
            return False

        with (
            patch.object(
                device_api,
                "_get_primary_local_network",
                return_value=("192.168.50.5", ipaddress.ip_network("192.168.50.0/24")),
            ),
            patch.object(device_api, "_tcp_probe", side_effect=probe),
        ):
            await device_api._scan_subnet_for_port(62078, concurrency=32)

        self.assertLessEqual(maximum, 32)

    async def test_manual_port_scan_drops_known_lockdownd_port(self):
        scan = AsyncMock(return_value=[62078, 54000])

        with patch.object(device_api, "_scan_ports_for_ip", scan):
            result = await wifi_tunnel_find_port(WifiTunnelFindPortRequest(ip="192.0.2.10"))

        self.assertEqual(result, {"ip": "192.0.2.10", "ports": [54000]})

    async def test_full_range_scanner_bounds_scheduled_probe_concurrency(self):
        active = 0
        maximum = 0

        async def probe(_ip, port, _timeout):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0)
            active -= 1
            return port in {3, 17}

        with patch.object(device_api, "_tcp_probe", side_effect=probe):
            hits = await device_api._scan_ports_for_ip(
                "192.0.2.10",
                start=1,
                end=20,
                concurrency=4,
            )

        self.assertEqual(hits, [3, 17])
        self.assertLessEqual(maximum, 4)

    async def test_default_port_scan_keeps_event_loop_responsive(self):
        active = 0
        maximum = 0
        heartbeat_ticks = 0
        scan_finished = asyncio.Event()

        async def probe(_ip, _port, _timeout):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.001)
            active -= 1
            return False

        async def heartbeat():
            nonlocal heartbeat_ticks
            while not scan_finished.is_set():
                heartbeat_ticks += 1
                await asyncio.sleep(0)

        with patch.object(device_api, "_tcp_probe", side_effect=probe):
            heartbeat_task = asyncio.create_task(heartbeat())
            try:
                await device_api._scan_ports_for_ip(
                    "192.0.2.10",
                    start=1,
                    end=512,
                )
            finally:
                scan_finished.set()
                await heartbeat_task

        self.assertLessEqual(maximum, 128)
        self.assertGreater(heartbeat_ticks, 0)

    async def test_port_scan_cancellation_finishes_all_probe_tasks(self):
        started = asyncio.Event()
        probe_tasks = set()
        cancelled = 0

        async def probe(_ip, _port, _timeout):
            nonlocal cancelled
            task = asyncio.current_task()
            probe_tasks.add(task)
            started.set()
            try:
                await asyncio.sleep(60)
            finally:
                cancelled += 1
                probe_tasks.discard(task)
            return False

        with patch.object(device_api, "_tcp_probe", side_effect=probe):
            scan_task = asyncio.create_task(
                device_api._scan_ports_for_ip(
                    "192.0.2.10",
                    start=1,
                    end=128,
                )
            )
            try:
                # Startup timing is not the cancellation contract. Asyncio's
                # debug task creation can exceed 500ms on a loaded Mac.
                await asyncio.wait_for(started.wait(), timeout=2)
            finally:
                scan_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(scan_task, timeout=2)

        self.assertEqual(probe_tasks, set())
        self.assertGreater(cancelled, 0)

    async def test_discovery_skips_full_range_scan_while_simulation_is_active(self):
        subnet_scan = AsyncMock(return_value=["192.168.1.102"])
        port_scan = AsyncMock(return_value=[57621])

        with (
            patch.object(device_api, "_has_active_simulation", return_value=True),
            patch("pymobiledevice3.bonjour.browse_remotepairing", new=AsyncMock(return_value=[])),
            patch.object(device_api, "_get_primary_local_ip", return_value="192.168.1.125"),
            patch.object(device_api, "_scan_subnet_for_port", subnet_scan),
            patch.object(device_api, "_scan_ports_for_ip", port_scan),
        ):
            result = await device_api._wifi_tunnel_discover_impl()

        self.assertEqual(result, {"devices": []})
        port_scan.assert_not_awaited()
        self.assertEqual(subnet_scan.await_count, 2)

    async def test_discovery_port_scan_stops_after_first_hit_batch(self):
        probed = []

        async def probe(_ip, port, _timeout):
            probed.append(port)
            return port in {3, 4, 17}

        with patch.object(device_api, "_tcp_probe", side_effect=probe):
            hits = await device_api._scan_ports_for_ip(
                "192.0.2.10",
                start=1,
                end=20,
                concurrency=4,
                stop_after_hits=2,
            )

        self.assertEqual(hits, [3, 4])
        self.assertEqual(probed, [1, 2, 3, 4])

    async def test_tcp_probe_closes_owned_socket_after_timeout(self):
        sock = MagicMock()

        async def never_connect(*_args, **_kwargs):
            await asyncio.sleep(60)

        loop = asyncio.get_running_loop()
        with (
            patch("socket.socket", return_value=sock),
            patch.object(loop, "sock_connect", side_effect=never_connect),
        ):
            connected = await device_api._tcp_probe("192.0.2.10", 49152, timeout=0.001)

        self.assertFalse(connected)
        sock.setblocking.assert_called_once_with(False)
        sock.close.assert_called_once_with()

    async def test_discovery_is_server_bounded_and_releases_shared_task(self):
        async def never_finishes():
            await asyncio.sleep(60)

        device_api._wifi_discovery_task = None
        with (
            patch.object(device_api, "_wifi_tunnel_discover_impl", side_effect=never_finishes),
            patch.object(device_api, "WIFI_DISCOVERY_BUDGET", 0.001),
        ):
            result = await device_api.wifi_tunnel_discover()

        self.assertEqual(result, {"devices": []})
        self.assertTrue(device_api._wifi_discovery_task.done())

    async def test_different_devices_handshake_in_parallel_and_publish_canonical_ids(self):
        class ParallelRunner(_FakeRunner):
            started = 0
            maximum = 0
            both_started = asyncio.Event()

            async def start(self, udid, ip, port, timeout):
                type(self).started += 1
                type(self).maximum = max(type(self).maximum, type(self).started)
                if type(self).started == 2:
                    type(self).both_started.set()
                await asyncio.wait_for(type(self).both_started.wait(), timeout=0.5)
                self.target_ip = ip
                self.target_port = port
                self._running = True
                self.info = {
                    "udid": udid.upper(),
                    "rsd_address": "fd00::1",
                    "rsd_port": 12345,
                }
                type(self).started -= 1
                return self.info

        requests = [
            WifiTunnelStartRequest(ip="192.0.2.10", port=52000, udid="phone-a"),
            WifiTunnelStartRequest(ip="192.0.2.11", port=52001, udid="phone-b"),
        ]
        with (
            patch.object(device_api, "TunnelRunner", ParallelRunner),
            patch.object(device_api, "_per_tunnel_watchdog", new=lambda *args: None),
            patch.object(device_api.asyncio, "create_task", return_value=object()),
        ):
            results = await asyncio.gather(*(wifi_tunnel_start(req) for req in requests))

        self.assertEqual(ParallelRunner.maximum, 2)
        self.assertEqual({result["udid"] for result in results}, {"PHONE-A", "PHONE-B"})
        self.assertEqual(set(device_api._tunnels), {"phone-a", "phone-b"})

    async def test_same_target_start_is_idempotent_under_transaction_lock(self):
        request = WifiTunnelStartRequest(
            ip="192.0.2.10",
            port=52000,
            udid="PHONE-A",
        )
        with (
            patch.object(device_api, "TunnelRunner", _FakeRunner),
            patch.object(device_api, "_per_tunnel_watchdog", new=lambda *args: None),
            patch.object(device_api.asyncio, "create_task", return_value=object()),
        ):
            results = await asyncio.gather(
                wifi_tunnel_start(request),
                wifi_tunnel_start(request),
            )

        self.assertEqual({result["status"] for result in results}, {"started", "already_running"})
        self.assertEqual(len(_FakeRunner.attempts), 1)

    async def test_capacity_race_never_publishes_a_fourth_worker(self):
        class FourWayRunner(_FakeRunner):
            started = 0
            all_started = asyncio.Event()

            async def start(self, udid, ip, port, timeout):
                type(self).started += 1
                if type(self).started == 4:
                    type(self).all_started.set()
                await asyncio.wait_for(type(self).all_started.wait(), timeout=0.5)
                self.target_ip = ip
                self.target_port = port
                self._running = True
                self.info = {"udid": udid, "rsd_address": "fd00::1", "rsd_port": 12345}
                return self.info

            async def stop(self):
                self._running = False

        requests = [
            WifiTunnelStartRequest(ip=f"192.0.2.{20 + index}", port=53000 + index, udid=f"phone-{index}")
            for index in range(4)
        ]
        with (
            patch.object(device_api, "TunnelRunner", FourWayRunner),
            patch.object(device_api, "_per_tunnel_watchdog", new=lambda *args: None),
            patch.object(device_api.asyncio, "create_task", return_value=object()),
        ):
            results = await asyncio.gather(
                *(wifi_tunnel_start(req) for req in requests),
                return_exceptions=True,
            )

        self.assertEqual(len(device_api._tunnels), 3)
        rejected = [item for item in results if isinstance(item, HTTPException)]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0].status_code, 409)

    async def test_cancelled_start_stops_unpublished_runner_and_clears_tracking(self):
        class BlockingRunner(_FakeRunner):
            started = asyncio.Event()
            stopped = asyncio.Event()

            async def start(self, udid, ip, port, timeout):
                self.target_ip = ip
                self.target_port = port
                type(self).started.set()
                await asyncio.Event().wait()

            async def stop(self):
                self._running = False
                type(self).stopped.set()

        request = WifiTunnelStartRequest(
            ip="192.0.2.10",
            port=52000,
            udid="PHONE-A",
        )
        with (
            patch.object(device_api, "TunnelRunner", BlockingRunner),
            patch.object(device_api, "_per_tunnel_watchdog", new=lambda *args: None),
        ):
            task = asyncio.create_task(wifi_tunnel_start(request))
            await asyncio.wait_for(BlockingRunner.started.wait(), timeout=0.5)
            self.assertIn("udid:phone-a", device_api._tunnel_start_runners)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(BlockingRunner.stopped.wait(), timeout=0.5)

        self.assertEqual(device_api._tunnel_start_runners, {})


if __name__ == "__main__":
    unittest.main()
