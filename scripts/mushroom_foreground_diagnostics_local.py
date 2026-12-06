"""Bounded USB foreground diagnostics: no GPS, taps, or app activation."""
import argparse
import asyncio
import json
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))


async def run(output):
    import psutil
    from pymobiledevice3.usbmux import list_devices
    from core.mushroom_controller import ManagedMushroomController, TARGET_DEVICE
    if any(p.info['exe'] in {'/Applications/LocWarp.app/Contents/MacOS/locwarp',
            '/Applications/LocWarp.app/Contents/Resources/backend/locwarp-backend'} for p in psutil.process_iter(['exe'])):
        raise RuntimeError('close_desktop_app_before_exclusive_diagnostics')
    devices = await asyncio.wait_for(list_devices(), 5)
    if not any(d.serial == TARGET_DEVICE and d.connection_type == 'USB' for d in devices):
        raise RuntimeError('approved_target_device_usb_required')
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    connection = SimpleNamespace(udid=TARGET_DEVICE, connection_type='USB')
    state = SimpleNamespace(device_manager=SimpleNamespace(
        _connection_for=lambda udid: connection if udid == TARGET_DEVICE else None))
    controller = ManagedMushroomController(TARGET_DEVICE, state)
    samples = []
    try:
        async with asyncio.timeout(90), controller:
            for index in range(15):
                sample = await controller._foreground_snapshot()
                sample['timing'] = 'periodic_read_only_sample'
                sample['index'] = index
                try:
                    await controller.check()
                    sample['check'] = 'game_verified'
                    if index in (0, 7, 14):
                        frame = await controller.prepare_frame()
                        (output / f'frame-{index:02d}.png').write_bytes(frame['image_bytes'])
                        sample['frame_hash'] = frame['frame_hash']
                        sample['screen_state'] = frame['screen_state']
                except Exception as exc:
                    sample['check'] = str(exc)
                sample['diagnostics'] = deepcopy(controller.diagnostics)
                samples.append(sample)
                print(json.dumps(sample, ensure_ascii=False), flush=True)
                await asyncio.sleep(1.)
    finally:
        report = {'samples': samples, 'diagnostics': controller.diagnostics,
            'cleanup_verified': controller.cleanup_verified, 'gps_writes': 0, 'taps': 0, 'app_activation': 0}
        (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({'finished': True, 'samples': len(samples), 'cleanup_verified': controller.cleanup_verified,
            'gps_writes': 0, 'taps': 0, 'app_activation': 0}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run(args.output_dir))
