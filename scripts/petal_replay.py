#!/usr/bin/env python3
"""Replay saved frames through real OCR, without any phone or input connection."""
import argparse
import asyncio
import json
import tempfile
import time
from pathlib import Path
from petal_probe import capture


async def main(args):
    for path in args.frames:
        class SavedScreenshot:
            async def get_screenshot(self):
                return path.read_bytes()
        with tempfile.TemporaryDirectory(prefix='petal-replay-') as folder:
            started = time.monotonic()
            frame = await capture(SavedScreenshot(), args.ocr, Path(folder)/'frame.png')
            print(json.dumps({'frame':path.name,'elapsed':round(time.monotonic()-started,3),
                              'menu':frame['menu']},ensure_ascii=False),flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ocr',required=True,type=Path)
    parser.add_argument('frames',nargs='+',type=Path)
    asyncio.run(main(parser.parse_args()))
