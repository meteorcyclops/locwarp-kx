"""Controller acceptance must use the production read pipeline, never policy."""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parents[2] / 'scripts'))
from petal_watch_worker import check_controller, FLOWERS


class ControllerCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_check_uses_catalog_read_and_closes_without_actions(self):
        closed = []
        phone = object()  # No tap, GPS or planting methods exist.
        @contextlib.asynccontextmanager
        async def connection(*args, **kwargs):
            try:
                yield phone
            finally:
                closed.append(True)
        sample = {'menu': {'valid': True, 'planting': False,
                          'evidence': 'white_panel_and_disabled_play',
                          'selected': FLOWERS[1],
                          'cards': {FLOWERS[1]: {'count': None}}},
                  'catalog': {'valid': True, 'selected': FLOWERS[1],
                              'cards': {FLOWERS[1]: {'count': 0, 'count_confirmed': True}}}}
        read = AsyncMock(return_value=sample)
        output = io.StringIO()
        with patch('petal_device_control.connect', connection), \
             patch('petal_catalog_probe.observe_catalog', read), \
             contextlib.redirect_stdout(output):
            code = await check_controller(SimpleNamespace(ocr=Path('unused')))
        self.assertEqual(code, 0)
        self.assertEqual(closed, [True])
        self.assertIs(read.call_args.args[0], phone)
        result = json.loads(output.getvalue())
        self.assertEqual(result['inventory'][FLOWERS[1]], 0)
        self.assertTrue(result['count_confirmed'][FLOWERS[1]])
        self.assertEqual(result['cleanup'], 'completed')
        self.assertEqual(result['touch_commands'], 0)
        self.assertEqual(result['gps_commands'], 0)
        self.assertEqual(result['planting_commands'], 0)
