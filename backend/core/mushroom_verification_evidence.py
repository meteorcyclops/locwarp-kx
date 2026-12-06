"""Validate an archived confirmed screenshot after a slower safe map return.

This grants permission to save existing evidence only. It never refreshes a
frame's timestamp or authorizes a device action.
"""
import hashlib
import math
from collections.abc import Mapping

from core.mushroom_probe import MAX_PHONE_FRAME_AGE_SECONDS


def verified_archive_is_bound(report, *, udid, epoch, ack_at, started_at, now):
    def finite(value):
        try:
            return type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            return False
    def same_device(value):
        return isinstance(value, str) and bool(value) and value.casefold() == udid.casefold()
    def valid_hash(value):
        return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)
    if (not isinstance(report, Mapping) or not isinstance(udid, str) or not udid
            or type(epoch) is not int):
        return False
    evidence, result = report.get('evidence', {}), report.get('result', {})
    if not isinstance(evidence, Mapping) or not isinstance(result, Mapping):
        return False
    classified, returned = evidence.get('classification_capture'), evidence.get('return_capture')
    if (result.get('outcome') != 'found' or evidence.get('navigation_roundtrip_verified') is not True
            or not isinstance(classified, Mapping) or not isinstance(returned, Mapping)
            or classified != evidence.get('selected_capture')
            or not all(finite(v) for v in (ack_at, started_at, now))):
        return False
    if not ack_at <= started_at <= now:
        return False
    for capture in (classified, returned):
        stamp, checked = capture.get('captured_at'), capture.get('checked_at')
        analyzed = capture.get('analysis_finished_at')
        if (not all(finite(v) for v in (stamp, checked, analyzed)) or not same_device(capture.get('device_udid'))
                or type(capture.get('location_epoch')) is not int or capture['location_epoch'] != epoch
                or capture.get('gps_ack_at') != ack_at or type(capture.get('gps_ack_at')) is bool
                or not valid_hash(capture.get('frame_hash'))
                or capture.get('screenshot_hash') != capture['frame_hash']
                or not max(ack_at, started_at) <= stamp <= analyzed <= checked <= now
                or checked - stamp > MAX_PHONE_FRAME_AGE_SECONDS):
            return False
    if (classified['captured_at'] != evidence.get('captured_at')
            or classified['frame_hash'] != evidence.get('screenshot_hash')
            or returned['frame_hash'] != evidence.get('return_frame_hash')
            or returned['captured_at'] != evidence.get('return_captured_at')
            or classified['checked_at'] > returned['captured_at']
            or now - returned['captured_at'] > MAX_PHONE_FRAME_AGE_SECONDS
            or now - classified['captured_at'] > 45.):
        return False
    image = report.get('image_bytes')
    if not isinstance(image, bytes) or hashlib.sha256(image).hexdigest() != classified['frame_hash']:
        return False
    entries = evidence.get('candidate_inspections')
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get('details_frame_hash') != classified['frame_hash']:
            continue
        agreement = entry.get('title_agreement') or {}
        if not isinstance(agreement, Mapping) or not isinstance(entry.get('result'), Mapping):
            continue
        times, hashes = agreement.get('captured_at'), agreement.get('frame_hashes')
        first_checked = agreement.get('first_checked_at')
        if (entry.get('navigation_roundtrip_verified') is True
                and entry.get('result', {}).get('outcome') == 'found'
                and entry.get('result', {}).get('items') == result.get('items')
                and agreement.get('verified') is True and agreement.get('agreement_count') == 2
                and isinstance(times, list) and len(times) == 2 and all(finite(v) for v in times)
                and isinstance(hashes, list) and len(hashes) == 2 and all(valid_hash(v) for v in hashes)
                and hashes[1] == classified['frame_hash'] and times[1] == classified['captured_at']
                and finite(first_checked) and max(ack_at, started_at) <= times[0] <= first_checked <= times[1]
                and times[0] < times[1] and first_checked - times[0] <= MAX_PHONE_FRAME_AGE_SECONDS):
            return True
    return False
