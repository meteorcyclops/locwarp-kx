"""Offline catalog identity/queue supervision; no phone or GPS access."""
import asyncio
import copy
import json
import unittest
from unittest.mock import AsyncMock
from core.petal_catalog import (COUNT_TTL_SECONDS, CatalogAccumulator, default_queue,
    empty_catalog, flower_name, header_matches, load_queue, merge_catalog,
    merge_inventory, sanitize_catalog, validate_queue)
from core.petal_service import PetalBusyError, PetalInputError, MAX_OUTPUT_LINE, MAX_PREFERENCES_BYTES
from test_petal_service import PetalServiceTests, _FakeProcess


class CatalogTests(unittest.TestCase):
    def test_dynamic_exact_chinese_species_without_petal_suffix(self):
        self.assertEqual(flower_name("白色洋桔梗"), "白色洋桔梗")
        self.assertEqual(flower_name("粉蝶花"), "粉蝶花")
        self.assertEqual(flower_name("向日葵"), "向日葵")
        for value in (None,"白色花瓣\n", "向日葵\n", "http://secret", "購買花瓣", "white petals", "" ):
            self.assertIsNone(flower_name(value))

    def test_rare_not_enabled_by_discovery(self):
        catalog = empty_catalog()
        request = dict(revision=0,entries=[dict(flower_id="白色洋桔梗",reserve=0)],repeat=True)
        with self.assertRaises(ValueError): validate_queue(request,catalog)
        catalog["entries"] = [dict(id="白色洋桔梗",verified=True)]
        self.assertEqual(validate_queue(request,catalog)["entries"],request["entries"])
        self.assertNotIn("白色洋桔梗",[e["flower_id"] for e in default_queue()["entries"]])

    def test_queue_rejects_duplicates_boolean_reserves_and_stale_revision(self):
        original = default_queue()
        with self.assertRaisesRegex(ValueError,"revision_conflict"):
            validate_queue(original,empty_catalog(),expected_revision=2)
        for reserve in (True,-1,10001,None):
            request = copy.deepcopy(original)
            request["entries"][0]["reserve"] = reserve
            with self.assertRaises(ValueError): validate_queue(request,empty_catalog())
        original["entries"].append(original["entries"][0])
        with self.assertRaises(ValueError): validate_queue(original,empty_catalog())

    def test_inventory_two_distinct_frames_and_no_coordinate_persistence(self):
        acc = CatalogAccumulator("a"*32,100)
        frame = dict(observed_at=100,catalog=dict(cards={"白色洋桔梗":dict(count=0,confidence=1,tap=[.5,.7])}))
        acc.observe(frame)
        self.assertFalse(acc.snapshot()["entries"][0]["verified"])
        acc.observe(frame)
        self.assertFalse(acc.snapshot()["entries"][0]["verified"])
        frame["observed_at"] = 101
        acc.observe(frame)
        entry = acc.snapshot()["entries"][0]
        self.assertTrue(entry["verified"])
        self.assertEqual(entry["count"],0)
        self.assertNotIn("tap",entry)
        frame["observed_at"],frame["catalog"]["cards"]["白色洋桔梗"]["count"] = 102,8
        acc.observe(frame)
        self.assertFalse(acc.snapshot()["entries"][0]["verified"])

    def test_thumbnail_requires_all_samples_and_rejects_changes(self):
        self.assertTrue(header_matches([100]*48,[101]*48))
        self.assertFalse(header_matches([100]*48,[170]*48))
        self.assertFalse(header_matches(None,[100]*48))
        self.assertFalse(header_matches([float("nan")]*48,[100]*48))

    def test_sanitizer_removes_geometry_and_unknown_stock_stays_unknown(self):
        value = empty_catalog()
        value["entries"] = [dict(id="白色洋桔梗",name="白色洋桔梗",count=None,
                                confidence=1,verified=True,tap=[.5,.7])]
        entry = sanitize_catalog(value)["entries"][0]
        self.assertFalse(entry["verified"])
        self.assertIsNone(entry["count"])
        self.assertNotIn("tap",entry)

    def test_logical_location_and_coverage_are_bounded_and_coordinate_free(self):
        value = empty_catalog()
        value.update(state="partial", reason="page_observed", scan_id="a" * 32,
                     updated_at=1788800000.0, page_count=9999)
        value["coverage"] = {
            "scan_id": "a" * 32,
            "top_confirmed": True,
            "bottom_confirmed": True,
            "slot_evidence": True,
            "continuity_gaps": 0,
            "unresolved_slots": [
                {"row": 2, "column": 1, "page": 3, "row_y": .61,
                 "state": "obscured", "name": None, "tap": [999, 999]},
                {"row": -1, "column": 999, "page": 9999,
                 "state": "secret", "raw": "do not persist"},
            ],
        }
        value["entries"] = [{
            "id": "白色洋桔梗", "name": "白色洋桔梗", "count": 7,
            "confidence": .98, "identity_confidence": .97,
            "identity_verified": True, "count_verified": True, "current": True,
            "tap": [.2, .61], "bbox": [.1, .5, .3, .7],
            "location": {"page": 3, "row": 2, "column": 1, "row_y": .61,
                         "anchors": ["白色洋桔梗", "黃色洋桔梗", "raw text"],
                         "scan_id": "a" * 32, "evidence_at": 1788800000.0},
        }]
        result = sanitize_catalog(value)
        self.assertEqual(result["page_count"], 160)
        self.assertEqual(result["state"], "partial")
        self.assertFalse(result["coverage"]["complete"])
        self.assertEqual(len(result["coverage"]["unresolved_slots"]), 1)
        location = result["entries"][0]["location"]
        self.assertEqual(location["page_index"], 3)
        self.assertEqual(location["row"], 2)
        self.assertEqual(location["column"], 1)
        self.assertEqual(location["label_y"], .61)
        self.assertEqual(location["neighbor_names"], ["黃色洋桔梗"])
        self.assertNotIn("tap", location)
        self.assertNotIn("bbox", location)
        self.assertNotIn("tap", result["entries"][0])

    def test_complete_requires_top_bottom_slot_evidence_and_no_gaps(self):
        value = empty_catalog()
        value.update(state="complete", reason="scan_complete", scan_id="b" * 32)
        value["coverage"] = {"scan_id": "b" * 32, "bottom_confirmed": True}
        result = sanitize_catalog(value)
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reason"], "coverage_incomplete")
        self.assertFalse(result["coverage"]["complete"])
        value["coverage"] = {"scan_id": "b" * 32, "top_confirmed": True,
                              "bottom_confirmed": True, "slot_evidence": True,
                              "continuity_gaps": 0, "unresolved_slots": []}
        result = sanitize_catalog(value)
        self.assertEqual(result["state"], "complete")
        self.assertTrue(result["coverage"]["complete"])

    def test_record_view_separates_identity_from_current_count(self):
        acc = CatalogAccumulator("c" * 32, 100)
        first = {"observed_at": 100, "catalog": {"cards": {
            "白色洋桔梗": {"count": 8, "confidence": 1, "tap": [.2, .6]},
        }}}
        second = {"observed_at": 101, "catalog": {"cards": {
            "白色洋桔梗": {"count": 8, "confidence": 1, "tap": [.2, .6]},
        }}}
        acc.record_view(first, second, page_index=4, top_confirmed=True,
                        unresolved_slots=[{"row": 4, "column": 1, "page": 4,
                                           "state": "unread"}])
        entry = acc.snapshot()["entries"][0]
        self.assertTrue(entry["identity_verified"])
        self.assertTrue(entry["count_verified"])
        self.assertTrue(entry["current"])
        self.assertTrue(entry["verified"])
        self.assertEqual(entry["location"]["page_index"], 4)
        self.assertEqual(entry["location"]["view_rank"], 0)
        self.assertNotIn("tap", entry)
        self.assertFalse(acc.snapshot()["coverage"]["complete"])

    def test_merge_partial_empty_retains_old_identity_but_revokes_current_count(self):
        previous = empty_catalog()
        previous.update(state="complete", reason="scan_complete", scan_id="d" * 32)
        previous["coverage"] = {"scan_id": "d" * 32, "top_confirmed": True,
                                "bottom_confirmed": True, "slot_evidence": True,
                                "continuity_gaps": 0}
        previous["entries"] = [{"id": "白色洋桔梗", "name": "白色洋桔梗", "count": 4,
                                 "confidence": 1, "verified": True,
                                 "identity_verified": True, "count_verified": True,
                                 "current": True}]
        incoming = empty_catalog()
        incoming.update(state="partial", reason="scan_failed", scan_id="e" * 32)
        merged = merge_catalog(previous, incoming)
        entry = merged["entries"][0]
        self.assertEqual(entry["count"], 4)
        self.assertTrue(entry["identity_verified"])
        self.assertFalse(entry["count_verified"])
        self.assertFalse(entry["current"])
        self.assertFalse(entry["verified"])
        request = dict(revision=0, repeat=True,
                       entries=[dict(flower_id="白色洋桔梗", reserve=0)])
        self.assertEqual(validate_queue(request, merged)["entries"], request["entries"])

    def test_stale_count_flag_cannot_authorize_unverified_identity(self):
        catalog = empty_catalog()
        catalog["entries"] = [{"id": "白色洋桔梗", "name": "白色洋桔梗",
                                "verified": True, "identity_verified": False,
                                "count": 8, "count_verified": False, "current": False}]
        request = dict(revision=0, repeat=True,
                       entries=[dict(flower_id="白色洋桔梗", reserve=0)])
        with self.assertRaisesRegex(ValueError, "unverified"):
            validate_queue(request, catalog)

    def test_ttl_is_clock_injected_and_live_inventory_merges_per_entry(self):
        catalog = empty_catalog()
        catalog.update(state="partial", updated_at=1000, live_updated_at=1005)
        catalog["entries"] = [{
            "id": "白色洋桔梗", "name": "白色洋桔梗", "count": 4,
            "confidence": 1, "identity_verified": True, "count_verified": True,
            "current": True, "observed_at": 1000,
            "location": {"page": 3, "row": 1, "scan_id": "a" * 32},
        }]
        fresh = sanitize_catalog(catalog, now=1001)
        self.assertFalse(fresh["entries"][0]["count_stale"])
        stale = sanitize_catalog(catalog, now=1000 + COUNT_TTL_SECONDS + 1)
        self.assertTrue(stale["entries"][0]["count_stale"])
        self.assertFalse(stale["entries"][0]["current"])

        merged, changed, names = merge_inventory(
            catalog,
            {"白色洋桔梗": {"count": 8, "count_confirmed": True, "observed_at": 1010}},
            now=1011,
        )
        self.assertTrue(changed)
        self.assertEqual(names, ["白色洋桔梗"])
        self.assertEqual(merged["entries"][0]["count"], 8)
        self.assertEqual(merged["entries"][0]["location"]["page_index"], 3)
        self.assertEqual(merged["live_updated_at"], 1010)

        unchanged, changed, _ = merge_inventory(
            merged,
            {"白色洋桔梗": {"count": 9, "count_confirmed": True, "observed_at": 1009}},
            now=1011,
        )
        self.assertFalse(changed)
        self.assertEqual(unchanged["entries"][0]["count"], 8)

    def test_persisted_queue_drops_invalid_rows_without_resetting_valid_queue(self):
        catalog = empty_catalog()
        catalog["entries"] = [{"id": "白色洋桔梗", "name": "白色洋桔梗",
                                "identity_verified": True}]
        queue = {"revision": 4, "repeat": False, "entries": [
            {"flower_id": "白色花瓣", "reserve": 1},
            {"flower_id": "白色洋桔梗", "reserve": 2},
            {"flower_id": "白色洋桔梗", "reserve": 2},
            {"flower_id": "not-a-flower", "reserve": 0},
        ]}
        loaded, dropped = load_queue(queue, catalog)
        self.assertEqual(dropped, 2)
        self.assertEqual(loaded["revision"], 4)
        self.assertFalse(loaded["repeat"])
        self.assertEqual([item["flower_id"] for item in loaded["entries"]],
                         ["白色花瓣", "白色洋桔梗"])

    def test_partial_progress_keeps_current_scan_entries_current(self):
        previous = empty_catalog()
        previous.update(state="scanning", scan_id="e" * 32, updated_at=100)
        previous["entries"] = [{
            "id": "白色洋桔梗", "name": "白色洋桔梗", "count": 7,
            "confidence": 1, "identity_verified": True, "count_verified": True,
            "current": True, "observed_at": 100,
            "location": {"scan_id": "e" * 32, "page": 1, "row": 0},
        }]
        incoming = empty_catalog()
        incoming.update(state="partial", reason="scan_interrupted",
                        scan_id="e" * 32, updated_at=101)
        merged = merge_catalog(previous, incoming, now=101)
        entry = merged["entries"][0]
        self.assertTrue(entry["current"])
        self.assertTrue(entry["count_verified"])
        self.assertEqual(entry["location"]["scan_id"], "e" * 32)


class CatalogServiceTests(PetalServiceTests):
    async def test_full_catalog_transport_and_preferences_survive_restart(self):
        calls = []
        process = _FakeProcess()
        async def spawn(command, **kwargs):
            calls.append(kwargs)
            return process
        service = self.make_service(spawn_factory=spawn)
        catalog = empty_catalog()
        catalog.update(state="complete", reason="scan_complete", scan_id="a" * 32)
        for index in range(240):
            name = "白色" + "花" * 21 + chr(0x4e00 + index)
            catalog["entries"].append(dict(id=name, name=name, count=1000000,
                confidence=.9999999999999999, observed_at=1788800000.1234567,
                ordinary=False, verified=True))
        catalog = sanitize_catalog(catalog)
        line = json.dumps(dict(type="catalog", catalog=catalog), ensure_ascii=False).encode()
        self.assertGreater(len(line), 64 * 1024)
        self.assertLess(len(line) + 1, MAX_OUTPUT_LINE)
        service._catalog = catalog
        queue = dict(revision=0, repeat=True, entries=[dict(flower_id=e["id"], reserve=10000)
                                                      for e in catalog["entries"]])
        await service.update_queue(queue)
        size = service._preferences_path.stat().st_size
        self.assertGreater(size, 64 * 1024)
        self.assertLess(size, MAX_PREFERENCES_BYTES)
        restored = self.make_service()
        self.assertEqual((await restored.status())["queue"]["entries"], queue["entries"])
        self.assertEqual(len((await restored.status())["catalog"]["entries"]), 240)
        await service.start("00008000-0000000000000001", True)
        self.assertGreater(calls[0]["limit"], len(line))
        self.assertLess(len(json.dumps(dict(command="queue", queue=queue), ensure_ascii=False).encode()), 32768)
        await service.stop()

    async def test_scan_crash_without_final_line_allows_restart(self):
        service=self.make_service()
        first=await service.scan_catalog("00008000-0000000000000001",True)
        process=service._test_created[0]
        process.exit(1)
        await service._finalize_process_exit(first["session_id"],process,stopping=False)
        status=await service.status()
        self.assertEqual(status["reason"],"worker_exited")
        self.assertEqual(status["catalog"]["state"],"partial")
        self.assertEqual(status["catalog"]["reason"],"scan_interrupted")
        self.assertTrue(status["restart_ready"])
        await service.scan_catalog("00008000-0000000000000001",True)
        await service.stop()

    async def test_unconfirmed_queue_revocation_stops_old_worker(self):
        service=self.make_service()
        await service.start("00008000-0000000000000001",True)
        process=service._test_created[0]
        process.stdin.drain=AsyncMock(side_effect=[TimeoutError(),None])
        queue=default_queue();queue["entries"]=[]
        with self.assertRaisesRegex(Exception,"worker_command_failed"):
            await service.update_queue(queue)
        status=await service.status()
        self.assertEqual(status["queue"]["entries"],[])
        self.assertFalse(status["worker_running"])
        self.assertEqual(status["reason"],"queue_delivery_unverified")
        self.assertEqual([json.loads(x)["command"] for x in process.stdin.writes],["queue","stop"])

    async def test_restart_waits_for_cleanup_then_new_session(self):
        service = self.make_service()
        created = service._test_created
        first = await service.start("00008000-0000000000000001",True)
        child = created[0]
        service._apply_worker_status(dict(state="needs_attention",reason="active_app_mismatch"),
                                    session_id=first["session_id"],process=child)
        status = await service.status()
        self.assertTrue(status["worker_running"])
        self.assertFalse(status["restart_ready"])
        await service.stop()
        self.assertTrue((await service.status())["restart_ready"])
        second = await service.start("00008000-0000000000000001",True)
        self.assertNotEqual(first["session_id"],second["session_id"])
        await service.stop()

    async def test_startup_wait_is_alive_not_expired_eight_second_failure(self):
        mono = [0.0]
        service = self.make_service(monotonic=lambda:mono[0],watchdog_interval=.01)
        created = service._test_created
        first = await service.start("00008000-0000000000000001",True)
        for value in (20,60,120):
            mono[0] = value
            service._apply_worker_status(dict(state="waiting",reason="waiting_for_game_foreground"),
                                        session_id=first["session_id"],process=created[0])
            await asyncio.sleep(.02)
        self.assertEqual((await service.status())["state"],"waiting")
        service._apply_worker_status(dict(state="starting",reason="checking_controller"),
                                    session_id=first["session_id"],process=created[0])
        await asyncio.sleep(.02)
        self.assertEqual((await service.status())["state"],"starting")
        await service.stop()

    async def test_queue_roundtrip_conflict_no_remote_actions(self):
        service = self.make_service()
        value = default_queue()
        value["entries"].reverse()
        status = await service.update_queue(value)
        self.assertEqual(status["queue"]["revision"],1)
        self.assertEqual(status["queue"]["entries"][0]["flower_id"],"藍色花瓣")
        with self.assertRaises(PetalBusyError): await service.update_queue(value)
        self.assertTrue(service._preferences_path.is_file())
        self.assertFalse(status["worker_running"])

    async def test_catalog_scan_from_off_is_scan_only_no_switch_mode(self):
        calls=[]
        process=_FakeProcess()
        async def spawn(command,**kwargs):
            calls.append(command)
            return process
        service=self.make_service(spawn_factory=spawn)
        status=await service.scan_catalog("00008000-0000000000000001",True)
        self.assertIn("--scan-only",calls[0])
        self.assertEqual(status["catalog"]["state"],"scanning")
        await service.stop()

    async def test_queue_ack_is_separate_from_saved_revision(self):
        service=self.make_service()
        created=service._test_created
        first=await service.start("00008000-0000000000000001",True)
        value=default_queue()
        status=await service.update_queue(value)
        self.assertIsNone(status["queue"]["applied_revision"])
        service._handle_worker_line(first["session_id"],created[0],json.dumps(
            dict(type="queue_applied",revision=1)).encode())
        self.assertEqual((await service.status())["queue"]["applied_revision"],1)
        await service.stop()

    async def test_empty_partial_worker_scan_preserves_known_catalog_and_queue(self):
        service = self.make_service()
        previous = empty_catalog()
        previous.update(state="complete", reason="scan_complete", scan_id="f" * 32)
        previous["coverage"] = {"scan_id": "f" * 32, "top_confirmed": True,
                                "bottom_confirmed": True, "slot_evidence": True,
                                "continuity_gaps": 0}
        previous["entries"] = [{"id": "白色洋桔梗", "name": "白色洋桔梗", "count": 9,
                                 "confidence": 1, "identity_verified": True,
                                 "count_verified": True, "current": True, "verified": True}]
        service._catalog = sanitize_catalog(previous)
        service._queue = validate_queue(
            dict(revision=0, repeat=True,
                 entries=[dict(flower_id="白色洋桔梗", reserve=0)]),
            service._catalog,
        )
        started = await service.scan_catalog("00008000-0000000000000001", True)
        process = service._test_created[0]
        scan_id = started["catalog"]["scan_id"]
        service._handle_worker_line(scan_id, process, json.dumps({
            "type": "catalog", "catalog": {
                "state": "partial", "reason": "scan_failed", "scan_id": scan_id,
                "entries": [], "coverage": {"scan_id": scan_id},
            },
        }).encode())
        status = await service.status()
        entry = next(item for item in status["catalog"]["entries"]
                     if item["id"] == "白色洋桔梗")
        self.assertEqual(entry["count"], 9)
        self.assertTrue(entry["identity_verified"])
        self.assertFalse(entry["current"])
        self.assertFalse(entry["count_verified"])
        self.assertFalse(entry["verified"])
        self.assertEqual(status["queue"]["entries"],
                         [dict(flower_id="白色洋桔梗", reserve=0)])
        await service.stop()

    async def test_stale_catalog_scan_id_cannot_replace_current_coverage(self):
        service = self.make_service()
        started = await service.scan_catalog("00008000-0000000000000001", True)
        process = service._test_created[0]
        current = started["catalog"]["scan_id"]
        service._handle_worker_line(service._session_id, process, json.dumps({
            "type": "catalog", "catalog": {
                "state": "complete", "reason": "scan_complete", "scan_id": "0" * 32,
                "coverage": {"scan_id": "0" * 32, "top_confirmed": True,
                              "bottom_confirmed": True, "slot_evidence": True},
            },
        }).encode())
        status = await service.status()
        self.assertEqual(status["catalog"]["scan_id"], current)
        self.assertFalse(status["catalog"]["coverage"]["complete"])
        self.assertEqual(status["events"][-1]["reason"], "catalog_stale")
        await service.stop()

    async def test_empty_inventory_telemetry_does_not_clear_prior_values(self):
        service = self.make_service()
        started = await service.start("00008000-0000000000000001", True)
        process = service._test_created[0]
        service._apply_worker_status({
            "state": "watching", "reason": "watching_menu",
            "inventory": {"白色花瓣": 27},
        }, session_id=started["session_id"], process=process)
        service._apply_worker_status({
            "state": "waiting", "reason": "catalog_scan", "inventory": {},
        }, session_id=started["session_id"], process=process)
        self.assertEqual((await service.status())["inventory"]["白色花瓣"], 27)
        await service.stop()

    async def test_catalog_seed_command_is_bounded_and_coordinate_free(self):
        calls = []
        process = _FakeProcess()

        async def spawn(command, **kwargs):
            calls.append(command)
            return process

        service = self.make_service(spawn_factory=spawn)
        catalog = empty_catalog()
        catalog.update(state="partial", reason="page_observed", scan_id="1" * 32)
        catalog["entries"] = [{"id": "白色洋桔梗", "name": "白色洋桔梗", "count": 3,
                               "confidence": 1, "identity_verified": True,
                               "count_verified": False, "current": False,
                               "location": {"page": 2, "row": 1, "column": 0,
                                            "label_y": .6, "tap": [.1, .6]}}]
        service._catalog = sanitize_catalog(catalog)
        await service.start("00008000-0000000000000001", True)
        command = calls[0]
        seed = json.loads(command[command.index("--catalog-json") + 1])
        self.assertNotIn("tap", json.dumps(seed, ensure_ascii=False))
        self.assertLessEqual(len(command[command.index("--catalog-json") + 1].encode()),
                             MAX_OUTPUT_LINE)
        await service.stop()
