"""No-device tests for explicit consuming-test and fresh action gates."""
import asyncio
from contextlib import ExitStack, contextmanager
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
import petal_device_control as control


def reading(running=True):
    return {"observed_at":1000., "ocr":{"width":1179,"height":2556,"lines":[]},
            "menu":{"valid":True,"selected":"白色花瓣","planting":running,
                    "sheet_y":.235,"header_remaining":77,
                    "evidence":"red_panel_and_stop_square" if running else "white_panel_and_play_triangle",
            "cards":{"白色花瓣":{"count":77,"confidence":1,"tap":[.198,.7]},
                             "黃色花瓣":{"count":89,"confidence":1,"tap":[.5,.7]}}}}


def catalog_reading():
    frame = reading()
    frame["menu"].update(header_roi_remaining=77, header_roi_confidence=.99,
                          header_conflict=False)
    frame["catalog"] = {
        "valid": True,
        "selected": "白色花瓣",
        "header_signature": [100.0] * 48,
        "scroll_safe": True,
        "scroll_region": [.032, .55, .048, .84],
        "cards": {
            "白色花瓣": {
                "id": "白色花瓣", "name": "白色花瓣", "count": 77,
                "count_confirmed": True, "action_safe": True, "confidence": 1, "identity_confidence": .99,
                "tap": [.20, .60], "bbox": [.08, .431, .32, .636],
            },
            "黃色洋桔梗": {
                "id": "黃色洋桔梗", "name": "黃色洋桔梗", "count": 12,
                "count_confirmed": True, "action_safe": True, "confidence": .98, "identity_confidence": .99,
                "tap": [.50, .60], "bbox": [.38, .431, .62, .636],
            },
        },
    }
    frame["catalog_target_verified"] = True
    frame["catalog_source"] = {"name": "白色花瓣", "header_signature": [100.0] * 48,
                                "count": 77}
    return frame


class _AsyncResource:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@contextmanager
def patched_controller(gate_side_effect, runner):
    """Build a fully mocked controller stack without opening a device tunnel."""
    rsd = SimpleNamespace(udid=control.TARGET_DEVICE)
    tunnel = SimpleNamespace(aopen=AsyncMock(return_value=rsd), aclose=AsyncMock())
    client = SimpleNamespace()
    config_create = AsyncMock(return_value=object())
    gate_mock = AsyncMock(side_effect=gate_side_effect)

    async def request_side_effect(_client, method, path, payload=None):
        if method == "POST" and path == "/session":
            return {"sessionId": "owned"}
        if method == "GET" and path.endswith("/window/size"):
            return {"value": {"width": 393, "height": 852}}
        if method == "DELETE":
            return {}
        raise AssertionError((method, path, payload))

    request_mock = AsyncMock(side_effect=request_side_effect)
    with ExitStack() as stack:
        stack.enter_context(patch.object(control, "NativeRemotedTunnel", return_value=tunnel))
        stack.enter_context(patch.object(control, "native_wda_client", return_value=client))
        stack.enter_context(patch.object(control, "ensure_controller_unowned", new_callable=AsyncMock))
        stack.enter_context(patch.object(control.TestConfig, "create_for", config_create))
        stack.enter_context(patch.object(
            control, "XCUITestService", return_value=SimpleNamespace(run=runner)))
        stack.enter_context(patch.object(control, "_wait_for_ready", new_callable=AsyncMock,
                                         return_value={"value": {"ready": True}}))
        stack.enter_context(patch.object(control, "gate", gate_mock))
        stack.enter_context(patch.object(control, "request", request_mock))
        stack.enter_context(patch.object(control, "DvtProvider", return_value=_AsyncResource()))
        stack.enter_context(patch.object(control, "Screenshot", return_value=_AsyncResource()))
        yield SimpleNamespace(tunnel=tunnel, client=client, gate=gate_mock, request=request_mock,
                              config_create=config_create)


class DeviceControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.phone = control.PetalDevice(None,"session",None,None,SimpleNamespace(done=lambda:False))
        self.phone.check = AsyncMock()
        self.clock = patch.object(control.time,"time",return_value=1000.5)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.req = patch.object(control,"request",new_callable=AsyncMock)
        self.request = self.req.start()
        self.addCleanup(self.req.stop)

    async def test_running_selection_uses_guarded_points(self):
        await self.phone.tap_label(reading(),target="黃色花瓣",source="白色花瓣")
        self.assertEqual(self.request.call_args.args[3],{"x":196.5,"y":596.4})

    async def test_catalog_screen_gate_failure_is_explicitly_not_dispatched(self):
        from petal_wda_runner import HealthCheckError
        self.phone.check.side_effect = HealthCheckError('active_app_mismatch')
        frame = catalog_reading()
        frame['view_epoch'] = 0
        with self.assertRaises(control.ScrollPreflightUnavailable) as caught:
            await self.phone.scroll_catalog(frame, 'down')
        self.assertTrue(caught.exception.petal_scroll_not_dispatched)
        self.assertEqual(caught.exception.code, 'active_app_mismatch')
        self.assertEqual(self.phone.view_epoch, 1)
        self.assertTrue(self.phone.actions_enabled)
        self.request.assert_not_awaited()
        with self.assertRaises(ValueError):
            self.phone._fresh(frame)

    async def test_catalog_transport_failure_is_never_tagged_replayable(self):
        self.phone.check.side_effect = TimeoutError('wda_connect_timeout')
        with self.assertRaises(TimeoutError) as caught:
            await self.phone.scroll_catalog(catalog_reading(), 'down')
        self.assertFalse(getattr(caught.exception, 'petal_scroll_not_dispatched', False))
        self.request.assert_not_awaited()

    async def test_unknown_source_target_or_partial_menu_cannot_switch(self):
        for changes,target in (({},"紅色花瓣"),({"selected":None},"黃色花瓣"),
                               ({"valid":False},"黃色花瓣"),({"planting":None},"黃色花瓣")):
            r=reading();r["menu"].update(changes)
            with self.assertRaises(ValueError):
                await self.phone.tap_label(r,target=target,source="白色花瓣")
        self.request.assert_not_called()

    async def test_stale_frame_and_same_frame_replay_rejected(self):
        r=reading();r["observed_at"]=990
        with self.assertRaises(ValueError):
            await self.phone.tap_label(r,target="黃色花瓣",source="白色花瓣")
        await self.phone.tap_label(reading(),target="黃色花瓣",source="白色花瓣")
        with self.assertRaises(ValueError):
            await self.phone.tap_label(reading(),target="黃色花瓣",source="白色花瓣")
        self.assertEqual(self.request.call_count,1)

    async def test_failed_ack_disables_further_actions(self):
        self.request.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.phone.tap_label(reading(),target="黃色花瓣",source="白色花瓣")
        self.assertFalse(self.phone.actions_enabled)
        self.request.side_effect=None
        r=reading();r["observed_at"]=1000.2
        with self.assertRaises(ValueError):
            await self.phone.tap_label(r,target="黃色花瓣",source="白色花瓣")
        self.assertEqual(self.request.call_count,1)

    async def test_queue_revision_change_during_check_revokes_dispatch(self):
        frame = reading()
        frame["queue_revision"] = 7
        revision = [7]
        self.phone.queue_revision = lambda: revision[0]

        async def check_then_revoke():
            revision[0] = 8

        self.phone.check = AsyncMock(side_effect=check_then_revoke)
        with self.assertRaisesRegex(ValueError, "queue_revision_changed"):
            await self.phone.tap_label(frame, target="黃色花瓣", source="白色花瓣")
        self.request.assert_not_called()

    async def test_catalog_scroll_uses_verified_edge_gutter_and_bounded_delta(self):
        await self.phone.scroll_catalog(catalog_reading(), "up")
        payload = self.request.call_args.args[3]
        actions = payload["actions"][0]["actions"]
        self.assertEqual(actions[0]["x"], round(.04 * 393))
        self.assertEqual(actions[0]["x"], actions[3]["x"])
        self.assertLessEqual(abs(actions[3]["y"] - actions[0]["y"]), round(.20 * 852) + 1)
        self.assertGreater(actions[3]["y"], actions[0]["y"])
        self.assertEqual(actions[1]["type"], "pointerDown")
        self.assertEqual(actions[-1]["type"], "pointerUp")

    async def test_catalog_scroll_direction_has_true_content_semantics(self):
        up = catalog_reading()
        await self.phone.scroll_catalog(up, "up")
        up_actions = self.request.call_args.args[3]["actions"][0]["actions"]

        down = catalog_reading()
        down["observed_at"] = 1000.1
        await self.phone.scroll_catalog(down, "down")
        down_actions = self.request.call_args.args[3]["actions"][0]["actions"]

        # Seeking the top drags the finger down; seeking the bottom drags it up.
        self.assertGreater(up_actions[3]["y"], up_actions[0]["y"])
        self.assertLess(down_actions[3]["y"], down_actions[0]["y"])

    async def test_catalog_scroll_rejects_unattested_or_unsafe_geometry(self):
        frame = catalog_reading()
        frame["catalog"]["scroll_safe"] = False
        with self.assertRaisesRegex(ValueError, "catalog_scroll_unverified"):
            await self.phone.scroll_catalog(frame, "down")
        frame = catalog_reading()
        frame["catalog"]["cards"]["白色花瓣"]["bbox"] = [.0, .43, .02, .635]
        with self.assertRaisesRegex(ValueError, "catalog_geometry_unverified"):
            await self.phone.scroll_catalog(frame, "down")
        self.request.assert_not_called()

    async def test_catalog_scroll_delivery_failure_disables_actions(self):
        self.request.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.phone.scroll_catalog(catalog_reading(), "down")
        self.assertFalse(self.phone.actions_enabled)

    async def test_unknown_optional_count_does_not_block_verified_scroll(self):
        frame = catalog_reading()
        frame["catalog"]["cards"]["黃色洋桔梗"].update(count=None, confidence=0,
                                                        count_confirmed=False)
        await self.phone.scroll_catalog(frame, "down")
        self.assertEqual(self.request.call_count, 1)

    async def test_unsafe_scroll_gutter_does_not_block_current_page_tap(self):
        frame = catalog_reading()
        frame["catalog"].update(scroll_safe=False, scroll_region=None)
        frame["catalog"]["cards"]["紅色洋桔梗"] = {
            "id": "紅色洋桔梗", "name": "紅色洋桔梗", "count": None,
            "count_confirmed": False, "confidence": 0, "identity_confidence": .99,
            "tap": [.80, .60], "bbox": [.68, .431, .92, .636],
        }
        await self.phone.tap_catalog_label(frame, target="黃色洋桔梗", source="白色花瓣")
        self.assertEqual(self.request.call_count, 1)

    async def test_known_ordinary_bbox_stays_inside_current_content_boundary(self):
        card = catalog_reading()["catalog"]["cards"]["白色花瓣"]
        self.assertEqual(card["bbox"][1], .431)
        self.assertEqual(card["bbox"][3], .636)
        self.assertLess(control.CATALOG_CONTENT_REGION[1], card["bbox"][1])
        self.assertIsNotNone(control.PetalDevice._catalog_card_geometry("白色花瓣", card,
                                                                        region=control.CATALOG_CONTENT_REGION))

    async def test_catalog_tap_allows_offscreen_source_only_with_fresh_header_proof(self):
        frame = catalog_reading()
        frame["catalog"]["selected"] = None
        frame["catalog"]["cards"].pop("白色花瓣")
        await self.phone.tap_catalog_label(frame, target="黃色洋桔梗", source="白色花瓣")
        self.assertEqual(self.request.call_count, 1)

        bad = catalog_reading()
        bad["catalog"]["selected"] = None
        bad["catalog"]["cards"].pop("白色花瓣")
        bad["catalog_source"]["header_signature"] = [300.0] * 48
        bad["observed_at"] = 1000.1
        with self.assertRaisesRegex(ValueError, "catalog_header_mismatch"):
            await self.phone.tap_catalog_label(bad, target="黃色洋桔梗", source="白色花瓣")
        self.assertEqual(self.request.call_count, 1)

    async def test_idle_catalog_tap_requires_explicit_not_planting(self):
        idle = catalog_reading()
        idle["menu"]["planting"] = False
        with self.assertRaisesRegex(ValueError, "catalog_selection_unverified"):
            await self.phone.tap_catalog_label(idle, target="黃色洋桔梗", source="白色花瓣")
        self.assertEqual(self.request.call_count, 0)
        for planting in (True, None):
            bad = catalog_reading()
            bad["menu"]["planting"] = planting
            with self.subTest(planting=planting), self.assertRaisesRegex(ValueError, "catalog_selection_unverified"):
                await self.phone.tap_catalog_label(bad, target="黃色洋桔梗", source="白色花瓣", idle=True)
        self.assertEqual(self.request.call_count, 0)
        await self.phone.tap_catalog_label(idle, target="黃色洋桔梗", source="白色花瓣", idle=True)
        self.assertEqual(self.request.call_count, 1)

    async def test_catalog_tap_requires_exact_fresh_card_and_header(self):
        frame = catalog_reading()
        await self.phone.tap_catalog_label(frame, target="黃色洋桔梗", source="白色花瓣")
        self.assertEqual(self.request.call_args.args[2], "/session/session/wda/tap")
        self.assertEqual(self.request.call_args.args[3], {"x": .50 * 393, "y": .60 * 852})

        for mutate, reason in (
            (lambda f: f["catalog"]["cards"]["黃色洋桔梗"].pop("action_safe"),
             "catalog_target_unverified"),
            (lambda f: f["catalog"]["cards"]["黃色洋桔梗"].update(action_safe=None),
             "catalog_target_unverified"),
            (lambda f: f["catalog"]["cards"]["黃色洋桔梗"].update(action_safe=False),
             "catalog_target_unverified"),
            (lambda f: f["catalog"]["cards"]["黃色洋桔梗"].update(count_confirmed=False),
             "catalog_stock_unverified"),
            (lambda f: f["catalog"]["cards"]["黃色洋桔梗"].update(confidence=.89),
             "catalog_stock_unverified"),
            (lambda f: f["menu"].update(header_remaining=76), "catalog_header_mismatch"),
            (lambda f: f["catalog"]["cards"]["黃色洋桔梗"].update(name="其他花"),
             "catalog_geometry_unverified"),
        ):
            bad = catalog_reading()
            bad["observed_at"] = 1000.1
            mutate(bad)
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                await self.phone.tap_catalog_label(bad, target="黃色洋桔梗", source="白色花瓣")
        self.assertEqual(self.request.call_count, 1)

    async def test_start_requires_explicit_consuming_authorization(self):
        with self.assertRaises(ValueError):
            await self.phone.set_planting(reading(False),running=True)
        self.request.assert_not_called()

    async def test_start_rejects_unknown_selection_and_header_mismatch(self):
        for changes in ({"selected":None},{"header_remaining":7},{"planting":None},{"header_conflict":True}):
            r=reading(False);r["menu"].update(changes)
            with self.assertRaises(ValueError):
                await self.phone.set_planting(r,running=True,consuming_test_authorized=True)
        self.request.assert_not_called()

    async def test_stop_idle_is_noop_not_toggle(self):
        await self.phone.set_planting(reading(False),running=False,consuming_test_authorized=True)
        self.request.assert_not_called()

    async def test_stop_partial_running_sheet_uses_positive_stop_evidence(self):
        r=reading();r["menu"].update(valid=False,selected=None,sheet_y=.591)
        await self.phone.set_planting(r,running=False,consuming_test_authorized=True)
        self.assertAlmostEqual(self.request.call_args.args[3]["y"],(.591-.015)*852)

    async def test_expand_requires_fresh_known_collapsed_sheet(self):
        with self.assertRaises(ValueError):
            await self.phone.expand_sheet(reading())
        r=reading();r["menu"].update(valid=False,sheet_y=.591)
        await self.phone.expand_sheet(r)
        self.assertIn("dragfromtoforduration",self.request.call_args.args[2])

    async def test_open_menu_needs_known_home_or_map(self):
        r=reading();r["menu"]["sheet_y"]=None
        with self.assertRaises(ValueError):
            await self.phone.open_menu(r)
        self.request.assert_not_called()

    async def test_other_device_rejected_before_connect(self):
        with self.assertRaises(ValueError):
            async with control.connect("other-device",Path("unused")):
                self.fail("unexpected connection")


class ControllerForegroundWaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_overall_budget_timeout_retains_last_foreground_wait_reason(self):
        async def fake_gate(_client):
            raise RuntimeError("active_app_mismatch")

        async def runner(_config):
            await asyncio.Event().wait()

        last_report = {}

        def report(item):
            last_report.update(item)

        original_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await original_sleep(0)

        with patched_controller(fake_gate, runner):
            # connect() intentionally enforces a one-second minimum budget;
            # make only the passive retry yield without adding one-second
            # sleeps so this stays a non-device regression test.
            with patch.object(control.asyncio, "sleep", side_effect=fast_sleep):
                with self.assertRaises(control.ControllerFault) as caught:
                    async with control.connect(control.TARGET_DEVICE, Path("unused"), budget=1,
                                               report=report):
                        self.fail("foreground wait should exhaust the outer budget")

        fault = caught.exception
        self.assertEqual(fault.diagnostics["controller_stage"], "foreground")
        self.assertEqual(fault.diagnostics["controller_error"], "timeout")
        self.assertEqual(fault.diagnostics["controller_wait_reason"],
                         "waiting_for_game_foreground")
        self.assertEqual(last_report["controller_wait_reason"],
                         "waiting_for_game_foreground")

    async def test_gate_timeout_clears_prior_wait_reason(self):
        calls = 0

        async def fake_gate(_client):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("active_app_mismatch")
            raise TimeoutError()

        async def runner(_config):
            await asyncio.Event().wait()

        last_report = {}

        def report(item):
            last_report.update(item)

        original_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await original_sleep(0)

        with patched_controller(fake_gate, runner):
            with patch.object(control.asyncio, "sleep", side_effect=fast_sleep):
                with self.assertRaises(control.ControllerFault) as caught:
                    async with control.connect(control.TARGET_DEVICE, Path("unused"), budget=10,
                                               report=report):
                        self.fail("gate timeout should fail before session creation")

        fault = caught.exception
        self.assertEqual(fault.diagnostics["controller_stage"], "foreground")
        self.assertEqual(fault.diagnostics["controller_error"], "timeout")
        self.assertNotIn("controller_wait_reason", fault.diagnostics)
        self.assertIsNone(last_report["controller_wait_reason"])

    async def test_foreground_wait_survives_eight_seconds_and_clears_reason(self):
        calls = 0
        release = asyncio.Event()

        async def fake_gate(_client):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("device_locked_or_unknown")
            if calls <= 10:
                raise RuntimeError("active_app_mismatch")

        async def runner(_config):
            await release.wait()

        reports = []
        original_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await original_sleep(0)

        with patched_controller(fake_gate, runner) as fixture:
            with patch.object(control.asyncio, "sleep", side_effect=fast_sleep):
                async with control.connect(control.TARGET_DEVICE, Path("unused"), budget=60,
                                           report=reports.append):
                    pass
            release.set()
        self.assertGreaterEqual(calls, 11)
        reasons = [item.get("controller_wait_reason") for item in reports]
        self.assertIn("waiting_for_device_unlock", reasons)
        self.assertIn("waiting_for_game_foreground", reasons)
        self.assertIsNone(reports[-1]["controller_wait_reason"])

    async def test_stop_during_foreground_wait_cancels_owned_runner_and_tunnel(self):
        waiting = asyncio.Event()

        async def fake_gate(_client):
            raise RuntimeError("active_app_mismatch")

        async def runner(_config):
            await asyncio.Event().wait()

        reports = []

        def report(item):
            reports.append(item)
            if item.get("controller_wait_reason"):
                waiting.set()

        with patched_controller(fake_gate, runner) as fixture:
            async def hold_connection():
                async with control.connect(control.TARGET_DEVICE, Path("unused"), budget=None,
                                           report=report):
                    await asyncio.Event().wait()

            task = asyncio.create_task(hold_connection())
            await asyncio.wait_for(waiting.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(any(call.args[1] == "POST" and call.args[2] == "/session"
                                  for call in fixture.request.await_args_list))
            fixture.tunnel.aclose.assert_awaited_once()

    async def test_runner_exit_during_foreground_wait_is_reported_immediately(self):
        async def fake_gate(_client):
            raise RuntimeError("active_app_mismatch")

        async def runner(_config):
            return None

        original_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await original_sleep(0)

        with patched_controller(fake_gate, runner):
            with patch.object(control.asyncio, "sleep", side_effect=fast_sleep):
                with self.assertRaisesRegex(control.ControllerFault, "runner_exited"):
                    async with control.connect(control.TARGET_DEVICE, Path("unused"), budget=60):
                        self.fail("runner should exit before session creation")


if __name__=="__main__":
    unittest.main()
