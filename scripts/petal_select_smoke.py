#!/usr/bin/env python3
"""iPhone-only, two-tap ordinary-petal selection test; never starts planting.

Requires a manually inspected idle screenshot as the play-button reference.
Selects the explicit target once, visually verifies, then restores the original
selection once. Any uncertainty stops the sequence; taps are never retried.
No GPS, app launch, purchasing, scrolling, or planting-start endpoint exists.
"""
import argparse
import asyncio
import json
import math
import time
from pathlib import Path

from PIL import Image, ImageChops, ImageStat
from petal_probe import capture
from petal_wda_runner import (
    _check_active_bundle, _check_ready, _check_unlocked,
    _cleanup, _wait_for_ready,
)
from pymobiledevice3.remote.native_tunnel import NativeRemotedTunnel
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot
from pymobiledevice3.services.dvt.testmanaged.xcuitest import TestConfig, XCUITestService
from pymobiledevice3.services.wda import WdaServiceClient

TARGET_DEVICE = "00008000-0000000000000001"
GAME = "com.nianticlabs.pikmin"
RUNNER = "com.example.locwarp.PetalAssistant.xctrunner"
ALLOWED = ("白色花瓣", "黃色花瓣")


def idle_matches(image_path, reference_path):
    """Only accepts the manually verified iPhone idle play-button appearance."""
    with Image.open(image_path) as raw, Image.open(reference_path) as ref:
        if raw.size != (1179, 2556) or ref.size != raw.size:
            return False
        box = tuple(round(v * n) for v, n in zip((.375, .207, .423, .237), (1179, 2556, 1179, 2556)))
        a, b = raw.convert("RGB").crop(box), ref.convert("RGB").crop(box)
        pixels = list(b.getdata())
        whites = sum(min(p) > 240 for p in pixels) / len(pixels)
        greens = sum(p[1] > p[0] + 25 and p[1] > p[2] + 10 for p in pixels) / len(pixels)
        if not .12 < whites < .65 or greens < .2:
            return False
        return max(ImageStat.Stat(ImageChops.difference(a, b)).mean) < 6


def checked_target(result, *, target, source, now, size):
    menu = result["menu"]
    age = now - result["observed_at"]
    if (target not in ALLOWED or source not in ALLOWED or target == source
            or not math.isfinite(age) or not 0 <= age <= 5
            or menu.get("valid") is not True or menu.get("selected") != source
            or result["ocr"].get("width") != 1179 or result["ocr"].get("height") != 2556
            or size != {"width": 393, "height": 852}):
        raise ValueError("screen_or_target_unverified")
    card = menu["cards"].get(target, {})
    confidence = card.get("confidence", 0)
    if (type(card.get("count")) is not int or card["count"] <= 0
            or not isinstance(confidence, (float, int)) or not math.isfinite(confidence)
            or not .9 <= confidence <= 1):
        raise ValueError("target_stock_unverified")
    x, y = card["tap"]
    # Only the first-row ordinary flower label area. Never the plus badge,
    # header play/accelerator, bottom back button, or any offscreen card.
    if not .12 <= x <= .56 or not .65 <= y <= .74:
        raise ValueError("target_outside_calibrated_label")
    return {"x": x * size["width"], "y": y * size["height"]}


async def request(client, method, path, payload=None):
    data = await asyncio.wait_for(client._request_json(method, path, payload), 8)
    if not isinstance(data, dict) or (isinstance(data.get("value"), dict) and data["value"].get("error")):
        raise RuntimeError("wda_request_failed")
    return data


async def gate(client):
    _check_ready(await request(client, "GET", "/status"))
    _check_unlocked(await request(client, "GET", "/wda/locked"))
    _check_active_bundle(await request(client, "GET", "/wda/activeAppInfo"), GAME)


async def run(args):
    if args.udid != TARGET_DEVICE or args.target not in ALLOWED:
        raise ValueError("unapproved_device_or_flower")
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    tunnel, runner_task, client, session = None, None, None, None
    report = {"state": "not_started", "taps_dispatched": 0, "gps_commands": 0,
              "planting_start_commands": 0, "remote_runner_exit_verified": False}
    try:
        async with asyncio.timeout(90):
            tunnel = NativeRemotedTunnel(serial=args.udid)
            rsd = await asyncio.wait_for(tunnel.aopen(), 15)
            if rsd.udid.casefold() != args.udid.casefold():
                raise RuntimeError("device_identity_mismatch")
            config = await asyncio.wait_for(TestConfig.create_for(rsd, runner_bundle_id=RUNNER), 10)
            runner_task = asyncio.create_task(XCUITestService(rsd).run(config))
            client = WdaServiceClient(service_provider=rsd, timeout=3)
            clock = asyncio.get_running_loop().time
            status = await _wait_for_ready(client, runner_task, deadline=clock() + 25, clock=clock)
            if status.get("sessionId"):
                raise RuntimeError("existing_session_do_not_replace")
            await gate(client)
            # No bundleId means WDA creates no tested application and launches
            # nothing. Explicit no-terminate additionally protects the game.
            caps = {"shouldTerminateApp": False, "forceAppLaunch": False,
                    "waitForIdleTimeout": 0}
            created = await request(client, "POST", "/session", {"capabilities": {"alwaysMatch": caps}})
            session = created.get("sessionId") or created.get("value", {}).get("sessionId")
            if not isinstance(session, str) or not session.replace("-", "").isalnum():
                raise RuntimeError("invalid_session_id")
            size = (await request(client, "GET", f"/session/{session}/window/size"))["value"]
            async with DvtProvider(rsd) as dvt, Screenshot(dvt) as screen:
                before_path = args.output / "before.png"
                before = await capture(screen, args.ocr, before_path)
                source = before["menu"].get("selected")
                report["original_selection"] = source
                report["before_stock"] = {k: v.get("count") for k, v in before["menu"].get("cards", {}).items()}
                for index, (target, expected) in enumerate(((args.target, source), (source, args.target))):
                    path = before_path if index == 0 else args.output / "restore-before.png"
                    reading = before if index == 0 else await capture(screen, args.ocr, path)
                    if not idle_matches(path, args.idle_reference):
                        raise RuntimeError("idle_play_button_unverified")
                    await gate(client)
                    if runner_task.done():
                        raise RuntimeError("runner_exited")
                    point = checked_target(reading, target=target, source=expected, now=time.time(), size=size)
                    report["taps_dispatched"] += 1  # dispatch intent, even if ACK is lost
                    await request(client, "POST", f"/session/{session}/wda/tap", point)
                    await asyncio.sleep(.8)
                    verified = False
                    for attempt in range(3):
                        await gate(client)
                        after_path = args.output / f"after-{index}-{attempt}.png"
                        after = await capture(screen, args.ocr, after_path)
                        if (after["menu"].get("valid") is True
                                and after["menu"].get("selected") == target
                                and idle_matches(after_path, args.idle_reference)):
                            verified = True
                            report[f"selection_{index}"] = target
                            report["after_stock"] = {k: v.get("count") for k, v in after["menu"].get("cards", {}).items()}
                            break
                    if not verified:
                        raise RuntimeError("selection_not_verified_no_retry")
            report["state"] = "selected_and_restored"
    except Exception as exc:
        report["state"] = "needs_attention"
        report["reason"] = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
    finally:
        if session and client:
            try:
                await request(client, "DELETE", f"/session/{session}")
                report["session_cleanup"] = "deleted_no_app_termination_requested"
            except Exception:
                report["session_cleanup"] = "unverified"
                report["state"] = "needs_attention"
        report["cleanup"] = await _cleanup(runner_task, tunnel)
        if any(v in ("cleanup_timeout", "close_error") for v in report["cleanup"].values()):
            report["state"] = "needs_attention"
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--udid", required=True)
    parser.add_argument("--target", choices=ALLOWED, required=True)
    parser.add_argument("--ocr", type=Path, required=True)
    parser.add_argument("--idle-reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    result = asyncio.run(run(parser.parse_args()))
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["state"] == "selected_and_restored" else 1)
