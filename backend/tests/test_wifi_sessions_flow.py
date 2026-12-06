"""Hardware-free end-to-end intent flow through the real session scheduler.

Only physical transport callbacks are fakes; startup, persistence, discovery,
network epochs, health polling, rest/rejoin and cancellation are real code.
"""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.wifi_sessions import WifiSessionManager


class WifiSessionFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_phone_migration_network_change_rest_and_rejoin(self):
        network = {"prefix": "192.168.1"}
        channels = {}
        attempts = []
        numbers = {"SAB": 20, "TARGET_DEVICE": 21}

        async def discover(udid, session):
            return [{"udid": udid, "ip": f"{network['prefix']}.{numbers[udid]}", "port": 50123}]

        async def connect(udid, endpoint, session):
            attempts.append((udid, endpoint["ip"]))
            if not endpoint["ip"].startswith(network["prefix"] + "."):
                raise RuntimeError("old subnet is unreachable")
            channels[udid] = endpoint["ip"]
            return {"udid": udid, "verified": True, "ip": endpoint["ip"], "port": 50123, "transport": "Network"}

        async def health(udid, session, result):
            connected = channels.get(udid, "").startswith(network["prefix"] + ".")
            return {"ready": connected, "connected": connected, "terminal": not connected, "transport": "Network", "gps_ready": False}

        async def disconnect(udid, **kwargs):
            channels.pop(udid, None)

        async def eventually(predicate):
            async with asyncio.timeout(2):
                while not predicate():
                    await asyncio.sleep(0.01)

        with tempfile.TemporaryDirectory() as directory:
            manager = WifiSessionManager(
                connect_callback=connect, discover_callback=discover,
                health_callback=health, disconnect_callback=disconnect,
                persistence_path=Path(directory) / "sessions.json",
                membership_coordinator=SimpleNamespace(set_member_enabled=lambda *args, **kwargs: {"ok": True}),
                retry_backoff=(0.05,), disconnect_timeout=0.05,
            )
            manager.health_interval = 0.01
            await manager.startup()
            try:
                # The renderer migrates pins *after* backend startup.
                manager.observe_devices([
                    {"udid": udid, "name": udid, "connection_type": "Network", "is_connected": False}
                    for udid in numbers
                ])
                await manager.set_network({"signature": "A", "ipv4": "192.168.1.10", "cidr": 24, "changedAt": 100})
                for udid, number in numbers.items():
                    await manager.set_preferences(udid, enabled=True, auto_reconnect=True, preferred_transport="wifi", ip=f"192.168.1.{number}", port=50123, only_if_unconfigured=True)
                await eventually(lambda: all(manager.session(udid)["phase"] == "ready" for udid in numbers))
                first_generations = {udid: manager.session(udid)["generation"] for udid in numbers}
                self.assertEqual(len(set(channels.values())), 2)
                self.assertTrue(all(manager.session(udid)["gps_ready"] is False for udid in numbers))

                # A real network change must replace old endpoints without
                # requiring another click or overwriting a sibling identity.
                network["prefix"] = "192.168.2"
                await manager.set_network({"signature": "B", "ipv4": "192.168.2.10", "cidr": 24, "changedAt": 200})
                await eventually(lambda: all(
                    manager.session(udid)["phase"] == "ready"
                    and (manager.session(udid)["verified_ip"] or "").startswith("192.168.2.")
                    for udid in numbers
                ))
                self.assertTrue(all(manager.session(udid)["generation"] > first_generations[udid] for udid in numbers))

                await manager.set_preferences("SAB", enabled=False)
                sab_attempts = sum(udid == "SAB" for udid, _ in attempts)
                network["prefix"] = "192.168.3"
                await manager.set_network({"signature": "C", "ipv4": "192.168.3.10", "cidr": 24, "changedAt": 300})
                await eventually(lambda: manager.session("TARGET_DEVICE")["phase"] == "ready" and (manager.session("TARGET_DEVICE")["verified_ip"] or "").startswith("192.168.3."))
                self.assertFalse(manager.session("SAB")["enabled"])
                self.assertEqual(sum(udid == "SAB" for udid, _ in attempts), sab_attempts)
                await manager.set_preferences("SAB", enabled=True)
                await eventually(lambda: manager.session("SAB")["phase"] == "ready" and (manager.session("SAB")["verified_ip"] or "").startswith("192.168.3."))
                self.assertEqual(len(set(channels.values())), 2)
            finally:
                await manager.shutdown()
            self.assertFalse(manager._tasks)
            self.assertIsNone(manager._health_task)
            channels.clear()
            restart = WifiSessionManager(
                connect_callback=connect, discover_callback=discover,
                health_callback=health, disconnect_callback=disconnect,
                persistence_path=Path(directory) / "sessions.json",
                membership_coordinator=SimpleNamespace(set_member_enabled=lambda *args, **kwargs: {"ok": True}),
                retry_backoff=(0.05,), disconnect_timeout=0.05,
            )
            restart.health_interval = 0.01
            try:
                # Like Electron, the initial context can arrive just after
                # startup has queued reconnects. It must re-arm, not strand,
                # both restored preferences.
                await restart.startup()
                await restart.set_network({"signature": "C", "ipv4": "192.168.3.10", "cidr": 24, "changedAt": 300})
                await eventually(lambda: all(restart.session(udid)["phase"] == "ready" for udid in numbers))
                self.assertEqual(len(set(channels.values())), 2)
                self.assertNotEqual(restart.server_instance_id, manager.server_instance_id)
                self.assertTrue(all(restart.session(udid)["gps_ready"] is False for udid in numbers))
            finally:
                await restart.shutdown()
