"""Exercise the production ACK reader after a mocked engine write, never GPS."""
import unittest
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from api import mushrooms
from core.mushroom_session import FinderError
from models.schemas import SimulationState
from services.cooldown import CooldownTimer


class RevisitCooldownAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_cooldown_requires_full_interval_from_ack_with_original_binding(self):
        timer = CooldownTimer()
        timer.enabled = True
        timer.start = AsyncMock(side_effect=RuntimeError('cooldown persistence fault'))
        engine = SimpleNamespace(current_position=SimpleNamespace(lat=24., lng=121.),
            _position_sequence=7, state=SimulationState.IDLE, _active_task=None,
            _last_position_request_monotonic=None, _last_position_ack_monotonic=None,
            location_service=SimpleNamespace(_active=True))
        async def teleport(lat, lng):
            engine._last_position_request_monotonic = 101.
            engine._last_position_ack_monotonic = 102.
            engine._position_sequence += 1
            engine.current_position = SimpleNamespace(lat=lat, lng=lng)
        engine.teleport = AsyncMock(side_effect=teleport)
        request = 'abcdef01-abcd-abcd-abcd-abcdef012345'
        point = {'lat': 25., 'lng': 121., 'revisit_request_id': request}
        operation = {'request_id': request, 'device_udid': 'phone',
                     'coordinate': {'lat': 25., 'lng': 121.}}
        monotonic = Mock(return_value=100.)
        with patch.object(mushrooms, '_state', return_value=SimpleNamespace(cooldown_timer=timer)), \
             patch.object(mushrooms, '_cached_engine', return_value=engine), \
             patch.object(mushrooms, '_revisit_dispatch_evidence', {}), \
             patch('api.location._assert_device_enabled'), \
             patch.object(mushrooms, 'time', SimpleNamespace(monotonic=monotonic, time=time.time)):
            with self.assertRaisesRegex(RuntimeError, 'cooldown persistence fault'):
                await mushrooms._write_point('phone', point)
            evidence = mushrooms._revisit_dispatch_evidence[request]
            required = evidence['cooldown_seconds']
            self.assertGreater(required, 0)
            monotonic.return_value = 102. + required - .001
            with self.assertRaisesRegex(FinderError, 'revisit_cooldown_wait_required'):
                mushrooms._revisit_ack(operation)
            monotonic.return_value = 102. + required
            self.assertEqual(mushrooms._revisit_ack(operation)['position_sequence'], 8)
            # The elapsed-time branch must not silently trust a different policy.
            with patch.object(mushrooms, '_cooldown_policy_signature', return_value=('changed',)):
                with self.assertRaisesRegex(FinderError, 'revisit_ack_evidence_unverified'):
                    mushrooms._revisit_ack(operation)
            timer.enabled = False
            with self.assertRaisesRegex(FinderError, 'revisit_ack_evidence_unverified'):
                mushrooms._revisit_ack(operation)
            engine.teleport.assert_awaited_once()
            timer.start.assert_awaited_once()
