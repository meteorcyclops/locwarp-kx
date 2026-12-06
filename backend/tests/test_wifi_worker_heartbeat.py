"""Hardware-free tests for the child worker's read-only RSD heartbeat."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from core.wifi_worker import WifiTunnelWorker, WifiWorkerRunner


class WifiWorkerHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def test_transport_heartbeat_reads_rsd_without_touching_location(self):
        worker = WifiTunnelWorker("phone", "192.0.2.4", 49152)
        worker._state = "ready"
        worker._probe_transport_date = AsyncMock(return_value=None)
        worker._location = type("Location", (), {"status": lambda self: {"active": True}})()
        sent: list[dict] = []
        worker.protocol.send = AsyncMock(side_effect=lambda payload: sent.append(payload))

        keep_running = await worker._handle_command(
            {"id": 7, "op": "health", "probe_transport": True}
        )

        self.assertTrue(keep_running)
        reply = sent[-1]
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["heartbeat_transport_alive"])
        self.assertEqual(reply["heartbeat_probe"], "rsd_get_date")
        self.assertIsNotNone(reply["heartbeat_last_success_unix"])
        worker._probe_transport_date.assert_awaited_once()

    async def test_transport_probe_failure_is_reported_without_writing_or_replaying_gps(self):
        worker = WifiTunnelWorker("phone", "192.0.2.4", 49152)
        worker._state = "ready"
        worker._probe_transport_date = AsyncMock(side_effect=ConnectionError("closed"))
        worker._location = None
        sent: list[dict] = []
        worker.protocol.send = AsyncMock(side_effect=lambda payload: sent.append(payload))

        keep_running = await worker._handle_command(
            {"id": 8, "op": "health", "probe_transport": True}
        )

        self.assertTrue(keep_running, "the session manager owns the two-miss recovery threshold")
        reply = sent[-1]
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["heartbeat_transport_alive"])
        self.assertEqual(reply["heartbeat_error_cause"], "tunnel_dead")
        self.assertNotIn("lat", reply)
        self.assertNotIn("lng", reply)

    async def test_fresh_probe_preserves_gps_provider_and_checks_identity(self):
        worker = WifiTunnelWorker("phone", "192.0.2.4", 49152)
        original = SimpleNamespace(service=SimpleNamespace(address=("fd00::1", 1234)),
                                   open_connection=object(), close=AsyncMock(), get_date=AsyncMock())
        worker._rsd = original
        for identity in ("PHONE", "other-phone"):
            probe = SimpleNamespace(udid=identity, connect=AsyncMock(), get_date=AsyncMock(), close=AsyncMock())
            with patch('pymobiledevice3.remote.remote_service_discovery.RemoteServiceDiscoveryService', return_value=probe) as factory:
                if identity == "PHONE":
                    await worker._probe_transport_date()
                    probe.get_date.assert_awaited_once()
                else:
                    with self.assertRaisesRegex(ConnectionError, 'identity mismatch'):
                        await worker._probe_transport_date()
                    probe.get_date.assert_not_awaited()
                factory.assert_called_once_with(original.service.address, open_connection=original.open_connection)
            probe.close.assert_awaited_once()
        original.close.assert_not_awaited()
        original.get_date.assert_not_awaited()

    async def test_active_gps_ack_is_heartbeat_without_an_extra_control_probe(self):
        worker = WifiTunnelWorker("phone", "192.0.2.4", 49152)
        worker._state = "ready"
        worker._location = SimpleNamespace(status=lambda: {
            "active": True, "last_set_at": 199.5, "location_last_elapsed_ms": 24.0,
        })
        worker._probe_transport_date = AsyncMock()
        worker.protocol.send = AsyncMock()
        with patch('core.wifi_worker.time.time', return_value=200):
            await worker._handle_command({'id': 1, 'op': 'health', 'probe_transport': True})
        reply = worker.protocol.send.call_args.args[0]
        self.assertTrue(reply['heartbeat_transport_alive'])
        self.assertEqual(reply['heartbeat_probe'], 'gps_ack')
        self.assertEqual(reply['heartbeat_last_success_unix'], 199.5)
        worker._probe_transport_date.assert_not_awaited()

    async def test_expired_gps_heartbeat_cannot_remain_green_from_rate_limit(self):
        worker = WifiTunnelWorker("phone", "192.0.2.4", 49152)
        worker._state = "ready"
        worker._heartbeat.update(heartbeat_probe='gps_ack', heartbeat_transport_alive=True)
        worker._location = SimpleNamespace(status=lambda: {'active': True, 'last_set_at': 190})
        worker._probe_transport_date = AsyncMock(side_effect=ConnectionError('lost'))
        worker.protocol.send = AsyncMock()
        with patch('core.wifi_worker.time.time', return_value=200):
            await worker._handle_command({'id': 1, 'op': 'health', 'probe_transport': False})
        reply = worker.protocol.send.call_args.args[0]
        self.assertFalse(reply['heartbeat_transport_alive'])
        self.assertEqual(reply['heartbeat_probe'], 'rsd_get_date')
        worker._probe_transport_date.assert_awaited_once()

    async def test_cancelled_probe_closes_only_its_own_service(self):
        worker = WifiTunnelWorker("phone", "192.0.2.4", 49152)
        worker._rsd = SimpleNamespace(service=SimpleNamespace(address=("fd00::1", 1234)),
                                      open_connection=None, close=AsyncMock())
        entered = asyncio.Event()
        async def hold():
            entered.set()
            await asyncio.Event().wait()
        probe = SimpleNamespace(udid="phone", connect=AsyncMock(side_effect=hold),
                                get_date=AsyncMock(), close=AsyncMock())
        with patch('pymobiledevice3.remote.remote_service_discovery.RemoteServiceDiscoveryService', return_value=probe):
            task = asyncio.create_task(worker._probe_transport_date())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        probe.close.assert_awaited_once()
        probe.get_date.assert_not_awaited()
        worker._rsd.close.assert_not_awaited()

    async def test_busy_location_command_skips_probe_instead_of_counting_a_miss(self):
        runner = WifiWorkerRunner()
        await runner._request_lock.acquire()
        try:
            result = await runner.health()
        finally:
            runner._request_lock.release()

        self.assertTrue(result["heartbeat_busy"])
        self.assertIsNone(result["heartbeat_transport_alive"])
        self.assertIs(runner.last_health_result, result)

    async def test_transport_probe_is_rate_limited_but_a_failed_probe_retries_next_tick(self):
        runner = WifiWorkerRunner()
        runner.request = AsyncMock(side_effect=[
            {"ok": True, "state": "ready", "heartbeat_transport_alive": True},
            {"ok": True, "state": "ready", "heartbeat_transport_alive": True},
            {"ok": True, "state": "ready", "heartbeat_transport_alive": False},
            {"ok": True, "state": "ready", "heartbeat_transport_alive": True},
        ])

        await runner.health()
        await runner.health()
        runner._last_transport_probe_mono = None
        await runner.health()
        await runner.health()

        probes = [call.args[1]["probe_transport"] for call in runner.request.await_args_list]
        self.assertEqual(probes, [True, False, True, True])


if __name__ == "__main__":
    unittest.main()
