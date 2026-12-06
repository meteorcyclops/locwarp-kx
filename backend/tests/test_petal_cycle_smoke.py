"""Pure mocks for the explicitly authorized one-cycle petal smoke."""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


SCRIPTS = Path(__file__).parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import petal_cycle_smoke as cycle_smoke


def menu_reading(*, planting=False, selected="白色花瓣", valid=True,
                 evidence="white_panel_and_play_triangle", sheet_y=.235):
    return {
        "observed_at": 1000.0,
        "ocr": {"width": 1179, "height": 2556, "lines": []},
        "menu": {
            "planting": planting,
            "selected": selected,
            "valid": valid,
            "sheet_y": sheet_y,
            "evidence": evidence,
            "header_remaining": 77,
            "cards": {
                "白色花瓣": {"count": 77, "confidence": 1, "tap": [.198, .7]},
                "黃色花瓣": {"count": 89, "confidence": 1, "tap": [.5, .7]},
            },
        },
    }


def notice_reading():
    reading = menu_reading(planting=None, valid=False, sheet_y=None)
    reading["ocr"]["lines"] = [
        {"text": "其他玩家的畫面也可以看見已種植的花朵", "confidence": .99},
        {"text": "多多種花吧", "confidence": .99},
    ]
    return reading


class FakePhone:
    def __init__(self, readings):
        self.readings = list(readings)
        self.actions = []

    async def observe(self, _path):
        return self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]

    async def open_menu(self, _reading):
        self.actions.append("open_menu")

    async def expand_sheet(self, _reading):
        self.actions.append("expand_sheet")

    async def handle_start_notice(self, _reading, *, confirm, consuming_test_authorized):
        self.actions.append(("notice", confirm, consuming_test_authorized))


class FakeConnection:
    def __init__(self, phone):
        self.phone = phone

    async def __aenter__(self):
        return self.phone

    async def __aexit__(self, exc_type, exc, tb):
        return False


class PetalCycleSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_consuming_test_requires_explicit_target_device_authorization(self):
        args = SimpleNamespace(
            allow_consuming_test=False,
            udid=cycle_smoke.TARGET_DEVICE,
            output=Path(tempfile.mkdtemp()),
            ocr=Path("unused"),
        )
        with patch.object(cycle_smoke, "connect") as connect:
            with self.assertRaisesRegex(ValueError, "explicit_target_device_consuming_test"):
                await cycle_smoke.run(args)
        connect.assert_not_called()

    async def test_unknown_menu_never_dispatches_an_action(self):
        phone = FakePhone([{
            "observed_at": 1000.0,
            "ocr": {"width": 1179, "height": 2556, "lines": []},
            "menu": {"planting": None, "valid": False, "selected": None,
                     "sheet_y": None, "evidence": "button_unverified"},
        }])
        cycle = cycle_smoke.Cycle(phone, Path(tempfile.mkdtemp()))
        with patch.object(cycle_smoke.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(RuntimeError, "menu_not_verified"):
                await cycle.menu(full=True)
        self.assertEqual(phone.actions, [])

    async def test_start_notice_confirms_only_when_explicitly_allowed(self):
        for allow_start_notice, expected in ((False, False), (True, True)):
            phone = FakePhone([notice_reading(), menu_reading()])
            cycle = cycle_smoke.Cycle(phone, Path(tempfile.mkdtemp()))
            with patch.object(cycle_smoke.asyncio, "sleep", new_callable=AsyncMock):
                result = await cycle.menu(full=True, allow_start_notice=allow_start_notice)
            self.assertEqual(result["menu"]["selected"], "白色花瓣")
            self.assertEqual(phone.actions, [("notice", expected, True)])

    async def test_complete_known_idle_reading_is_returned_without_action(self):
        phone = FakePhone([menu_reading(planting=False)])
        cycle = cycle_smoke.Cycle(phone, Path(tempfile.mkdtemp()))
        result = await cycle.menu(full=True)
        self.assertIs(result["menu"], phone.readings[0]["menu"])
        self.assertEqual(phone.actions, [])

    async def test_final_stop_failure_cannot_report_cycle_success(self):
        phone = FakePhone([
            menu_reading(planting=False),
            menu_reading(planting=True, evidence="red_panel_and_stop_square"),
            menu_reading(planting=True, selected="黃色花瓣", evidence="red_panel_and_stop_square"),
            menu_reading(planting=True, selected="黃色花瓣", evidence="red_panel_and_stop_square"),
        ])

        async def set_planting(reading, *, running, consuming_test_authorized=False):
            phone.actions.append(("set_planting", running, consuming_test_authorized))
            if not running:
                raise RuntimeError("stop_failed")

        async def tap_label(reading, *, target, source):
            phone.actions.append(("tap", target, source))

        phone.set_planting = set_planting
        phone.tap_label = tap_label
        args = SimpleNamespace(
            allow_consuming_test=True,
            udid=cycle_smoke.TARGET_DEVICE,
            output=Path(tempfile.mkdtemp()),
            ocr=Path("unused"),
        )
        with patch.object(cycle_smoke, "connect", return_value=FakeConnection(phone)), \
                patch.object(cycle_smoke.asyncio, "sleep", new_callable=AsyncMock), \
                contextlib.redirect_stdout(io.StringIO()):
            result = await cycle_smoke.run(args)
        self.assertEqual(result["state"], "manual_stop_required")
        self.assertFalse(result["stopped_verified"])
        self.assertNotEqual(result["state"], "cycle_verified_and_stopped")
        self.assertIn(("set_planting", False, True), phone.actions)


if __name__ == "__main__":
    unittest.main()
