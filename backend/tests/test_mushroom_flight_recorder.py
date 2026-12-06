"""Flight recorder: bounded, deduplicated, never on the action path."""
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from core.mushroom_flight_recorder import FlightRecorder
from tests.test_mushroom_resilient_scan import FakeClock, MemoryStore, RadarObserver, make_service, start_plan

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))


def frame(data=b"png-bytes", **extra):
    return {"frame_hash": hashlib.sha256(data).hexdigest(), "image_bytes": data, "screen_state": "map",
            "captured_at": 1.0, "icon_detection": {"reason": "x", "candidates": [{"type": "fire", "score": 1}],
                                                   "diagnostics": {"map_frame": {"rejection": None}}}, **extra}


class FlightRecorderTests(unittest.TestCase):
    def test_frames_are_stored_once_and_events_logged(self):
        with tempfile.TemporaryDirectory() as root:
            recorder = FlightRecorder(root, "s1")
            recorder.frame(frame(), mode="map", point={"id": "p1"}, epoch=1)
            recorder.frame(frame(), mode="map", point={"id": "p1"}, epoch=1)
            recorder.event("trace", trace={"event": "gps_ack"})
            recorder.close()
            files = list((Path(root) / "s1" / "frames").iterdir())
            self.assertEqual(len(files), 1)
            events = [json.loads(line) for line in (Path(root) / "s1" / "events.jsonl").read_text().splitlines()]
            self.assertEqual([e["kind"] for e in events], ["capture", "capture", "trace", "recorder_closed"])
            self.assertEqual(events[0]["candidates"][0]["type"], "fire")
            self.assertEqual(events[0]["point_id"], "p1")

    def test_repeated_decisions_keep_events_not_images(self):
        with tempfile.TemporaryDirectory() as root:
            recorder = FlightRecorder(root, "s1")
            recorder.frame(frame(b"a"), mode="map", point={"id": "p1"})
            recorder.frame(frame(b"b"), mode="map", point={"id": "p1"})   # same decision
            recorder.frame(frame(b"c", screen_state="unknown"), mode="map", point={"id": "p1"})
            recorder.frame(frame(b"d"), mode="map", point={"id": "p2"})   # new point
            recorder.close()
            self.assertEqual(len(list((Path(root) / "s1" / "frames").iterdir())), 3)
            events = [json.loads(line) for line in (Path(root) / "s1" / "events.jsonl").read_text().splitlines()]
            self.assertEqual([e.get("repeated") for e in events if e["kind"] == "capture"], [False, True, False, False])
            self.assertEqual(events[-1]["frames_repeated"], 1)

    def test_observation_frames_are_always_kept(self):
        with tempfile.TemporaryDirectory() as root:
            recorder = FlightRecorder(root, "s1")
            recorder.frame(frame(b"a"), mode="map", point={"id": "p1"})
            recorder.frame(frame(b"b"), mode="map", point={"id": "p1"})   # repeated: not stored
            recorder.keep_image(hashlib.sha256(b"b").hexdigest(), b"b")  # but it was observed
            recorder.close()
            self.assertEqual(len(list((Path(root) / "s1" / "frames").iterdir())), 2)

    def test_session_byte_cap_keeps_events_but_drops_frames(self):
        with tempfile.TemporaryDirectory() as root:
            recorder = FlightRecorder(root, "s1", max_session_bytes=10)
            recorder.frame(frame(b"0123456789abc"), mode="map")
            recorder.close()
            self.assertEqual(list((Path(root) / "s1" / "frames").iterdir()), [])
            last = json.loads((Path(root) / "s1" / "events.jsonl").read_text().splitlines()[-1])
            self.assertEqual(last["frames_skipped"], 1)

    def test_old_recordings_are_pruned(self):
        with tempfile.TemporaryDirectory() as root:
            for index in range(7):
                (Path(root) / f"old{index}").mkdir()
                os.utime(Path(root) / f"old{index}", (index, index))
            FlightRecorder(root, "new", keep_sessions=3).close()
            self.assertEqual(sorted(p.name for p in Path(root).iterdir()), ["new", "old5", "old6"])

    def test_unwritable_root_disables_recording_quietly(self):
        # A directory cannot be created under a regular file on any OS.
        with tempfile.NamedTemporaryFile(delete=False) as blocker:
            pass
        self.addCleanup(os.unlink, blocker.name)
        recorder = FlightRecorder(Path(blocker.name) / "not-a-dir", "s1")
        self.assertFalse(recorder.enabled)
        recorder.frame(frame(), mode="map")
        recorder.event("trace")


class RootedStore(MemoryStore):
    def __init__(self, root):
        super().__init__()
        self.root = root


class RecordingSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_radar_run_is_recorded_and_replayable(self):
        import mushroom_replay
        with tempfile.TemporaryDirectory() as root:
            clock = FakeClock()
            observer = RadarObserver(clock, advance_per_observation=200)
            service = make_service(clock, observer, store=RootedStore(root))
            await start_plan(service, cities=2, duration=400)
            sessions = list((Path(root) / "recordings").iterdir())
            self.assertEqual(len(sessions), 1)
            self.assertIs(observer.recorder, service._recorder)
            report = mushroom_replay.replay_recording(sessions[0])
            self.assertEqual(report["mode"], "radar")
            self.assertEqual(report["points_observed"], service.status()["visited_count"])
            self.assertEqual(report["gps_writes"], len(service._test_writes))
            self.assertEqual(report["ended"]["state"], service.status()["state"])

    async def test_stored_observation_images_are_referenced_not_copied(self):
        from core.mushroom_session import MushroomFinderService as MushroomScanService

        class Recorder:
            def __init__(self):
                self.kept, self.events = [], []

            def keep_image(self, *args):
                self.kept.append(args)

            def event(self, kind, **fields):
                self.events.append((kind, fields))

        for available, copies in ((True, 0), (False, 1)):
            with self.subTest(evidence_available=available):
                service = MushroomScanService.__new__(MushroomScanService)
                service.store, service._results, service._current = None, [], None
                service._recorder = Recorder()
                try:
                    service._record({"simulated": True, "screenshot_hash": "h", "record_id": "r",
                                     "evidence_available": available, "search_mode": "verified"}, b"png")
                except AttributeError:
                    pass  # session bookkeeping after the recorder is not set up here
                self.assertEqual(len(service._recorder.kept), copies)
                kind, fields = service._recorder.events[0]
                self.assertEqual((kind, fields["record_id"]), ("observation", "r"))

    async def test_dry_runs_record_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            service = make_service(FakeClock(), RadarObserver(FakeClock()), store=RootedStore(root))
            plan = await service.preview([{"id": "c", "name": "C", "lat": 25.0, "lng": 121.0}],
                                         {"max_cities": 1, "max_points": 1, "points_per_city": 1})
            await service.start(plan["plan_id"], None, dry_run=True, confirmed=True)
            await service._task
            self.assertFalse((Path(root) / "recordings").exists())


if __name__ == "__main__":
    unittest.main()
