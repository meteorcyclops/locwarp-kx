"""iPhone menu-layout preparation only: one guarded scroll, no planting/GPS."""
import argparse
import asyncio
import json
from pathlib import Path
from petal_device_control import connect, TARGET_DEVICE


async def run(args):
    args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
    async with connect(TARGET_DEVICE, args.ocr, budget=90) as phone:
        before = await phone.observe(args.output / "before.png")
        if before["menu"].get("planting") is not False:
            raise ValueError("idle_menu_required")
        await phone.reveal_four_colors(before)
        await asyncio.sleep(1)
        after = await phone.observe(args.output / "after.png")
        print(json.dumps({"menu": after["menu"], "observed_at": after["observed_at"],
                          "gps_commands": 0, "planting_start_commands": 0}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ocr", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    asyncio.run(run(parser.parse_args()))
