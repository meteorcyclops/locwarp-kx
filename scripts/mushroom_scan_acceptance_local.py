"""Explicit real-device acceptance, using the production API service and GPS writer.

Requires the desktop app to be closed, the exact USB iPhone, a separate data
directory, and an existing validated calibration. Never starts a route or
joins a mushroom. Saves real frames and status for acceptance evidence.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


async def run(output, coordinates, supervised_empty_tap=False):
    import psutil
    from pymobiledevice3.usbmux import list_devices
    from core.mushroom_controller import ManagedMushroomController, TARGET_DEVICE, validate_navigation_profile
    from core.mushroom_calibration_store import MushroomCalibrationStore
    data = Path(os.environ["LOCWARP_DATA_DIR"]).resolve()
    if data == Path('/Users/USER/.locwarp') or not str(data).startswith('/Users/USER/locwarp-fixtures/work/'):
        raise RuntimeError('isolated_acceptance_directory_required')
    for process in psutil.process_iter(['exe']):
        if process.info['exe'] in {'/Applications/LocWarp.app/Contents/MacOS/locwarp', '/Applications/LocWarp.app/Contents/Resources/backend/locwarp-backend'}:
            raise RuntimeError('close_desktop_app_before_exclusive_acceptance')
    inventory = await asyncio.wait_for(list_devices(), 5)
    if not any(item.serial == TARGET_DEVICE and item.connection_type == 'USB' for item in inventory):
        raise RuntimeError('approved_target_device_usb_required')
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    import main
    from api.mushrooms import service, _store
    original = MushroomCalibrationStore('/Users/USER/.locwarp/mushrooms/calibration.json', validator=validate_navigation_profile).get(TARGET_DEVICE)
    if not original:
        raise RuntimeError('existing_validated_calibration_required')
    service.calibration_store.save(TARGET_DEVICE, original)
    _store()
    sequence = 0

    class EvidenceController(ManagedMushroomController):
        empty_tap_checked = False

        async def inspect_candidates(self, **kwargs):
            # Local, supervised negative-path acceptance only. This never
            # fabricates a detector proposal, target, score, or notification.
            if supervised_empty_tap and not self.empty_tap_checked:
                from core.mushroom_clear_map import clear_map_evidence
                from core.mushroom_controller import _manual_patch_signature, _manual_patch_distance, _map_distance
                self.empty_tap_checked = True
                context = {key: kwargs[key] for key in ('point', 'epoch', 'gps_ack_at')}
                selected, _ = await self._stable_map_frames(**context)
                if not clear_map_evidence(selected).get('valid'):
                    raise RuntimeError('supervised_clear_map_required')
                print('SUPERVISED_EMPTY_TAP: inspect the last saved real frame, then enter: tap X Y', flush=True)
                answer = await asyncio.wait_for(asyncio.to_thread(input), 90)
                parts = answer.split()
                if len(parts) != 3 or parts[0] != 'tap':
                    raise RuntimeError('supervised_tap_not_confirmed')
                x, y = map(float, parts[1:])
                if not .08 <= x <= .92 or not .18 <= y <= .70 or (.43 <= x <= .57 and y >= .47):
                    raise RuntimeError('supervised_point_outside_safe_map')
                fresh = await self._capture(**context, mode='map')
                distance = _manual_patch_distance(_manual_patch_signature(selected['image_bytes'], x, y),
                    _manual_patch_signature(fresh['image_bytes'], x, y))
                if distance is None or distance > .075 or _map_distance(selected, fresh) > .025 or not clear_map_evidence(fresh).get('valid'):
                    raise RuntimeError('supervised_map_changed')
                manual = {'index': -1, 'tap': {'x': x, 'y': y},
                    'proposal_origin': 'supervised_empty_map_acceptance', 'score': None}
                opened = await self._open_candidate(fresh, manual)
                details, result = await self._confirmed_details(opened)
                if result.get('reason') != 'candidate_tap_no_callout' or result.get('outcome') != 'unknown':
                    raise RuntimeError('supervised_empty_tap_branch_not_observed')
                returned = await self._return_to_map(details)
                proof = {'test': 'supervised_empty_map_acceptance', 'detector_hit': False,
                    'found': False, 'selected_frame': selected['frame_hash'], 'point': kwargs['point'],
                    'candidate_map_noop': details.get('candidate_map_noop'),
                    'return_frame': returned['frame_hash'], 'action_blocked': self._action_blocked}
                (output / 'supervised-empty-tap.json').write_text(json.dumps(proof, ensure_ascii=False, indent=2))
                print(json.dumps(proof, ensure_ascii=False), flush=True)
            return await super().inspect_candidates(**kwargs)

        async def _capture(self, **kwargs):
            nonlocal sequence
            frame = await super()._capture(**kwargs)
            sequence += 1
            name = f'frame-{sequence:03d}'
            (output / f'{name}.png').write_bytes(frame['image_bytes'])
            public = {k: v for k, v in frame.items() if k != 'image_bytes'}
            (output / f'{name}.json').write_text(json.dumps(public, ensure_ascii=False, indent=2))
            print(json.dumps({'frame': name, 'state': frame['screen_state'], 'view': frame.get('map_view_evidence'),
                'point': frame.get('point'), 'candidates': len(frame.get('icon_candidates', [])),
                'details': frame.get('details_evidence')}, ensure_ascii=False), flush=True)
            return frame

    service.controller_factory = lambda udid, profile=None: EvidenceController(udid, main.app_state, profile)
    dm = main.app_state.device_manager
    try:
        await asyncio.wait_for(dm.connect(TARGET_DEVICE), 60)
        await main.app_state.create_engine_for_device(TARGET_DEVICE)
        cities = [dict(id=f'acceptance-{i}', name=f'實機驗收點 {i + 1}', lat=lat, lng=lng) for i, (lat, lng) in enumerate(coordinates)]
        plan = await service.preview(cities, dict(max_cities=len(cities), max_points=len(cities), points_per_city=1,
            offset_meters=0., max_duration_seconds=600))
        await service.start(plan['plan_id'], TARGET_DEVICE, dry_run=False, confirmed=True, acknowledge_gps_risk=True,
            settle_seconds=8, max_unknown_streak=3)
        seen = None
        while service._task and not service._task.done():
            status = service.status()
            summary = {k: status[k] for k in ('state', 'reason', 'visited_count', 'found_count', 'current_point')}
            if summary != seen:
                print(json.dumps(summary, ensure_ascii=False), flush=True)
                seen = summary
            await asyncio.sleep(1)
        final = service.status()
        (output / 'final-status.json').write_text(json.dumps(final, ensure_ascii=False, indent=2))
        print(json.dumps({'final': final['state'], 'reason': final['reason'], 'visited': final['visited_count'],
            'found': final['found_count'], 'reservations': final['reservations']}, ensure_ascii=False), flush=True)
    finally:
        await service.shutdown()
        await dm.disconnect(TARGET_DEVICE, clear_location=False)
        print(json.dumps({'owned_controller_closed': True, 'explicit_gps_clear': False}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--point', nargs=2, type=float, action='append', required=True)
    parser.add_argument('--supervised-empty-tap', action='store_true',
        help='Pause on the first real map for an explicitly selected empty-map tap; never a detector/target acceptance.')
    args = parser.parse_args()
    if not 1 <= len(args.point) <= 10 or any(not -90 <= lat <= 90 or not -180 <= lng <= 180 for lat, lng in args.point):
        parser.error('one to ten valid explicitly selected coordinates required')
    asyncio.run(run(args.output_dir, args.point, args.supervised_empty_tap))
