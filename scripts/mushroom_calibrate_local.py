"""Supervised, non-GPS acceptance of the same controller used by LocWarp.

Starts an owned WDA session on the physically connected iPhone. Commands are
limited to screenshot, candidate details, a verified return button, and stop.
There are deliberately no location, planting, join, or purchase primitives.
"""
import argparse
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.mushroom_controller import ManagedMushroomController, TARGET_DEVICE
from core.mushroom_calibration_store import MushroomCalibrationStore
from core.mushroom_controller import validate_navigation_profile


async def run(output):
    from pymobiledevice3.usbmux import list_devices
    inventory = await asyncio.wait_for(list_devices(), 5)
    present = any(item.serial == TARGET_DEVICE and item.connection_type == "USB" for item in inventory)
    if not present:
        raise RuntimeError("approved_target_device_usb_required")
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    connection = SimpleNamespace(udid=TARGET_DEVICE, connection_type="USB")
    app_state = SimpleNamespace(device_manager=SimpleNamespace(
        _connection_for=lambda udid: connection if udid == TARGET_DEVICE else None))
    sequence = 0

    def publish(frame):
        nonlocal sequence
        sequence += 1
        name = f"frame-{sequence:02d}"
        data = frame["image_bytes"]
        path = output / f"{name}.png"
        path.write_bytes(data)
        public = {key: value for key, value in frame.items() if key != "image_bytes"}
        (output / f"{name}.json").write_text(json.dumps(public, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"frame": str(path), "state": frame.get("screen_state"),
                          "frame_hash": frame.get("screenshot_hash", frame.get("frame_hash")),
                          "candidates": frame.get("icon_candidates", frame.get("icon_detection", {}).get("candidates", []))}, ensure_ascii=False), flush=True)

    controller = ManagedMushroomController(TARGET_DEVICE, app_state)
    try:
        async with asyncio.timeout(600), controller:
            publish(await controller.prepare_frame())
            while True:
                raw = await asyncio.to_thread(sys.stdin.readline)
                if not raw:
                    break
                command = json.loads(raw)
                action = command.pop("action")
                if action == "stop":
                    break
                if action == "refresh":
                    publish(await controller.prepare_frame())
                elif action in {"walk-view", "birdseye-view"}:
                    frame = await controller.prepare_frame()
                    publish(await controller.switch_map_view(frame, "walking" if action == "walk-view" else "birdseye"))
                elif action == "probe":
                    publish(await controller.probe_candidate(**command))
                elif action == "recover-details":
                    # Read-only recovery from an already open, independently
                    # verified full details page. No guessed back-button tap.
                    controller.profile = MushroomCalibrationStore('/Users/USER/.locwarp/mushrooms/calibration.json',
                        validator=validate_navigation_profile).get(TARGET_DEVICE)
                    if not controller.profile:
                        raise RuntimeError('existing_calibration_required')
                    details = await controller.capture_details()
                    publish(details)
                    if not details.get('details_evidence', {}).get('valid'):
                        raise RuntimeError('details_frame_unverified')
                    publish(await controller._return_to_map(details))
                elif action == "recover-callout":
                    # A supervised recovery still needs a newly captured
                    # label, dark card, arrow and selected-point relationship.
                    from core.mushroom_callout import callout_evidence
                    from core.mushroom_targets import classify_four_elements
                    current = await controller._capture(point=None, epoch=None, gps_ack_at=None, mode="details")
                    publish(current)
                    evidence = callout_evidence(current, selected_point=command["selected_point"])
                    if not evidence.get("valid"):
                        raise RuntimeError(evidence["reason"])
                    controller.profile = MushroomCalibrationStore('/Users/USER/.locwarp/mushrooms/calibration.json',
                        validator=validate_navigation_profile).get(TARGET_DEVICE)
                    if not controller.profile:
                        raise RuntimeError('existing_calibration_required')
                    await controller._post_tap(current, evidence['tap'])
                    details = await controller._details_after_candidate(current, command['selected_point'])
                    controller._action_blocked = False
                    publish(details)
                    print(json.dumps({'offline_title_check': classify_four_elements(details['ocr']),
                        'gps_writes': 0}, ensure_ascii=False), flush=True)
                    publish(await controller._return_to_map(details))
                elif action == "manual-probe":
                    publish(await controller.probe_manual_candidate(**command))
                elif action == "return":
                    result = await controller.calibrate_return(**command)
                    publish(result["frame"])
                    MushroomCalibrationStore(output / "calibration.json", validator=validate_navigation_profile).save(TARGET_DEVICE, result["profile"])
                    print(json.dumps({"calibration_saved": True, "gps_writes": 0, "gameplay_actions": 0}), flush=True)
                    break
                else:
                    raise RuntimeError("unsupported_acceptance_action")
    except BaseException:
        print(json.dumps({'controller_diagnostics': controller.diagnostics,
                          'cleanup_verified': controller.cleanup_verified}), flush=True)
        # Save the most recent frame for diagnosing a refused/uncertain
        # transition; this is evidence only and never retries a phone action.
        frame = controller._last_frame
        if isinstance(frame, dict) and frame.get("image_bytes"):
            publish(frame)
        raise
    print(json.dumps({"owned_controller_closed": True}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    arguments = parser.parse_args()
    asyncio.run(run(arguments.output_dir))
