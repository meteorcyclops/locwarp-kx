import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import api.device as device_api
import api.location as location_api
from core.device_manager import DeviceManager, _ActiveConnection
from services.location_service import DeviceLostError
from services.connection_health import ConnectionHealthTracker


class WifiLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        device_api.begin_wifi_tunnel_lifecycle()
        device_api._tunnels.clear()
        device_api._tunnel_watchdogs.clear()
        device_api._tunnel_target_locks.clear()
        device_api._tunnel_start_cancellations.clear()
        device_api._tunnel_start_runners.clear()

    async def test_shutdown_detaches_watchdogs_and_stops_unadopted_worker(self):
        runner = SimpleNamespace(info={"udid": "Phone-A"}, stop=AsyncMock())
        watchdog = asyncio.create_task(asyncio.sleep(60))
        device_api._tunnels["phone-a"] = runner
        device_api._tunnel_watchdogs["phone-a"] = watchdog

        await device_api.shutdown_wifi_tunnels()

        self.assertTrue(device_api._tunnel_shutting_down)
        self.assertEqual(device_api._tunnels, {})
        self.assertEqual(device_api._tunnel_watchdogs, {})
        self.assertTrue(watchdog.cancelled())
        runner.stop.assert_awaited_once()

    async def test_explicit_secondary_recovery_returns_secondary_engine(self):
        primary = object()
        secondary = object()
        engines = {"PHONE-A": primary}

        async def create_engine(udid):
            engines[udid] = secondary

        app_state = SimpleNamespace(
            simulation_engines=engines,
            simulation_engine=primary,
            _primary_udid="PHONE-A",
            device_manager=SimpleNamespace(_connections={"PHONE-B": object()}),
            get_engine=lambda udid: engines.get(udid) if udid else primary,
            create_engine_for_device=create_engine,
        )
        with patch.dict(sys.modules, {"main": SimpleNamespace(app_state=app_state)}):
            recovered = await location_api._recover_engine("phone-b")

        self.assertIs(recovered, secondary)
        self.assertIsNot(recovered, primary)

    async def test_secondary_engine_recovery_does_not_block_primary(self):
        """Lazy recovery locks are isolated by explicit UDID."""
        engines = {}
        started_a = asyncio.Event()
        release_a = asyncio.Event()
        created_b = asyncio.Event()

        async def create_engine(udid):
            if udid == "PHONE-A":
                started_a.set()
                await release_a.wait()
            engines[udid] = object()
            if udid == "PHONE-B":
                created_b.set()

        app_state = SimpleNamespace(
            simulation_engines=engines,
            simulation_engine=None,
            _primary_udid="PHONE-A",
            device_manager=SimpleNamespace(
                _connections={"PHONE-A": object(), "PHONE-B": object()},
            ),
            get_engine=lambda udid: engines.get(udid) if udid else None,
            create_engine_for_device=create_engine,
        )
        with patch.dict(sys.modules, {"main": SimpleNamespace(app_state=app_state)}):
            task_a = asyncio.create_task(location_api._engine("PHONE-A"))
            await asyncio.wait_for(started_a.wait(), timeout=0.5)
            task_b = asyncio.create_task(location_api._engine("PHONE-B"))
            await asyncio.wait_for(created_b.wait(), timeout=0.5)
            self.assertFalse(task_a.done())
            self.assertTrue(task_b.done())
            release_a.set()
            await asyncio.wait_for(task_a, timeout=0.5)

    def test_recovery_lock_registry_is_bounded_and_case_insensitive(self):
        original_locks = location_api._engine_recovery_locks
        original_limit = location_api._ENGINE_RECOVERY_LOCK_LIMIT
        try:
            location_api._engine_recovery_locks = {}
            location_api._ENGINE_RECOVERY_LOCK_LIMIT = 2
            first = location_api._engine_recovery_lock_for("Phone-A")
            self.assertIs(first, location_api._engine_recovery_lock_for("phone-a"))
            location_api._engine_recovery_lock_for("phone-b")
            location_api._engine_recovery_lock_for("phone-c")
            self.assertLessEqual(
                len(location_api._engine_recovery_locks),
                location_api._ENGINE_RECOVERY_LOCK_LIMIT,
            )
        finally:
            location_api._engine_recovery_locks = original_locks
            location_api._ENGINE_RECOVERY_LOCK_LIMIT = original_limit

    async def test_wifi_recovery_health_events_are_scoped_to_the_worker_udid(self):
        tracker = ConnectionHealthTracker()
        app_state = SimpleNamespace(connection_health=tracker)
        broadcast = AsyncMock()
        with (
            patch.dict(sys.modules, {"main": SimpleNamespace(app_state=app_state)}),
            patch("api.websocket.broadcast", broadcast),
        ):
            await device_api._broadcast_tunnel_recovery_attempt(
                "PHONE-A",
                phase="tunnel_restart",
                attempt=1,
                max_attempts=3,
                reason="task_exited",
                retry_in_seconds=3,
                endpoint="192.168.1.118:57525",
            )
            await device_api._broadcast_tunnel_recovery_terminal(
                "PHONE-A",
                reason="reconnect_exhausted",
                attempt=3,
                max_attempts=3,
            )

        health = tracker.get_device("PHONE-A")
        self.assertEqual(health["state"], "reconnect_backoff")
        self.assertEqual(health["recovery_transport"], "wifi")
        self.assertEqual(health["recovery_phase"], "terminal")
        self.assertFalse(health["requires_usb_repair"])
        self.assertEqual(broadcast.await_count, 2)

    async def test_worker_connection_never_constructs_dvt_provider_with_none(self):
        manager = DeviceManager()
        manager._connections["phone-a"] = _ActiveConnection(
            udid="phone-a",
            lockdown=None,
            ios_version="18.0",
            connection_type="Network",
            worker=object(),
            external_location_service=True,
        )

        with self.assertRaises(DeviceLostError) as caught:
            await manager.get_fresh_dvt_provider("phone-a", timeout=0.1)

        self.assertEqual(caught.exception.reason, DeviceLostError.REASON_TUNNEL_DEAD)

    async def test_full_reconnect_uses_case_insensitive_network_target(self):
        manager = DeviceManager()
        manager._connections["phone-a"] = _ActiveConnection(
            udid="phone-a",
            lockdown=None,
            ios_version="18.0",
            connection_type="Network",
        )
        runner = SimpleNamespace(
            target_ip="192.0.2.41",
            target_port=54321,
        )
        restart = AsyncMock(return_value=True)
        with (
            patch.dict(device_api._tunnels, {"phone-a": runner}, clear=True),
            patch.object(device_api, "_attempt_tunnel_restart", restart),
        ):
            self.assertTrue(await manager.full_reconnect("PHONE-A"))

        restart.assert_awaited_once_with(
            "phone-a", "192.0.2.41", 54321, None, runner,
        )

    async def test_full_reconnect_legacy_network_is_singleflight_per_udid(self):
        """Concurrent safety-net callers must share one worker restart."""
        manager = DeviceManager()
        manager._connections["phone-a"] = _ActiveConnection(
            udid="phone-a",
            lockdown=None,
            ios_version="18.0",
            connection_type="Network",
        )
        runner = SimpleNamespace(
            target_ip="192.0.2.41",
            target_port=54321,
        )
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def restart(*_args):
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return True

        with (
            patch.dict(device_api._tunnels, {"phone-a": runner}, clear=True),
            patch.object(device_api, "_attempt_tunnel_restart", side_effect=restart),
        ):
            owner = asyncio.create_task(manager.full_reconnect("PHONE-A"))
            await asyncio.wait_for(started.wait(), timeout=0.5)
            follower = asyncio.create_task(manager.full_reconnect("phone-a"))
            await asyncio.sleep(0)
            self.assertFalse(follower.done())
            release.set()
            self.assertEqual(
                [True, True],
                await asyncio.wait_for(asyncio.gather(owner, follower), timeout=0.5),
            )

        self.assertEqual(calls, 1)

    async def test_legacy_restart_reuses_verified_replacement_after_waiting(self):
        """A watchdog follower health-checks the worker that won the lock."""
        manager = DeviceManager()
        manager._connections["phone-a"] = _ActiveConnection(
            udid="phone-a",
            lockdown=None,
            ios_version="18.0",
            connection_type="Network",
        )
        original_runner = SimpleNamespace(target_ip="192.0.2.41", target_port=54321)
        replacement_started = asyncio.Event()
        release_replacement = asyncio.Event()
        starts = 0

        class ReplacementRunner:
            rsd = None
            info = {"udid": "phone-a"}

            def is_running(self):
                return True

            async def start(self, *_args, **_kwargs):
                nonlocal starts
                starts += 1
                replacement_started.set()
                await release_replacement.wait()
                return {
                    "udid": "phone-a",
                    "rsd_address": "fd00::1",
                    "rsd_port": 12345,
                }

            async def stop(self):
                return None

        replacement = ReplacementRunner()
        device_info = SimpleNamespace(udid="phone-a", name="A", ios_version="18.0")
        app_state = SimpleNamespace(
            simulation_engines={},
            _primary_udid=None,
            create_engine_for_device=AsyncMock(),
        )
        dm = SimpleNamespace(connect_wifi_tunnel=AsyncMock(return_value=device_info))

        with (
            patch.dict(device_api._tunnels, {"phone-a": original_runner}, clear=True),
            patch.object(device_api, "_new_tunnel_runner", return_value=replacement),
            patch.object(device_api, "_dm", return_value=dm),
            patch.object(device_api, "_network_connection_is_healthy", AsyncMock(return_value=True)) as healthy,
            patch.object(device_api, "ensure_tunnel_watchdog"),
            patch.object(device_api, "_broadcast_tunnel_recovery_success", AsyncMock()),
            patch("api.websocket.broadcast", new_callable=AsyncMock),
            patch.dict(sys.modules, {"main": SimpleNamespace(app_state=app_state)}),
        ):
            owner = asyncio.create_task(
                device_api._attempt_tunnel_restart(
                    "PHONE-A",
                    "192.0.2.41",
                    54321,
                    {"kind": "test"},
                    original_runner,
                )
            )
            await asyncio.wait_for(replacement_started.wait(), timeout=0.5)
            follower = asyncio.create_task(
                device_api._attempt_tunnel_restart(
                    "phone-a",
                    "192.0.2.41",
                    54321,
                    {"kind": "test"},
                    original_runner,
                )
            )
            await asyncio.sleep(0)
            self.assertFalse(follower.done())
            release_replacement.set()
            self.assertEqual(
                [True, True],
                await asyncio.wait_for(asyncio.gather(owner, follower), timeout=0.5),
            )

        self.assertEqual(starts, 1)
        healthy.assert_awaited_once()

    async def test_managed_recovery_boundary_holds_legacy_owner(self):
        manager = MagicMock()
        manager.session.return_value = {
            "udid": "Phone-A",
            "preferences_configured": True,
            "phase": "ready",
            "enabled": True,
        }
        manager.has_pending_operation.return_value = False
        manager.notify_transport_lost = AsyncMock(return_value={"phase": "checking"})

        with patch.object(device_api, "_wifi_session_manager", manager):
            self.assertTrue(
                await device_api.request_managed_wifi_recovery(
                    "phone-a", reason="task_exited"
                )
            )

        manager.notify_transport_lost.assert_awaited_once_with(
            "phone-a",
            reason="task_exited",
            request={"pause_route": True},
        )

    async def test_unconfigured_inventory_does_not_claim_legacy_recovery(self):
        manager = MagicMock()
        manager.session.return_value = {
            "udid": "Phone-A",
            "preferences_configured": False,
            "phase": "idle",
        }
        manager.has_pending_operation.return_value = False
        manager.notify_transport_lost = AsyncMock()

        with patch.object(device_api, "_wifi_session_manager", manager):
            self.assertFalse(await device_api.request_managed_wifi_recovery("phone-a"))

        manager.notify_transport_lost.assert_not_awaited()

    async def test_inprocess_network_full_reconnect_replaces_stale_transport_once(self):
        manager = DeviceManager()
        location_service = object()
        stale = _ActiveConnection(
            udid="phone-a",
            lockdown=object(),
            ios_version="18.0",
            connection_type="Network",
            userspace_tunnel=object(),
            location_service=location_service,
        )
        manager._connections["phone-a"] = stale
        disconnect_calls = 0
        connect_calls = 0
        connect_started = asyncio.Event()
        release_connect = asyncio.Event()

        async def disconnect(udid, *, clear_location=True):
            nonlocal disconnect_calls
            disconnect_calls += 1
            self.assertFalse(clear_location)
            manager._connections.pop("phone-a", None)

        async def connect_once(udid):
            nonlocal connect_calls
            connect_calls += 1
            connect_started.set()
            await release_connect.wait()
            manager._connections["phone-a"] = _ActiveConnection(
                udid="phone-a",
                lockdown=object(),
                ios_version="18.0",
                connection_type="Network",
                userspace_tunnel=object(),
            )

        with (
            patch.object(manager, "disconnect", side_effect=disconnect),
            patch.object(manager, "_connect_once", side_effect=connect_once),
        ):
            owner = asyncio.create_task(manager.full_reconnect("PHONE-A"))
            await asyncio.wait_for(connect_started.wait(), timeout=0.5)
            follower = asyncio.create_task(manager.full_reconnect("phone-a"))
            release_connect.set()
            self.assertTrue(await asyncio.wait_for(owner, timeout=0.5))
            self.assertTrue(await asyncio.wait_for(follower, timeout=0.5))

        self.assertEqual(disconnect_calls, 1)
        self.assertEqual(connect_calls, 1)
        self.assertIs(manager._connections["phone-a"].location_service, location_service)

    async def test_fresh_dvt_rebuilds_inprocess_network_before_retrying_provider(self):
        manager = DeviceManager()
        stale = _ActiveConnection(
            udid="phone-a",
            lockdown=object(),
            ios_version="18.0",
            connection_type="Network",
            userspace_tunnel=object(),
        )
        replacement_lockdown = object()
        manager._connections["phone-a"] = stale

        async def rebuild(udid, observed):
            self.assertEqual(udid, "phone-a")
            self.assertIs(observed, stale)
            manager._connections["phone-a"] = _ActiveConnection(
                udid="phone-a",
                lockdown=replacement_lockdown,
                ios_version="18.0",
                connection_type="Network",
                userspace_tunnel=object(),
            )
            return True

        dead_provider = MagicMock()
        dead_provider.__aenter__ = AsyncMock(
            side_effect=RuntimeError("userspace dial plane is closed")
        )
        live_provider = MagicMock()
        live_provider.__aenter__ = AsyncMock(return_value=live_provider)

        with (
            patch.object(manager, "_reconnect_inprocess_network", side_effect=rebuild) as reconnect,
            patch("core.device_manager.DvtProvider", side_effect=[dead_provider, live_provider]) as provider,
        ):
            result = await manager.get_fresh_dvt_provider("phone-a", timeout=0.1)

        self.assertIs(result, live_provider)
        reconnect.assert_awaited_once_with("phone-a", stale)
        self.assertEqual(provider.call_count, 2)
        self.assertIs(provider.call_args_list[1].args[0], replacement_lockdown)

    async def test_missing_worker_task_enters_watchdog_recovery(self):
        runner = SimpleNamespace(
            task=None,
            target_ip="192.0.2.41",
            target_port=54321,
            is_running=lambda: False,
        )
        device_api._tunnels["phone-a"] = runner
        restart = AsyncMock(return_value=True)
        app_state = SimpleNamespace(simulation_engines={})
        with (
            patch.object(device_api, "_TUNNEL_RESTART_BACKOFF", (0.0,)),
            patch.object(device_api, "_attempt_tunnel_restart", restart),
            patch.object(device_api, "_broadcast_tunnel_recovery_attempt", AsyncMock()),
            patch("api.websocket.broadcast", AsyncMock()),
            patch.dict(sys.modules, {"main": SimpleNamespace(app_state=app_state)}),
        ):
            await device_api._per_tunnel_watchdog("phone-a", runner)

        restart.assert_awaited_once()

    async def test_ensure_watchdog_rearms_completed_owner_only_once(self):
        runner = SimpleNamespace(
            task=None,
            target_ip=None,
            target_port=None,
            is_running=lambda: False,
        )
        device_api._tunnels["phone-a"] = runner
        existing = asyncio.create_task(asyncio.sleep(0))
        await existing
        device_api._tunnel_watchdogs["phone-a"] = existing
        with patch.object(device_api, "_per_tunnel_watchdog", AsyncMock()) as watchdog:
            first = device_api.ensure_tunnel_watchdog("PHONE-A", runner)
            second = device_api.ensure_tunnel_watchdog("phone-a", runner)
            self.assertIs(first, second)
            await first

        watchdog.assert_awaited_once_with("PHONE-A", runner)

    async def test_cancelled_start_and_connect_stops_newly_started_worker(self):
        runner = SimpleNamespace(
            info={"udid": "phone-a"},
            target_ip="192.0.2.41",
            target_port=54321,
            is_running=lambda: True,
            stop=AsyncMock(),
        )
        device_api._tunnels["phone-a"] = runner
        connect_started = asyncio.Event()

        class BlockingDeviceManager:
            _connections = {}

            async def connect_wifi_tunnel(self, *args, **kwargs):
                connect_started.set()
                await asyncio.Event().wait()

        app_state = SimpleNamespace(
            simulation_engines={},
            _primary_udid=None,
            create_engine_for_device=AsyncMock(),
        )
        start_result = {
            "status": "started",
            "udid": "phone-a",
            "port": 54321,
            "rsd_address": "fd00::1",
            "rsd_port": 12345,
        }
        req = device_api.WifiTunnelStartRequest(
            ip="192.0.2.41",
            port=54321,
            udid="phone-a",
        )
        with (
            patch.object(device_api, "_wifi_tunnel_start_impl", AsyncMock(return_value=start_result)),
            patch.object(device_api, "_dm", return_value=BlockingDeviceManager()),
            patch.dict(sys.modules, {"main": SimpleNamespace(app_state=app_state)}),
        ):
            task = asyncio.create_task(device_api.wifi_tunnel_start_and_connect(req))
            await asyncio.wait_for(connect_started.wait(), timeout=0.5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        runner.stop.assert_awaited_once()
        self.assertEqual(device_api._tunnels, {})

    async def test_same_target_start_and_connect_serializes_full_transaction(self):
        active = 0
        maximum = 0

        async def transaction(_req, _target_key):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.01)
            active -= 1
            return {"status": "connected", "udid": "phone-a"}

        req = device_api.WifiTunnelStartRequest(
            ip="192.0.2.41",
            port=54321,
            udid="PHONE-A",
        )
        with patch.object(
            device_api,
            "_wifi_tunnel_start_and_connect_impl",
            side_effect=transaction,
        ):
            results = await asyncio.gather(
                device_api.wifi_tunnel_start_and_connect(req),
                device_api.wifi_tunnel_start_and_connect(req),
                device_api.wifi_tunnel_start_and_connect(req),
            )

        self.assertEqual(maximum, 1)
        self.assertEqual([item["udid"] for item in results], ["phone-a"] * 3)

    async def test_explicit_wifi_connect_auto_syncs_fresh_device_to_primary(self):
        runner = SimpleNamespace(
            rsd=object(),
            is_running=lambda: True,
        )
        device_api._tunnels["phone-b"] = runner
        info = SimpleNamespace(
            udid="phone-b",
            name="Phone B",
            ios_version="18.0",
        )
        manager = SimpleNamespace(
            _connections={},
            connect_wifi_tunnel=AsyncMock(return_value=info),
        )
        auto_sync = AsyncMock()
        app_state = SimpleNamespace(
            simulation_engines={"phone-a": object()},
            _primary_udid="phone-a",
            create_engine_for_device=AsyncMock(),
        )
        start_result = {
            "status": "started",
            "udid": "phone-b",
            "port": 54321,
            "rsd_address": "fd00::2",
            "rsd_port": 12346,
        }
        req = device_api.WifiTunnelStartRequest(
            ip="192.0.2.42",
            port=54321,
            udid="phone-b",
        )

        with (
            patch.object(device_api, "_wifi_tunnel_start_impl", AsyncMock(return_value=start_result)),
            patch.object(device_api, "_dm", return_value=manager),
            patch("api.websocket.broadcast", new_callable=AsyncMock),
            patch.dict(
                sys.modules,
                {"main": SimpleNamespace(
                    app_state=app_state,
                    _auto_sync_new_device_to_primary=auto_sync,
                )},
            ),
        ):
            result = await device_api._wifi_tunnel_start_and_connect_impl(req, "phone-b")

        self.assertEqual(result["status"], "connected")
        app_state.create_engine_for_device.assert_awaited_once_with("phone-b")
        auto_sync.assert_awaited_once_with("phone-b")

    async def test_start_and_connect_replaces_dead_network_registry_row(self):
        stale = SimpleNamespace(
            connection_type="Network",
            lockdown=None,
            rsd=None,
            worker=None,
        )

        class Manager:
            def __init__(self):
                self._connections = {"PHONE-A": stale}
                self.disconnect = AsyncMock(side_effect=self._disconnect)
                self.connect_wifi_tunnel = AsyncMock(
                    return_value=SimpleNamespace(
                        udid="PHONE-A",
                        name="A",
                        ios_version="18.0",
                    )
                )

            async def _disconnect(self, udid, *, clear_location=True):
                del clear_location
                self._connections.pop(udid, None)

        manager = Manager()
        runner = SimpleNamespace(
            rsd=object(),
            is_running=lambda: True,
            info={"udid": "PHONE-A"},
            stop=AsyncMock(),
        )
        app_state = SimpleNamespace(
            simulation_engines={},
            _primary_udid=None,
            create_engine_for_device=AsyncMock(),
        )
        start_result = {
            "status": "started",
            "udid": "PHONE-A",
            "port": 54321,
            "rsd_address": "fd00::1",
            "rsd_port": 12345,
        }
        req = device_api.WifiTunnelStartRequest(
            ip="192.0.2.41",
            port=54321,
            udid="PHONE-A",
        )
        async def start_replacement(*_args, **_kwargs):
            device_api._tunnels["phone-a"] = runner
            return start_result

        with (
            patch.object(device_api, "_wifi_tunnel_start_impl", AsyncMock(side_effect=start_replacement)),
            patch.object(device_api, "_dm", return_value=manager),
            patch("api.websocket.broadcast", new_callable=AsyncMock),
            patch.dict(
                sys.modules,
                {
                    "main": SimpleNamespace(
                        app_state=app_state,
                        _auto_sync_new_device_to_primary=AsyncMock(),
                    )
                },
            ),
        ):
            result = await device_api._wifi_tunnel_start_and_connect_impl(req, "udid:phone-a")

        self.assertEqual(result["status"], "connected")
        manager.disconnect.assert_awaited_once_with("PHONE-A", clear_location=False)
        manager.connect_wifi_tunnel.assert_awaited_once()
        app_state.create_engine_for_device.assert_awaited_once_with("PHONE-A")

    async def test_wifi_start_is_refused_before_worker_when_usb_is_already_connected(self):
        runner = SimpleNamespace(
            rsd=None,
            is_running=lambda: True,
            info={"udid": "PHONE-SCAN-HANDOFF"},
            stop=AsyncMock(),
        )
        existing_usb = SimpleNamespace(connection_type="USB")
        manager = SimpleNamespace(
            _connections={"PHONE-SCAN-HANDOFF": existing_usb},
            connect_wifi_tunnel=AsyncMock(),
        )
        app_state = SimpleNamespace(
            simulation_engines={"PHONE-SCAN-HANDOFF": object()},
            _primary_udid="PHONE-SCAN-HANDOFF",
            create_engine_for_device=AsyncMock(),
        )
        start_result = {
            "status": "started",
            "udid": "PHONE-SCAN-HANDOFF",
            "port": 49152,
            "rsd_address": "fd00::scan",
            "rsd_port": 58962,
        }
        req = device_api.WifiTunnelStartRequest(
            ip="169.254.247.60",
            port=49152,
            udid="PHONE-SCAN-HANDOFF",
        )

        async def start_worker(*_args, **_kwargs):
            device_api._tunnels["phone-scan-handoff"] = runner
            return start_result

        with (
            patch.object(device_api, "_wifi_tunnel_start_impl", AsyncMock(side_effect=start_worker)),
            patch.object(device_api, "_dm", return_value=manager),
            patch.dict(sys.modules, {"main": SimpleNamespace(app_state=app_state)}),
        ):
            with self.assertRaises(device_api.HTTPException) as caught:
                await device_api._wifi_tunnel_start_and_connect_impl(
                    req, "udid:phone-scan-handoff"
                )

        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail["code"], "usb_preferred")
        self.assertIs(manager._connections["PHONE-SCAN-HANDOFF"], existing_usb)
        app_state.create_engine_for_device.assert_not_awaited()
        runner.stop.assert_not_awaited()
        self.assertNotIn("phone-scan-handoff", device_api._tunnels)

    async def test_explicit_usb_connect_persists_usb_preference_before_opening_device(self):
        manager = SimpleNamespace(
            _connections={},
            connect=AsyncMock(),
            discover_devices=AsyncMock(return_value=[]),
        )
        sessions = SimpleNamespace(
            set_preferences=AsyncMock(return_value={"preferred_transport": "usb"}),
            observe_devices=MagicMock(),
        )
        app_state = SimpleNamespace(
            device_manager=manager,
            create_engine_for_device=AsyncMock(),
            connection_health=ConnectionHealthTracker(),
        )
        with (
            patch.object(device_api, "_dm", return_value=manager),
            patch.object(device_api, "get_wifi_session_manager", return_value=sessions),
            patch.dict(sys.modules, {"main": SimpleNamespace(app_state=app_state)}),
        ):
            result = await device_api.connect_device("PHONE-USB")

        self.assertEqual(result, {"status": "connected", "udid": "PHONE-USB"})
        sessions.set_preferences.assert_awaited_once_with(
            "PHONE-USB", preferred_transport="usb"
        )
        manager.connect.assert_awaited_once_with("PHONE-USB")
        app_state.create_engine_for_device.assert_awaited_once_with("PHONE-USB")
        sessions.observe_devices.assert_called_once_with([])

    async def test_cancel_after_publish_removes_owned_worker_and_watchdog(self):
        publish_reached = asyncio.Event()

        class Runner:
            def __init__(self):
                self.info = None
                self.udid = None
                self.target_ip = None
                self.target_port = None
                self._running = False
                self.stop = AsyncMock(side_effect=self._stop)

            async def _stop(self):
                self._running = False

            async def start(self, udid, ip, port, timeout):
                self.udid = udid
                self.target_ip = ip
                self.target_port = port
                self._running = True
                self.info = {
                    "udid": udid,
                    "rsd_address": "fd00::1",
                    "rsd_port": 12345,
                }
                return self.info

            def is_running(self):
                return self._running

        untrack_calls = 0

        async def block_after_publish(target_key, runner):
            nonlocal untrack_calls
            untrack_calls += 1
            if untrack_calls == 1:
                publish_reached.set()
                await asyncio.Event().wait()
            if device_api._tunnel_start_runners.get(target_key) is runner:
                device_api._tunnel_start_runners.pop(target_key, None)

        async def watchdog(*_args):
            await asyncio.Event().wait()

        app_state = SimpleNamespace(
            simulation_engines={},
            _primary_udid=None,
        )
        req = device_api.WifiTunnelStartRequest(
            ip="192.0.2.41",
            port=54321,
            udid="phone-a",
        )
        with (
            patch.object(device_api, "TunnelRunner", Runner),
            patch.object(device_api, "_untrack_start_runner", side_effect=block_after_publish),
            patch.object(device_api, "_per_tunnel_watchdog", side_effect=watchdog),
            patch.dict(sys.modules, {"main": SimpleNamespace(app_state=app_state)}),
        ):
            task = asyncio.create_task(device_api.wifi_tunnel_start_and_connect(req))
            await asyncio.wait_for(publish_reached.wait(), timeout=0.5)
            self.assertIn("phone-a", device_api._tunnels)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(device_api._tunnels, {})
        self.assertEqual(device_api._tunnel_watchdogs, {})
        self.assertEqual(device_api._tunnel_start_runners, {})


if __name__ == "__main__":
    unittest.main()
