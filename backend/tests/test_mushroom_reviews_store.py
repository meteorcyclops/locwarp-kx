"""Persistence and safety tests for manual Mushroom Finder reviews."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from core.mushroom_store import MushroomObservationStore, MushroomStoreError


def observation(**overrides):
    value = {
        "point_id": "city-a:seed",
        "city_id": "city-a",
        "city_name": "Alpha",
        "coordinate": {"lat": 25.0, "lng": 121.0},
        "coordinate_basis": "backend_gps_ack_observation_point",
        "outcome": "found",
        "density_count": 3,
        "confidence": 0.91,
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


class MushroomReviewStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mushroom-review-store-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "store"

    def store(self):
        return MushroomObservationStore(self.root)

    def test_append_and_read_have_null_layer_and_raw_injection_is_rejected(self):
        store = self.store()
        saved = store.append(observation())
        self.assertIsNone(saved["user_review"])
        self.assertEqual(store.get(saved["record_id"]), saved)
        self.assertEqual(store.list_records(), [saved])
        with self.assertRaises(MushroomStoreError):
            store.append(observation(user_review={"status": "confirmed", "element": "fire"}))

    def test_review_persists_across_instances_without_changing_observation_bytes(self):
        first = self.store()
        evidence = b"phone screenshot bytes"
        saved = first.append(observation(), image_bytes=evidence)
        record_id = saved["record_id"]
        before = first._connect()
        try:
            before_row = before.execute(
                "SELECT fingerprint, outcome, density_count, evidence_name, evidence_sha256, "
                "game_location_verified, mushroom_exact_coordinates_verified, payload_json "
                "FROM observations WHERE record_id = ?",
                (record_id,),
            ).fetchone()
        finally:
            before.close()
        before_values = tuple(before_row)

        reviewed = first.review(record_id, status="confirmed", element="fire")
        self.assertEqual(reviewed["record_id"], record_id)
        self.assertEqual(reviewed["user_review"]["status"], "confirmed")
        self.assertEqual(reviewed["user_review"]["element"], "fire")
        self.assertEqual(reviewed["user_review"]["source"], "user")
        self.assertIsInstance(reviewed["user_review"]["reviewed_at"], float)

        second = MushroomObservationStore(self.root)
        self.assertEqual(second.get(record_id), reviewed)
        self.assertEqual(second.list_records(), [reviewed])
        self.assertEqual(second.evidence_path(record_id).read_bytes(), evidence)

        after = second._connect()
        try:
            after_row = after.execute(
                "SELECT fingerprint, outcome, density_count, evidence_name, evidence_sha256, "
                "game_location_verified, mushroom_exact_coordinates_verified, payload_json "
                "FROM observations WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            review_row = after.execute(
                "SELECT status, element, source FROM observation_reviews WHERE record_id = ?",
                (record_id,),
            ).fetchone()
        finally:
            after.close()
        self.assertEqual(tuple(after_row), before_values)
        self.assertEqual(tuple(review_row), ("confirmed", "fire", "user"))

    def test_dismissed_and_unreviewed_transitions_keep_original_record(self):
        store = self.store()
        saved = store.append(observation())
        record_id = saved["record_id"]
        dismissed = store.review(record_id, status="dismissed")
        self.assertEqual(dismissed["user_review"]["status"], "dismissed")
        self.assertIsNone(dismissed["user_review"]["element"])
        cleared = MushroomObservationStore(self.root).review(record_id, status="unreviewed")
        self.assertIsNone(cleared["user_review"])
        self.assertEqual(cleared["record_id"], record_id)
        self.assertEqual(cleared["density_count"], saved["density_count"])
        self.assertEqual(MushroomObservationStore(self.root).get(record_id), cleared)
        connection = store._connect()
        try:
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM observation_reviews WHERE record_id = ?", (record_id,)
            ).fetchone())
        finally:
            connection.close()

    def test_review_request_values_are_strict(self):
        store = self.store()
        record_id = store.append(observation())["record_id"]
        invalid = (
            ("confirmed", None),
            ("confirmed", "earth"),
            ("dismissed", "fire"),
            ("unreviewed", "water"),
            ("CONFIRMED", "fire"),
            (True, None),
        )
        for status, element in invalid:
            with self.subTest(status=status, element=element):
                with self.assertRaisesRegex(MushroomStoreError, "^review_invalid$"):
                    store.review(record_id, status=status, element=element)
        with self.assertRaisesRegex(MushroomStoreError, "^review_invalid$"):
            store.review("not-a-record", status="dismissed")
        with self.assertRaisesRegex(MushroomStoreError, "^observation_not_found$"):
            store.review("0" * 32, status="dismissed")

    def test_only_real_phone_screenshot_observations_are_reviewable(self):
        store = self.store()
        cases = (
            observation(evidence_source="offline_classifier"),
            observation(simulated=True),
            observation(coordinate=None),
            observation(coordinate={"lat": 25.0, "lng": 121.0}, evidence_source="dry_run"),
        )
        for entry in cases:
            with self.subTest(entry=entry):
                record_id = store.append(entry)["record_id"]
                with self.assertRaisesRegex(MushroomStoreError, "^observation_not_reviewable$"):
                    store.review(record_id, status="confirmed", element="fire")


if __name__ == "__main__":
    unittest.main()
