"""Deterministic bounded-recovery checks for the owned Wi-Fi manager."""

from __future__ import annotations

import asyncio
import unittest

from core.wifi_sessions import WifiSessionError, WifiSessionManager


class _Clock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


class WifiSessionRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self) -> None:
        manager = getattr(self, "manager", None)
        if manager is not None:
            await manager.shutdown()

    async def _drain(self, manager: WifiSessionManager, udid: str) -> None:
        for _ in range(200):
            if not manager.has_pending_operation(udid):
                return
            await asyncio.sleep(0)
        self.fail(f"operation for {udid} did not finish")

    def _new_manager(self, clock: _Clock, **callbacks):
        self.manager = WifiSessionManager(
            persistence_path=None,
            max_attempts=1,
            retry_backoff=(0,),
            clock=clock,
            monotonic=clock,
            **callbacks,
        )
        return self.manager

    async def _configure(self, manager: WifiSessionManager) -> None:
        await manager.set_preferences(
            "A",
            enabled=True,
            auto_reconnect=True,
            preferred_transport="wifi",
        )

    async def _exhaust(self, manager: WifiSessionManager) -> None:
        session = manager._sessions["a"]
        await manager.connect(
            {
                "udid": "A",
                "ip": "192.168.1.20",
                "port": 50123,
                "_auto_recovery": True,
            }
        )
        await self._drain(manager, "A")
        for _ in range(2):
            # The test deliberately moves the retry deadline to now.  This
            # exercises the real health-tick owner without sleeping 5/15/30s.
            session.next_retry_at = 0.0
            await manager._health_tick("a", session)
            await self._drain(manager, "A")

    async def test_exhausted_session_is_not_restarted_by_repeated_health_ticks(self):
        clock = _Clock()
        calls: list[str] = []

        async def discover(session, network):
            del session, network
            return [{"ip": "192.168.1.20", "port": 50123}]

        async def connect(udid, endpoint, session):
            del endpoint, session
            calls.append(udid)
            raise WifiSessionError("phone is absent", code="waiting_device")

        manager = self._new_manager(
            clock,
            discover_callback=discover,
            connect_callback=connect,
        )
        await self._configure(manager)
        await self._exhaust(manager)

        state = manager.session("A")
        self.assertEqual(len(calls), 3)
        self.assertEqual(state["phase"], "waiting_device")
        self.assertEqual(state["code"], "reconnect_exhausted")
        self.assertEqual(state["recovery_attempts"], 3)
        self.assertEqual(state["recovery_max_attempts"], 3)
        self.assertEqual(state["reconnect_failure_count"], 3)
        self.assertIsNone(state["next_retry_at"])
        self.assertIsNone(state["next_probe_at"])
        for _ in range(20):
            await manager._health_tick("a", manager._sessions["a"])
        self.assertEqual(len(calls), 3)
        self.assertLessEqual(len(state["recent_events"]), 16)

    async def test_exhausted_session_is_not_revived_by_old_network_inventory(self):
        clock = _Clock()
        manager = self._new_manager(clock)
        session = manager._ensure_session("A", name="Phone")
        manager._trip_recovery_budget(session)

        observed = manager.observe_devices(
            [{"udid": "A", "connection_type": "Network", "is_connected": True}]
        )
        state = observed[0]

        self.assertEqual(state["phase"], "waiting_device")
        self.assertEqual(state["code"], "reconnect_exhausted")
        self.assertFalse(state["connected"])
        self.assertEqual(state["recovery_attempts"], 0)
        self.assertTrue(session._recovery_open_latched)

    async def test_manual_connect_is_a_fresh_intent_after_inventory_fence(self):
        clock = _Clock()
        calls = 0

        async def connect(udid, endpoint, session):
            nonlocal calls
            del endpoint, session
            calls += 1
            return {
                "udid": udid,
                "verified": True,
                "ip": "192.168.1.20",
                "port": 50123,
                "transport": "Network",
            }

        manager = self._new_manager(clock, connect_callback=connect)
        session = manager._ensure_session("A", name="Phone")
        manager._trip_recovery_budget(session)
        manager.observe_devices(
            [{"udid": "A", "connection_type": "Network", "is_connected": True}]
        )

        returned = await manager.connect(
            {
                "udid": "A",
                "manual": True,
                "ip": "192.168.1.20",
                "port": 50123,
            }
        )
        await self._drain(manager, "A")
        state = manager.session("A")

        self.assertEqual(returned["phase"], "checking")
        self.assertEqual(calls, 1)
        self.assertEqual(state["phase"], "ready")
        self.assertIsNone(state["code"])
        self.assertTrue(state["connected"])
        self.assertFalse(session._recovery_open_latched)
        self.assertEqual(state["recovery_attempts"], 0)

    async def test_short_successful_flaps_do_not_reset_the_recovery_window(self):
        clock = _Clock()
        calls = 0

        async def connect(udid, endpoint, session):
            nonlocal calls
            del session
            calls += 1
            return {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "port": endpoint["port"],
                "transport": "Network",
            }

        manager = self._new_manager(clock, connect_callback=connect)
        await self._configure(manager)
        await manager.connect(
            {
                "udid": "A",
                "ip": "192.168.1.20",
                "port": 50123,
                "_auto_recovery": True,
            }
        )
        await self._drain(manager, "A")
        for _ in range(2):
            recovered = await manager.notify_transport_lost("A")
            self.assertEqual(recovered["phase"], "checking")
            await self._drain(manager, "A")
            self.assertEqual(manager.session("A")["phase"], "ready")

        # The third short-lived success consumed the last slot.  A fourth
        # loss must park the device rather than reset the budget on success.
        exhausted = await manager.notify_transport_lost("A")
        self.assertEqual(exhausted["phase"], "waiting_device")
        self.assertEqual(exhausted["code"], "reconnect_exhausted")
        self.assertEqual(calls, 3)
        self.assertEqual(exhausted["loss_count"], 3)
        self.assertEqual(exhausted["reconnect_success_count"], 3)
        self.assertEqual(exhausted["reconnect_failure_count"], 0)
        self.assertEqual(exhausted["recovery_started_at"], 1000.0)
        self.assertEqual(exhausted["recovery_deadline"], 1090.0)

    async def test_exhausted_circuit_stays_latched_after_window_without_new_intent(self):
        clock = _Clock()
        calls: list[str] = []

        async def discover(session, network):
            del session, network
            return [{"ip": "192.168.1.20", "port": 50123}]

        async def connect(udid, endpoint, session):
            del endpoint, session
            calls.append(udid)
            raise WifiSessionError("phone is absent", code="waiting_device")

        manager = self._new_manager(
            clock,
            discover_callback=discover,
            connect_callback=connect,
        )
        await self._configure(manager)
        await self._exhaust(manager)
        clock.advance(3600)

        # Expiry alone is not a safe identity/fresh-device signal.  Neither
        # polling nor a repeated legacy loss notification may reopen it.
        await manager._health_tick("a", manager._sessions["a"])
        notified = await manager.notify_transport_lost("A")
        direct = await manager.connect({"udid": "A", "_auto_recovery": True})
        self.assertEqual(notified["code"], "reconnect_exhausted")
        self.assertEqual(direct["code"], "reconnect_exhausted")
        self.assertEqual(len(calls), 3)
        self.assertFalse(manager.allows_legacy_recovery("A"))
        self.assertEqual(manager.session("A")["recovery_attempts"], 3)

    async def test_stable_health_after_window_allows_a_new_outage_round(self):
        clock = _Clock()
        calls = 0

        async def connect(udid, endpoint, session):
            nonlocal calls
            del session
            calls += 1
            return {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "port": endpoint["port"],
                "transport": "Network",
            }

        async def health(udid, session, result):
            del udid, session, result
            return {"connected": True, "transport": "Network"}

        manager = self._new_manager(
            clock,
            connect_callback=connect,
            health_callback=health,
        )
        await self._configure(manager)
        await manager.connect(
            {
                "udid": "A",
                "ip": "192.168.1.20",
                "port": 50123,
                "_auto_recovery": True,
            }
        )
        await self._drain(manager, "A")
        self.assertEqual(manager.session("A")["recovery_attempts"], 1)

        # A verified health response after one full window proves this is no
        # longer the same short-flap outage.  The next loss may start a new
        # round, unlike an exhausted waiting session with no health proof.
        clock.advance(91)
        await manager._health_tick("a", manager._sessions["a"])
        self.assertIsNone(manager.session("A")["recovery_started_at"])
        recovered = await manager.notify_transport_lost("A")
        await self._drain(manager, "A")
        self.assertEqual(recovered["phase"], "checking")
        self.assertEqual(calls, 2)
        state = manager.session("A")
        self.assertEqual(state["phase"], "ready")
        self.assertEqual(state["recovery_attempts"], 1)

    async def test_hanging_auto_operation_is_bounded_by_recovery_deadline(self):
        clock = _Clock()
        started = asyncio.Event()
        released = asyncio.Event()

        async def connect(udid, endpoint, session):
            del udid, endpoint, session
            started.set()
            try:
                await released.wait()
            except asyncio.CancelledError:
                # The deadline must cancel a wedged callback; do not swallow
                # cancellation here or the test would hide an unbounded op.
                raise

        manager = self._new_manager(
            clock,
            connect_callback=connect,
        )
        manager.recovery_window_seconds = 0.05
        await self._configure(manager)
        await manager.connect(
            {
                "udid": "A",
                "ip": "192.168.1.20",
                "port": 50123,
                "_auto_recovery": True,
            }
        )
        await started.wait()
        await asyncio.sleep(0.1)
        await self._drain(manager, "A")
        state = manager.session("A")
        self.assertEqual(state["phase"], "waiting_device")
        self.assertEqual(state["code"], "reconnect_exhausted")
        self.assertEqual(state["reconnect_failure_count"], 1)

    async def test_cancellation_resistant_callback_cannot_publish_after_deadline(self):
        clock = _Clock()
        started = asyncio.Event()
        cancellation_seen = asyncio.Event()
        release = asyncio.Event()

        async def connect(udid, endpoint, session):
            del endpoint, session
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                # Simulate a worker wrapper that must finish a cleanup section
                # before it can return.  The manager must not wait for this
                # event in its recovery owner path.
                cancellation_seen.set()
                await release.wait()
                return {
                    "udid": udid,
                    "verified": True,
                    "ip": "192.168.1.20",
                    "port": 50123,
                    "transport": "Network",
                }

        manager = self._new_manager(clock, connect_callback=connect)
        # Ten milliseconds can expire between the manager's setup awaits,
        # before the callback under test starts, especially during packaging.
        # Keep the deadline real and short, but actually exercise cancellation
        # of a running callback rather than hanging on a never-set Event.
        manager.recovery_window_seconds = 0.5
        await self._configure(manager)
        await manager.connect(
            {
                "udid": "A",
                "ip": "192.168.1.20",
                "port": 50123,
                "_auto_recovery": True,
            }
        )
        await asyncio.wait_for(started.wait(), timeout=2)

        # The child ignores cancellation until ``release``.  A shielded,
        # bounded owner must still settle promptly and park the session.
        for _ in range(200):
            if not manager.has_pending_operation("A"):
                break
            await asyncio.sleep(0.01)
        self.assertFalse(manager.has_pending_operation("A"))
        await asyncio.wait_for(cancellation_seen.wait(), timeout=0.5)
        state = manager.session("A")
        self.assertEqual(state["phase"], "waiting_device")
        self.assertEqual(state["code"], "reconnect_exhausted")
        self.assertEqual(state["reconnect_failure_count"], 1)

        # Let the orphan finish.  Its late verified result is stale by
        # generation and must not revive the waiting session.
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0.01)
        self.assertEqual(manager.session("A")["phase"], "waiting_device")

    async def test_manual_retry_resets_an_exhausted_budget(self):
        clock = _Clock()
        calls = 0
        should_fail = True

        async def discover(session, network):
            del session, network
            return [{"ip": "192.168.1.20", "port": 50123}]

        async def connect(udid, endpoint, session):
            nonlocal calls
            del session
            calls += 1
            if should_fail:
                raise WifiSessionError("phone is absent", code="waiting_device")
            return {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "port": endpoint["port"],
                "transport": "Network",
            }

        manager = self._new_manager(
            clock,
            discover_callback=discover,
            connect_callback=connect,
        )
        await self._configure(manager)
        await self._exhaust(manager)
        self.assertEqual(manager.session("A")["code"], "reconnect_exhausted")

        should_fail = False
        retried = await manager.connect(
            {
                "udid": "A",
                "ip": "192.168.1.20",
                "port": 50123,
                "manual": True,
            }
        )
        self.assertEqual(retried["phase"], "checking")
        await self._drain(manager, "A")
        state = manager.session("A")
        self.assertEqual(calls, 4)
        self.assertEqual(state["phase"], "ready")
        self.assertIsNone(state["recovery_started_at"])
        self.assertIsNone(state["recovery_deadline"])
        self.assertIsNone(state["next_probe_at"])

    async def test_network_epoch_starts_a_fresh_recovery_round(self):
        clock = _Clock()
        calls = 0
        should_fail = True

        async def discover(session, network):
            del session, network
            return [{"ip": "192.168.2.20", "port": 50123}]

        async def connect(udid, endpoint, session):
            nonlocal calls
            del session
            calls += 1
            if should_fail:
                raise WifiSessionError("old network", code="network_unreachable")
            return {
                "udid": udid,
                "verified": True,
                "ip": endpoint["ip"],
                "port": endpoint["port"],
                "transport": "Network",
            }

        manager = self._new_manager(
            clock,
            discover_callback=discover,
            connect_callback=connect,
        )
        await self._configure(manager)
        await self._exhaust(manager)
        self.assertEqual(calls, 3)

        should_fail = False
        network = await manager.set_network(
            {
                "signature": "en0:new",
                "ipv4": "192.168.2.10",
                "cidr": 24,
                "changedAt": 200,
            }
        )
        self.assertEqual(network["network_epoch"], 1)
        self.assertEqual(manager.session("A")["phase"], "cancelled")
        self.assertEqual(manager.session("A")["waiting_reason"], "waiting_device")
        manager._sessions["a"].next_retry_at = 0.0
        await manager._health_tick("a", manager._sessions["a"])
        await self._drain(manager, "A")
        state = manager.session("A")
        self.assertEqual(calls, 4)
        self.assertEqual(state["phase"], "ready")
        self.assertEqual(state["reconnect_success_count"], 1)
        self.assertEqual(state["recovery_started_at"], 1000.0)

    async def test_user_cancel_and_disable_fence_out_network_recovery(self):
        clock = _Clock()
        calls = 0

        async def connect(udid, endpoint, session):
            nonlocal calls
            del udid, endpoint, session
            calls += 1
            raise WifiSessionError("gone", code="waiting_device")

        async def discover(session, network):
            del session, network
            return [{"ip": "192.168.1.20", "port": 50123}]

        manager = self._new_manager(
            clock,
            discover_callback=discover,
            connect_callback=connect,
        )
        await self._configure(manager)
        await manager.connect(
            {
                "udid": "A",
                "ip": "192.168.1.20",
                "_auto_recovery": True,
            }
        )
        await self._drain(manager, "A")
        await manager.cancel("A")
        await manager.set_network(
            {"signature": "en0:other", "ipv4": "10.0.0.2", "cidr": 24, "changedAt": 300}
        )
        await manager._health_tick("a", manager._sessions["a"])
        await manager.connect({"udid": "A", "_auto_recovery": True})
        self.assertEqual(calls, 1)
        self.assertEqual(manager.session("A")["phase"], "cancelled")

        await manager.set_preferences("A", enabled=False)
        await manager.set_network(
            {"signature": "en0:third", "ipv4": "10.0.1.2", "cidr": 24, "changedAt": 400}
        )
        await manager._health_tick("a", manager._sessions["a"])
        self.assertEqual(calls, 1)
        self.assertEqual(manager.session("A")["phase"], "disabled")

    async def test_waiting_reason_distinguishes_verified_usb_pairing_action(self):
        clock = _Clock()

        async def connect(udid, endpoint, session):
            del udid, endpoint, session
            raise WifiSessionError(
                "pairing record is invalid",
                code="pairing_invalid",
                verified_target=True,
            )

        manager = self._new_manager(clock, connect_callback=connect)
        await self._configure(manager)
        await manager.connect(
            {
                "udid": "A",
                "ip": "192.168.1.20",
                "manual": True,
            }
        )
        await self._drain(manager, "A")
        state = manager.session("A")
        self.assertEqual(state["phase"], "action_required")
        self.assertEqual(state["waiting_reason"], "usb_pairing_required")

    async def test_waiting_reason_preserves_developer_mode_action(self):
        clock = _Clock()

        async def connect(udid, endpoint, session):
            del udid, endpoint, session
            raise WifiSessionError(
                "Developer Mode is required",
                code="developer_mode_required",
            )

        manager = self._new_manager(clock, connect_callback=connect)
        await self._configure(manager)
        await manager.connect(
            {"udid": "A", "ip": "192.168.1.20", "manual": True}
        )
        await self._drain(manager, "A")
        state = manager.session("A")
        self.assertEqual(state["phase"], "action_required")
        self.assertEqual(state["waiting_reason"], "developer_mode_required")


if __name__ == "__main__":
    unittest.main()
