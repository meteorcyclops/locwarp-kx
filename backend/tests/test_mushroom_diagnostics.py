"""Hardware-free tests for the bounded Mushroom Finder diagnostic log."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import os
import stat
import tempfile
import unittest
from unittest.mock import patch

from core import mushroom_diagnostics as diagnostics
from core.mushroom_diagnostics import MushroomDiagnosticLog


def event_for(session_id: str = "session-a", image: bytes | None = None, *, marker: str = "failure") -> dict:
    image_hash = hashlib.sha256(image).hexdigest() if image is not None else "0" * 64
    return {
        "session_id": session_id,
        "stage": "capture",
        "reason": marker,
        "capture": {
            "screenshot_hash": image_hash,
            "captured_at": 1_700_000_000.25,
        },
    }


@unittest.skipIf(os.name == "nt", "mushroom finder is not part of the Windows build; its diagnostic log storage is unported")
class MushroomDiagnosticLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mushroom-diagnostics-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "diagnostics"

    def log(self) -> MushroomDiagnosticLog:
        return MushroomDiagnosticLog(self.root)

    def test_event_round_trip_does_not_add_fields_or_open_unbounded_handlers(self):
        log = self.log()
        event = {"session_id": "s1", "stage": "capture", "value": 3.5}
        saved = log.record(event)
        self.assertEqual(saved, {"saved": True, "image_saved": False, "error": None})
        self.assertEqual(json.loads(log.events_path.read_text(encoding="utf-8")), event)
        self.assertEqual(list(self.root.glob(".mushroom-diagnostic-*")), [])

        # A second instance can append without relying on a global logger or
        # retaining any file descriptor from the first record.
        self.assertTrue(MushroomDiagnosticLog(self.root).record({"session_id": "s2"})["saved"])

    def test_jsonl_rotation_is_bounded_to_active_plus_three_backups(self):
        log = self.log()
        for index in range(150):
            result = log.record({"session_id": f"s-{index}", "payload": "x" * 30_000})
            self.assertTrue(result["saved"], (index, result))

        paths = sorted(self.root.glob("events.jsonl*"), key=lambda path: path.name)
        self.assertEqual(
            {path.name for path in paths},
            {"events.jsonl", "events.jsonl.1", "events.jsonl.2", "events.jsonl.3"},
        )
        self.assertTrue(all(path.stat().st_size <= diagnostics.MAX_EVENTS_FILE_BYTES for path in paths))
        self.assertFalse((self.root / "events.jsonl.4").exists())
        retained = sum(len(path.read_bytes().splitlines()) for path in paths)
        self.assertGreater(retained, 0)
        self.assertLess(retained, 150)

    def test_first_and_latest_slots_follow_session_boundaries(self):
        log = self.log()
        first_image = b"first-session-first"
        second_image = b"first-session-latest"
        new_session_image = b"new-session-first"

        self.assertTrue(log.record(event_for("s1", first_image), image_bytes=first_image)["image_saved"])
        self.assertEqual(log.first_failure_path.read_bytes(), first_image)
        self.assertEqual(log.latest_failure_path.read_bytes(), first_image)

        self.assertTrue(log.record(event_for("s1", second_image), image_bytes=second_image)["image_saved"])
        self.assertEqual(log.first_failure_path.read_bytes(), first_image)
        self.assertEqual(log.latest_failure_path.read_bytes(), second_image)
        self.assertEqual(
            json.loads((self.root / "first-failure.json").read_text(encoding="utf-8"))["session_id"],
            "s1",
        )
        self.assertEqual(
            json.loads((self.root / "latest-failure.json").read_text(encoding="utf-8"))["session_id"],
            "s1",
        )

        self.assertTrue(
            log.record(event_for("s2", new_session_image), image_bytes=new_session_image)["image_saved"]
        )
        self.assertEqual(log.first_failure_path.read_bytes(), new_session_image)
        self.assertEqual(log.latest_failure_path.read_bytes(), new_session_image)
        self.assertEqual(
            json.loads((self.root / "first-failure.json").read_text(encoding="utf-8"))["hash"],
            hashlib.sha256(new_session_image).hexdigest(),
        )

    def test_hash_mismatch_saves_event_but_never_saves_image(self):
        log = self.log()
        expected = b"expected"
        actual = b"different"
        result = log.record(event_for("s1", expected), image_bytes=actual)
        self.assertEqual(result["saved"], True)
        self.assertEqual(result["image_saved"], False)
        self.assertEqual(result["error"], "screenshot_hash_mismatch")
        self.assertFalse(log.first_failure_path.exists())
        self.assertFalse(log.latest_failure_path.exists())

    def test_missing_capture_time_is_not_replaced_with_log_time(self):
        log = self.log()
        raw = b"captured"
        result = log.record({'session_id': 's', 'capture': {
            'screenshot_hash': hashlib.sha256(raw).hexdigest()}}, image_bytes=raw)
        self.assertEqual(result, {'saved': True, 'image_saved': False, 'error': 'captured_at_invalid'})
        self.assertFalse(log.latest_failure_path.exists())

    def test_invalid_payloads_are_rejected_without_throwing(self):
        log = self.log()
        cases = (
            ({"session_id": "s", "bytes": b"secret"}, "event_binary_not_allowed"),
            ({"session_id": "s", "number": float("nan")}, "event_number_invalid"),
            ({"session_id": "s", "payload": "x" * diagnostics.MAX_EVENT_BYTES}, "event_too_large"),
        )
        for event, error in cases:
            with self.subTest(error=error):
                result = log.record(event)
                self.assertEqual(result, {"saved": False, "image_saved": False, "error": error})
        self.assertFalse(log.events_path.exists())

        no_hash = log.record({"session_id": "s", "capture": {}}, image_bytes=b"bytes")
        self.assertTrue(no_hash["saved"])
        self.assertFalse(no_hash["image_saved"])
        self.assertEqual(no_hash["error"], "screenshot_hash_missing")

    def test_failed_event_write_is_not_reported_as_saved_and_retry_recovers(self):
        log = self.log()
        event = {"session_id": "retry", "stage": "capture"}
        with patch.object(diagnostics.os, "write", side_effect=OSError("raw secret exception")):
            failed = log.record(event)
        self.assertFalse(failed["saved"])
        self.assertFalse(failed["image_saved"])
        self.assertNotIn("raw secret exception", repr(failed))
        self.assertEqual(failed["error"], "events_write_failed")
        self.assertEqual(log.record(event), {"saved": True, "image_saved": False, "error": None})

    def test_failed_image_write_is_recoverable_on_retry(self):
        log = self.log()
        image = b"recoverable screenshot"
        original = log._atomic_write
        failed_once = {"value": False}

        def fail_latest_metadata(path, data):
            if path.name == "latest-failure.json" and not failed_once["value"]:
                failed_once["value"] = True
                raise OSError("should never escape")
            return original(path, data)

        with patch.object(log, "_atomic_write", side_effect=fail_latest_metadata):
            failed = log.record(event_for("retry-image", image), image_bytes=image)
        self.assertTrue(failed["saved"])
        self.assertFalse(failed["image_saved"])
        self.assertEqual(failed["error"], "image_write_failed")
        self.assertTrue(log.record(event_for("retry-image", image), image_bytes=image)["image_saved"])
        self.assertEqual(log.latest_failure_path.read_bytes(), image)

    def test_disk_failure_is_closed_and_symlink_targets_are_never_touched(self):
        outside = Path(self.tmp.name) / "outside.bin"
        outside.write_bytes(b"do not touch")
        events_link = self.root / "events.jsonl"
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            events_link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unavailable")

        result = self.log().record({"session_id": "symlink"})
        self.assertFalse(result["saved"])
        self.assertEqual(result["error"], "symlink_skipped")
        self.assertEqual(outside.read_bytes(), b"do not touch")

        # A screenshot slot symlink is rejected after the event is saved; its
        # target still remains untouched.
        events_link.unlink()
        target = Path(self.tmp.name) / "outside-image.bin"
        target.write_bytes(b"do not touch image")
        (self.root / "first-failure.bin").symlink_to(target)
        image = b"image"
        image_result = self.log().record(event_for("symlink-image", image), image_bytes=image)
        self.assertTrue(image_result["saved"])
        self.assertFalse(image_result["image_saved"])
        self.assertEqual(image_result["error"], "symlink_skipped")
        self.assertEqual(target.read_bytes(), b"do not touch image")

    def test_image_size_and_file_permissions_are_bounded(self):
        log = self.log()
        image = b"permission-check"
        oversized = b"x" * (diagnostics.MAX_IMAGE_BYTES + 1)
        result = log.record(event_for("size", image), image_bytes=oversized)
        self.assertTrue(result["saved"])
        self.assertFalse(result["image_saved"])
        self.assertEqual(result["error"], "image_too_large")

        self.assertTrue(log.record(event_for("permissions", image), image_bytes=image)["image_saved"])
        if os.name == "nt":  # Windows has no POSIX mode bits; only read-only applies.
            return
        self.assertEqual(stat.S_IMODE(log.root.stat().st_mode), 0o700)
        for path in (
            log.events_path,
            self.root / "first-failure.bin",
            self.root / "first-failure.json",
            self.root / "latest-failure.bin",
            self.root / "latest-failure.json",
        ):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)


if __name__ == "__main__":
    unittest.main()
