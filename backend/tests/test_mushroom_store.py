"""Hardware-free persistence tests for Mushroom Finder history."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from core.mushroom_store import (
    MAX_IMAGE_BYTES,
    MushroomObservationStore,
    MushroomStoreCorruptError,
    MushroomStoreError,
)


def observation(**overrides):
    value = {
        "point_id": "city-a:seed",
        "city_id": "city-a",
        "city_name": "Alpha",
        "coordinate": {"lat": 25.0, "lng": 121.0},
        "coordinate_basis": "backend_gps_ack_observation_point",
        "outcome": "found",
        "density_count": 3,
        "observed_at": 1_700_000_000.0,
        "evidence_source": "phone_screenshot",
        "simulated": False,
        "game_location_verified": False,
        "mushroom_exact_coordinates_verified": False,
        "items": [{"type": "fire", "size": "large"}],
        "screenshot_hash": "abc123",
    }
    value.update(overrides)
    return value


class MushroomStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mushroom-store-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "store"

    def store(self):
        return MushroomObservationStore(self.root)

    def test_cross_instance_round_trip_and_stable_record_id(self):
        first = self.store()
        saved = first.append(observation())
        second = MushroomObservationStore(self.root)
        self.assertEqual(second.get(saved["record_id"]), saved)
        self.assertEqual(second.list_records(), [saved])
        self.assertRegex(saved["record_id"], r"^[0-9a-f]{32}$")

    def test_repeated_observation_is_retained_and_marked(self):
        store = self.store()
        first = store.append(observation(observed_at=1_700_000_000.0))
        repeated = store.append(observation(observed_at=1_700_000_123.0))
        self.assertFalse(first["repeated_observation"])
        self.assertTrue(repeated["repeated_observation"])
        self.assertEqual(repeated["repeat_of"], first["record_id"])
        self.assertEqual(len(store.list_records()), 2)
        self.assertTrue(repeated["items"])
        self.assertNotIn("unique_mushroom_count", repeated)

    def test_simulated_records_are_stored_but_filterable_and_unverified(self):
        store = self.store()
        simulated = store.append(
            observation(simulated=True, evidence_source="dry_run", game_location_verified=True)
        )
        self.assertTrue(simulated["simulated"])
        self.assertFalse(simulated["game_location_verified"])
        self.assertEqual(store.list_records(simulated=True), [simulated])
        self.assertEqual(store.list_records(simulated=False), [])

    def test_limit_bounds_and_filters_are_strict(self):
        store = self.store()
        store.append(observation(city_id="city-a"))
        store.append(observation(city_id="city-b", outcome="unknown", density_count=None))
        self.assertEqual(len(store.list_records(limit=1)), 1)
        self.assertEqual(len(store.list_records(city_id="city-b", outcome="unknown")), 1)
        for bad in (0, 201, True, 1.0):
            with self.subTest(limit=bad), self.assertRaises(MushroomStoreError):
                store.list_records(limit=bad)

    def test_evidence_is_size_limited_and_stays_inside_owned_directory(self):
        store = self.store()
        payload = b"private evidence bytes"
        saved = store.append(observation(), image_bytes=payload)
        path = store.evidence_path(saved["record_id"])
        self.assertIsNotNone(path)
        assert path is not None
        self.assertEqual(path.read_bytes(), payload)
        self.assertEqual(path.parent.resolve(), store.evidence_dir.resolve())
        self.assertNotIn("evidence_path", saved)
        with self.assertRaises(MushroomStoreError):
            store.append(observation(), image_bytes=b"x" * (MAX_IMAGE_BYTES + 1))
        with self.assertRaises(MushroomStoreError):
            store.evidence_path("../observations.sqlite3")

    def test_local_path_metadata_is_rejected_instead_of_persisted(self):
        store = self.store()
        with self.assertRaises(MushroomStoreError):
            store.append(observation(screenshot_path="/Users/private/frame.png"))
        self.assertEqual(store.list_records(), [])

    def test_corrupt_database_is_not_overwritten(self):
        self.root.mkdir(parents=True, exist_ok=True)
        db = self.root / "observations.sqlite3"
        original = b"not a sqlite database"
        db.write_bytes(original)
        with self.assertRaises(MushroomStoreCorruptError):
            MushroomObservationStore(self.root)
        self.assertEqual(db.read_bytes(), original)

    def test_checkpoint_round_trip_is_data_only_and_never_auto_resume(self):
        store = self.store()
        checkpoint = store.save_checkpoint({
            "session_id": "session-a",
            "device_udid": "phone-a",
            "state": "stopped",
            "reason": "user_stop",
            "visited_point_ids": ["city-a:seed"],
            "updated_at": 1_700_000_001.0,
            "plan": {"plan_id": "plan-a", "points": []},
        })
        self.assertFalse(checkpoint["automatic_resume"])
        loaded = MushroomObservationStore(self.root).load_checkpoint()
        self.assertEqual(loaded, checkpoint)
        self.assertEqual(loaded["state"], "stopped")

    def test_checkpoint_rejects_auto_resume_and_paths(self):
        store = self.store()
        with self.assertRaises(MushroomStoreError):
            store.save_checkpoint({"automatic_resume": True})
        with self.assertRaises(MushroomStoreError):
            store.save_checkpoint({"plan": {"local_path": "/tmp/plan.json"}})

    def test_missing_evidence_and_unknown_record_are_safe(self):
        store = self.store()
        saved = store.append(observation())
        self.assertIsNone(store.evidence_path(saved["record_id"]))
        self.assertIsNone(store.get("0" * 32))


if __name__ == "__main__":
    unittest.main()
