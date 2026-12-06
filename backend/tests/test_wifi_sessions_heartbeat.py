"""Channel-heartbeat contract for owned Wi-Fi sessions."""

from __future__ import annotations

import asyncio
import unittest

from core.wifi_sessions import WifiSessionManager


class _Clock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class WifiSessionHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self) -> None:
        manager = getattr(self, "manager", None)
        if manager is not None:
            await manager.shutdown()

    def _manager(self, clock: _Clock, health):
        self.manager = WifiSessionManager(
            persistence_path=None,
            clock=clock,
            monotonic=clock,
            health_callback=health,
            retry_backoff=(5,),
        )
        session = self.manager._ensure_session("PHONE", name="Phone")
        self.manager._touch(
            session,
            phase="ready",
            connected=True,
            transport="Network",
            heartbeat_state="checking",
        )
        return self.manager, session

    async def test_success_records_non_mutating_channel_evidence(self):
        clock = _Clock()

        async def health(*_args):
            clock.advance(0.018)
            return {"connected": True, "transport": "Network"}

        manager, session = self._manager(clock, health)
        await manager._refresh_health("phone", session)
        state = manager.session("PHONE")

        self.assertEqual(state["heartbeat_state"], "alive")
        self.assertEqual(state["heartbeat_missed"], 0)
        self.assertAlmostEqual(state["heartbeat_latency_ms"], 18.0)
        self.assertEqual(state["heartbeat_last_probe_unix"], 1000.0)
        self.assertEqual(state["heartbeat_last_success_unix"], 1000.018)
        self.assertIsNone(state["last_success_unix"], "heartbeat must not fabricate a GPS ACK")

    async def test_one_miss_is_suspect_and_second_miss_enters_recovery(self):
        clock = _Clock()

        async def health(*_args):
            return False

        manager, session = self._manager(clock, health)
        session.preferences_configured = True
        session.auto_reconnect = True
        await manager._refresh_health("phone", session)
        first = manager.session("PHONE")
        self.assertEqual(first["heartbeat_state"], "suspect")
        self.assertEqual(first["heartbeat_missed"], 1)
        self.assertTrue(first["connected"])

        clock.advance(1.5)
        await manager._refresh_health("phone", session)
        second = manager.session("PHONE")
        self.assertEqual(second["heartbeat_state"], "lost")
        self.assertEqual(second["heartbeat_missed"], 2)
        self.assertFalse(second["connected"])
        self.assertEqual(second["phase"], "waiting_device")
        self.assertIsNotNone(second["next_retry_at"])

    async def test_fresh_gps_ack_keeps_channel_connected_when_heartbeat_fails(self):
        clock = _Clock()

        async def health(*_args):
            return {
                "connected": True,
                "transport": "Network",
                "gps_ack_fresh": True,
                "gps_ready": True,
                "last_success_unix": 1000.4,
                "heartbeat_transport_alive": False,
                "heartbeat_error_cause": "worker_error",
            }

        manager, session = self._manager(clock, health)
        await manager._refresh_health("phone", session)
        state = manager.session("PHONE")

        self.assertEqual(state["phase"], "ready")
        self.assertTrue(state["connected"])
        self.assertTrue(state["gps_ready"])
        self.assertEqual(state["last_success_unix"], 1000.4)
        self.assertEqual(state["heartbeat_state"], "suspect")
        self.assertFalse(state["heartbeat_transport_alive"])
        self.assertEqual(state["heartbeat_error_cause"], "worker_error")
        self.assertEqual(state["heartbeat_missed"], 1)
        self.assertEqual(state["loss_count"], 0)
        self.assertEqual(state["code"], "health_probe_failed")
        self.assertEqual(manager._health_failures["phone"], 1)

    async def test_busy_heartbeat_merges_fresh_gps_without_marking_heartbeat_alive(self):
        clock = _Clock()

        async def health(*_args):
            return {
                "heartbeat_busy": True,
                "gps_ack_fresh": True,
                "gps_ready": True,
                "last_success_unix": 1000.5,
            }

        manager, session = self._manager(clock, health)
        manager._health_failures["phone"] = 1
        manager._touch(
            session,
            code="health_probe_failed",
            message="keep probe failure",
            heartbeat_state="suspect",
            heartbeat_missed=1,
            heartbeat_transport_alive=False,
            heartbeat_error_cause="worker_error",
        )
        await manager._refresh_health("phone", session)
        state = manager.session("PHONE")

        self.assertTrue(state["gps_ready"])
        self.assertEqual(state["last_success_unix"], 1000.5)
        self.assertEqual(state["heartbeat_state"], "suspect")
        self.assertEqual(state["heartbeat_missed"], 1)
        self.assertFalse(state["heartbeat_transport_alive"])
        self.assertEqual(state["heartbeat_error_cause"], "worker_error")
        self.assertEqual(state["code"], "health_probe_failed")
        self.assertEqual(manager._health_failures["phone"], 1)

    async def test_terminal_probe_wins_over_stale_gps_ack(self):
        clock = _Clock()

        async def health(*_args):
            return {
                "connected": False,
                "terminal": True,
                "gps_ack_fresh": True,
                "gps_ready": True,
                "last_success_unix": 1000.6,
                "heartbeat_transport_alive": False,
            }

        manager, session = self._manager(clock, health)
        await manager._refresh_health("phone", session)
        state = manager.session("PHONE")

        self.assertEqual(state["phase"], "waiting_device")
        self.assertFalse(state["connected"])
        self.assertIsNone(state["gps_ready"])
        self.assertIsNone(state["last_success_unix"])
        self.assertEqual(state["heartbeat_state"], "lost")

    async def test_successful_health_clears_transient_error_but_not_pairing_error(self):
        clock = _Clock()

        async def health(*_args):
            return {"connected": True, "transport": "Network"}

        manager, session = self._manager(clock, health)
        manager._health_failures["phone"] = 2
        manager._touch(
            session,
            code="transport_lost",
            message="old transport failure",
            waiting_reason="waiting_device",
        )
        await manager._refresh_health("phone", session)
        recovered = manager.session("PHONE")
        self.assertIsNone(recovered["code"])
        self.assertIsNone(recovered["message"])
        self.assertEqual(recovered["waiting_reason"], "gps_verification_pending")
        self.assertNotIn("phone", manager._health_failures)

        manager._touch(
            session,
            code="pairing_invalid",
            message="pair record requires action",
            waiting_reason="usb_pairing_required",
        )
        await manager._refresh_health("phone", session)
        protected = manager.session("PHONE")
        self.assertEqual(protected["code"], "pairing_invalid")
        self.assertEqual(protected["message"], "pair record requires action")
        self.assertEqual(protected["waiting_reason"], "usb_pairing_required")

    async def test_stale_probe_cannot_overwrite_a_new_network_epoch(self):
        clock = _Clock()
        release = asyncio.Event()

        async def health(*_args):
            await release.wait()
            return {"connected": True}

        manager, session = self._manager(clock, health)
        task = asyncio.create_task(manager._refresh_health("phone", session))
        await asyncio.sleep(0)
        await manager.set_network({"signature": "new-lan", "ipv4": "192.168.2.5", "cidr": 24})
        release.set()
        await task

        state = manager.session("PHONE")
        self.assertEqual(state["heartbeat_state"], "checking")
        self.assertIsNone(state["heartbeat_last_success_unix"])


if __name__ == "__main__":
    unittest.main()
