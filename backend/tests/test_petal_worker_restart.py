"""Worker terminal state when scan and explicit stop complete together."""
import asyncio
import unittest
from pathlib import Path
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch
import petal_device_control as controller
import petal_watch_worker as worker


class WorkerRestartTests(unittest.IsolatedAsyncioTestCase):
    async def test_scan_cancelled_at_stop_emits_off_only_after_owned_cleanup(self):
        cleanup=[]
        emitted=[]
        @asynccontextmanager
        async def connect(*a,**kw):
            try:yield SimpleNamespace()
            finally:cleanup.append(True)
        async def commands(stop,controls=None):
            await stop.wait()
        class Watch:
            action_uncertain=False
            def __init__(self,phone,path,publish,stop,**kw): self.stop=stop
            async def run(self):
                self.stop.set()
                raise asyncio.CancelledError()
        def emit(payload):
            if payload.get("state")=="off":self.assertTrue(cleanup)
            emitted.append(payload)
        loop=asyncio.get_running_loop()
        with patch.object(controller,"connect",connect),patch.object(worker,"commands",commands), \
             patch.object(worker,"PetalWatch",Watch),patch.object(worker,"emit",emit), \
             patch.object(loop,"add_signal_handler"):
            await worker.run(SimpleNamespace(ocr=Path("unused")))
        self.assertEqual(emitted[-1]["state"],"off")
        self.assertEqual(emitted[-1]["reason"],"stopped_actions_only")
