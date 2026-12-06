"""Real HTTP contract for user reports; isolated DB, no phone dependencies."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from api import mushrooms
from core.mushroom_session import MushroomFinderService
from core.mushroom_store import MushroomObservationStore
from security import DesktopApiSecurityMiddleware


class ReviewApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MushroomObservationStore(Path(self.tmp.name))
        self.row = self.store.append({'outcome': 'unknown', 'simulated': False,
            'evidence_source': 'phone_screenshot', 'coordinate': {'lat': 45.304513, 'lng': 11.446266},
            'pending_candidates': [{'candidate': {'type': 'electric', 'score': .778}}], 'items': []})
        self.service = MushroomFinderService(store=self.store)
        app = FastAPI()
        app.add_middleware(DesktopApiSecurityMiddleware)
        app.include_router(mushrooms.router)
        for p in (patch.object(mushrooms, 'service', self.service), patch('security.DESKTOP_TOKEN', 'review-test'), patch('security.ALLOW_INSECURE_LOCAL', False)):
            p.start(); self.addCleanup(p.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('127.0.0.1', 1234)), base_url='http://test.local', headers={'X-LocWarp-Desktop-Token': 'review-test'})

    async def asyncTearDown(self):
        await self.client.aclose()

    def body(self, **changes):
        return {'record_id': self.row['record_id'], 'status': 'confirmed', 'element': 'electric', 'confirmed': True, **changes}

    async def test_report_history_and_undo_never_promote_classifier_or_acquire_device(self):
        result = await self.client.post('/api/mushrooms/review', json=self.body())
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()['user_review']['source'], 'user')
        self.assertEqual(result.json()['user_review']['element'], 'electric')
        self.assertEqual(result.json()['outcome'], 'unknown')
        self.assertFalse(result.json()['mushroom_exact_coordinates_verified'])
        saved = (await self.client.get('/api/mushrooms/history')).json()['records'][0]
        self.assertEqual(saved['user_review'], result.json()['user_review'])
        self.assertIsNone(self.service._task); self.assertIsNone(self.service._lease)
        undone = await self.client.post('/api/mushrooms/review', json=self.body(status='unreviewed', element=None))
        self.assertIsNone(undone.json()['user_review'])
        self.assertEqual(undone.json()['pending_candidates'], self.row['pending_candidates'])

    async def test_report_requires_desktop_auth_and_strict_confirmation(self):
        response = await self.client.post('/api/mushrooms/review', json=self.body(), headers={'X-LocWarp-Desktop-Token': ''})
        self.assertEqual(response.status_code, 401)
        for body in (self.body(confirmed=1), self.body(confirmed=False), self.body(udid='phone'), self.body(lat=0), self.body(element='grey'), self.body(record_id='../file')):
            self.assertEqual((await self.client.post('/api/mushrooms/review', json=body)).status_code, 422)

    async def test_invalid_review_unknown_record_and_offline_upload_are_rejected(self):
        for body in (self.body(element=None), self.body(status='dismissed'), self.body(status='unreviewed')):
            self.assertEqual((await self.client.post('/api/mushrooms/review', json=body)).status_code, 409)
        self.assertEqual((await self.client.post('/api/mushrooms/review', json=self.body(record_id='0'*32))).status_code, 404)
        offline = self.store.append({'outcome': 'unknown', 'simulated': False, 'evidence_source': 'offline_upload', 'coordinate': {'lat': 1, 'lng': 2}})
        self.assertEqual((await self.client.post('/api/mushrooms/review', json=self.body(record_id=offline['record_id']))).status_code, 409)

    async def test_revisit_http_uses_saved_coordinate_and_one_selected_device(self):
        self.service.preflight = AsyncMock()
        self.service.write_point = AsyncMock(return_value={'gps_ack_at': 100, 'position_sequence': 1})
        body = {'record_id': self.row['record_id'], 'udid': 'selected-target_device', 'confirmed': True, 'acknowledge_gps_risk': True}
        response = await self.client.post('/api/mushrooms/revisit', json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['coordinate'], self.row['coordinate'])
        self.assertEqual(response.json()['device_udid'], 'selected-target_device')
        self.service.write_point.assert_awaited_once()
        self.assertEqual(self.service.write_point.await_args.args[0], 'selected-target_device')
        self.assertIsNone(self.service._lease)
        # Caller cannot replace the saved observation coordinate.
        rejected = await self.client.post('/api/mushrooms/revisit', json={**body, 'lat': 1, 'lng': 2})
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(self.service.write_point.await_count, 1)
        self.service._operation_busy = True
        blocked = await self.client.post('/api/mushrooms/revisit', json=body)
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(self.service.write_point.await_count, 1)
