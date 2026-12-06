#!/usr/bin/env python3
"""User-authorized one-cycle white -> yellow planting test; always attempts stop.

No GPS, routes, rare petals, accelerators or purchases. Only a calibration
command, never run in the background or without --allow-consuming-test.
"""
import argparse
import asyncio
import json
from pathlib import Path

from petal_device_control import connect, planting_notice
from petal_select_smoke import TARGET_DEVICE


class Cycle:
    def __init__(self, phone, output):
        self.phone, self.output, self.sequence = phone, output, 0

    async def observe(self):
        self.sequence += 1
        path = self.output / f"frame-{self.sequence:02d}.png"
        reading = await self.phone.observe(path)
        print(json.dumps({"frame": str(path), "menu": reading["menu"]}, ensure_ascii=False), flush=True)
        return reading

    async def menu(self, *, full, allow_start_notice=False):
        opened, expanded, handled_notice = False, False, False
        for _ in range(8):
            r = await self.observe()
            if planting_notice(r["ocr"]):
                if handled_notice:
                    raise RuntimeError("notice_did_not_close_no_retry")
                await self.phone.handle_start_notice(r, confirm=allow_start_notice, consuming_test_authorized=True)
                handled_notice = True
                await asyncio.sleep(.8)
                continue
            if (type(r["menu"].get("planting")) is bool
                    and (not full or r["menu"].get("valid") is True and r["menu"].get("selected") in ("白色花瓣", "黃色花瓣"))):
                return r
            if r["menu"].get("sheet_y") is None and not opened:
                labels = {x["text"] for x in r["ocr"]["lines"] if x["confidence"] >= .9}
                if ({"飾品一覽", "商店"} <= labels or
                        {"種植的花朵總數", "目前的獲得數量", "距離下一枚金幣："} <= labels):
                    await self.phone.open_menu(r)
                    opened = True
                    await asyncio.sleep(.8)
                    continue
            if (full and not expanded and type(r["menu"].get("planting")) is bool
                    and isinstance(r["menu"].get("sheet_y"), (int,float))
                    and .56 < r["menu"]["sheet_y"] < .63):
                await self.phone.expand_sheet(r)
                expanded = True
                await asyncio.sleep(.8)
                continue
            await asyncio.sleep(.3)
        raise RuntimeError("menu_not_verified")


async def run(args):
    if not args.allow_consuming_test or args.udid != TARGET_DEVICE:
        raise ValueError("explicit_target_device_consuming_test_authorization_required")
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = {"state": "not_started", "switch_verified": False, "stopped_verified": False,
              "gps_commands": 0, "remote_runner_exit_verified": False}
    try:
        async with connect(args.udid, args.ocr, budget=120) as phone:
            cycle = Cycle(phone, args.output)
            started_intent = False
            try:
                async with asyncio.timeout(65):
                    r = await cycle.menu(full=True)
                    if r["menu"]["selected"] != "白色花瓣" or r["menu"]["planting"] is not False:
                        raise RuntimeError("expected_idle_white_selection")
                    result["before_stock"] = {k:v["count"] for k,v in r["menu"]["cards"].items()}
                    started_intent = True
                    await phone.set_planting(r, running=True, consuming_test_authorized=True)
                    await asyncio.sleep(1)
                    r = await cycle.menu(full=True, allow_start_notice=True)
                    if r["menu"]["planting"] is not True or r["menu"]["selected"] != "白色花瓣":
                        raise RuntimeError("white_start_unverified")
                    await phone.tap_label(r, target="黃色花瓣", source="白色花瓣")
                    await asyncio.sleep(.8)
                    r = await cycle.menu(full=True)
                    if r["menu"]["planting"] is not True or r["menu"]["selected"] != "黃色花瓣":
                        raise RuntimeError("yellow_switch_unverified")
                    result["switch_verified"] = True
                    result["state"] = "switch_verified_awaiting_stop"
            except Exception as exc:
                result["state"] = "needs_attention"
                result["error"] = str(exc) if isinstance(exc,(RuntimeError,ValueError)) else type(exc).__name__
            finally:
                if started_intent:
                    try:
                        async with asyncio.timeout(30):
                            r = await cycle.menu(full=False)
                            await phone.set_planting(r, running=False, consuming_test_authorized=True)
                            await asyncio.sleep(.8)
                            r = await cycle.menu(full=False)
                            result["stopped_verified"] = r["menu"]["planting"] is False
                            result["last_header_remaining"] = r["menu"].get("header_remaining")
                    except Exception as exc:
                        result["stop_error"] = type(exc).__name__
                    if not result["stopped_verified"]:
                        result["state"] = "manual_stop_required"
                    elif result["switch_verified"]:
                        result["state"] = "cycle_verified_and_stopped"
    except Exception as exc:
        result["state"] = "needs_attention" if result["stopped_verified"] else "manual_check_required"
        result["connection_error"] = type(exc).__name__
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--udid", required=True)
    parser.add_argument("--ocr", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--allow-consuming-test", action="store_true")
    result = asyncio.run(run(parser.parse_args()))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    raise SystemExit(0 if result["state"] == "cycle_verified_and_stopped" else 1)
