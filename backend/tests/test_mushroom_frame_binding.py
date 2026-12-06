"""Mock-only provenance regression; no app/device/position adapters are used."""
import copy
import unittest
from unittest.mock import AsyncMock, Mock, patch

from core.mushroom_observer import ObservationError
from core.mushroom_session import MushroomFinderService


def frame(stamp=995.0):
    return {"device_udid":"DEVICE", "location_epoch":4, "captured_at":stamp,
            "ocr":{}, "screenshot_hash":str(stamp),
            "context":{"source":"phone", "device_udid":"DEVICE", "expected_udid":"DEVICE",
                       "location_epoch":4, "expected_epoch":4, "captured_at":stamp,
                       "gps_ack_at":990.0, "app_verified":True}}


class FrameBindingTests(unittest.IsolatedAsyncioTestCase):
    def service(self):
        classifier = Mock(return_value={"outcome":"found", "screen_state":"mushroom_details",
                                       "items":[{"size":"large","type":"red"}]})
        service = MushroomFinderService(classifier=classifier, clock=lambda:1000.0)
        service._udid, service._epoch, service._dry_run = "device", 4, False
        service._sleep = AsyncMock()
        return service, classifier

    async def rejected(self, item, ack=990.0):
        service, classifier = self.service()
        observer = Mock(observe=AsyncMock(return_value=item))
        with self.assertRaisesRegex(ObservationError, '^frame_binding_unverified$'):
            await service._observe(observer, {}, ack, 0)
        classifier.assert_not_called()

    async def test_valid_evidence_is_not_rewritten(self):
        service, classifier = self.service()
        items = [frame(), frame(996.0)]
        original = copy.deepcopy(items)
        observer = Mock(observe=AsyncMock(side_effect=items))
        result, evidence = await service._observe(observer, {}, 990.0, 0)
        self.assertEqual(result['outcome'], 'found')
        self.assertEqual(evidence['captured_at'], 996.0)
        self.assertEqual(items, original)
        for call, item in zip(classifier.call_args_list, original):
            self.assertEqual(call.kwargs['context'], item['context'])

    async def test_each_context_field_is_checked_before_classification(self):
        cases = [('source','offline'), ('device_udid','other'), ('expected_udid','other'),
                 ('location_epoch',3), ('expected_epoch',3), ('location_epoch',4.0),
                 ('expected_epoch',True), ('gps_ack_at',989.0), ('captured_at',994.0),
                 ('device_udid',123), ('expected_udid',None), ('app_verified',False),
                 ('app_verified',1)]
        for key,value in cases:
            with self.subTest(key=key,value=value):
                item=frame(); item['context'][key]=value
                await self.rejected(item)
        for key in frame()['context']:
            with self.subTest(missing=key):
                item=frame(); del item['context'][key]
                await self.rejected(item)

    async def test_malformed_outer_or_context_is_rejected(self):
        for context in (None, [], 'phone'):
            item=frame(); item['context']=context
            await self.rejected(item)
        for key,value in [('device_udid',None),('device_udid','other'),
                          ('location_epoch',4.0),('location_epoch',True)]:
            item=frame(); item[key]=value
            await self.rejected(item)
        await self.rejected(None)

    async def test_timestamp_types_bounds_and_nonfinite_values(self):
        for bad in (True, '995', float('nan'), float('inf'), 10**400,
                    980.0, 994.0, 994.999, 1001.0):
            with self.subTest(stamp=repr(bad)[:30]):
                item=frame(bad)
                await self.rejected(item)
        for bad in (True, None, float('nan'), float('inf'), 10**400, 996.0):
            with self.subTest(ack=repr(bad)[:30]):
                item=frame(); item['context']['gps_ack_at']=bad
                await self.rejected(item, bad)

    async def test_repeated_capture_time_cannot_be_stable_found(self):
        service, _ = self.service()
        observer = Mock(observe=AsyncMock(side_effect=[frame(),frame()]))
        result, _ = await service._observe(observer, {}, 990.0, 0)
        self.assertEqual(result['outcome'], 'unknown')
        self.assertEqual(result['reason'], 'screen_not_stable')


class HistoryBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_unverified_game_location_cannot_be_density_history(self):
        service = MushroomFinderService()
        bound = {'simulated': False, 'game_location_verified': True, 'point_id': 'bound'}
        service._results = [bound, {'simulated': False, 'game_location_verified': False},
                            {'simulated': False}, {'simulated': True, 'game_location_verified': True}]
        with patch('core.mushroom_session.preview_plan', return_value={'plan_id': 'fixture'}) as planner:
            await service.preview([{'name':'fixture','lat':25.0,'lng':121.0}])
        self.assertEqual(planner.call_args.args[2], [bound])


if __name__ == '__main__':
    unittest.main()
