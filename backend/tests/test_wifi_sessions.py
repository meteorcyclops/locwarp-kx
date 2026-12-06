"""Focused behavioural checks for the owned Wi-Fi session controller."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.wifi_sessions import WifiSessionError, WifiSessionManager


class WifiSessionManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        manager = getattr(self, "manager", None)
        if manager is not None:
            await manager.shutdown()

    async def _drain(self, manager: WifiSessionManager, udid: str) -> None:
        for _ in range(200):
            if not manager.has_pending_operation(udid):
                return
            await asyncio.sleep(0.001)
        self.fail(f"operation for {udid} did not finish")

    async def test_duplicate_connects_share_one_owner(self):
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[dict] = []

        async def connector(udid, endpoint, session):
            del session
            calls.append(endpoint)
            started.set()
            await release.wait()
            return {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "port": endpoint["port"],
                "transport": "wifi",
            }

        self.manager = WifiSessionManager(
            connect_callback=connector,
            persistence_path=None,
            max_attempts=1,
        )
        first = await self.manager.connect({"udid": "A", "ip": "192.168.1.20", "port": 50123})
        await started.wait()
        duplicate = await self.manager.connect({"udid": "A", "ip": "192.168.1.99", "port": 50124})
        self.assertEqual(first["operation_id"], duplicate["operation_id"])
        self.assertEqual(len(calls), 1)
        release.set()
        await self._drain(self.manager, "A")
        self.assertEqual(self.manager.session("A")["phase"], "ready")

    async def test_cancel_pending_operation_cannot_publish_late_success(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def connector(udid, endpoint, session):
            del session
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Simulate a child process that finishes its handshake despite
                # the parent cancellation request.
                await release.wait()
            return {"udid": udid, "verified": True, "ip": endpoint["ip"]}

        self.manager = WifiSessionManager(
            connect_callback=connector,
            persistence_path=None,
            max_attempts=1,
            disconnect_timeout=0.05,
        )
        queued = await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        await started.wait()
        cancelled = await self.manager.cancel("A", queued["operation_id"])
        self.assertEqual(cancelled["phase"], "cancelled")
        release.set()
        await asyncio.sleep(0.02)
        self.assertEqual(self.manager.session("A")["phase"], "cancelled")
        self.assertFalse(self.manager.session("A")["connected"])

    async def test_network_change_invalidates_late_success(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def connector(udid, endpoint, session):
            del session
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return {"udid": udid, "verified": True, "ip": endpoint["ip"]}

        self.manager = WifiSessionManager(
            connect_callback=connector,
            persistence_path=None,
            max_attempts=1,
        )
        await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        await started.wait()
        network = await self.manager.set_network(
            {
                "signature": "en0:10.0.0.2/24",
                "interfaceName": "en0",
                "ipv4": "10.0.0.2",
                "cidr": 24,
            }
        )
        self.assertEqual(network["network_epoch"], 1)
        self.assertEqual(network["subnet"], "10.0.0.0/24")
        release.set()
        await asyncio.sleep(0.02)
        self.assertEqual(self.manager.session("A")["phase"], "cancelled")
        self.assertFalse(self.manager.session("A")["connected"])

    async def test_one_phone_failure_does_not_stop_sibling(self):
        async def connector(udid, endpoint, session):
            del endpoint, session
            if udid == "A":
                raise WifiSessionError("phone is absent", code="waiting_device")
            return {"udid": udid, "verified": True, "ip": "192.168.1.21"}

        self.manager = WifiSessionManager(
            connect_callback=connector,
            persistence_path=None,
            max_attempts=1,
        )
        await self.manager.set_preferences("A", auto_reconnect=False)
        await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        await self.manager.connect({"udid": "B", "ip": "192.168.1.21"})
        await asyncio.gather(self._drain(self.manager, "A"), self._drain(self.manager, "B"))
        self.assertEqual(self.manager.session("A")["phase"], "failed")
        self.assertEqual(self.manager.session("B")["phase"], "ready")

    async def test_saved_endpoint_is_only_a_hint_and_persists_verified_pair(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "wifi.json"
            path.write_text(
                json.dumps(
                    {
                        "sessions": {
                            "a": {
                                "udid": "A",
                                "enabled": True,
                                "auto_reconnect": False,
                                "verified_ip": "192.168.1.20",
                                "port": 50123,
                                "endpoint_hints": [
                                    {"ip": "192.168.1.20", "port": 50123}
                                ],
                            }
                        }
                    }
                )
            )
            attempted: list[str] = []

            async def connector(udid, endpoint, session):
                del session
                attempted.append(endpoint["ip"])
                if endpoint["ip"] == "192.168.1.20":
                    raise WifiSessionError("old DHCP address", code="network_unreachable")
                return {"udid": udid, "verified": True, "ip": endpoint["ip"], "port": 50124}

            async def discover(session, network):
                del session, network
                return [{"ip": "192.168.1.21", "port": 50124}]

            self.manager = WifiSessionManager(
                connect_callback=connector,
                discover_callback=discover,
                persistence_path=path,
                max_attempts=2,
            )
            await self.manager.connect({"udid": "A"})
            await self._drain(self.manager, "A")
            state = self.manager.session("A")
            self.assertEqual(attempted, ["192.168.1.20", "192.168.1.21"])
            self.assertEqual(state["attempted_ip"], "192.168.1.21")
            self.assertEqual(state["verified_ip"], "192.168.1.21")
            persisted = json.loads(path.read_text())
            record = persisted["sessions"]["a"]
            self.assertEqual(record["verified_ip"], "192.168.1.21")
            self.assertNotIn("attempted_ip", record)

    async def test_disabled_preference_stays_off_and_never_reconnects(self):
        calls = 0

        async def connector(udid, endpoint, session):
            nonlocal calls
            del udid, endpoint, session
            calls += 1
            return {"verified": True}

        self.manager = WifiSessionManager(
            connect_callback=connector,
            persistence_path=None,
        )
        disabled = await self.manager.set_preferences(
            "A", enabled=False, auto_reconnect=True
        )
        self.assertEqual(disabled["phase"], "disabled")
        result = await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        self.assertEqual(result["phase"], "disabled")
        lost = await self.manager.notify_transport_lost("A")
        self.assertEqual(lost["phase"], "disabled")
        self.assertEqual(calls, 0)
        self.assertFalse(self.manager.allows_legacy_recovery("A"))

    async def test_verified_channel_is_ready_but_not_gps_without_location_ack(self):
        now = 1000.0
        self.manager = WifiSessionManager(
            connect_callback=lambda udid, endpoint, session: {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "transport": "wifi",
            },
            persistence_path=None,
            clock=lambda: now,
        )
        await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        await self._drain(self.manager, "A")
        state = self.manager.session("A")
        self.assertEqual(state["phase"], "ready")
        self.assertFalse(state["gps_ready"])
        self.assertIsNone(state["last_success_unix"])
        self.assertEqual(state["transport"], "Network")
        self.assertEqual(state["connected_since_unix"], now)

    async def test_health_requires_consecutive_failures_and_is_per_phone(self):
        health_calls: dict[str, int] = {"A": 0, "B": 0}

        async def connector(udid, endpoint, session):
            del session
            return {"udid": udid, "verified": True, "ip": endpoint["ip"]}

        async def health(udid, session, result):
            del session, result
            health_calls[udid] += 1
            if health_calls[udid] == 1:
                return {"connected": True, "transport": "Network"}
            if udid == "A":
                return False
            return {"connected": True, "transport": "Network"}

        self.manager = WifiSessionManager(
            connect_callback=connector,
            health_callback=health,
            persistence_path=None,
            max_attempts=1,
        )
        await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        await self.manager.connect({"udid": "B", "ip": "192.168.1.21"})
        await asyncio.gather(self._drain(self.manager, "A"), self._drain(self.manager, "B"))
        await asyncio.gather(
            self.manager._health_tick("a", self.manager._sessions["a"]),
            self.manager._health_tick("b", self.manager._sessions["b"]),
        )
        self.assertEqual(self.manager.session("A")["phase"], "ready")
        self.assertEqual(self.manager.session("B")["phase"], "ready")
        await self.manager._health_tick("a", self.manager._sessions["a"])
        self.assertEqual(self.manager.session("A")["phase"], "waiting_device")
        self.assertEqual(self.manager.session("B")["phase"], "ready")
        self.assertEqual(health_calls, {"A": 3, "B": 2})

    async def test_usb_preference_never_starts_wifi_and_inventory_marks_usb_ready(self):
        calls = 0

        async def connector(udid, endpoint, session):
            nonlocal calls
            del udid, endpoint, session
            calls += 1
            return {"verified": True}

        self.manager = WifiSessionManager(
            connect_callback=connector,
            persistence_path=None,
        )
        await self.manager.set_preferences("A", preferred_transport="usb")
        waiting = await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        self.assertEqual(waiting["phase"], "waiting_device")
        self.assertEqual(waiting["code"], "usb_preferred")
        self.manager.observe_devices(
            [{"udid": "A", "name": "A", "connection_type": "USB", "is_connected": True}]
        )
        ready = self.manager.session("A")
        self.assertEqual(ready["phase"], "ready")
        self.assertEqual(ready["transport"], "USB")
        self.assertEqual(calls, 0)

    async def test_switching_to_usb_cancels_inflight_wifi_and_fences_late_success(self):
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def connector(udid, endpoint, session):
            nonlocal calls
            del session
            calls += 1
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # A real worker can finish a handshake after its parent was
                # cancelled.  The USB preference must invalidate this late
                # result instead of allowing it to publish Network.
                await release.wait()
            return {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "transport": "Network",
            }

        self.manager = WifiSessionManager(
            connect_callback=connector,
            persistence_path=None,
            max_attempts=1,
            disconnect_timeout=0.01,
        )
        await self.manager.set_preferences("A", preferred_transport="wifi")
        await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        await started.wait()

        switched = await self.manager.set_preferences(
            "A", preferred_transport="usb"
        )
        self.assertEqual(switched["preferred_transport"], "usb")
        self.assertEqual(switched["phase"], "waiting_device")
        self.assertEqual(switched["code"], "usb_preferred")
        self.assertFalse(self.manager.has_pending_operation("A"))

        release.set()
        await asyncio.sleep(0.03)
        state = self.manager.session("A")
        self.assertEqual(calls, 1)
        self.assertFalse(state["connected"])
        self.assertIsNone(state["transport"])
        self.assertEqual(state["preferred_transport"], "usb")

    async def test_switching_to_usb_disconnects_an_existing_network_channel(self):
        disconnect_reasons: list[str] = []

        async def connector(udid, endpoint, session):
            del session
            return {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "transport": "Network",
            }

        async def disconnect(udid, session, reason):
            del udid, session
            disconnect_reasons.append(reason)

        self.manager = WifiSessionManager(
            connect_callback=connector,
            disconnect_callback=disconnect,
            persistence_path=None,
            max_attempts=1,
        )
        await self.manager.set_preferences("A", preferred_transport="wifi")
        await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        await self._drain(self.manager, "A")
        connected = self.manager.session("A")
        self.assertTrue(connected["connected"])
        self.assertEqual(connected["transport"], "Network")

        switched = await self.manager.set_preferences(
            "A", preferred_transport="usb"
        )
        self.assertEqual(disconnect_reasons, ["usb_preferred"])
        self.assertEqual(switched["preferred_transport"], "usb")
        self.assertEqual(switched["phase"], "waiting_device")
        self.assertFalse(switched["connected"])
        self.assertIsNone(switched["transport"])

    async def test_connected_network_inventory_is_adopted_for_health_only(self):
        health_calls: list[str] = []

        async def health(udid, session, result):
            del session, result
            health_calls.append(udid)
            return {
                "connected": True,
                "transport": "Network",
                "gps_ready": True,
                "last_location_success_unix": 100.0,
            }

        self.manager = WifiSessionManager(
            connect_callback=lambda *_: {"verified": True},
            health_callback=health,
            persistence_path=None,
            clock=lambda: 100.0,
        )
        # A connected DeviceManager registry row is an already-handshaken
        # channel and may be health-checked. A Bonjour/usbmux presence row is
        # only a candidate and must remain idle.
        self.manager.observe_devices(
            [
                {"udid": "A", "connection_type": "Network", "is_connected": True},
                {"udid": "B", "connection_type": "Network", "is_connected": False},
            ]
        )
        adopted = self.manager.session("A")
        candidate = self.manager.session("B")
        self.assertEqual(adopted["phase"], "ready")
        self.assertTrue(adopted["connected"])
        self.assertEqual(adopted["transport"], "Network")
        self.assertFalse(adopted["gps_ready"])
        self.assertEqual(candidate["phase"], "idle")
        self.assertFalse(candidate["connected"])

        await self.manager._health_tick("a", self.manager._sessions["a"])
        self.assertEqual(health_calls, ["A"])
        self.assertTrue(self.manager.session("A")["gps_ready"])

    async def test_manual_connect_overrides_auto_usb_preservation(self):
        calls = 0

        async def connector(udid, endpoint, session):
            nonlocal calls
            calls += 1
            return {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "transport": "Network",
            }

        self.manager = WifiSessionManager(
            connect_callback=connector,
            persistence_path=None,
        )
        await self.manager.set_preferences("A", preferred_transport="auto")
        self.manager.observe_devices(
            [{"udid": "A", "connection_type": "USB", "is_connected": True}]
        )
        preserved = await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        self.assertEqual(preserved["transport"], "USB")
        self.assertEqual(calls, 0)
        switched = await self.manager.connect(
            {"udid": "A", "ip": "192.168.1.20", "manual": True}
        )
        self.assertEqual(switched["phase"], "checking")
        await self._drain(self.manager, "A")
        self.assertEqual(self.manager.session("A")["transport"], "Network")
        self.assertEqual(calls, 1)

    async def test_late_cancel_cleanup_token_cannot_remove_replacement_channel(self):
        cleanup_release = asyncio.Event()
        channels: list[str] = []
        active_channel: list[str] = []

        async def connector(udid, endpoint, session):
            del endpoint, session
            channel = f"channel-{len(channels) + 1}"
            channels.append(channel)
            active_channel[:] = [channel]
            return {"udid": udid, "verified": True, "channel": channel}

        async def disconnect(udid, session, cleanup_token):
            del session
            await cleanup_release.wait()
            # An embedding callback must check the owner token immediately
            # before removing its UDID-wide channel.
            if self.manager.cleanup_is_current(udid, cleanup_token):
                active_channel.clear()

        self.manager = WifiSessionManager(
            connect_callback=connector,
            disconnect_callback=disconnect,
            persistence_path=None,
            disconnect_timeout=0.01,
        )
        await self.manager.connect({"udid": "A", "ip": "192.168.1.20"})
        await self._drain(self.manager, "A")
        await self.manager.cancel("A")
        # cancel() has timed out the old cleanup but retained its strong task;
        # connect() waits the bounded barrier and revokes its token.
        await self.manager.connect({"udid": "A", "ip": "192.168.1.21", "manual": True})
        await self._drain(self.manager, "A")
        cleanup_release.set()
        await asyncio.sleep(0.02)
        self.assertEqual(active_channel, ["channel-2"])
        self.assertEqual(self.manager.session("A")["phase"], "ready")

    async def test_preferences_migration_compare_and_set_keeps_existing_intent(self):
        self.manager = WifiSessionManager(persistence_path=None)

        configured = await self.manager.set_preferences(
            "A", enabled=False, auto_reconnect=False
        )
        self.assertTrue(configured["preferences_configured"])
        ignored = await self.manager.set_preferences(
            "A",
            enabled=True,
            auto_reconnect=True,
            only_if_unconfigured=True,
        )
        self.assertFalse(ignored["enabled"])
        self.assertFalse(ignored["auto_reconnect"])
        self.assertEqual(ignored["phase"], "disabled")

    async def test_enabled_preference_fails_closed_when_group_is_active(self):
        calls: list[tuple[str, bool, bool]] = []

        def set_member_enabled(udid, enabled, *, resting):
            calls.append((udid, enabled, resting))
            return {"ok": False, "reason": "group_active"}

        coordinator = SimpleNamespace(set_member_enabled=set_member_enabled)
        self.manager = WifiSessionManager(
            persistence_path=None,
            membership_coordinator=coordinator,
        )
        await self.manager.set_preferences("A", auto_reconnect=False)
        with self.assertRaises(WifiSessionError) as context:
            await self.manager.set_preferences("A", enabled=False)
        self.assertEqual(context.exception.code, "group_active")
        self.assertEqual(calls, [("A", False, True)])
        self.assertTrue(self.manager.session("A")["enabled"])

    async def test_network_notifications_are_ordered_without_duplicate_epoch(self):
        self.manager = WifiSessionManager(persistence_path=None)
        first = await self.manager.set_network(
            {
                "signature": "en0:192.168.1.2/24",
                "interfaceName": "en0",
                "ipv4": "192.168.1.2",
                "cidr": 24,
                "changedAt": 200,
            }
        )
        same = await self.manager.set_network(
            {
                "signature": "en0:192.168.1.2/24",
                "interfaceName": "en0",
                "ipv4": "192.168.1.2",
                "cidr": 24,
                "changedAt": 300,
            }
        )
        self.assertEqual(first["network_epoch"], same["network_epoch"])
        self.assertNotIn("ignored", same)
        stale = await self.manager.set_network(
            {
                "signature": "en0:192.168.1.2/24",
                "interfaceName": "en0",
                "ipv4": "192.168.1.3",
                "cidr": 24,
                "changedAt": 250,
            }
        )
        self.assertTrue(stale["ignored"])
        self.assertEqual(stale["network_epoch"], first["network_epoch"])
        newer = await self.manager.set_network(
            {
                "signature": "en0:10.0.0.2/24",
                "interfaceName": "en0",
                "ipv4": "10.0.0.2",
                "cidr": 24,
                "changedAt": 400,
            }
        )
        self.assertEqual(newer["network_epoch"], first["network_epoch"] + 1)
        self.assertEqual(newer["subnet"], "10.0.0.0/24")

    async def test_network_client_epoch_allows_renderer_clock_restart(self):
        self.manager = WifiSessionManager(persistence_path=None)
        await self.manager.set_network(
            {
                "signature": "en0:192.168.1.2/24",
                "ipv4": "192.168.1.2",
                "cidr": 24,
                "changedAt": 900,
                "source": "electron-main",
                "client_epoch": 4,
            }
        )
        restarted = await self.manager.set_network(
            {
                "signature": "en0:10.0.0.2/24",
                "ipv4": "10.0.0.2",
                "cidr": 24,
                "changedAt": 10,
                "source": "electron-main",
                "client_epoch": 5,
            }
        )
        self.assertFalse(restarted.get("ignored", False))
        self.assertEqual(restarted["network_epoch"], 2)

    async def test_preference_save_failure_keeps_disabled_state(self):
        self.manager = WifiSessionManager(persistence_path="/tmp/wifi-session-test.json")
        with patch.object(self.manager, "_persist", return_value=False):
            with self.assertRaises(WifiSessionError) as context:
                await self.manager.set_preferences("A", enabled=False)
        self.assertEqual(context.exception.code, "preferences_save_failed")
        state = self.manager.session("A")
        self.assertFalse(state["enabled"])
        self.assertEqual(state["phase"], "disabled")
        self.assertFalse(self.manager.allows_legacy_recovery("A"))

    async def test_session_revision_and_server_instance_are_monotonic(self):
        self.manager = WifiSessionManager(
            persistence_path=None,
            server_instance_id="server-test",
        )
        first = await self.manager.set_preferences("A", auto_reconnect=False)
        second = await self.manager.set_preferences("A", auto_reconnect=True)
        self.assertEqual(first["server_instance_id"], "server-test")
        self.assertEqual(second["server_instance_id"], "server-test")
        self.assertGreater(second["revision"], first["revision"])

    async def test_late_health_probe_cannot_overwrite_replacement_connect(self):
        health_started = asyncio.Event()
        release_health = asyncio.Event()
        health_calls = 0

        async def connector(udid, endpoint, session):
            del session
            return {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "port": endpoint["port"],
                "transport": "Network",
            }

        async def health(udid, session, result):
            nonlocal health_calls
            del udid, session
            health_calls += 1
            if result is None:
                health_started.set()
                await release_health.wait()
                return {"connected": False, "terminal": True}
            return {"connected": True, "transport": "Network"}

        self.manager = WifiSessionManager(
            connect_callback=connector,
            health_callback=health,
            persistence_path=None,
            max_attempts=1,
        )
        await self.manager.connect({"udid": "A", "ip": "192.168.1.20", "port": 50123})
        await self._drain(self.manager, "A")
        stale_probe = asyncio.create_task(
            self.manager._refresh_health("a", self.manager._sessions["a"])
        )
        await health_started.wait()
        await self.manager.connect(
            {
                "udid": "A",
                "ip": "192.168.2.20",
                "port": 50123,
                "manual": True,
            }
        )
        await self._drain(self.manager, "A")
        release_health.set()
        await stale_probe
        current = self.manager.session("A")
        self.assertEqual(current["phase"], "ready")
        self.assertEqual(current["verified_ip"], "192.168.2.20")
        self.assertTrue(current["connected"])

    async def test_explicit_cancel_is_not_rearmed_by_network_change(self):
        calls = 0
        started = asyncio.Event()

        async def connector(udid, endpoint, session):
            nonlocal calls
            del udid, endpoint, session
            calls += 1
            started.set()
            await asyncio.Event().wait()

        self.manager = WifiSessionManager(
            connect_callback=connector,
            persistence_path=None,
            max_attempts=1,
            disconnect_timeout=0.05,
        )
        await self.manager.set_preferences("A", enabled=True, auto_reconnect=True)
        queued = await self.manager.connect(
            {"udid": "A", "ip": "192.168.1.20", "port": 50123}
        )
        await started.wait()
        cancelled = await self.manager.cancel("A", queued["operation_id"])
        self.assertEqual(cancelled["phase"], "cancelled")
        await self.manager.set_network(
            {
                "signature": "en0:10.0.0.2/24",
                "ipv4": "10.0.0.2",
                "cidr": 24,
                "changedAt": 100,
            }
        )
        await self.manager._health_tick("a", self.manager._sessions["a"])
        await asyncio.sleep(0.01)
        self.assertEqual(calls, 1)
        self.assertEqual(self.manager.session("A")["phase"], "cancelled")

    async def test_manual_new_phone_is_configured_for_health_retry(self):
        calls = 0

        async def connector(udid, endpoint, session):
            nonlocal calls
            calls += 1
            return {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "port": endpoint["port"],
                "transport": "Network",
            }

        async def health(udid, session, result):
            del udid, session
            # The connect handshake must be verified before the subsequent
            # health probe is allowed to simulate a transport loss.
            return {"connected": True, "transport": "Network"} if result is not None else False

        self.manager = WifiSessionManager(
            connect_callback=connector,
            health_callback=health,
            persistence_path=None,
            max_attempts=1,
            retry_backoff=(0,),
        )
        self.manager.health_failure_threshold = 1
        await self.manager.connect(
            {
                "udid": "A",
                "ip": "192.168.1.20",
                "port": 50123,
                "manual": True,
            }
        )
        await self._drain(self.manager, "A")
        self.assertTrue(self.manager.session("A")["preferences_configured"])
        await self.manager._health_tick("a", self.manager._sessions["a"])
        self.assertEqual(self.manager.session("A")["phase"], "waiting_device")
        self.manager._touch(self.manager._sessions["a"], next_retry_at=0.0)
        await self.manager._health_tick("a", self.manager._sessions["a"])
        await self._drain(self.manager, "A")
        self.assertEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()
