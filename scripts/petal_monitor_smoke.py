"""Bounded supervisor integration check; intended for a manually idle iPhone.

No start-planting/GPS endpoints. Always stops the watcher, not phone planting.
"""
import asyncio
import json
from pathlib import Path
import sys
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from core.petal_service import PetalService, DEVICE_UDID


async def run():
    service = PetalService()
    started = time.time()
    seen = []
    try:
        await service.start(DEVICE_UDID, True)
        async with asyncio.timeout(60):
            while True:
                status = await service.status()
                seen.append(status)
                if status["state"] == "needs_attention":
                    break
                if status["reason"] == "waiting_for_manual_planting" and (status["observed_at"] or 0) > started + 3:
                    break
                await asyncio.sleep(1)
    finally:
        final = await service.stop()
        await service.shutdown()
        print(json.dumps({"last_observed": seen[-1] if seen else None, "final": final,
                          "samples": len(seen), "gps_commands":0, "planting_start_commands":0}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(run())
