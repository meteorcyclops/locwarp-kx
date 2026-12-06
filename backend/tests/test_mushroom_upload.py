"""ASGI-only upload/API checks. No lifespan, phone, GPS, WDA or public query."""
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from api import mushrooms
from core.mushroom_observer import MAX_IMAGE_BYTES, ObservationError
from security import DesktopApiSecurityMiddleware


def fixture_observation():
    return {'screenshot_hash': 'fixture-only', 'width': 869, 'height': 1884,
            'icon_detection': {'screen_state': 'map', 'outcome': 'unknown',
                'reason': 'icon_candidates_require_detail_confirmation',
                'reference_only': True, 'elapsed_ms': 9,
                'candidates': [{'type': 'fire', 'score': .9,
                    'bbox': {'x': .4, 'y': .4, 'width': .1, 'height': .1},
                    'size_verified': False}]}}


class MushroomUploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = FastAPI()
        app.add_middleware(DesktopApiSecurityMiddleware)
        app.include_router(mushrooms.router)
        self.token = patch('security.DESKTOP_TOKEN', 'mushroom-unit-token')
        self.insecure = patch('security.ALLOW_INSECURE_LOCAL', False)
        self.token.start(); self.insecure.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(
            app=app, client=('127.0.0.1', 1234)), base_url='http://test.local',
            headers={'X-LocWarp-Desktop-Token': 'mushroom-unit-token'})

    async def asyncTearDown(self):
        await self.client.aclose()
        self.token.stop(); self.insecure.stop()

    async def upload(self, url='/api/mushrooms/inspect?mode=map', content=b'fixture'):
        return await self.client.post(url, content=content, headers={'Content-Type': 'image/jpeg'})

    async def test_missing_token_cannot_reach_detector(self):
        with patch.object(mushrooms, 'inspect_screen', AsyncMock()) as detector:
            response = await self.client.post('/api/mushrooms/inspect', content=b'fixture',
                headers={'Content-Type': 'image/jpeg', 'X-LocWarp-Desktop-Token': ''})
        self.assertEqual(response.status_code, 401)
        detector.assert_not_awaited()

    async def test_map_mode_returns_candidates_never_verified_size_or_coordinates(self):
        with patch.object(mushrooms, 'inspect_screen', AsyncMock(return_value=fixture_observation())) as detector:
            response = await self.upload('/api/mushrooms/inspect?mode=map&lat=45.38&lng=11.38')
        self.assertEqual(response.status_code, 200, response.text)
        detector.assert_awaited_once_with(b'fixture', mode='map')
        body = response.json()
        self.assertEqual(body['outcome'], 'unknown')
        self.assertFalse(body['icon_candidates'][0]['size_verified'])
        self.assertFalse(body['mushroom_exact_coordinates_verified'])
        self.assertFalse(body['game_location_verified'])
        self.assertEqual(body['coordinate_basis'], 'user_supplied_unverified')

    async def test_bad_modes_and_coordinates_fail_before_detection(self):
        for query in ('mode=tap', 'mode=map&lat=91&lng=0',
                      'mode=map&lat=nan&lng=0', 'mode=map&lat=1'):
            with self.subTest(query=query), patch.object(mushrooms, 'inspect_screen', AsyncMock()) as detector:
                response = await self.upload('/api/mushrooms/inspect?' + query)
                self.assertEqual(response.status_code, 422)
                detector.assert_not_awaited()

    async def test_wrong_content_type_and_oversized_body_fail_before_detection(self):
        with patch.object(mushrooms, 'inspect_screen', AsyncMock()) as detector:
            wrong = await self.client.post('/api/mushrooms/inspect', content=b'{}',
                headers={'Content-Type': 'application/json'})
            large = await self.upload(content=b'x' * (MAX_IMAGE_BYTES + 1))
        self.assertEqual(wrong.status_code, 415)
        self.assertEqual(large.status_code, 413)
        detector.assert_not_awaited()

    async def test_concurrent_upload_fails_closed(self):
        async with mushrooms._image_lock:
            with patch.object(mushrooms, 'inspect_screen', AsyncMock()) as detector:
                response = await self.upload()
        self.assertEqual(response.status_code, 409)
        detector.assert_not_awaited()

    async def test_invalid_image_and_missing_helper_are_closed_errors(self):
        for code, expected in [('image_format_invalid', 422), ('icon_profiles_unavailable', 503)]:
            with self.subTest(code=code), patch.object(mushrooms, 'inspect_screen',
                    AsyncMock(side_effect=ObservationError(code))):
                response = await self.upload()
                self.assertEqual(response.status_code, expected)
                self.assertEqual(response.json()['detail']['code'], code)

    async def test_live_start_is_rejected_before_any_service_adapter(self):
        with patch.object(mushrooms.service, 'start', AsyncMock()) as start:
            response = await self.client.post('/api/mushrooms/start', json={
                'plan_id': 'fixture', 'confirmed': True, 'dry_run': False,
                'acknowledge_gps_risk': True, 'udid': 'fixture-phone'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['detail']['code'], 'map_navigation_not_calibrated')
        start.assert_not_awaited()
