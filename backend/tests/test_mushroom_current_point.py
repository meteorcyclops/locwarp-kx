"""Cached ACK validation only; no device discovery or position writes."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from contextlib import nullcontext
from api import mushrooms
from models.schemas import SimulationState
from core.mushroom_session import FinderError


class CachedPointTests(unittest.TestCase):
    def engine(self, ack=990.0, sequence=4, active=True):
        return SimpleNamespace(_last_position_ack_monotonic=ack, _position_sequence=sequence,
            current_position=SimpleNamespace(lat=25.0, lng=121.0),
            location_service=SimpleNamespace(_active=active))

    def read(self, engine):
        with patch.object(mushrooms, '_cached_engine', return_value=engine), \
                patch.object(mushrooms.time, 'monotonic', return_value=1000.0), \
                patch.object(mushrooms.time, 'time', return_value=2000.0):
            return mushrooms._current_point('fixture-device')

    def test_recent_ack_has_explicit_age_and_sequence(self):
        point, ack = self.read(self.engine())
        self.assertEqual(point['lat'], 25.0)
        self.assertEqual(ack, {'gps_ack_at': 1990.0, 'gps_ack_age_seconds': 10.0, 'position_sequence': 4})

    def test_stale_future_nonfinite_missing_or_boolean_ack_is_rejected(self):
        for ack in (939.999, 1000.001, float('nan'), float('inf'), 10**400, None, True, '990'):
            with self.subTest(ack=ack), self.assertRaisesRegex(FinderError, '^gps_position_unverified$'):
                self.read(self.engine(ack=ack))

    def test_invalid_sequence_or_inactive_channel_is_rejected(self):
        for sequence in (0, -1, 1.0, True):
            with self.subTest(sequence=sequence), self.assertRaises(FinderError):
                self.read(self.engine(sequence=sequence))
        with self.assertRaises(FinderError):
            self.read(self.engine(active=False))


class ReadOnlyCooldownTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_inspection_does_not_require_or_disable_cooldown(self):
        engine = SimpleNamespace(state=SimulationState.IDLE, _active_task=None,
                                 get_route_checkpoint=lambda: None)
        timer = SimpleNamespace(enabled=True, is_active=True, remaining=120)
        state = SimpleNamespace(device_manager=SimpleNamespace(_connection_for=lambda _: object()),
                                group_sync=None, cooldown_timer=timer)
        petal_service = SimpleNamespace(snapshot=lambda: {})
        with patch.object(mushrooms, '_state', return_value=state), \
                patch.object(mushrooms, '_cached_engine', return_value=engine), \
                patch.object(mushrooms.automation_registry, 'write_context', return_value=nullcontext()), \
                patch('api.location._assert_device_enabled'), \
                patch('api.petals.get_petal_service', return_value=petal_service), \
                patch('core.mushroom_device_auth.is_authorized', return_value=True):
            await mushrooms._preflight('fixture-device', for_write=False)
            with self.assertRaisesRegex(FinderError, '^cooldown_active$'):
                await mushrooms._preflight('fixture-device')
        self.assertEqual(timer.remaining, 120)
