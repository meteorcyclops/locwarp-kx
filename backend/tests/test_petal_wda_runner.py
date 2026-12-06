"""Mock-only lifecycle tests for the experimental WDA runner bootstrap."""

import asyncio
import importlib.util
from pathlib import Path
import sys
import unittest


MODULE_PATH = Path(__file__).parents[2] / "scripts" / "petal_wda_runner.py"
sys.path.insert(0, str(MODULE_PATH.parent))
SPEC = importlib.util.spec_from_file_location("petal_wda_runner", MODULE_PATH)
RUNNER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = RUNNER
SPEC.loader.exec_module(RUNNER)


UDID = "00008000-0000000000000001"
RUNNER_BUNDLE = "com.example.locwarp.PetalAssistant.xctrunner"
EXPECTED_APP = "com.example.pikmin"


class FakeRsd:
    def __init__(self, udid=UDID):
        self.udid = udid


class FakeTunnel:
    instances = []

    def __init__(self, *, serial):
        self.serial = serial
        self.rsd = FakeRsd()
        self.opened = False
        self.closed = False
        type(self).instances.append(self)

    async def aopen(self):
        self.opened = True
        return self.rsd

    async def aclose(self):
        self.closed = True


class MismatchedTunnel(FakeTunnel):
    def __init__(self, *, serial):
        super().__init__(serial=serial)
        self.rsd.udid = "OTHER-DEVICE"


class CloseFailTunnel(FakeTunnel):
    async def aclose(self):
        self.closed = True
        raise RuntimeError("close failure")


class FakeConfig:
    pass


class FakeService:
    instances = []

    def __init__(self, provider):
        self.provider = provider
        self.started = asyncio.Event()
        self.cancelled = False
        type(self).instances.append(self)

    async def run(self, config):
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class ExitingService(FakeService):
    async def run(self, config):
        self.started.set()
        return None


class FakeClient:
    def __init__(self, *, service_provider, port, timeout, responses=None):
        self.service_provider = service_provider
        self.port = port
        self.timeout = timeout
        self.responses = responses or {}
        self.calls = []

    async def _request_json(self, method, path, payload):
        self.calls.append((method, path, payload))
        response = self.responses[path]
        if isinstance(response, BaseException):
            raise response
        return response


class Clock:
    def __call__(self):
        return asyncio.get_running_loop().time()


def good_responses():
    return {
        "/status": {"value": {"ready": True}},
        "/wda/locked": {"value": False},
        "/wda/activeAppInfo": {"value": {"bundleId": EXPECTED_APP}},
    }


class PetalWdaRunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeTunnel.instances.clear()
        FakeService.instances.clear()
        self.config_calls = []
        self.client = None
        self.responses = good_responses()

    async def config_factory(self, provider, runner):
        self.config_calls.append((provider, runner))
        return FakeConfig()

    def service_factory(self, provider):
        return FakeService(provider)

    def client_factory(self, *, service_provider, port, timeout):
        self.client = FakeClient(
            service_provider=service_provider,
            port=port,
            timeout=timeout,
            responses=self.responses,
        )
        return self.client

    async def run_bootstrap_case(self, **kwargs):
        return await RUNNER.run_bootstrap(
            udid=UDID,
            runner=RUNNER_BUNDLE,
            expected_app=EXPECTED_APP,
            duration=kwargs.pop("duration", 0.01),
            startup_timeout=kwargs.pop("startup_timeout", 2.0),
            tunnel_factory=kwargs.pop("tunnel_factory", FakeTunnel),
            config_factory=kwargs.pop("config_factory", self.config_factory),
            service_factory=kwargs.pop("service_factory", self.service_factory),
            client_factory=kwargs.pop("client_factory", self.client_factory),
            **kwargs,
        )

    async def test_happy_lifecycle_is_bounded_and_get_only(self):
        result = await self.run_bootstrap_case()

        self.assertEqual(result.state, "duration_elapsed")
        self.assertTrue(result.identity_verified)
        self.assertFalse(result.http_udid_evidence)
        self.assertEqual(result.checks["status"]["ready"], True)
        self.assertEqual(result.checks["locked"]["locked"], False)
        self.assertTrue(result.checks["active_app"]["bundle_id_match"])
        self.assertEqual(
            [call[:2] for call in self.client.calls],
            [("GET", "/status"), ("GET", "/wda/locked"), ("GET", "/wda/activeAppInfo")],
        )
        self.assertTrue(all(call[2] is None for call in self.client.calls))
        self.assertTrue(FakeService.instances[0].cancelled)
        self.assertTrue(FakeTunnel.instances[0].closed)

    async def test_identity_mismatch_prevents_config_and_runner(self):
        result = await self.run_bootstrap_case(tunnel_factory=MismatchedTunnel)

        self.assertEqual(result.state, "identity_mismatch")
        self.assertFalse(result.identity_verified)
        self.assertEqual(self.config_calls, [])
        self.assertEqual(FakeService.instances, [])
        self.assertTrue(FakeTunnel.instances[0].closed)

    async def test_runner_premature_exit_is_detected(self):
        result = await self.run_bootstrap_case(service_factory=lambda provider: ExitingService(provider))

        self.assertEqual(result.state, "runner_exited")
        self.assertTrue(result.checks["status"]["ready"])
        self.assertTrue(FakeTunnel.instances[0].closed)

    async def test_startup_timeout_cleans_tunnel_without_starting_runner(self):
        async def hanging_config(provider, runner):
            await asyncio.Event().wait()

        result = await self.run_bootstrap_case(config_factory=hanging_config, startup_timeout=0.03)

        self.assertEqual(result.state, "startup_timeout")
        self.assertEqual(FakeService.instances, [])
        self.assertTrue(FakeTunnel.instances[0].closed)

    async def test_locked_state_fails_closed_and_never_holds(self):
        self.responses["/wda/locked"] = {"value": True}

        result = await self.run_bootstrap_case()

        self.assertEqual(result.state, "device_locked_or_unknown")
        self.assertEqual(list(result.checks), ["status"])
        self.assertEqual(result.cleanup["runner"], "cancelled")
        self.assertTrue(FakeTunnel.instances[0].closed)

    async def test_active_app_requires_exact_expected_app_bundle(self):
        self.responses["/wda/activeAppInfo"] = {
            "value": {"bundleId": "com.example.other"}
        }

        result = await self.run_bootstrap_case()

        self.assertEqual(result.state, "active_app_mismatch")
        self.assertEqual(list(result.checks), ["status", "locked"])

    async def test_duration_is_capped_by_validation(self):
        with self.assertRaises(ValueError):
            await self.run_bootstrap_case(duration=RUNNER.MAX_DURATION_SECONDS + 1)

    async def test_only_runner_bundles_are_accepted(self):
        with self.assertRaises(ValueError):
            await RUNNER.run_bootstrap(
                udid=UDID,
                runner="com.example.game",
                expected_app=EXPECTED_APP,
                duration=0.01,
                tunnel_factory=FakeTunnel,
                config_factory=self.config_factory,
                service_factory=self.service_factory,
                client_factory=self.client_factory,
            )

    async def test_runner_can_be_alive_while_expected_game_is_foreground(self):
        result = await self.run_bootstrap_case()

        self.assertEqual(result.state, "duration_elapsed")
        self.assertEqual(result.runner, RUNNER_BUNDLE)
        self.assertEqual(result.expected_app, EXPECTED_APP)
        self.assertTrue(result.checks["active_app"]["bundle_id_match"])

    async def test_empty_expected_app_is_rejected(self):
        with self.assertRaises(ValueError):
            await RUNNER.run_bootstrap(
                udid=UDID,
                runner=RUNNER_BUNDLE,
                expected_app="",
                duration=0.01,
                tunnel_factory=FakeTunnel,
                config_factory=self.config_factory,
                service_factory=self.service_factory,
                client_factory=self.client_factory,
            )

    async def test_unknown_wda_path_is_rejected_before_http(self):
        with self.assertRaises(RUNNER.RunnerBootstrapError):
            await RUNNER._wda_get(self.client_factory(
                service_provider=FakeRsd(), port=8100, timeout=1.0
            ), "/session", 0.1)

    async def test_external_cancellation_cleans_runner_and_tunnel(self):
        task = asyncio.create_task(self.run_bootstrap_case(duration=1.0))
        await asyncio.sleep(0.02)
        task.cancel()

        result = await task

        self.assertEqual(result.state, "cancelled")
        self.assertEqual(result.cleanup["runner"], "cancelled")
        self.assertEqual(result.cleanup["tunnel"], "closed")

    async def test_cleanup_failure_cannot_report_success(self):
        result = await self.run_bootstrap_case(tunnel_factory=CloseFailTunnel)

        self.assertEqual(result.state, "cleanup_failed")
        self.assertEqual(result.reason, "cleanup_failed")
        self.assertEqual(result.cleanup["tunnel"], "close_error")


if __name__ == "__main__":
    unittest.main()
