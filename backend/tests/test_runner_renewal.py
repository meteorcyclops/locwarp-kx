"""One-click runner renewal: fixed steps, never while the runner is in use.

Field cases 2026-10-24 and 2026-11-01: the free 7-day profile expired and the
assistant failed with runner_signature_invalid until a manual xcodebuild +
devicectl session.  2026-11-03: a still-valid cached profile is reused by
Xcode, so renewal must move it aside first.  No real build or device here.
"""

import asyncio
import datetime as dt
import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import petals
from core.runner_renewal import (
    BUILT_RUNNER,
    PRODUCT_BUNDLE_ID,
    RunnerRenewal,
    RunnerRenewalError,
    classify_build_output,
    classify_install_output,
    read_profile,
)
from core.mushroom_runner_profile import RUNNER_BUNDLE_ID
from core.petal_service import DEVICE_UDID as UDID

TEAM = "ABCDE12345"
NOW = dt.datetime(2026, 11, 3, 7, 0, tzinfo=dt.timezone.utc).timestamp()


def profile_bytes(*, expires: float, app_id: str = f"{TEAM}.{RUNNER_BUNDLE_ID}", devices=(UDID,)) -> bytes:
    plist = plistlib.dumps({
        "ExpirationDate": dt.datetime.fromtimestamp(expires, dt.timezone.utc).replace(tzinfo=None),
        "Entitlements": {"application-identifier": app_id},
        "ProvisionedDevices": list(devices),
    })
    return b"\x30\x80CMS-envelope" + plist + b"\x00signature"


class Fixture:
    def __init__(self, test, *, team=TEAM, cached_expires=NOW + 2 * 86400):
        tmp = Path(tempfile.mkdtemp())
        test.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        self.root = tmp / "runner"
        (self.root / "source" / "WebDriverAgent.xcodeproj").mkdir(parents=True)
        if team:
            (self.root / "renewal.json").write_text(json.dumps({"team_id": team}))
        self.developer = tmp / "Developer"
        (self.developer / "usr" / "bin").mkdir(parents=True)
        (self.developer / "usr" / "bin" / "xcodebuild").write_text("")
        self.profiles = tmp / "Provisioning Profiles"
        self.profiles.mkdir()
        self.cached = self.profiles / "cached-runner.mobileprovision"
        if cached_expires is not None:
            self.cached.write_bytes(profile_bytes(expires=cached_expires))
        self.foreign = self.profiles / "other-app.mobileprovision"
        self.foreign.write_bytes(profile_bytes(expires=NOW + 86400, app_id=f"{TEAM}.com.example.other"))
        self.commands = []
        self.build_result = (0, "** TEST BUILD SUCCEEDED **")
        self.install_result = (0, "App installed:")
        self.built_expires = NOW + 7 * 86400
        self.built_devices = (UDID,)
        self.busy_answers = []
        self.refreshed = []

    async def run(self, argv, *, timeout, env, log):
        self.commands.append(list(argv))
        assert env["DEVELOPER_DIR"] == str(self.developer)
        if argv[0].endswith("xcodebuild"):
            if self.build_result[0] == 0:
                app = self.root / "DerivedData" / BUILT_RUNNER
                app.mkdir(parents=True, exist_ok=True)
                (app / "embedded.mobileprovision").write_bytes(
                    profile_bytes(expires=self.built_expires, devices=self.built_devices))
            return self.build_result
        return self.install_result

    def busy(self):
        return self.busy_answers.pop(0) if self.busy_answers else None

    async def refresh(self, udid):
        self.refreshed.append(udid)

    def renewal(self):
        return RunnerRenewal(root=self.root, developer_dir=self.developer, profile_dirs=(self.profiles,),
                             run=self.run, clock=lambda: NOW, busy=self.busy, profile_refresh=self.refresh,
                             platform="darwin")


async def renew(renewal):
    await renewal.start(UDID)
    await renewal.wait()
    return renewal.status()


class RunnerRenewalTests(unittest.IsolatedAsyncioTestCase):
    async def test_windows_reports_that_renewal_needs_a_mac(self):
        fx = Fixture(self)
        renewal = RunnerRenewal(root=fx.root, developer_dir=fx.developer, profile_dirs=(fx.profiles,),
                                run=fx.run, clock=lambda: NOW, platform="win32")
        self.assertEqual(renewal.readiness(), "mac_required")

    async def test_renewal_moves_the_cached_profile_builds_and_installs(self):
        fx = Fixture(self)
        status = await renew(fx.renewal())
        self.assertEqual((status["state"], status["error"]), ("succeeded", None), status)
        self.assertEqual(status["expires_at"], fx.built_expires)
        self.assertEqual(status["previous_expires_at"], NOW + 2 * 86400)
        self.assertFalse(fx.cached.exists(), "Xcode must not reuse the cached profile")
        self.assertTrue(fx.foreign.exists(), "other apps' profiles are left alone")
        self.assertEqual(len(list((fx.root / "replaced-profiles").rglob("*.mobileprovision"))), 1)
        build, install = fx.commands
        self.assertIn(f"DEVELOPMENT_TEAM={TEAM}", build)
        self.assertIn(f"PRODUCT_BUNDLE_IDENTIFIER={PRODUCT_BUNDLE_ID}", build)
        self.assertIn("-allowProvisioningUpdates", build)
        self.assertEqual(build[build.index("-derivedDataPath") + 1], str(fx.root / "DerivedData"))
        self.assertEqual(install[:7], ["/usr/bin/xcrun", "devicectl", "device", "install", "app", "--device", UDID])
        self.assertEqual(fx.refreshed, [UDID])
        last = json.loads((fx.root / "renewal.json").read_text())
        self.assertEqual(last["team_id"], TEAM)
        self.assertEqual(last["last"], {"renewed_at": NOW, "expires_at": fx.built_expires})
        self.assertEqual(fx.renewal().status()["last_expires_at"], fx.built_expires)

    async def test_a_profile_that_is_not_later_is_never_installed(self):
        fx = Fixture(self)
        fx.built_expires = NOW + 2 * 86400
        status = await renew(fx.renewal())
        self.assertEqual((status["state"], status["error"]), ("failed", "not_extended"))
        self.assertEqual(len(fx.commands), 1, "no devicectl install")

    async def test_a_profile_without_this_phone_is_never_installed(self):
        fx = Fixture(self)
        fx.built_devices = ("00008000-0000000000000003",)
        status = await renew(fx.renewal())
        self.assertEqual(status["error"], "device_not_in_profile")
        self.assertEqual(len(fx.commands), 1)

    async def test_signed_out_xcode_restores_the_cached_profile(self):
        fx = Fixture(self)
        fx.build_result = (65, 'error: No Accounts: Add a new account in Accounts settings.')
        status = await renew(fx.renewal())
        self.assertEqual(status["error"], "account_signin_required")
        self.assertTrue(fx.cached.exists())

    async def test_runner_in_use_blocks_the_start_and_moves_nothing(self):
        fx = Fixture(self)
        fx.busy_answers = ["assistant_running"]
        renewal = fx.renewal()
        with self.assertRaises(RunnerRenewalError) as caught:
            await renewal.start(UDID)
        self.assertEqual(caught.exception.code, "assistant_running")
        self.assertTrue(fx.cached.exists())
        self.assertEqual(fx.commands, [])

    async def test_runner_taken_during_the_build_skips_the_install(self):
        fx = Fixture(self)
        fx.busy_answers = [None, "mushroom_running"]
        status = await renew(fx.renewal())
        self.assertEqual(status["error"], "mushroom_running")
        self.assertEqual(len(fx.commands), 1)

    async def test_unreachable_phone_is_reported_after_a_good_build(self):
        fx = Fixture(self)
        fx.install_result = (1, "ERROR: Unable to locate a device matching the provided identifier")
        status = await renew(fx.renewal())
        self.assertEqual(status["error"], "device_unreachable")
        self.assertIsNone(fx.renewal().status()["last_expires_at"])

    async def test_missing_setup_is_reported_before_anything_runs(self):
        fx = Fixture(self, team=None)
        renewal = fx.renewal()
        self.assertEqual(renewal.status()["unavailable_reason"], "team_missing")
        with self.assertRaises(RunnerRenewalError) as caught:
            await renewal.start(UDID)
        self.assertEqual((caught.exception.code, caught.exception.status_code), ("team_missing", 503))
        self.assertEqual(fx.commands, [])

    async def test_only_one_renewal_runs_at_a_time(self):
        fx = Fixture(self, cached_expires=None)
        gate = asyncio.Event()
        original = fx.run

        async def slow_run(argv, **kwargs):
            await gate.wait()
            return await original(argv, **kwargs)

        fx.run = slow_run
        renewal = fx.renewal()
        await renewal.start(UDID)
        self.assertTrue(renewal.busy)
        with self.assertRaises(RunnerRenewalError) as caught:
            await renewal.start(UDID)
        self.assertEqual(caught.exception.code, "renewal_in_progress")
        gate.set()
        await renewal.wait()
        self.assertEqual(renewal.status()["state"], "succeeded", "no cached profile: nothing to compare")


class RunnerRenewalHelperTests(unittest.TestCase):
    def test_profile_plist_is_read_from_the_envelope(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.mobileprovision"
            path.write_bytes(profile_bytes(expires=NOW))
            self.assertEqual(read_profile(path)["ProvisionedDevices"], [UDID])
            path.write_bytes(b"not a profile")
            self.assertIsNone(read_profile(path))

    def test_failure_text_is_classified_into_closed_codes(self):
        self.assertEqual(classify_build_output("No account for team \"X\"."), "account_signin_required")
        self.assertEqual(classify_build_output("error: No profiles for 'x' were found"), "signing_failed")
        self.assertEqual(classify_build_output("error: compile failed"), "build_failed")
        self.assertEqual(classify_install_output("The device is locked."), "device_locked")
        self.assertEqual(classify_install_output("weird"), "install_failed")


class RunnerApiTests(unittest.TestCase):
    def setUp(self):
        fx = Fixture(self)
        self.renewal = RunnerRenewal(root=fx.root, developer_dir=fx.developer, profile_dirs=(fx.profiles,),
                                     run=fx.run, clock=lambda: NOW, busy=petals._runner_in_use,
                                     platform="darwin")
        self.service = SimpleNamespace(snapshot=lambda: {"state": "off", "worker_running": False})
        app = FastAPI()
        app.include_router(petals.router)
        self.client = TestClient(app)
        self.addCleanup(patch.stopall)
        patch.object(petals, "runner_renewal", self.renewal).start()
        patch.object(petals, "_petal_service", self.service).start()
        patch.object(petals, "_mushroom_in_use", lambda: False).start()

        async def profile(udid, *, refresh=False):
            return {"status": "ok", "expires_at": NOW + 86400, "seconds_left": 86400.0}

        patch.object(petals, "_runner_profile", profile).start()

    def test_runner_status_has_profile_and_renewal(self):
        body = self.client.get("/api/petals/runner").json()
        self.assertEqual(body["profile"]["status"], "ok")
        self.assertEqual(body["renewal"]["state"], "idle")
        self.assertTrue(body["renewal"]["ready"])

    def test_renew_requires_the_exact_phone_and_confirmation(self):
        self.assertEqual(self.client.post("/api/petals/runner/renew", json={"udid": UDID, "confirmed": False}).status_code, 422)
        response = self.client.post("/api/petals/runner/renew", json={"udid": "other", "confirmed": True})
        self.assertEqual((response.status_code, response.json()["detail"]["code"]), (403, "device_not_allowed"))

    def test_start_and_scan_are_refused_while_renewing(self):
        with patch.object(type(self.renewal), "busy", new=property(lambda _self: True)):
            for path in ("/api/petals/start", "/api/petals/catalog/scan"):
                response = self.client.post(path, json={"udid": UDID, "confirmed": True})
                self.assertEqual((response.status_code, response.json()["detail"]["code"]), (409, "runner_renewal_busy"))

    def test_running_watcher_blocks_renewal(self):
        self.service.snapshot = lambda: {"state": "watching", "worker_running": True}
        response = self.client.post("/api/petals/runner/renew", json={"udid": UDID, "confirmed": True})
        self.assertEqual((response.status_code, response.json()["detail"]["code"]), (409, "assistant_running"))


if __name__ == "__main__":
    unittest.main()
