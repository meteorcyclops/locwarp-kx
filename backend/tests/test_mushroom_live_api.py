"""Actual ASGI routes, injected hardware and private storage only."""
import io
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from PIL import Image

from api import mushrooms
from core.mushroom_store import MushroomObservationStore
from core.mushroom_session import MushroomFinderService
from security import DesktopApiSecurityMiddleware


class LiveApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = MushroomObservationStore(Path(self.directory.name) / "observations")
        self.service = MushroomFinderService(store=self.store)
        app = FastAPI()
        app.add_middleware(DesktopApiSecurityMiddleware)
        app.include_router(mushrooms.router)
        self.patches = [patch.object(mushrooms, "service", self.service),
            patch("security.DESKTOP_TOKEN", "local-test-only"), patch("security.ALLOW_INSECURE_LOCAL", False)]
        for active in self.patches:
            active.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url="http://test.local", headers={"X-LocWarp-Desktop-Token": "local-test-only"})

    async def asyncTearDown(self):
        await self.client.aclose()
        for active in reversed(self.patches):
            active.stop()

    async def test_frame_and_history_require_desktop_auth(self):
        for path in ("history", "frame/owned", "evidence/" + "a" * 32):
            response = await self.client.get("/api/mushrooms/" + path,
                headers={"X-LocWarp-Desktop-Token": ""})
            self.assertEqual(response.status_code, 401)

    async def test_radar_http_start_does_not_require_gesture_calibration(self):
        self.service.start = AsyncMock(return_value={"state": "starting"})
        with patch.object(self.service, "has_calibration", return_value=False):
            response = await self.client.post("/api/mushrooms/start", json={
                "plan_id": "private-plan", "udid": "target_device", "dry_run": False,
                "confirmed": True, "acknowledge_gps_risk": True, "search_mode": "radar"})
        self.assertEqual(response.status_code, 200, response.text)
        self.service.start.assert_awaited_once()
        self.assertEqual(self.service.start.call_args.kwargs["search_mode"], "radar")

    async def test_verified_http_start_still_requires_gesture_calibration(self):
        self.service.start = AsyncMock(return_value={"state": "starting"})
        with patch.object(self.service, "has_calibration", return_value=False):
            response = await self.client.post("/api/mushrooms/start", json={
                "plan_id": "private-plan", "udid": "target_device", "dry_run": False,
                "confirmed": True, "acknowledge_gps_risk": True, "search_mode": "verified"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "map_navigation_not_calibrated")
        self.service.start.assert_not_awaited()

    async def test_label_http_start_requires_gesture_calibration_like_verified(self):
        self.service.start = AsyncMock(return_value={"state": "starting"})
        body = {"plan_id": "private-plan", "udid": "target_device", "dry_run": False,
                "confirmed": True, "acknowledge_gps_risk": True, "search_mode": "label"}
        with patch.object(self.service, "has_calibration", return_value=False):
            response = await self.client.post("/api/mushrooms/start", json=body)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "map_navigation_not_calibrated")
        with patch.object(self.service, "has_calibration", return_value=True):
            response = await self.client.post("/api/mushrooms/start", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.service.start.call_args.kwargs["search_mode"], "label")

    async def test_actual_quick_start_defaults_pass_the_preview_http_schema(self):
        # Read the real frontend constants, not a hand-maintained 20-city mock.
        source = (Path(__file__).parents[2] / 'frontend/src/services/mushroomQuickStart.ts').read_text()
        def option(name):
            match = re.search(rf'const {name} = (\d+)\b', source)
            self.assertIsNotNone(match, name)
            return int(match.group(1))
        maximum = option('MAX_CITIES')
        body = {'cities': [{'name': f'City {i}', 'lat': 25.0 + i / 300, 'lng': 121.0}
                           for i in range(maximum)], 'options': {
            'max_cities': maximum, 'max_points': option('DEFAULT_MAX_POINTS'),
            'points_per_city': option('POINTS_PER_CITY'), 'offset_meters': option('OFFSET_METERS'),
            'max_duration_seconds': option('DEFAULT_MINUTES') * 60}}
        response = await self.client.post('/api/mushrooms/preview', json=body)
        self.assertEqual(response.status_code, 200, response.text)
        plan = response.json()
        self.assertEqual(len(plan['cities']), maximum)
        self.assertEqual(plan['limits']['max_cities'], maximum)
        self.assertLessEqual(len(plan['points']), option('DEFAULT_MAX_POINTS'))
        self.assertEqual(plan['points'][0]['lat'], body['cities'][0]['lat'])
        self.assertIsNone(self.service._task)
        self.assertFalse(self.service.status()['running'])
        self.assertIsNone(self.service._lease)
        # The 100-city cap remains strict; widening it is not part of this fix.
        for invalid in (101, 0, True, '100'):
            body['options']['max_cities'] = invalid
            rejected = await self.client.post('/api/mushrooms/preview', json=body)
            self.assertEqual(rejected.status_code, 422, rejected.text)

    async def test_calibration_commands_are_strict_and_not_a_raw_profile_endpoint(self):
        for payload in ({"udid": "phone", "confirmed": True, "profile": {"calibrated": True}},
                        {"udid": "phone", "confirmed": 1}):
            response = await self.client.post("/api/mushrooms/prepare", json=payload)
            self.assertEqual(response.status_code, 422)
        response = await self.client.post("/api/mushrooms/calibration/return", json={
            "session_id": "x", "frame_hash": "a" * 64, "x": True, "y": .9, "confirmed": True})
        self.assertEqual(response.status_code, 422)

    async def test_prepare_does_not_accept_coordinate_or_gps_command(self):
        prepare = AsyncMock(return_value={"state": "starting"})
        self.service.prepare = prepare
        response = await self.client.post("/api/mushrooms/prepare", json={"udid": "selected", "confirmed": True})
        self.assertEqual(response.status_code, 200)
        prepare.assert_awaited_once_with(udid="selected", confirmed=True)
        response = await self.client.post("/api/mushrooms/prepare", json={
            "udid": "selected", "confirmed": True, "lat": 25., "lng": 121.})
        self.assertEqual(response.status_code, 422)

    async def test_history_persists_evidence_with_no_local_path_exposure(self):
        image = io.BytesIO()
        Image.new("RGB", (100, 100), "green").save(image, "PNG")
        record = self.store.append({"outcome": "found", "simulated": False, "evidence_source": "phone_screenshot",
            "coordinate": {"lat": 25., "lng": 121.}, "observed_at": 100., "items": []}, image_bytes=image.getvalue())
        history = await self.client.get("/api/mushrooms/history")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json()["records"][0]["record_id"], record["record_id"])
        self.assertNotIn(self.directory.name, history.text)
        evidence = await self.client.get("/api/mushrooms/evidence/" + record["record_id"])
        self.assertEqual(evidence.status_code, 200)
        self.assertEqual(evidence.content, image.getvalue())
        self.assertEqual(evidence.headers["cache-control"], "no-store")
        self.assertEqual((await self.client.get("/api/mushrooms/history?limit=99999")).status_code, 422)

    async def test_revisit_is_explicitly_device_scoped(self):
        operation = AsyncMock(return_value={"device_udid": "selected"})
        self.service.revisit = operation
        body = {"udid": "selected", "record_id": "a" * 32, "confirmed": True, "acknowledge_gps_risk": True}
        response = await self.client.post("/api/mushrooms/revisit", json=body)
        self.assertEqual(response.status_code, 200)
        operation.assert_awaited_once_with(**body)
        body["record_id"] = "../settings.json"
        self.assertEqual((await self.client.post("/api/mushrooms/revisit", json=body)).status_code, 422)

    async def test_restore_checkpoint_only_loads_plan_no_start(self):
        plan = await self.service.preview([{"id": "city", "name": "城市", "lat": 25., "lng": 121.}])
        self.store.append({"session_id": "old", "point_id": "city:seed", "simulated": False,
            "outcome": "unknown", "items": [], "observed_at": 100., "coordinate": {"lat": 25., "lng": 121.}})
        self.store.save_checkpoint({"plan": plan, "session_id": "old", "automatic_resume": False})
        response = await self.client.post("/api/mushrooms/restore-plan", json={"confirmed": True})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["state"], "preview_ready")
        self.assertFalse(body["running"])
        self.assertEqual(body["resume_visited_count"], 1)
        self.assertIsNone(self.service._task)


if __name__ == "__main__":
    unittest.main()
