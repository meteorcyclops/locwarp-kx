import math
import unittest

from core.mushroom_planner import (
    MIN_CITY_SEED_SPACING_METERS,
    MIN_PLAN_POINT_SPACING_METERS,
    _distance_meters,
    next_point,
    preview_plan,
)


NOW = 1_700_000_000.0


def city(city_id, name, lat, lng):
    value = {"name": name, "lat": lat, "lng": lng}
    if city_id is not None:
        value["id"] = city_id
    return value


def observation(point_id, city_id, outcome="none", density_count=None, observed_at=NOW):
    return {
        "point_id": point_id,
        "city_id": city_id,
        "outcome": outcome,
        "density_count": density_count,
        "observed_at": observed_at,
        "evidence_source": "phone_screenshot",
        "game_location_verified": True,
    }


class MushroomPlannerPreviewTests(unittest.TestCase):
    def test_output_shape_and_source(self):
        plan = preview_plan([city("a", "Alpha", 25.0, 121.0)], now=NOW)
        self.assertEqual(plan["source"], "user_seeds")
        self.assertEqual(plan["created_at"], NOW)
        self.assertTrue(plan["plan_id"].startswith("mushroom-plan-"))
        self.assertEqual(set(plan), {"plan_id", "created_at", "source", "cities", "points", "limits", "warnings"})
        self.assertEqual(set(plan["cities"][0]), {"id", "name", "lat", "lng", "score", "density_source"})
        self.assertEqual(set(plan["points"][0]), {"id", "city_id", "city_name", "lat", "lng", "kind", "score"})

    def test_default_limits_are_bounded(self):
        plan = preview_plan([city("a", "Alpha", 25.0, 121.0)], now=NOW)
        self.assertEqual(plan["limits"]["max_cities"], 5)
        self.assertEqual(plan["limits"]["max_points"], 20)
        self.assertEqual(plan["limits"]["points_per_city"], 3)
        self.assertEqual(plan["limits"]["offset_meters"], 100.0)
        self.assertEqual(plan["limits"]["max_duration_seconds"], 600.0)

    def test_custom_limits_are_preserved(self):
        options = {
            "max_cities": 2,
            "max_points": 4,
            "points_per_city": 2,
            "offset_meters": 250,
            "max_duration_seconds": 120,
        }
        plan = preview_plan([city("a", "Alpha", 25.0, 121.0)], options, now=NOW)
        self.assertEqual(plan["limits"], {
            "max_cities": 2,
            "max_points": 4,
            "points_per_city": 2,
            "offset_meters": 250.0,
            "offset_north_meters": 250.0,
            "max_duration_seconds": 120.0,
        })

    def test_north_south_refinements_use_the_taller_view_step(self):
        plan = preview_plan([city("a", "Alpha", 25.0, 121.0)],
                            {"max_cities": 1, "max_points": 5, "points_per_city": 5,
                             "offset_meters": 350, "offset_north_meters": 650}, now=NOW)
        seed, *rest = plan["points"]
        north_south = [round(_distance_meters(seed["lat"], seed["lng"], p["lat"], p["lng"]))
                       for p in rest if abs(p["lng"] - seed["lng"]) < 1e-9]
        east_west = [round(_distance_meters(seed["lat"], seed["lng"], p["lat"], p["lng"]))
                     for p in rest if abs(p["lat"] - seed["lat"]) < 1e-6]
        self.assertEqual(north_south, [650, 650])
        self.assertEqual(east_west, [350, 350])
        with self.assertRaises(ValueError):
            preview_plan([city("a", "Alpha", 25.0, 121.0)], {"offset_north_meters": 2000}, now=NOW)

    def test_empty_city_list_is_a_valid_empty_plan(self):
        plan = preview_plan([], now=NOW)
        self.assertEqual(plan["cities"], [])
        self.assertEqual(plan["points"], [])
        self.assertIn("no_city_seeds", plan["warnings"])

    def test_non_list_cities_rejected(self):
        with self.assertRaises(ValueError):
            preview_plan((city("a", "Alpha", 25.0, 121.0),), now=NOW)

    def test_city_shape_and_text_are_strict(self):
        for bad in (
            {"name": "Alpha", "lat": 25.0},
            {"name": "", "lat": 25.0, "lng": 121.0},
            {"name": True, "lat": 25.0, "lng": 121.0},
            {"name": "Alpha", "lat": 25.0, "lng": 121.0, "id": True},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                preview_plan([bad], now=NOW)

    def test_boolean_and_nonfinite_coordinates_rejected(self):
        for lat, lng in ((True, 121.0), (25.0, False), (math.nan, 121.0), (25.0, math.inf)):
            with self.subTest(lat=lat, lng=lng), self.assertRaises(ValueError):
                preview_plan([city("a", "Alpha", lat, lng)], now=NOW)

    def test_coordinate_bounds_rejected(self):
        for lat, lng in ((90.000001, 121.0), (-90.000001, 121.0), (25.0, 180.000001), (25.0, -180.000001)):
            with self.subTest(lat=lat, lng=lng), self.assertRaises(ValueError):
                preview_plan([city("a", "Alpha", lat, lng)], now=NOW)

    def test_option_booleans_nonfinite_and_ranges_rejected(self):
        bad_options = (
            {"max_cities": True},
            {"max_points": False},
            {"points_per_city": 2.0},
            {"offset_meters": math.nan},
            {"max_duration_seconds": math.inf},
            {"max_cities": 0},
            {"max_cities": 101},
            {"max_points": 0},
            {"max_points": 101},
            {"points_per_city": 0},
            {"points_per_city": 6},
            {"offset_meters": -1},
            {"offset_meters": 1001},
            {"max_duration_seconds": 29},
            {"max_duration_seconds": 3601},
        )
        for options in bad_options:
            with self.subTest(options=options), self.assertRaises(ValueError):
                preview_plan([city("a", "Alpha", 25.0, 121.0)], options, now=NOW)

    def test_unknown_options_rejected(self):
        with self.assertRaises(ValueError):
            preview_plan([city("a", "Alpha", 25.0, 121.0)], {"population": 100}, now=NOW)

    def test_one_hundred_city_inputs_are_accepted(self):
        cities = [city(f"c{i}", f"City {i}", 20.0 + i / 100, 120.0) for i in range(100)]
        plan = preview_plan(cities, {"max_cities": 20, "max_points": 20, "points_per_city": 1}, now=NOW)
        self.assertEqual(len(plan["cities"]), 20)
        self.assertIn("city_limit_applied", plan["warnings"])

    def test_one_hundred_and_one_city_inputs_are_rejected(self):
        cities = [city(f"c{i}", f"City {i}", 20.0 + i / 100, 120.0) for i in range(101)]
        with self.assertRaises(ValueError):
            preview_plan(cities, now=NOW)

    def test_duplicate_id_is_removed(self):
        cities = [city("a", "Alpha", 25.0, 121.0), city("A", "Alpha", 25.0, 121.0)]
        plan = preview_plan(cities, {"points_per_city": 1}, now=NOW)
        self.assertEqual(len(plan["cities"]), 1)
        self.assertIn("duplicate_cities_removed", plan["warnings"])

    def test_conflicting_duplicate_id_is_rejected(self):
        cities = [city("a", "Alpha", 25.0, 121.0), city("a", "Other", 25.1, 121.1)]
        with self.assertRaises(ValueError):
            preview_plan(cities, now=NOW)

    def test_duplicate_coordinate_is_removed_and_history_alias_is_used(self):
        cities = [city("a", "Alpha", 25.0, 121.0), city("b", "Beta", 25.0, 121.0)]
        history = [{
            "city_id": "b", "density_count": 7, "observed_at": NOW,
            "evidence_source": "phone_screenshot", "game_location_verified": True,
        }]
        plan = preview_plan(cities, {"points_per_city": 1}, history, now=NOW)
        self.assertEqual(len(plan["cities"]), 1)
        self.assertEqual(plan["cities"][0]["score"], 7)
        self.assertEqual(plan["cities"][0]["density_source"], "history")

    def test_nearby_city_seed_is_removed_to_avoid_overlapping_locations(self):
        # 100 m apart: close enough that two city labels would send the phone
        # to the same local map view.  The first input remains canonical.
        cities = [
            city("a", "Alpha", 25.0, 121.0),
            city("b", "Beta", 25.0008, 121.0),
            city("c", "Gamma", 25.004, 121.0),
        ]
        plan = preview_plan(cities, {"points_per_city": 1}, now=NOW)
        self.assertEqual([item["id"] for item in plan["cities"]], ["a", "c"])
        self.assertIn("duplicate_cities_removed", plan["warnings"])

    def test_city_seed_spacing_boundary_is_strict(self):
        # The contract removes points strictly below 250 m; points at or just
        # beyond the boundary remain eligible for independent exploration.
        degree = MIN_CITY_SEED_SPACING_METERS / 6_371_008.8 * 180 / math.pi
        for label, multiplier, expected in (
            ("Below", 249 / 250, ["a"]),
            ("At", 1.0, ["a", "b"]),
            ("Above", 251 / 250, ["a", "b"]),
        ):
            with self.subTest(label=label):
                plan = preview_plan(
                    [city("a", "Alpha", 25.0, 121.0),
                     city("b", label, 25.0 + degree * multiplier, 121.0)],
                    {"points_per_city": 1, "max_cities": 10},
                    now=NOW,
                )
                self.assertEqual([item["id"] for item in plan["cities"]], expected)
                if expected == ["a"]:
                    self.assertIn("duplicate_cities_removed", plan["warnings"])

    def test_refinement_points_have_physical_spacing(self):
        # Opposite offsets around two 500 m-separated seeds would otherwise
        # land on the same location. The planner keeps one and records why.
        degree = 500.0 / (6_371_008.8 * math.cos(math.radians(25.0))) * 180 / math.pi
        plan = preview_plan(
            [city("a", "Alpha", 25.0, 121.0), city("b", "Beta", 25.0, 121.0 + degree)],
            {"max_cities": 2, "max_points": 20, "points_per_city": 5,
             "offset_meters": 250},
            now=NOW,
        )
        points = plan["points"]
        for index, first in enumerate(points):
            for second in points[index + 1:]:
                self.assertGreaterEqual(
                    _distance_meters(first["lat"], first["lng"], second["lat"], second["lng"]),
                    MIN_PLAN_POINT_SPACING_METERS,
                )
        self.assertIn("overlapping_refinements_removed", plan["warnings"])

    def test_missing_city_id_gets_stable_id(self):
        source = [city(None, "Alpha", 25.0, 121.0)]
        first = preview_plan(source, {"points_per_city": 1}, now=NOW)
        second = preview_plan(source, {"points_per_city": 1}, now=NOW)
        self.assertEqual(first["cities"][0]["id"], second["cities"][0]["id"])
        self.assertEqual(first["points"][0]["city_id"], first["cities"][0]["id"])

    def test_recent_history_ranks_dense_city_first(self):
        cities = [city("a", "Alpha", 25.0, 121.0), city("b", "Beta", 25.1, 121.1)]
        history = [
            {"city_id": "a", "density_count": 2, "observed_at": NOW,
             "evidence_source": "phone_screenshot", "game_location_verified": True},
            {"city_id": "b", "density_count": 9, "observed_at": NOW - 10,
             "evidence_source": "phone_screenshot", "game_location_verified": True},
        ]
        plan = preview_plan(cities, {"max_cities": 2, "points_per_city": 1}, history, now=NOW)
        self.assertEqual([item["id"] for item in plan["cities"]], ["b", "a"])
        self.assertEqual([item["id"] for item in plan["points"]], ["b:seed", "a:seed"])

    def test_phone_screenshot_session_entry_schema_ranks_city(self):
        history = [{
            "city_id": "a",
            "coordinate": {"lat": 25.0, "lng": 121.0},
            "observed_at": NOW,
            "evidence_source": "phone_screenshot",
            "simulated": False,
            "game_location_verified": True,
            "outcome": "observed",
            "density_count": 6,
        }]
        plan = preview_plan(
            [city("a", "Alpha", 25.0, 121.0), city("b", "Beta", 25.1, 121.1)],
            {"max_cities": 2, "points_per_city": 1},
            history,
            now=NOW,
        )
        self.assertEqual(plan["cities"][0]["id"], "a")
        self.assertEqual(plan["cities"][0]["score"], 6)

    def test_simulated_history_never_ranks_a_fresh_plan(self):
        history = [{
            "city_id": "a",
            "coordinate": {"lat": 25.0, "lng": 121.0},
            "observed_at": NOW,
            "evidence_source": "phone_screenshot",
            "simulated": True,
            "outcome": "found",
            "density_count": 99,
        }]
        plan = preview_plan([city("a", "Alpha", 25.0, 121.0)], {"points_per_city": 1}, history, now=NOW)
        self.assertEqual(plan["cities"][0]["score"], 0)
        self.assertEqual(plan["cities"][0]["density_source"], "unknown")

    def test_unverified_phone_screenshot_never_teaches_city_density(self):
        history = [{
            "city_id": "a", "density_count": 99, "observed_at": NOW,
            "evidence_source": "phone_screenshot", "game_location_verified": False,
            "outcome": "found", "simulated": False,
        }]
        plan = preview_plan([city("a", "Alpha", 25.0, 121.0)], {"points_per_city": 1}, history, now=NOW)
        self.assertEqual(plan["cities"][0]["density_source"], "unknown")
        self.assertIn("stale_or_unreliable_history_ignored", plan["warnings"])

    def test_dry_run_history_source_never_ranks_a_fresh_plan(self):
        history = [{
            "city_id": "a",
            "density_count": 99,
            "observed_at": NOW,
            "source": "dry_run",
        }]
        plan = preview_plan([city("a", "Alpha", 25.0, 121.0)], {"points_per_city": 1}, history, now=NOW)
        self.assertEqual(plan["cities"][0]["score"], 0)
        self.assertEqual(plan["cities"][0]["density_source"], "unknown")

    def test_stale_and_future_history_are_ignored(self):
        cities = [city("a", "Alpha", 25.0, 121.0), city("b", "Beta", 25.1, 121.1)]
        history = [
            {"city_id": "a", "density_count": 100, "observed_at": NOW - 86_401,
             "evidence_source": "phone_screenshot", "game_location_verified": True},
            {"city_id": "b", "density_count": 50, "observed_at": NOW + 1,
             "evidence_source": "phone_screenshot", "game_location_verified": True},
        ]
        plan = preview_plan(cities, {"max_cities": 2, "points_per_city": 1}, history, now=NOW)
        self.assertEqual([item["score"] for item in plan["cities"]], [0, 0])
        self.assertTrue(all(item["density_source"] == "unknown" for item in plan["cities"]))
        self.assertIn("stale_or_unreliable_history_ignored", plan["warnings"])

    def test_unknown_zero_history_does_not_claim_empty_density(self):
        history = [{"city_id": "a", "outcome": "unknown", "density_count": 0, "observed_at": NOW,
                    "evidence_source": "phone_screenshot", "game_location_verified": True}]
        plan = preview_plan([city("a", "Alpha", 25.0, 121.0)], {"points_per_city": 1}, history, now=NOW)
        self.assertEqual(plan["cities"][0]["score"], 0)
        self.assertEqual(plan["cities"][0]["density_source"], "unknown")

    def test_osm_and_population_fields_never_become_density(self):
        value = city("a", "Alpha", 25.0, 121.0)
        value.update({"population": 10_000_000, "osm_density": 10_000})
        plan = preview_plan([value], {"points_per_city": 1}, now=NOW)
        self.assertEqual(plan["cities"][0]["score"], 0)
        self.assertEqual(plan["cities"][0]["density_source"], "unknown")

    def test_osm_history_source_never_becomes_game_density(self):
        history = [{
            "city_id": "a",
            "density_count": 99,
            "observed_at": NOW,
            "source": "OSM",
            "game_location_verified": True,
        }]
        plan = preview_plan([city("a", "Alpha", 25.0, 121.0)], {"points_per_city": 1}, history, now=NOW)
        self.assertEqual(plan["cities"][0]["score"], 0)
        self.assertEqual(plan["cities"][0]["density_source"], "unknown")

    def test_invalid_history_values_rejected(self):
        base = {"city_id": "a", "observed_at": NOW}
        for count in (True, -1, 1.0):
            item = dict(base, density_count=count)
            with self.subTest(count=count), self.assertRaises(ValueError):
                preview_plan([city("a", "Alpha", 25.0, 121.0)], history=[item], now=NOW)
        with self.assertRaises(ValueError):
            preview_plan([city("a", "Alpha", 25.0, 121.0)], history=[dict(base, density_count=1, observed_at=True)], now=NOW)

    def test_date_line_offset_is_wrapped(self):
        plan = preview_plan(
            [city("a", "Date line", 0.0, 179.999999)],
            {"points_per_city": 5, "offset_meters": 1000},
            now=NOW,
        )
        self.assertTrue(all(-180.0 <= point["lng"] <= 180.0 for point in plan["points"]))
        self.assertTrue(any(point["lng"] < -179.0 for point in plan["points"][1:]))

    def test_polar_offset_is_finite_and_bounded(self):
        plan = preview_plan(
            [city("a", "North pole", 90.0, 180.0), city("b", "South pole", -90.0, -180.0)],
            {"max_cities": 2, "points_per_city": 5, "offset_meters": 1000},
            now=NOW,
        )
        for point in plan["points"]:
            self.assertTrue(math.isfinite(point["lat"]))
            self.assertTrue(math.isfinite(point["lng"]))
            self.assertTrue(-90.0 <= point["lat"] <= 90.0)
            self.assertTrue(-180.0 <= point["lng"] <= 180.0)
        self.assertIn("polar_offsets_wrapped_safely", plan["warnings"])

    def test_zero_offset_does_not_emit_duplicate_refinements(self):
        plan = preview_plan(
            [city("a", "Alpha", 25.0, 121.0)],
            {"points_per_city": 5, "offset_meters": 0},
            now=NOW,
        )
        self.assertEqual([point["kind"] for point in plan["points"]], ["seed"])
        self.assertIn("zero_offset_removed_refinements", plan["warnings"])

    def test_points_are_seed_first_and_bounded(self):
        cities = [city(f"c{i}", f"City {i}", 25.0 + i / 100, 121.0) for i in range(4)]
        plan = preview_plan(cities, {"max_cities": 4, "max_points": 6, "points_per_city": 5}, now=NOW)
        self.assertLessEqual(len(plan["cities"]), 4)
        self.assertLessEqual(len(plan["points"]), 6)
        kinds = [point["kind"] for point in plan["points"]]
        first_refinement = next((i for i, kind in enumerate(kinds) if kind == "refinement"), len(kinds))
        self.assertTrue(all(kind == "seed" for kind in kinds[:first_refinement]))
        self.assertTrue(all(kind == "refinement" for kind in kinds[first_refinement:]))

    def test_bounded_refinements_are_distributed_across_cities_first(self):
        cities = [city(f"c{i}", f"City {i}", 25.0 + i / 100, 121.0) for i in range(4)]
        plan = preview_plan(
            cities,
            {"max_cities": 4, "max_points": 8, "points_per_city": 5},
            now=NOW,
        )
        self.assertEqual(
            [point["id"] for point in plan["points"][4:]],
            ["c0:refinement-1", "c1:refinement-1", "c2:refinement-1", "c3:refinement-1"],
        )
        self.assertIn("refinement_candidate_priority_with_city_fallback", plan["warnings"])


class MushroomPlannerRouteTests(unittest.TestCase):
    """Device run f9ca39624598 alternated between two towns ~9 km apart."""

    def test_two_towns_are_not_visited_alternately(self):
        plan = preview_plan(
            [city("a", "Alpha", -36.93712, 174.64245), city("b", "Beta", -36.99972, 174.57287)],
            {"max_cities": 2, "max_points": 8, "points_per_city": 4, "offset_meters": 250},
            now=NOW,
        )
        visited, order = set(), []
        while True:
            point = next_point(plan, [observation(pid, pid.split(":")[0]) for pid in order], visited)
            if point is None:
                break
            order.append(point["id"])
            visited.add(point["id"])
        towns = [pid.split(":")[0] for pid in order]
        switches = sum(1 for first, second in zip(towns, towns[1:]) if first != second)
        self.assertEqual(order[:2], ["a:seed", "b:seed"])
        self.assertEqual(len(order), 8)
        self.assertEqual(switches, 2)  # a -> b, then b's ring, then back to a once

    def test_next_seed_is_the_nearest_remaining_town(self):
        plan = preview_plan(
            [city("a", "Alpha", 25.0, 121.0), city("far", "Far", 25.5, 121.5),
             city("near", "Near", 25.02, 121.02)],
            {"max_cities": 3, "max_points": 3, "points_per_city": 1},
            now=NOW,
        )
        point = next_point(plan, [observation("a:seed", "a")], {"a:seed"})
        self.assertEqual(point["id"], "near:seed")


class MushroomPlannerNextPointTests(unittest.TestCase):
    def setUp(self):
        self.plan = preview_plan(
            [city("a", "Alpha", 25.0, 121.0), city("b", "Beta", 25.1, 121.1)],
            {"max_cities": 2, "max_points": 6, "points_per_city": 3, "offset_meters": 100},
            history=[{"city_id": "a", "density_count": 10, "observed_at": NOW,
                      "evidence_source": "phone_screenshot", "game_location_verified": True}],
            now=NOW,
        )
        self.seed_a = "a:seed"
        self.seed_b = "b:seed"

    def test_seed_first_across_all_cities(self):
        first = next_point(self.plan, [], set())
        self.assertEqual(first["id"], self.seed_a)
        second = next_point(self.plan, [], {self.seed_a})
        self.assertEqual(second["id"], self.seed_b)

    def test_unknown_observation_does_not_block_city_fallback(self):
        visited = {self.seed_a, self.seed_b}
        obs = [observation(self.seed_a, "a", "unknown", None)]
        self.assertEqual(next_point(self.plan, obs, visited)["id"], "a:refinement-1")

    def test_zero_density_observation_does_not_block_city_fallback(self):
        visited = {self.seed_a, self.seed_b}
        obs = [observation(self.seed_a, "a", "none", 0)]
        self.assertEqual(next_point(self.plan, obs, visited)["id"], "a:refinement-1")

    def test_positive_density_unlocks_refinement(self):
        visited = {self.seed_a, self.seed_b}
        obs = [observation(self.seed_a, "a", "observed", 1)]
        point = next_point(self.plan, obs, visited)
        self.assertEqual(point["id"], "a:refinement-1")

    def test_found_without_count_unlocks_refinement(self):
        visited = {self.seed_a, self.seed_b}
        obs = [observation(self.seed_a, "a", "found", None)]
        point = next_point(self.plan, obs, visited)
        self.assertEqual(point["id"], "a:refinement-1")

    def test_unknown_positive_count_is_not_treated_as_priority(self):
        visited = {self.seed_a, self.seed_b}
        obs = [observation(self.seed_a, "a", "unknown", 2)]
        self.assertEqual(next_point(self.plan, obs, visited)["id"], "a:refinement-1")

    def test_safe_candidate_city_refinement_is_prioritised(self):
        plan = preview_plan(
            [city("a", "Alpha", 25.0, 121.0), city("b", "Beta", 25.1, 121.1)],
            {"max_cities": 2, "max_points": 6, "points_per_city": 3},
            now=NOW,
        )
        obs = [observation("b:seed", "b", "unknown", None)]
        obs[0].update({
            "game_location_verified": False,
            "navigation_roundtrip_verified": True,
            "observed_icon_candidates": [{"type": "electric", "score": .8}],
        })
        point = next_point(plan, obs, {"a:seed", "b:seed"})
        self.assertEqual(point["id"], "b:refinement-1")

    def test_resolved_non_target_candidate_does_not_change_fallback_order(self):
        plan = preview_plan(
            [city("a", "Alpha", 25.0, 121.0), city("b", "Beta", 25.1, 121.1)],
            {"max_cities": 2, "max_points": 6, "points_per_city": 3},
            now=NOW,
        )
        obs = [observation("b:seed", "b", "no_target", None)]
        obs[0].update({
            "game_location_verified": False,
            "navigation_roundtrip_verified": True,
            "observed_icon_candidates": [{"type": "ordinary", "score": .8}],
        })
        baseline = [observation("b:seed", "b", "no_target", None)]
        point = next_point(plan, obs, {"a:seed", "b:seed"})
        # Proximity keeps the phone in Beta; the resolved candidate itself
        # changes nothing compared with an empty observation there.
        self.assertEqual(point["id"], next_point(plan, baseline, {"a:seed", "b:seed"})["id"])
        self.assertEqual(point["id"], "b:refinement-1")

    def test_full_phone_screenshot_session_entry_unlocks_refinement(self):
        visited = {self.seed_a, self.seed_b}
        obs = [{
            "point_id": self.seed_a,
            "city_id": "a",
            "coordinate": {"lat": 25.0, "lng": 121.0},
            "observed_at": NOW,
            "evidence_source": "phone_screenshot",
            "simulated": False,
            "game_location_verified": True,
            "outcome": "observed",
            "density_count": 4,
        }]
        self.assertEqual(next_point(self.plan, obs, visited)["id"], "a:refinement-1")

    def test_simulated_observation_cannot_prioritise_real_plan(self):
        visited = {self.seed_a, self.seed_b}
        obs = [observation(self.seed_a, "a", "found", None)]
        obs[0].update({"simulated": True, "evidence_source": "phone_screenshot"})
        self.assertEqual(next_point(self.plan, obs, visited)["id"], "a:refinement-1")

    def test_simulated_observation_unlocks_explicit_dry_run_plan_only(self):
        visited = {self.seed_a, self.seed_b}
        dry_run_plan = dict(self.plan, dry_run=True)
        obs = [observation(self.seed_a, "a", "found", None)]
        obs[0].update({"simulated": True, "evidence_source": "dry_run"})
        self.assertEqual(next_point(dry_run_plan, obs, visited)["id"], "a:refinement-1")

    def test_non_phone_evidence_cannot_change_fallback_order(self):
        visited = {self.seed_a, self.seed_b}
        obs = [observation(self.seed_a, "a", "found", None)]
        obs[0]["evidence_source"] = "osm"
        self.assertEqual(next_point(self.plan, obs, visited)["id"], "a:refinement-1")

    def test_error_observation_does_not_unlock_refinement(self):
        visited = {self.seed_a, self.seed_b}
        obs = [observation(self.seed_a, "a", "error", 2)]
        self.assertEqual(next_point(self.plan, obs, visited)["id"], "a:refinement-1")

    def test_mismatched_city_observation_cannot_unlock(self):
        visited = {self.seed_a, self.seed_b}
        obs = [observation(self.seed_a, "b", "found", None)]
        self.assertEqual(next_point(self.plan, obs, visited)["id"], "a:refinement-1")

    def test_observed_point_counts_as_consumed_without_visited_id(self):
        obs = [observation(self.seed_a, "a", "none", 0)]
        point = next_point(self.plan, obs, set())
        self.assertEqual(point["id"], self.seed_b)

    def test_max_points_stops_at_limit(self):
        plan = preview_plan(
            [city("a", "Alpha", 25.0, 121.0)],
            {"max_points": 1, "points_per_city": 5, "offset_meters": 100},
            now=NOW,
        )
        self.assertEqual(next_point(plan, [], set())["id"], "a:seed")
        self.assertIsNone(next_point(plan, [], {"a:seed"}))

    def test_unknown_visited_ids_do_not_consume_budget(self):
        point = next_point(self.plan, [], {"old-plan:seed"})
        self.assertEqual(point["id"], self.seed_a)

    def test_all_seeds_must_be_consumed_before_any_refinement(self):
        visited = {self.seed_a}
        obs = [observation(self.seed_a, "a", "found", None)]
        point = next_point(self.plan, obs, visited)
        self.assertEqual(point["id"], self.seed_b)

    def test_refinement_sequence_is_stateless_and_replayable(self):
        visited = {self.seed_a, self.seed_b}
        obs = [observation(self.seed_a, "a", "found", None)]
        first = next_point(self.plan, obs, visited)
        second = next_point(self.plan, obs, visited | {first["id"]})
        again = next_point(self.plan, obs, visited)
        self.assertEqual(first["id"], "a:refinement-1")
        self.assertEqual(second["id"], "a:refinement-2")
        self.assertEqual(again["id"], first["id"])

    def test_dry_run_has_no_external_side_effect(self):
        before = (self.plan["plan_id"], list(self.plan["points"]))
        _ = next_point(self.plan, [], set())
        self.assertEqual((self.plan["plan_id"], self.plan["points"]), before)

    def test_observation_validation_is_strict(self):
        bad = observation(self.seed_a, "a", "found", True)
        with self.assertRaises(ValueError):
            next_point(self.plan, [bad], set())
        with self.assertRaises(ValueError):
            next_point(self.plan, [dict(bad, density_count=1, observed_at=math.nan)], set())
        with self.assertRaises(ValueError):
            next_point(self.plan, [], {True})
        with self.assertRaises(ValueError):
            next_point(self.plan, [dict(observation(self.seed_a, "a"), coordinate={"lat": True, "lng": 121.0})], set())
        with self.assertRaises(ValueError):
            next_point(self.plan, [dict(observation(self.seed_a, "a"), observed_icon_candidates={})], set())
        with self.assertRaises(ValueError):
            next_point(self.plan, [dict(observation(self.seed_a, "a"), navigation_roundtrip_verified=1)], set())

    def test_malformed_plan_is_rejected(self):
        with self.assertRaises(ValueError):
            next_point({"limits": {"max_points": 1}, "points": [{"id": "x"}]}, [], set())

    def test_next_point_accepts_unknown_observation_point_for_replay(self):
        obs = [observation("old-plan:seed", "old-city", "found", None)]
        self.assertEqual(next_point(self.plan, obs, set())["id"], self.seed_a)


if __name__ == "__main__":
    unittest.main()
