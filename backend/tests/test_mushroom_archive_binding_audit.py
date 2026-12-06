"""Adversarial edits of a real controller report; no phone transport."""
from copy import deepcopy
import unittest

import test_mushroom_verified_record_chain as verified_chain
from core.mushroom_verification_evidence import verified_archive_is_bound


class ArchiveBindingAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_return_evidence_cannot_be_rebound_or_refreshed(self):
        service, _, report, _ = await verified_chain.VerifiedRecordChainTests.run_chain(self, slow_return=True)
        evidence = report['evidence']
        arguments = dict(udid=service._udid, epoch=service._epoch,
                         ack_at=evidence['gps_ack_at'], started_at=evidence['gps_ack_at'], now=service.clock())
        self.assertTrue(verified_archive_is_bound(report, **arguments))
        cases = [
            ('missing classification', lambda r: r['evidence'].pop('classification_capture')),
            ('unverified return', lambda r: r['evidence'].update(navigation_roundtrip_verified=False)),
            ('foreign return device', lambda r: r['evidence']['return_capture'].update(device_udid='other-phone')),
            ('foreign return epoch', lambda r: r['evidence']['return_capture'].update(location_epoch=service._epoch + 1)),
            ('foreign ACK', lambda r: r['evidence']['return_capture'].update(gps_ack_at=evidence['gps_ack_at'] + 1)),
            ('missing return analysis time', lambda r: r['evidence']['return_capture'].pop('analysis_finished_at')),
            ('analysis after verification', lambda r: r['evidence']['return_capture'].update(analysis_finished_at=arguments['now'] + 1)),
            ('wrong PNG bytes', lambda r: r.update(image_bytes=b'another screenshot')),
            ('wrong selected evidence', lambda r: r['evidence']['selected_capture'].update(checked_at=0)),
            ('missing title agreement', lambda r: r['evidence'].update(candidate_inspections=[])),
            ('changed classification', lambda r: r['result'].update(items=[{'type': 'water', 'size': 'large'}])),
            ('unknown is not found', lambda r: r['result'].update(outcome='unknown')),
        ]
        for label, mutate in cases:
            with self.subTest(label=label):
                edited = deepcopy(report)
                mutate(edited)
                self.assertFalse(verified_archive_is_bound(edited, **arguments))
        # The old detail remains archival only: a stale return or a new report
        # cannot reuse it by retaining the original epoch and ACK.
        self.assertFalse(verified_archive_is_bound(report, **{**arguments, 'now': arguments['now'] + 6.}))
        self.assertFalse(verified_archive_is_bound(report, **{
            **arguments, 'started_at': evidence['classification_capture']['captured_at'] + .01}))
        edited = deepcopy(report)
        classified = edited['evidence']['classification_capture']
        classified['checked_at'] = classified['captured_at'] + 6.
        edited['evidence']['selected_capture'] = deepcopy(classified)
        self.assertFalse(verified_archive_is_bound(edited, **arguments))
        edited = deepcopy(report)
        returned = edited['evidence']['return_capture']
        for key in ('captured_at', 'analysis_finished_at', 'checked_at'):
            returned[key] += 40.
        edited['evidence']['return_captured_at'] = returned['captured_at']
        self.assertFalse(verified_archive_is_bound(edited, **{**arguments, 'now': arguments['now'] + 40.}))

    async def test_stop_after_slow_return_does_not_publish_archived_found(self):
        _, store, report, _ = await verified_chain.VerifiedRecordChainTests.run_chain(
            self, slow_return=True, stop_after_report=True)
        self.assertEqual(report['result']['outcome'], 'found')
        self.assertEqual(store.list_records(), [])
