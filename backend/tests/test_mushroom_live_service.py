"""No hardware: owner lifecycle, calibration contract and one-device revisit."""
import asyncio
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from core.device_automation import DeviceAutomationRegistry
from core.mushroom_calibration_store import MushroomCalibrationStore
from core.mushroom_session import MushroomFinderService, FinderError


def png():
    output = io.BytesIO()
    Image.new("RGB", (393, 852), "green").save(output, "PNG")
    return output.getvalue()


class Controller:
    def __init__(self):
        self.cleanup_verified = True
        self.entered = self.exited = 0
        self.probes = 0
        self.returns = 0
        self.data = png()

    async def __aenter__(self):
        self.entered += 1
        return self

    async def __aexit__(self, *_):
        self.exited += 1

    async def prepare_frame(self):
        return {"image_bytes": self.data, "screen_state": "map", "icon_candidates": []}

    async def probe_candidate(self, **_):
        self.probes += 1
        return {"image_bytes": self.data, "screen_state": "details", "details_result": {"outcome": "found"}}

    async def calibrate_return(self, **_):
        self.returns += 1
        return {"profile": {"calibrated": True}, "frame": await self.prepare_frame()}


class LiveServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.registry = DeviceAutomationRegistry()
        self.controller = Controller()
        self.write = AsyncMock(return_value={"position_sequence": 2, "gps_ack_at": 20})
        self.service = MushroomFinderService(registry=self.registry, preflight=AsyncMock(),
            inspection_preflight=AsyncMock(), observer_factory=lambda _: self.controller,
            controller_factory=lambda *_: self.controller, write_point=self.write,
            calibration_store=MushroomCalibrationStore(Path(self.directory.name) / "profiles.json"))

    async def prepared(self):
        started = await self.service.prepare("target_device", confirmed=True)
        for _ in range(30):
            await asyncio.sleep(0)
            if self.service.status()["state"] == "calibrating":
                return started["session_id"]
        self.fail(self.service.status())

    async def test_prepare_owns_one_controller_without_gps_or_ack(self):
        sid = await self.prepared()
        self.assertEqual(len(self.registry.status()), 1)
        self.assertEqual(self.controller.entered, 1)
        self.assertEqual(self.service.status()["readiness"]["state"], "map")
        self.write.assert_not_awaited()
        await self.service.stop(sid)
        self.assertEqual(self.registry.status(), [])
        self.assertEqual(self.controller.exited, 1)

    async def test_completed_round_trip_persists_profile_then_releases_owner(self):
        sid = await self.prepared()
        frame_hash = self.service.status()["readiness"]["frame_hash"]
        await self.service.calibration_command(sid, "probe", frame_hash=frame_hash, candidate_index=0)
        result = await self.service.calibration_command(sid, "return", frame_hash=frame_hash, x=.1, y=.9)
        self.assertEqual(result["state"], "calibrated")
        self.assertFalse(result["running"])
        self.assertTrue(result["capabilities"]["live_traversal_enabled"])
        self.assertEqual(self.registry.status(), [])
        self.assertEqual((self.controller.probes, self.controller.returns, self.controller.exited), (1, 1, 1))
        self.write.assert_not_awaited()

    async def test_wrong_session_cannot_command_current_phone(self):
        sid = await self.prepared()
        with self.assertRaises(FinderError):
            await self.service.calibration_command("stale", "refresh")
        self.assertEqual(self.controller.probes, 0)
        await self.service.stop(sid)

    async def test_live_start_without_calibration_does_not_touch_device(self):
        plan = await self.service.preview([{"name": "city", "lat": 25., "lng": 121.}])
        with self.assertRaisesRegex(FinderError, "map_navigation_not_calibrated"):
            await self.service.start(plan["plan_id"], "target_device", dry_run=False, confirmed=True,
                                     acknowledge_gps_risk=True)
        self.assertEqual(self.registry.status(), [])
        self.assertEqual(self.controller.entered, 0)
        self.write.assert_not_awaited()

    async def test_revisit_sends_exactly_once_to_selected_device(self):
        class Store:
            def get(self, _):
                return {"simulated": False, "evidence_source": "phone_screenshot", "coordinate": {"lat": 25., "lng": 121.}}
        self.service.store = Store()
        result = await self.service.revisit("chosen-phone", "a" * 32, confirmed=True, acknowledge_gps_risk=True)
        self.assertEqual(result["device_udid"], "chosen-phone")
        self.write.assert_awaited_once()
        self.assertEqual(self.write.await_args.args[0], "chosen-phone")
        self.assertEqual(self.registry.status(), [])

    async def test_revisit_requires_its_own_gps_confirmation(self):
        with self.assertRaises(FinderError):
            await self.service.revisit("chosen", "a" * 32, confirmed=True)
        self.write.assert_not_awaited()

    async def test_failure_does_not_enable_profile_or_retry_action(self):
        sid = await self.prepared()
        from core.mushroom_observer import ObservationError
        self.controller.probe_candidate = AsyncMock(side_effect=ObservationError("tap_delivery_uncertain"))
        with self.assertRaises(FinderError):
            await self.service.calibration_command(sid, "probe", frame_hash="a" * 64, candidate_index=0)
        await self.service._task
        self.assertFalse(self.service.has_calibration("target_device"))
        self.assertEqual(self.registry.status(), [])
        self.controller.probe_candidate.assert_awaited_once()


class CalibrationStoreTests(unittest.TestCase):
    def test_reopen_and_corrupt_file_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profiles.json"
            store = MushroomCalibrationStore(path)
            store.save("TARGET_DEVICE", {"verified_round_trip": True})
            self.assertEqual(MushroomCalibrationStore(path).devices(), ["target_device"])
            path.write_text("broken", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "calibration_store_invalid"):
                store.save("target_device", {"x": 1})
            self.assertEqual(path.read_text(), "broken")

    def test_failed_atomic_save_is_not_reported_as_calibration_success(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MushroomCalibrationStore(Path(directory) / "profiles.json")
            with patch("core.mushroom_calibration_store.safe_write_json", return_value=False):
                with self.assertRaisesRegex(OSError, "calibration_save_failed"):
                    store.save("phone", {"x": 1})


if __name__ == "__main__":
    unittest.main()
