"""DHCP regression: saved addresses must not hide fresh phone discovery."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from core.wifi_sessions import WifiSessionError, WifiSessionManager


class StaleWifiEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await self.manager.shutdown()

    async def drain(self):
        for _ in range(200):
            if not self.manager.has_pending_operation('phone'):
                return
            await asyncio.sleep(0)
        self.fail('connection did not finish')

    def setup_manager(self, discovered, *, max_attempts=3, saved=None, persistence_path=None):
        self.calls = []

        async def connect(udid, endpoint, session):
            self.calls.append(endpoint['ip'])
            if endpoint['ip'] != '192.168.1.104':
                raise WifiSessionError('unreachable old address', code='network_unreachable')
            return {'udid': udid, 'verified': True, 'ip': endpoint['ip'],
                    'port': endpoint['port'], 'transport': 'wifi'}

        self.manager = WifiSessionManager(
            persistence_path=persistence_path, max_attempts=max_attempts,
            connect_callback=connect,
            discover_callback=lambda **kw: discovered,
            saved_endpoint_callback=lambda **kw: saved or [],
        )
        return self.manager

    async def test_self_address_skipped_without_spending_only_attempt(self):
        manager = self.setup_manager([
            {'ip': '192.168.1.125'}, {'ip': '192.168.1.104', 'port': 56654},
        ], max_attempts=1, saved=[{'ip': '192.168.1.125'}])
        await manager.set_network({'ipv4': '192.168.1.125', 'signature': 'home'})
        await manager.connect({'udid': 'phone', 'ip': '192.168.1.125'})
        await self.drain()
        self.assertEqual(self.calls, ['192.168.1.104'])
        state = manager.session('phone')
        self.assertEqual(state['phase'], 'ready')
        self.assertEqual(state['verified_ip'], '192.168.1.104')
        self.assertEqual(state['attempt'], 1)
        self.assertFalse(state['gps_ready'])

    async def test_untried_saved_phone_is_eligible_when_rediscovered(self):
        manager = self.setup_manager([
            {'ip': '192.168.1.125'}, {'ip': '192.168.1.104', 'port': 56654},
            {'ip': '192.168.1.104', 'port': 56654},
        ], saved=[{'ip': '192.168.1.104', 'port': 56654}])
        await manager.connect({'udid': 'phone', 'ip': '192.168.1.125'})
        await self.drain()
        self.assertEqual(self.calls, ['192.168.1.125', '192.168.1.104'])
        self.assertEqual(manager.session('phone')['phase'], 'ready')

    async def test_verified_new_endpoint_replaces_old_persisted_hint(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'wifi.json'
            path.write_text(json.dumps({'sessions': {'phone': {
                'udid': 'phone', 'endpoint_hints': [{'ip': '192.168.1.125'}],
            }}}))
            manager = self.setup_manager([{'ip': '192.168.1.104', 'port': 56654}], persistence_path=path)
            await manager.connect({'udid': 'phone'})
            await self.drain()
            record = json.loads(path.read_text())['sessions']['phone']
            self.assertEqual([h['ip'] for h in record['endpoint_hints']], ['192.168.1.104'])

    async def test_new_candidate_still_requires_matching_device_identity(self):
        manager = self.setup_manager([{'ip': '192.168.1.104'}])
        manager.connect_callback = lambda **kw: {
            'udid': 'other-phone', 'verified': True, 'ip': '192.168.1.104',
        }
        await manager.connect({'udid': 'phone'})
        await self.drain()
        self.assertFalse(manager.session('phone')['connected'])
        self.assertEqual(manager.session('phone')['code'], 'identity_mismatch')

    async def test_fresh_advertisement_success_does_not_start_slow_fallback(self):
        manager = self.setup_manager([{'ip': '192.168.1.104', 'port': 56654}])
        fallback_calls = []
        manager.discover_fallback_callback = lambda **kw: fallback_calls.append(kw)
        await manager.connect({'udid': 'phone'})
        await self.drain()
        self.assertEqual(manager.session('phone')['phase'], 'ready')
        self.assertEqual(fallback_calls, [])

    async def test_unrelated_advertisement_does_not_hide_fallback_phone(self):
        manager = self.setup_manager([{'ip': '192.168.1.105'}])
        order = []
        original = manager.connect_callback

        async def connect(udid, endpoint, session):
            order.append(endpoint['ip'])
            return await original(udid, endpoint, session)

        def fallback(**kw):
            order.append('fallback')
            return [{'ip': '192.168.1.105'}, {'ip': '192.168.1.104', 'port': 56654}]

        manager.connect_callback = connect
        manager.discover_fallback_callback = fallback
        await manager.connect({'udid': 'phone'})
        await self.drain()
        self.assertEqual(order, ['192.168.1.105', 'fallback', '192.168.1.104'])
        self.assertEqual(manager.session('phone')['phase'], 'ready')

    async def test_fallback_does_not_exceed_attempt_budget(self):
        manager = self.setup_manager([{'ip': '192.168.1.105'}], max_attempts=1)
        fallback_calls = []
        manager.discover_fallback_callback = lambda **kw: fallback_calls.append(kw)
        await manager.connect({'udid': 'phone'})
        await self.drain()
        self.assertEqual(self.calls, ['192.168.1.105'])
        self.assertEqual(fallback_calls, [])
        self.assertFalse(manager.session('phone')['connected'])

    async def test_cancel_during_fallback_cannot_publish_late_candidate(self):
        manager = self.setup_manager([])
        started, release = asyncio.Event(), asyncio.Event()

        async def fallback(**kw):
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return [{'ip': '192.168.1.104'}]

        manager.discover_fallback_callback = fallback
        queued = await manager.connect({'udid': 'phone'})
        await started.wait()
        await manager.cancel('phone', queued['operation_id'])
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(self.calls, [])
        self.assertEqual(manager.session('phone')['phase'], 'cancelled')

    async def test_same_phone_ip_with_new_advertised_port_remains_eligible(self):
        manager = self.setup_manager([{'ip': '192.168.1.104', 'port': 56654}])
        ports = []

        async def connect(udid, endpoint, session):
            ports.append(endpoint['port'])
            if endpoint['port'] == 49152:
                raise WifiSessionError('old port closed', code='network_unreachable')
            return {'udid': udid, 'verified': True, 'ip': endpoint['ip'],
                    'port': endpoint['port']}

        manager.connect_callback = connect
        await manager.connect({'udid': 'phone', 'ip': '192.168.1.104', 'port': 49152})
        await self.drain()
        self.assertEqual(ports, [49152, 56654])
        self.assertEqual(manager.session('phone')['port'], 56654)
        self.assertEqual(manager.session('phone')['phase'], 'ready')
