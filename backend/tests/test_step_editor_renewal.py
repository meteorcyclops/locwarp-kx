"""StepEditor one-click renewal through the external refresh script."""
import asyncio
import datetime as dt
import json
import plistlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import fcntl
except ImportError:  # Windows: the renewal script and its lock are macOS-only
    fcntl = None

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import step_editor as step_editor_api
from core import step_editor_renewal
from core.step_editor_renewal import StepEditorRenewal, classify_script_output, lock_held

NOW = dt.datetime(2026, 11, 19, 7, 0, tzinfo=dt.timezone.utc).timestamp()
FORCE_SCRIPT = "parser.add_argument('--force', action='store_true')\n"


def profile_bytes(expires: float) -> bytes:
    plist = plistlib.dumps({
        "ExpirationDate": dt.datetime.fromtimestamp(expires, dt.timezone.utc).replace(tzinfo=None),
    })
    return b"\x30\x80CMS-envelope" + plist + b"\x00signature"


class Fixture:
    def __init__(self, test, *, script_text=FORCE_SCRIPT, configured=True, expires=NOW + 6 * 86400):
        tmp = Path(tempfile.mkdtemp())
        test.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        self.root = tmp / "step_editor"
        self.root.mkdir()
        self.work = tmp / "work"
        self.work.mkdir()
        self.script = self.work / "refresh.py"
        self.script.write_text(script_text)
        self.app = tmp / "StepEditorResigned.app"
        self.app.mkdir()
        self.set_expiry(expires)
        if configured:
            (self.root / "renewal.json").write_text(json.dumps({
                "script": str(self.script), "python": sys.executable, "app": str(self.app),
            }))
        self.commands = []
        self.result = (0, "Current cached profile expires ...\nSUCCESS: installed and verified")
        self.renewed_expiry = NOW + 7 * 86400

    def set_expiry(self, expires):
        (self.app / "embedded.mobileprovision").write_bytes(profile_bytes(expires))

    async def run(self, argv, *, timeout, env, log):
        self.commands.append(list(argv))
        if self.result[0] == 0 and "SUCCESS:" in self.result[1]:
            self.set_expiry(self.renewed_expiry)
        return self.result

    def renewal(self):
        return StepEditorRenewal(root=self.root, run=self.run, clock=lambda: NOW)


async def renew(renewal):
    await renewal.start()
    await renewal.wait()
    return renewal.status()


class StepEditorRenewalTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_reports_cached_expiry_and_force_support(self):
        status = Fixture(self).renewal().status()
        self.assertEqual(status["expires_at"], NOW + 6 * 86400)
        self.assertTrue(status["ready"])
        self.assertTrue(status["supports_force"])
        self.assertFalse(status["running_elsewhere"])

    async def test_success_runs_the_script_with_force_and_records_it(self):
        fx = Fixture(self)
        status = await renew(fx.renewal())
        self.assertEqual(fx.commands, [[sys.executable, str(fx.script), "--force"]])
        self.assertEqual((status["state"], status["error"]), ("succeeded", None))
        self.assertEqual(status["expires_at"], NOW + 7 * 86400)
        self.assertEqual(status["previous_expires_at"], NOW + 6 * 86400)
        self.assertEqual(json.loads((fx.root / "renewal.json").read_text())["last"], {"renewed_at": NOW})

    async def test_success_without_a_later_profile_is_not_extended(self):
        fx = Fixture(self)
        fx.renewed_expiry = NOW + 6 * 86400
        status = await renew(fx.renewal())
        self.assertEqual((status["state"], status["error"]), ("failed", "not_extended"))

    async def test_script_errors_become_closed_codes(self):
        fx = Fixture(self)
        fx.result = (1, "ERROR: Expected iPhone is not connected over USB; connect and unlock it")
        status = await renew(fx.renewal())
        self.assertEqual((status["state"], status["error"]), ("failed", "device_not_connected"))

    async def test_unconfigured_or_old_script_refuses_to_start(self):
        for fixture, code in ((Fixture(self, configured=False), "not_configured"),
                              (Fixture(self, script_text="parser.add_argument('--exercise')\n"), "force_unsupported")):
            renewal = fixture.renewal()
            with self.assertRaises(Exception) as caught:
                await renewal.start()
            self.assertEqual((caught.exception.code, caught.exception.status_code), (code, 503))
            self.assertEqual(fixture.commands, [])
        status = Fixture(self, script_text="parser.add_argument('--exercise')\n").renewal().status()
        self.assertTrue(status["ready"])
        self.assertFalse(status["supports_force"])

    @unittest.skipIf(fcntl is None, "flock is unavailable on Windows")
    async def test_scheduled_run_holding_the_lock_blocks_the_button(self):
        fx = Fixture(self)
        lock = (fx.work / "refresh-v2.lock").open("a")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        renewal = fx.renewal()
        self.assertTrue(renewal.status()["running_elsewhere"])
        with self.assertRaises(Exception) as caught:
            await renewal.start()
        self.assertEqual(caught.exception.code, "renewal_running_elsewhere")
        fcntl.flock(lock, fcntl.LOCK_UN)
        self.assertFalse(renewal.status()["running_elsewhere"])

    async def test_second_start_while_running_is_refused(self):
        fx = Fixture(self)
        release = asyncio.Event()

        async def slow(argv, *, timeout, env, log):
            await release.wait()
            return (1, "ERROR: x")

        renewal = StepEditorRenewal(root=fx.root, run=slow, clock=lambda: NOW)
        await renewal.start()
        with self.assertRaises(Exception) as caught:
            await renewal.start()
        self.assertEqual(caught.exception.code, "renewal_in_progress")
        release.set()
        await renewal.wait()

    async def test_timeout_is_reported(self):
        fx = Fixture(self)

        async def times_out(argv, *, timeout, env, log):
            raise asyncio.TimeoutError

        renewal = StepEditorRenewal(root=fx.root, run=times_out, clock=lambda: NOW)
        status = await renew(renewal)
        self.assertEqual(status["error"], "timeout")


class StepEditorHelperTests(unittest.TestCase):
    def test_classify_script_output(self):
        cases = {
            "SKIPPED: another renewal is already running": "renewal_running_elsewhere",
            "ERROR: Command timed out: /usr/bin/xcodebuild; installation state may be unknown": "timeout",
            "ERROR: HealthKit entitlement missing or disabled": "entitlement_missing",
            "ERROR: Provisioning profile does not include the expected iPhone": "device_not_in_profile",
            "ERROR: Build did not produce a newer provisioning profile; refusing installation": "not_extended",
            "ERROR: Cached app is missing and no verified backup was found": "app_missing",
            "ERROR: Installer exited without its success confirmation; check device before retrying": "install_failed",
            "ERROR: Command failed (65): /usr/bin/xcodebuild\nNo Accounts: Add a new account": "account_signin_required",
            "ERROR: Command failed (65): /usr/bin/xcodebuild\nerror: compile": "build_failed",
            "Traceback": "unknown",
        }
        for output, code in cases.items():
            self.assertEqual(classify_script_output(output), code, output)

    def test_missing_lock_file_is_not_held(self):
        self.assertFalse(lock_held(Path(tempfile.gettempdir()) / "no-such-step-editor.lock"))

    def test_lock_probe_without_flock_reports_free(self):
        with tempfile.NamedTemporaryFile() as lock, patch.object(step_editor_renewal, "fcntl", None):
            self.assertFalse(lock_held(Path(lock.name)))


class StepEditorApiTests(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture(self)
        app = FastAPI()
        app.include_router(step_editor_api.router)
        self.client = TestClient(app)
        patcher = patch.object(step_editor_api, "step_editor_renewal", self.fx.renewal())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_status(self):
        body = self.client.get("/api/step-editor/renewal").json()
        self.assertEqual((body["state"], body["ready"], body["supports_force"]), ("idle", True, True))

    def test_renew_requires_confirmation(self):
        response = self.client.post("/api/step-editor/renewal/renew", json={"confirmed": False})
        self.assertEqual((response.status_code, response.json()["detail"]["code"]), (428, "confirmation_required"))
        self.assertEqual(self.fx.commands, [])


if __name__ == "__main__":
    unittest.main()
