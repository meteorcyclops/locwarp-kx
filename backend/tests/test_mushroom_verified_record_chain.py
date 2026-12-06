"""Real OCR/controller -> session -> SQLite with mocked device transport only."""
import asyncio
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import tempfile
import unittest

from core.device_automation import DeviceAutomationRegistry
from core.mushroom_controller import TARGET_DEVICE
from core.mushroom_session import MushroomFinderService
from core.mushroom_store import MushroomObservationStore
import test_mushroom_controller as controller_fixture


class VerifiedRecordChainTests(unittest.IsolatedAsyncioTestCase):
    async def run_chain(self, *, poison=False, stop_after_report=False, slow_return=False, promote_evidence=False, missing_proof=False):
        harness=controller_fixture.MushroomControllerTests()
        harness.setUp()
        # A borrowed IsolatedAsyncioTestCase has no initialized asyncio runner,
        # so its doCleanups cannot execute patch.stop. Own the patches with a
        # synchronous stack and restore globals before this helper returns.
        with ExitStack() as patches:
            harness.addCleanup=patches.callback
            images=harness.images
            controller, _, device=harness._controller(
                [images[0],images[3],images[3],images[1],images[1],images[2],images[2]],
                [harness._screen(),harness._screen(),harness._screen(),
                 harness._screen(details=True),harness._screen(details=True),
                 harness._screen(),harness._screen()],profile=controller_fixture._profile(calibrated=True))
            if slow_return:
                raw_clock=controller._clock
                delay=[0.]
                controller._clock=lambda: raw_clock()+delay[0]
                async def delayed_back(*args):
                    if device.tap_normalized.await_count==2:
                        delay[0]+=6.
                device.tap_normalized.side_effect=delayed_back
            temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
            store=MushroomObservationStore(Path(temporary.name)/'history')
            registry=DeviceAutomationRegistry()
            async def write(*args):
                return {'gps_ack_at':controller._clock(),'position_sequence':7}
            service=MushroomFinderService(registry=registry,store=store,clock=controller._clock,
                preflight=AsyncMock(),write_point=write)
            await service.preview([{'id':'origin','name':'Origin','lat':25.,'lng':121.}],
                {'max_cities':1,'max_points':1,'points_per_city':1})
            service._session_id='owned-session';service._udid=TARGET_DEVICE;service._dry_run=False
            service._lease=registry.acquire(TARGET_DEVICE);service._sleep=AsyncMock()
            reports=[]
            async def inspect(**kwargs):
                report=await controller.inspect_candidates(**kwargs)
                self.assertEqual(report['result']['outcome'],'found')
                if poison:
                    report=deepcopy(report)
                    report['result'].update(session_id='wrong-session',point_id='wrong-point',
                        device_udid='wrong-device',coordinate={'lat':1.,'lng':2.},
                        coordinate_basis='mushroom_exact_location',simulated=True,
                        evidence_source='synthetic_fixture',observed_at=1.,
                        gps_ack_at=1.,position_sequence=999,location_epoch=999,
                        search_mode='radar',city_id='wrong-city',city_name='Wrong',
                        navigation_roundtrip_verified=False,map_detail_binding_verified=False,
                        screenshot_hash='wrong-image')
                if promote_evidence:
                    report=deepcopy(report)
                    report['evidence'].update(outcome='found',reason='false-evidence-found',
                        items=deepcopy(report['result']['items']),density_count=99)
                    report['result'].update(outcome='unknown',reason='candidate_details_unverified',
                        items=[],density_count=None)
                if missing_proof:
                    report=deepcopy(report)
                    report['result'].update(outcome='unknown',reason='candidate_details_unverified',items=[])
                    for key in ('navigation_roundtrip_verified','map_navigation_verified',
                                'radar_observation_verified','map_detail_binding_verified',
                                'map_callout_binding_verified','classification_capture',
                                'return_capture','selected_capture','candidate_inspections'):
                        report['evidence'].pop(key,None)
                        report['result'][key]=True
                    report['result']['pending_candidates']=[{'reason':'diagnostic-clue'}]
                reports.append(report)
                if stop_after_report:
                    service._stop.set()
                return report
            class Observer:
                check=controller.check
                inspect_candidates=staticmethod(inspect)
                @property
                def _action_blocked(self):return controller._action_blocked
            async with controller:
                try:
                    if stop_after_report:
                        with self.assertRaises(asyncio.CancelledError):
                            await service._run_points(service._plan,Observer(),0,3)
                    else:
                        await service._run_points(service._plan,Observer(),0,3)
                finally:
                    registry.release(TARGET_DEVICE,service._lease)
            return service,store,reports[0],device

    async def test_real_confirmed_screenshot_time_survives_publication(self):
        service,store,report,device=await self.run_chain()
        saved=store.list_records()[0]
        self.assertEqual(saved,service._results[0])
        self.assertEqual(saved['observed_at'],report['evidence']['captured_at'])
        self.assertEqual(saved['outcome'],'found')
        self.assertEqual(saved['items'][0]['size'],'large')
        self.assertEqual(saved['items'][0]['type'],'fire')
        self.assertEqual(store.evidence_path(saved['record_id']).read_bytes(),report['image_bytes'])
        self.assertEqual(device.tap_normalized.await_count,2)

    async def test_nested_classifier_metadata_cannot_change_observation_owner_or_location(self):
        service,store,report,_=await self.run_chain(poison=True)
        self.assertEqual(len(store.list_records()),1)  # Cannot disguise live evidence as simulated.
        saved=store.list_records()[0]
        point=service._plan['points'][0]
        self.assertEqual(saved['session_id'],'owned-session')
        self.assertEqual(saved['point_id'],point['id'])
        self.assertEqual(saved['device_udid'],TARGET_DEVICE)
        self.assertEqual(saved['coordinate'],{'lat':point['lat'],'lng':point['lng']})
        self.assertEqual(saved['coordinate_basis'],'backend_gps_ack_observation_point')
        self.assertEqual(saved['observed_at'],report['evidence']['captured_at'])
        self.assertEqual(saved['gps_ack_at'],report['evidence']['gps_ack_at'])
        self.assertEqual(saved['position_sequence'],7)
        self.assertEqual(saved['location_epoch'],1)
        self.assertEqual(saved['search_mode'],'verified')
        self.assertTrue(saved['navigation_roundtrip_verified'])
        self.assertTrue(saved['map_detail_binding_verified'])
        self.assertEqual(saved['screenshot_hash'],report['evidence']['screenshot_hash'])
        self.assertEqual(saved['evidence_source'],'phone_screenshot')
        self.assertFalse(saved['simulated'])

    async def test_stop_after_completed_confirmation_cannot_publish_late_found(self):
        service,store,report,device=await self.run_chain(stop_after_report=True,slow_return=True)
        self.assertEqual(report['result']['outcome'],'found')
        self.assertEqual(service._results,[])
        self.assertEqual(store.list_records(),[])
        self.assertEqual(device.tap_normalized.await_count,2)

    async def test_slow_safe_return_preserves_old_confirmed_image_and_capture_time(self):
        service,store,report,device=await self.run_chain(slow_return=True)
        saved=store.list_records()[0]
        self.assertEqual(saved['outcome'],'found')
        self.assertEqual(saved['observed_at'],report['evidence']['captured_at'])
        self.assertGreater(saved['return_captured_at']-saved['observed_at'],5.)
        self.assertEqual(store.evidence_path(saved['record_id']).read_bytes(),report['image_bytes'])
        self.assertEqual(device.tap_normalized.await_count,2)

    async def test_evidence_payload_cannot_promote_classifier_unknown_to_found(self):
        service,store,report,_=await self.run_chain(promote_evidence=True)
        saved=store.list_records()[0]
        self.assertEqual(saved['outcome'],'unknown')
        self.assertEqual(saved['items'],[])
        self.assertEqual(saved['reason'],'candidate_details_unverified')
        self.assertIsNone(saved['density_count'])

    async def test_missing_evidence_never_falls_back_to_classifier_proof_flags(self):
        service,store,report,_=await self.run_chain(missing_proof=True)
        saved=store.list_records()[0]
        self.assertEqual(saved['outcome'],'unknown')
        for key in ('navigation_roundtrip_verified','map_navigation_verified',
                    'radar_observation_verified','map_detail_binding_verified',
                    'map_callout_binding_verified','classification_capture',
                    'return_capture','selected_capture','candidate_inspections'):
            self.assertNotIn(key,saved)
        self.assertEqual(saved['pending_candidates'],[{'reason':'diagnostic-clue'}])

    async def test_transport_patches_are_restored_before_helper_returns(self):
        import core.mushroom_controller as module
        before=(module.image_metadata,module.inspect_screen,module.run_image_ocr)
        await self.run_chain()
        after=(module.image_metadata,module.inspect_screen,module.run_image_ocr)
        for original,current in zip(before,after):
            self.assertIs(current,original)
