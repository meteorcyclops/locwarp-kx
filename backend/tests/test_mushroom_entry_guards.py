"""No-I/O checks for remote navigate and Petal queue entry points."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock, patch
from fastapi import HTTPException
from api import phone_control
from core.device_automation import automation_registry
from core.petal_service import DEVICE_UDID, PetalService, PetalBusyError


class EntryGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_remote_navigate_blocks_all_before_any_task_is_scheduled(self):
        target = 'remote-entry-fixture'
        token = automation_registry.acquire(target)
        engines = [SimpleNamespace(udid='unleased-entry-fixture', current_position=object()),
                   SimpleNamespace(udid=target, current_position=object())]
        try:
            with patch.object(phone_control, '_check_token'), \
                    patch.object(phone_control, '_resolve_token', return_value='test-only'), \
                    patch.object(phone_control, '_all_engines', return_value=engines), \
                    patch('asyncio.create_task') as create:
                with self.assertRaises(HTTPException) as caught:
                    await phone_control.phone_navigate(phone_control._NavigateBody(lat=25.0,lng=121.0),
                                                       SimpleNamespace())
                self.assertEqual(caught.exception.status_code, 409)
                create.assert_not_called()
        finally:
            automation_registry.release(target, token)

    async def test_queue_update_cannot_save_or_send_while_scanner_owns_target_device(self):
        token = automation_registry.acquire(DEVICE_UDID)
        try:
            with tempfile.TemporaryDirectory() as directory:
                service = PetalService(preferences_path=Path(directory)/'fixture.json')
                with patch.object(service, '_save_preferences') as save, \
                        patch.object(service, '_send_command', AsyncMock()) as send:
                    with self.assertRaises(PetalBusyError): await service.update_queue({})
                    save.assert_not_called(); send.assert_not_awaited()
        finally:
            automation_registry.release(DEVICE_UDID, token)

    async def test_queue_command_gate_runs_after_command_lock_before_stdin_write(self):
        token = automation_registry.acquire(DEVICE_UDID)
        try:
            with tempfile.TemporaryDirectory() as directory:
                service = PetalService(preferences_path=Path(directory)/'fixture.json')
                write, drain = Mock(), AsyncMock()
                service._process = SimpleNamespace(stdin=SimpleNamespace(write=write, drain=drain))
                with self.assertRaises(PetalBusyError): await service._send_command({'command':'queue','queue':{}})
                write.assert_not_called(); drain.assert_not_awaited()
        finally:
            automation_registry.release(DEVICE_UDID, token)
