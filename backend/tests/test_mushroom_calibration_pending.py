"""Hardware-free calibration admission regression tests."""
import asyncio
import unittest
from unittest.mock import patch

from core.mushroom_live import MushroomLiveOperations
from core.mushroom_session import FinderError


class Harness(MushroomLiveOperations):
    def __init__(self):
        self._session_id = "current"
        self._state = "calibrating"
        self._commands = asyncio.Queue(maxsize=1)
        self._calibration_command_busy = False
        self._task = asyncio.create_task(asyncio.Event().wait())

    def status(self):
        return {"pending": self._calibration_command_busy}


class CalibrationPendingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service = Harness()

    async def asyncTearDown(self):
        self.service._task.cancel()
        await asyncio.gather(self.service._task, return_exceptions=True)

    async def timeout_command(self):
        async def timeout(*_, **__):
            return set(), set()
        with patch("core.mushroom_live.asyncio.wait", side_effect=timeout):
            with self.assertRaisesRegex(FinderError, "pending_check_status"):
                await self.service.calibration_command("current", "probe")
        return self.service._commands.get_nowait()[2]

    async def test_timeout_keeps_admission_until_owned_command_completes(self):
        future = await self.timeout_command()
        self.assertTrue(self.service._calibration_command_busy)
        with self.assertRaisesRegex(FinderError, "calibration_action_pending$"):
            await self.service.calibration_command("current", "probe")
        self.assertTrue(self.service._commands.empty())
        future.set_result(None)
        await asyncio.sleep(0)
        self.assertFalse(self.service._calibration_command_busy)

    async def test_http_cancellation_does_not_unlock_or_cancel_command(self):
        request = asyncio.create_task(self.service.calibration_command("current", "probe"))
        _, _, future = await self.service._commands.get()
        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.assertFalse(future.done())
        self.assertTrue(self.service._calibration_command_busy)
        future.set_exception(FinderError("action_failed", 409))
        await asyncio.sleep(0)
        self.assertFalse(self.service._calibration_command_busy)

    async def test_old_completion_cannot_unlock_new_session(self):
        future = await self.timeout_command()
        self.service._session_id = "new"
        self.service._calibration_command_busy = True
        future.set_result(None)
        await asyncio.sleep(0)
        self.assertTrue(self.service._calibration_command_busy)

    async def test_queue_full_is_pending_until_worker_terminates(self):
        self.service._commands.put_nowait(("existing", {}, None))
        with self.assertRaisesRegex(FinderError, "calibration_action_pending$"):
            await self.service.calibration_command("current", "probe")
        self.assertTrue(self.service._calibration_command_busy)
        self.assertEqual(self.service._commands.qsize(), 1)
        self.service._task.cancel()
        await asyncio.gather(self.service._task, return_exceptions=True)
        self.assertFalse(self.service._calibration_command_busy)


if __name__ == "__main__":
    unittest.main()
