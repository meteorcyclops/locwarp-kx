"""The controller's 7-day signature: read the phone's profiles, never write."""
from __future__ import annotations

import asyncio
import datetime as dt
import plistlib
import re
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase

from core import mushroom_runner_profile as rp
from tests.test_mushroom_resilient_scan import FakeClock, RadarObserver, make_service, start_plan

NOW = 1_800_000_000.0


def profile(app_id, expires, *, name="iOS Team Provisioning Profile"):
    return {"Name": name, "ExpirationDate": dt.datetime.fromtimestamp(expires, dt.timezone.utc).replace(tzinfo=None),
            "Entitlements": {"application-identifier": app_id}, "TeamIdentifier": ["TEAMID0000"]}


RUNNER = f"TEAMID0000.{rp.RUNNER_BUNDLE_ID}"


class SummaryTests(TestCase):
    def test_newest_runner_profile_wins_over_old_and_foreign_ones(self):
        result = rp.summarize([profile(RUNNER, NOW - 86400), profile(RUNNER, NOW + 5 * 86400),
                               profile("TEAMID0000.com.example.other", NOW + 30 * 86400)], now=NOW)
        self.assertEqual(result["status"], "ok")
        self.assertAlmostEqual(result["seconds_left"], 5 * 86400, delta=1)

    def test_statuses(self):
        self.assertEqual(rp.summarize([profile(RUNNER, NOW - 1)], now=NOW)["status"], "expired")
        self.assertEqual(rp.summarize([profile(RUNNER, NOW + 3600)], now=NOW)["status"], "expiring")
        self.assertEqual(rp.summarize([profile("X.com.example", NOW + 9e5)], now=NOW)["status"], "unknown")
        self.assertEqual(rp.summarize([{"junk": 1}, "x"], now=NOW)["status"], "unknown")

    def test_real_profile_bytes_parse(self):
        from pymobiledevice3.services.misagent import ProvisioningProfile
        raw = b"\x30\x82cms-header" + plistlib.dumps(profile(RUNNER, NOW + 86400 * 3)) + b"cms-signature"
        parsed = ProvisioningProfile(raw).plist
        self.assertEqual(rp.summarize([parsed], now=NOW)["status"], "ok")

    def test_module_only_ever_reads(self):
        source = Path(rp.__file__).read_text(encoding="utf-8")
        code = "\n".join(line.split("#", 1)[0] for line in source.splitlines())
        self.assertIn("copy_all()", code)
        self.assertIsNone(re.search(r"\.(install|remove)\s*\(|\"(Install|Remove)\"", code))


class CheckTests(IsolatedAsyncioTestCase):
    async def test_cached_and_status_recomputed_on_hit(self):
        calls, clock = [], {"t": NOW}

        async def reader(_lockdown):
            calls.append(1)
            return [profile(RUNNER, NOW + 100)]
        check = rp.RunnerProfileCheck(lambda _u: object(), clock=lambda: clock["t"], reader=reader)
        self.assertEqual((await check("u"))["status"], "expiring")
        clock["t"] = NOW + 200   # past expiry, still inside the cache window
        self.assertEqual((await check("u"))["status"], "expired")
        self.assertEqual(len(calls), 1)
        await check("u", refresh=True)
        self.assertEqual(len(calls), 2)

    async def test_failures_are_unknown_never_raise(self):
        async def broken(_lockdown):
            raise ConnectionError("tunnel closed")

        async def hangs(_lockdown):
            await asyncio.sleep(3600)
        self.assertEqual((await rp.RunnerProfileCheck(lambda _u: None)("u"))["reason"], "device_not_connected")
        self.assertEqual((await rp.RunnerProfileCheck(lambda _u: 1, reader=broken)("u"))["status"], "unknown")
        original = rp.READ_TIMEOUT_SECONDS
        rp.READ_TIMEOUT_SECONDS = .01
        try:
            self.assertEqual((await rp.RunnerProfileCheck(lambda _u: 1, reader=hangs)("u"))["status"], "unknown")
        finally:
            rp.READ_TIMEOUT_SECONDS = original


class AdmissionTests(IsolatedAsyncioTestCase):
    async def run_with(self, check):
        clock = FakeClock()
        observer = RadarObserver(clock)
        service = make_service(clock, observer)
        service.runner_check = check
        try:
            await start_plan(service, cities=2, max_unknown_streak=8)
        except Exception as exc:  # FinderError from start()
            return service, observer, exc
        return service, observer, None

    async def test_expired_signature_refuses_before_any_gps(self):
        async def expired(_udid):
            return {"status": "expired", "expires_at": NOW - 1}
        service, observer, error = await self.run_with(expired)
        self.assertEqual(getattr(error, "code", None), "runner_signature_invalid")
        self.assertEqual(service._test_writes, [])
        self.assertEqual(observer.inspect_calls, [])

    async def test_unknown_or_failed_reads_never_block(self):
        async def unknown(_udid):
            return {"status": "unknown"}

        async def broken(_udid):
            raise RuntimeError("misagent unavailable")
        for check in (unknown, broken):
            with self.subTest(check=check.__name__):
                service, observer, error = await self.run_with(check)
                self.assertIsNone(error)
                self.assertGreater(len(service._test_writes), 0)
