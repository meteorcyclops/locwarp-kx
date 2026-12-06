"""Label collection mode: every anchored object is opened once, titles kept."""
import hashlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.mushroom_controller import ManagedMushroomController, TARGET_DEVICE
from core.mushroom_label_collection import (LABEL_MAX_CANDIDATES, LABEL_TYPES, label_candidates,
                                            label_detection, label_records, parse_card_title)
from core.mushroom_navigation import NavigationError, candidate_for_index
from core.mushroom_store import MushroomObservationStore, MushroomStoreCorruptError
from tests.test_mushroom_resilient_scan import FakeClock, MemoryStore, RadarObserver, make_service, start_plan


def obj(label, x, y=.4, edge=False):
    return {"bbox": {"x": x, "y": y, "width": .1, "height": .05},
            "marker_bbox": {"x": x + .03, "y": y - .02, "width": .03, "height": .014},
            "anchor": "red_dot", "edge_clipped": edge, "label": label, "score": .8}


def detection(objects, candidates=()):
    return {"screen_state": "map", "outcome": "candidates" if candidates else "unknown",
            "candidates": list(candidates), "diagnostics": {"marker_channel": {"objects": objects}}}


def candidate(kind, x):
    return {"type": kind, "score": 1.0, "bbox": {"x": x, "y": .4, "width": .1, "height": .06}}


def frame(name, candidates, image=b"fixture"):
    return {"frame_hash": name, "screen_state": "map", "captured_at": 1000, "image_bytes": image,
            "icon_candidates": candidates, "icon_detection": {"screen_state": "map", "candidates": candidates}}


def details(name, title):
    return {"frame_hash": name, "screen_state": "map", "captured_at": 1000, "image_bytes": b"card",
            "map_callout": {"title": title, "label_confidence": .9},
            "title_agreement": {"verified": True, "frame_hashes": []}}


class LabelCandidateTests(unittest.TestCase):
    def test_every_visible_object_top_down_regular_included(self):
        items = label_candidates(detection([obj("electric", .6, .5), obj("regular", .2, .3),
                                            obj("fire", .9, .2, edge=True)]))
        self.assertEqual([c["type"] for c in items], ["regular", "electric"])
        self.assertTrue(all(c["size_verified"] is False for c in items))
        self.assertTrue(all(c["score"] == 1.0 for c in items))

    def test_objects_outside_the_calibrated_region_are_never_listed(self):
        objects = [obj("regular", .3, .4), obj("regular", .73, .886)]  # second: below the map
        region = (.02, .08, .96, .78)
        # Without a profile the card-reader bounds alone already drop it.
        self.assertEqual(len(label_candidates(detection(objects))), 1)
        listed = label_detection(detection(objects), region)["candidates"]
        self.assertEqual([round(c["bbox"]["y"], 3) for c in listed], [.4])
        gate = {"map": {"candidate_region": list(region)}, "candidate": {"min_score": .47}}
        for index in range(len(listed)):
            candidate_for_index({"candidates": listed}, index, profile=gate, frame_hash="a" * 64,
                                allowed_types=LABEL_TYPES)

    def test_taps_below_the_card_reader_bounds_are_never_listed(self):
        # Device run 59b24c1a32e5: inside the calibrated region, but its card
        # opened below the reader's map bounds and could not be dismissed.
        objects = [obj("regular", .3, .4), obj("regular", .583, .804)]
        listed = label_detection(detection(objects), (.02, .08, .96, .78))["candidates"]
        self.assertEqual([round(c["bbox"]["y"], 3) for c in listed], [.4])

    def test_cards_that_would_leave_the_screen_are_never_opened(self):
        # Device run fcf09f2981b7: a mushroom at x~0.84 opened a card whose
        # arrow was cut off at the right edge.
        objects = [obj("regular", .4, .5), obj("regular", .772, .5),   # centre x .822
                   obj("regular", .08, .5), obj("regular", .4, .15)]   # left edge, top
        listed = label_candidates(detection(objects))
        self.assertEqual([(round(c["bbox"]["x"], 3), round(c["bbox"]["y"], 3)) for c in listed], [(.4, .5)])

    def test_only_map_detections_are_rewritten(self):
        details_frame = {"screen_state": "mushroom_details", "candidates": []}
        self.assertEqual(label_detection(details_frame), details_frame)
        rewritten = label_detection(detection([obj("regular", .2)], [candidate("fire", .5)]))
        self.assertEqual([c["type"] for c in rewritten["candidates"]], ["regular"])
        self.assertEqual(rewritten["element_candidates"][0]["type"], "fire")
        self.assertTrue(rewritten["label_collection"])

    def test_label_view_keeps_the_element_detector_outcome_for_map_proof(self):
        rewritten = label_detection(detection([obj("regular", .2)]))
        self.assertEqual(rewritten["outcome"], "candidates")
        self.assertEqual(rewritten["element_outcome"], "unknown")
        self.assertEqual(rewritten["element_candidates"], [])

    def test_two_colour_card_titles_are_mushroom_cards(self):
        from core.mushroom_callout import _mushroom_label
        for title in ("小 冰藍蘑菇", "小冰藍蘑菇", "一般 火蘑菇", "紅色蘑菇", "ice blue mushroom",
                      "一般 萬聖節蘑菇"):
            self.assertTrue(_mushroom_label(title), title)
        for title in ("蘑菇", "萬聖節蘑菇", "一般聖誕節快樂蘑菇",
                      "大家的合計工作力", "Area verde L.Einaudi", "Trailmarker 68"):
            self.assertFalse(_mushroom_label(title), title)
        self.assertEqual(parse_card_title("小冰藍蘑菇")["type"], "regular")
        self.assertEqual(parse_card_title("一般 萬聖節蘑菇")["type"], "regular")

    def test_card_titles(self):
        cases = {"大水蘑菇": ("water", "large"), "一般 火蘑菇": ("fire", "normal"),
                 "大水晶蘑菇": ("crystal", "large"), "小電蘑菇": ("electric", "small"),
                 "一般 華麗蘑菇": ("regular", "normal"), "紅色蘑菇": ("regular", None),
                 "Antico Oratorio": ("not_mushroom", None)}
        for title, (kind, size) in cases.items():
            with self.subTest(title=title):
                parsed = parse_card_title(title)
                self.assertEqual((parsed["type"], parsed["size"]), (kind, size))
        self.assertIsNone(parse_card_title(None))

    def test_records_need_a_verified_return(self):
        entries = [{"candidate": candidate("regular", .2), "map_callout": {"title": "紅色蘑菇"},
                    "title_agreement": {"verified": True}, "navigation_roundtrip_verified": True,
                    "result": {"outcome": "no_target"}},
                   {"candidate": candidate("fire", .5), "map_callout": {"title": "大火蘑菇"},
                    "result": {"outcome": "found"}},
                   {"candidate": candidate("water", .7), "navigation_roundtrip_verified": True,
                    "result": {"outcome": "found", "items": [{"label": "大水蘑菇"}]}}]
        records = label_records(entries, overview_frame_hash="h")
        self.assertEqual([(r["card_type"], r["predicted"]) for r in records],
                         [("regular", "regular"), ("water", "water")])
        self.assertTrue(records[0]["title_confirmed"])


class LabelMapProofTests(unittest.TestCase):
    """Regular label targets must not disable the seasonal-terrain map proof."""

    def adaptive(self, detection_payload):
        import io
        from PIL import Image
        from core import mushroom_clear_map
        seen = []

        def dark_component(_image, **kwargs):
            # The seasonal-terrain path: near-black (60) or seasonal_overlay.
            seen.append(bool(kwargs.get("adaptive_terrain") or kwargs.get("seasonal_overlay")
                             or kwargs.get("dark_limit") == 60))
            return None

        def map_state(_image, diagnostics=None):
            if diagnostics is not None:
                diagnostics["road_style"] = "purple"
            return True

        data = io.BytesIO()
        Image.new("RGB", (1179, 2556), (60, 100, 90)).save(data, format="PNG")
        frame = {"image_bytes": data.getvalue(), "screen_state": "map",
                 "map_view_evidence": {"mode": "birdseye"},
                 "ocr": {"width": 1179, "height": 2556, "lines": []},
                 "icon_detection": detection_payload}
        with patch.object(mushroom_clear_map, "_dark_component", dark_component), \
                patch("core.mushroom_icons._map_state", map_state):
            result = mushroom_clear_map.clear_map_evidence(frame)
        self.assertTrue(result["valid"], result)
        return any(seen)

    def payload(self, element_candidates):
        base = detection([obj("regular", .2)], element_candidates)
        base["diagnostics"]["object_localization"] = {"accepted_component_count": 1}
        if not element_candidates:
            base["outcome"] = "unknown"
        return base

    def test_regular_label_targets_keep_the_verified_mode_judgement(self):
        self.assertTrue(self.adaptive(self.payload([])))
        self.assertTrue(self.adaptive(label_detection(self.payload([]))))

    def test_a_real_element_candidate_still_disables_the_terrain_mask(self):
        element = [candidate("fire", .5)]
        self.assertFalse(self.adaptive(self.payload(element)))
        self.assertFalse(self.adaptive(label_detection(self.payload(element))))


class LabelGateTests(unittest.TestCase):
    profile = {"map": {"candidate_region": [0, 0, 1, 1]}, "candidate": {"min_score": .47, "max_candidates": 3}}

    def test_regular_needs_the_label_type_set(self):
        found = {"candidates": [candidate("regular", .2)]}
        with self.assertRaises(NavigationError):
            candidate_for_index(found, 0, profile=self.profile, frame_hash="a" * 64)
        accepted = candidate_for_index(found, 0, profile=self.profile, frame_hash="a" * 64,
                                       allowed_types=LABEL_TYPES)
        self.assertEqual(accepted["type"], "regular")

    def test_label_image_is_content_addressed(self):
        with tempfile.TemporaryDirectory() as root:
            store = MushroomObservationStore(root)
            data = b"overview-png"
            digest = hashlib.sha256(data).hexdigest()
            self.assertEqual(store.write_label_image(digest, data), f"{digest}.bin")
            self.assertEqual(store.write_label_image(digest, data), f"{digest}.bin")
            with self.assertRaises(MushroomStoreCorruptError):
                store.write_label_image("0" * 64, data)


class LabelControllerTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, overview, returned, cards):
        c = ManagedMushroomController(TARGET_DEVICE, SimpleNamespace(), clock=lambda: 1000)
        c._capture = AsyncMock(return_value=overview)
        c._stable_map_frames = AsyncMock(return_value=(overview, [overview, overview]))
        c._phone_frame_reason = lambda *args, **kwargs: None
        c.probe_candidate = AsyncMock(side_effect=[card for card, _ in cards])
        c._confirmed_details = AsyncMock(side_effect=cards)
        c._return_to_map = AsyncMock(return_value=returned)
        return c

    async def inspect(self, c):
        with patch("core.mushroom_controller.is_calibrated", return_value=True), \
                patch("core.mushroom_controller.candidate_policy", return_value=(.47, 3)):
            return await c.inspect_candidates(point={}, epoch=1, gps_ack_at=999)

    async def test_label_mode_reads_past_a_target_up_to_its_own_budget(self):
        kinds = ["fire", "regular", "regular", "water", "regular", "regular", "regular"]
        objects = [candidate(kind, .02 + (i % 4) * .24) | {"bbox": {"x": .02 + (i % 4) * .24, "y": .2 + (i // 4) * .3,
                                                              "width": .1, "height": .06}}
                   for i, kind in enumerate(kinds)]
        overview = frame("overview", objects, image=b"overview")
        returned = frame("returned", objects, image=b"returned")
        titles = ["大火蘑菇", "紅色蘑菇", "黃色蘑菇", "一般 水蘑菇", "紅色蘑菇", "藍色蘑菇"]
        cards = [(details(f"card-{i}", t), {"outcome": "found" if i == 0 else "no_target"})
                 for i, t in enumerate(titles)]
        c = self.controller(overview, returned, cards)
        c.label_collection = True
        report = await self.inspect(c)
        self.assertEqual(c.probe_candidate.await_count, LABEL_MAX_CANDIDATES)
        self.assertEqual(report["result"]["outcome"], "found")
        records = report["evidence"]["label_records"]
        self.assertEqual([r["card_type"] for r in records],
                         ["fire", "regular", "regular", "water", "regular", "regular"])
        self.assertEqual(report["label_overview_image"], b"overview")
        self.assertEqual(report["image_bytes"], b"returned")
        self.assertTrue(report["evidence"]["navigation_roundtrip_verified"])

    async def test_labels_read_before_a_failure_are_kept(self):
        from core.mushroom_controller import MushroomControllerError
        objects = [candidate("regular", .2), candidate("regular", .6)]
        overview = frame("overview", objects, image=b"overview")
        c = self.controller(overview, frame("returned", objects), [
            (details("card-0", "一般 萬聖節蘑菇"), {"outcome": "no_target"})])
        c.probe_candidate = AsyncMock(side_effect=[details("card-0", "一般 萬聖節蘑菇"),
                                                   MushroomControllerError("candidate_map_recovery_unverified")])
        c.label_collection = True
        report = await self.inspect(c)
        self.assertEqual(report["result"]["reason"], "candidate_map_recovery_unverified")
        self.assertEqual([r["card_title"] for r in report["evidence"]["label_records"]], ["一般 萬聖節蘑菇"])
        self.assertEqual(report["label_overview_image"], b"overview")

    async def test_verified_mode_still_stops_at_the_target(self):
        objects = [candidate("fire", .2), candidate("water", .5)]
        overview = frame("overview", objects)
        cards = [(details("card-0", "大火蘑菇"), {"outcome": "found"})]
        c = self.controller(overview, frame("returned", objects), cards)
        report = await self.inspect(c)
        self.assertEqual(c.probe_candidate.await_count, 1)
        self.assertNotIn("label_records", report["evidence"])
        self.assertNotIn("label_overview_image", report)



class LabelStore(MemoryStore):
    def __init__(self):
        super().__init__()
        self.label_images = {}

    def write_label_image(self, frame_hash, image_bytes):
        self.label_images[frame_hash] = image_bytes
        return f"{frame_hash}.bin"


class LabelObserver(RadarObserver):
    label_collection = False

    async def inspect_candidates(self, **kwargs):
        report = await super().inspect_candidates(**kwargs)
        overview = b"overview-%d" % kwargs["epoch"]
        digest = hashlib.sha256(overview).hexdigest()
        report["result"] = {"outcome": "no_target", "reason": "verified_non_target_map_card",
                            "items": [], "density_count": None}
        report["evidence"].update(label_collection=True, navigation_roundtrip_verified=True,
            label_records=[{"overview_frame_hash": digest, "card_type": "regular"},
                           {"overview_frame_hash": digest, "card_type": "fire"}])
        report["label_overview_image"] = overview
        return report


class LabelSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_label_scan_flags_the_controller_and_keeps_overviews(self):
        clock = FakeClock()
        observer = LabelObserver(clock, advance_per_observation=1)
        store = LabelStore()
        service = make_service(clock, observer, store=store)
        service.has_calibration = lambda _udid: True
        await start_plan(service, cities=2, search_mode="label")
        status = service.status()
        self.assertTrue(observer.label_collection)
        self.assertFalse(observer.read_only_scan)
        self.assertEqual(status["search_mode"], "label")
        observations = len(store.records)
        self.assertGreaterEqual(observations, 2)
        self.assertEqual(status["label_record_count"], 2 * observations)
        self.assertEqual(len(store.label_images), observations)
        self.assertEqual(len(service._test_writes), observations)  # one GPS write per point
        self.assertTrue(all(r["search_mode"] == "label" for r in store.records))

    async def test_label_scan_requires_calibration(self):
        clock = FakeClock()
        service = make_service(clock, LabelObserver(clock))
        service.has_calibration = lambda _udid: False
        with self.assertRaisesRegex(Exception, "map_navigation_not_calibrated"):
            await start_plan(service, search_mode="label")


if __name__ == "__main__":
    unittest.main()
