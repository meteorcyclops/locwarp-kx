"""Acceptance tests for bounded city-seed discovery.

These tests never use the network: every provider call is routed through an
``httpx.MockTransport``.  Settlement data is only a planning prior; it is not
treated as evidence of mushroom density.
"""

from __future__ import annotations

import asyncio
import math
import unittest
from urllib.parse import parse_qs

import httpx
from pydantic import ValidationError

from api.mushrooms import CityDiscoveryRequest
from core.mushroom_cities import (
    MAX_RESPONSE_BYTES,
    OVERPASS_URL,
    CityDiscoveryError,
    CitySeedProvider,
    city_query,
    parse_city_response,
    validate_bounds,
)


BOUNDS = [25.0, 121.0, 25.1, 121.1]
OTHER_BOUNDS = [25.2, 121.2, 25.3, 121.3]


def node(identifier, *, lat=25.05, lng=121.05, place="city", name="Alpha"):
    return {
        "type": "node",
        "id": identifier,
        "lat": lat,
        "lon": lng,
        "tags": {"place": place, "name": name},
    }


def landuse_way(identifier, *, lat=25.05, lng=121.05, landuse="residential"):
    return {
        "type": "way",
        "id": identifier,
        "center": {"lat": lat, "lon": lng},
        "tags": {"landuse": landuse},
    }


def payload(*elements):
    return {"elements": list(elements)}


class MushroomCityValidationTests(unittest.TestCase):
    def test_request_requires_finite_numeric_bounds_and_literal_confirmation(self):
        for bad_bounds in (
            [25.0, True, 25.1, 121.1],
            [25.0, 121.0, math.nan, 121.1],
            [25.0, 121.0, 25.1, math.inf],
        ):
            with self.subTest(bad_bounds=bad_bounds), self.assertRaises(ValidationError):
                CityDiscoveryRequest.model_validate({"bounds": bad_bounds, "confirmed": True})
        for bad_confirmation in (False, 1, "true"):
            with self.subTest(bad_confirmation=bad_confirmation), self.assertRaises(ValidationError):
                CityDiscoveryRequest.model_validate({"bounds": BOUNDS, "confirmed": bad_confirmation})

    def test_request_rejects_injection_fields_and_non_list_bounds(self):
        with self.assertRaises(ValidationError):
            CityDiscoveryRequest.model_validate({
                "bounds": BOUNDS,
                "confirmed": True,
                "url": "https://attacker.invalid/overpass",
                "query": "node[*]",
            })
        with self.assertRaises(ValidationError):
            CityDiscoveryRequest.model_validate({"bounds": tuple(BOUNDS), "confirmed": True})

    def test_bounds_ranges_are_finite_ordered_and_bounded(self):
        for bad in (
            [-90.1, 0, 0, 1],
            [0, -181, 1, 0],
            [0, 0, 1, 181],
            [1, 0, 0, 1],
            [0, 1, 1, 1],
            [0, 0, 3, 3],
        ):
            with self.subTest(bad=bad), self.assertRaises(CityDiscoveryError):
                validate_bounds(bad)

    def test_dateline_wrapping_bounds_are_rejected_explicitly(self):
        with self.assertRaisesRegex(CityDiscoveryError, "city_bounds_invalid"):
            validate_bounds([10.0, 179.0, 10.1, -179.0])

    def test_max_city_ranges_are_strict(self):
        for bad in (0, 101, True, 20.0):
            with self.subTest(bad=bad), self.assertRaises(CityDiscoveryError):
                parse_city_response(payload(), BOUNDS, max_cities=bad)


class MushroomCityParserTests(unittest.TestCase):
    def test_place_prior_is_not_game_density_evidence(self):
        result = parse_city_response(
            payload(
                node(1, place="village", name="Village"),
                node(2, place="town", name="Town", lat=25.051),
                node(3, place="city", name="City", lat=25.052),
            ),
            BOUNDS,
        )
        self.assertEqual({item["place"] for item in result["cities"]}, {"city", "town", "village"})
        self.assertEqual(sorted(item["prior_score"] for item in result["cities"]), [2, 3, 3])
        self.assertTrue(all(item["density_source"] == "unknown" for item in result["cities"]))
        self.assertTrue(all(item["game_density_verified"] is False for item in result["cities"]))
        self.assertFalse(result["game_density_verified"])
        self.assertIn("settlement_prior_not_game_density", result["warnings"])

    def test_provider_remark_is_incomplete_not_an_empty_success(self):
        with self.assertRaisesRegex(CityDiscoveryError, "city_provider_incomplete") as raised:
            parse_city_response({"remark": "runtime error", "elements": []}, BOUNDS)
        self.assertEqual(raised.exception.status, 502)

    def test_off_bounds_and_malformed_nodes_are_skipped(self):
        result = parse_city_response(
            payload(
                node(1, lat=24.99),
                node(2, lng=121.11),
                {"type": "way", "id": 3, "tags": {"place": "city", "name": "Way"}},
                {"type": "node", "id": 4, "lat": 25.05, "lon": 121.05, "tags": {"place": "city"}},
                node(5, name="Valid"),
            ),
            BOUNDS,
        )
        self.assertEqual([item["id"] for item in result["cities"]], ["osm-node-5"])
        self.assertEqual(result["available_count"], 1)

    def test_duplicate_coordinates_are_deduplicated_after_rounding(self):
        result = parse_city_response(
            payload(
                node(1, lat=25.012341, lng=121.012341, name="First"),
                node(2, lat=25.012344, lng=121.012344, name="Second"),
                node(3, lat=25.01236, lng=121.01236, name="Third"),
            ),
            BOUNDS,
        )
        self.assertEqual({item["id"] for item in result["cities"]}, {"osm-node-1", "osm-node-3"})

    def test_nearby_osm_built_up_features_only_change_exploration_order(self):
        result = parse_city_response(
            payload(
                node(1, lat=25.02, lng=121.02, name="Rural town"),
                node(2, lat=25.08, lng=121.08, name="Urban town"),
                landuse_way(10, lat=25.08, lng=121.08, landuse="residential"),
                landuse_way(11, lat=25.08, lng=121.081, landuse="retail"),
            ),
            BOUNDS,
            max_cities=2,
        )
        self.assertEqual([item["name"] for item in result["cities"]], ["Urban town", "Rural town"])
        urban = result["cities"][0]
        self.assertEqual(urban["urban_feature_count"], 2)
        self.assertGreater(urban["urban_prior_score"], result["cities"][1]["urban_prior_score"])
        self.assertEqual(urban["urban_prior_source"], "osm_landuse")
        self.assertEqual(urban["density_source"], "unknown")
        self.assertFalse(result["game_density_verified"])
        self.assertIn("osm_urban_prior_not_game_density", result["warnings"])

    def test_malformed_or_out_of_bounds_landuse_is_ignored(self):
        result = parse_city_response(
            payload(
                node(1, name="Valid"),
                landuse_way(2, lat=25.05, lng=121.05),
                {"type": "way", "id": 3, "center": {"lat": 25.05}, "tags": {"landuse": "retail"}},
                landuse_way(4, lat=24.9, lng=121.05),
                landuse_way(5, lat=25.05, lng=121.05, landuse="farmland"),
            ),
            BOUNDS,
        )
        self.assertEqual(result["urban_feature_count"], 1)
        self.assertEqual(result["cities"][0]["urban_feature_count"], 1)

    def test_duplicate_landuse_way_is_counted_once(self):
        result = parse_city_response(
            payload(
                node(1, name="Urban"),
                landuse_way(20, landuse="retail"),
                landuse_way(20, landuse="retail"),
            ),
            BOUNDS,
        )
        self.assertEqual(result["urban_feature_count"], 1)
        self.assertEqual(result["cities"][0]["urban_feature_count"], 1)

    def test_one_hundred_city_limit_is_supported_without_unbounded_output(self):
        elements = [
            node(i + 1, lat=25.001 + i * 0.0005, lng=121.05, name=f"City {i}")
            for i in range(100)
        ]
        result = parse_city_response(payload(*elements), BOUNDS, max_cities=100)
        self.assertEqual(len(result["cities"]), 100)
        self.assertEqual(result["available_count"], 100)

    def test_unknown_places_do_not_become_city_seeds(self):
        result = parse_city_response(
            payload(
                node(1, place="hamlet"),
                node(2, place="suburb", lat=25.051),
                node(3, place="city", lat=25.052),
            ),
            BOUNDS,
        )
        self.assertEqual([item["id"] for item in result["cities"]], ["osm-node-3"])

    def test_too_many_provider_elements_are_incomplete(self):
        with self.assertRaisesRegex(CityDiscoveryError, "city_provider_incomplete"):
            parse_city_response({"elements": [{}] * 10001}, BOUNDS)


class MushroomCityProviderTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_mock_transport_uses_fixed_post_url_exact_query_and_user_agent(self):
        requests = []

        async def handler(request):
            requests.append(request)
            return httpx.Response(200, json=payload(node(1)), request=request)

        provider = CitySeedProvider(transport=httpx.MockTransport(handler), monotonic=lambda: 1000.0)
        result = await provider.discover(BOUNDS, max_cities=1)

        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(str(request.url), OVERPASS_URL)
        self.assertEqual(request.headers["user-agent"],
                         "LocWarp-MushroomFinder/experimental (personal desktop city preview)")
        self.assertEqual(parse_qs(request.content.decode()), {"data": [city_query(BOUNDS)]})
        query = city_query(BOUNDS)
        self.assertIn('way["landuse"', query)
        self.assertIn('out body;', query)
        self.assertIn('out tags center;', query)
        self.assertNotIn('out body center;', query)
        self.assertEqual(result["source"], "openstreetmap_overpass")

    async def test_provider_error_is_one_attempt_and_never_retried(self):
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(500, content=b"temporary", request=request)

        provider = CitySeedProvider(transport=httpx.MockTransport(handler), monotonic=lambda: 1000.0)
        with self.assertRaisesRegex(CityDiscoveryError, "city_provider_unavailable") as raised:
            await provider.discover(BOUNDS)
        self.assertEqual(raised.exception.status, 503)
        self.assertEqual(len(calls), 1)

    async def test_provider_429_is_one_attempt_and_preserves_rate_limit_code(self):
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(429, content=b"slow down", request=request)

        provider = CitySeedProvider(transport=httpx.MockTransport(handler), monotonic=lambda: 1000.0)
        with self.assertRaisesRegex(CityDiscoveryError, "city_provider_rate_limited") as raised:
            await provider.discover(BOUNDS)
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(len(calls), 1)

    async def test_provider_response_size_is_bounded(self):
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1), request=request)

        provider = CitySeedProvider(transport=httpx.MockTransport(handler), monotonic=lambda: 1000.0)
        with self.assertRaisesRegex(CityDiscoveryError, "city_provider_response_too_large") as raised:
            await provider.discover(BOUNDS)
        self.assertEqual(raised.exception.status, 502)
        self.assertEqual(len(calls), 1)

    async def test_cache_is_used_for_one_hour_without_a_second_request(self):
        clock = [1000.0]
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(200, json=payload(node(1)), request=request)

        provider = CitySeedProvider(transport=httpx.MockTransport(handler), monotonic=lambda: clock[0])
        first = await provider.discover(BOUNDS)
        clock[0] = 4599.0
        second = await provider.discover(BOUNDS)
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(len(calls), 1)

    async def test_cache_expires_after_one_hour_and_fetches_once_again(self):
        clock = [1000.0]
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(200, json=payload(node(len(calls))), request=request)

        provider = CitySeedProvider(transport=httpx.MockTransport(handler), monotonic=lambda: clock[0])
        await provider.discover(BOUNDS)
        clock[0] = 4601.0
        result = await provider.discover(BOUNDS)
        self.assertFalse(result["cached"])
        self.assertEqual(len(calls), 2)

    async def test_uncached_different_bounds_are_rate_limited_for_thirty_seconds(self):
        clock = [1000.0]
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(200, json=payload(), request=request)

        provider = CitySeedProvider(transport=httpx.MockTransport(handler), monotonic=lambda: clock[0])
        await provider.discover(BOUNDS)
        clock[0] = 1029.0
        with self.assertRaisesRegex(CityDiscoveryError, "city_discovery_rate_limited") as raised:
            await provider.discover(OTHER_BOUNDS)
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(len(calls), 1)

    async def test_transport_injection_is_the_only_network_path(self):
        requests = []

        async def handler(request):
            requests.append((request.method, str(request.url)))
            return httpx.Response(200, json=payload(), request=request)

        # MockTransport means a missing/extra request cannot reach the Internet.
        provider = CitySeedProvider(transport=httpx.MockTransport(handler), monotonic=lambda: 2000.0)
        await provider.discover(BOUNDS)
        self.assertEqual(requests, [("POST", OVERPASS_URL)])

    async def test_malformed_json_is_a_bounded_provider_failure(self):
        async def handler(request):
            return httpx.Response(200, content=b"not-json", request=request)

        provider = CitySeedProvider(transport=httpx.MockTransport(handler), monotonic=lambda: 3000.0)
        with self.assertRaisesRegex(CityDiscoveryError, "city_provider_unavailable") as raised:
            await provider.discover(BOUNDS)
        self.assertEqual(raised.exception.status, 503)


if __name__ == "__main__":
    unittest.main()
