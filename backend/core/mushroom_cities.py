"""Bounded, explicit city discovery. Settlement/OSM priors are NOT game density.

Public Overpass is optional, one request per user action, cached for an hour,
never a world crawler or Nominatim reverse-geocoding grid. No device I/O.
"""
from __future__ import annotations
import asyncio
from copy import deepcopy
import json
import math
import time
import httpx

OVERPASS_URL = 'https://overpass-api.de/api/interpreter'
MAX_RESPONSE_BYTES = 1024 * 1024
PRIOR = {'city': 3, 'town': 3, 'village': 2}
URBAN_LANDUSE = {
    'residential': 4,
    'commercial': 5,
    'retail': 5,
    'institutional': 4,
    'education': 4,
    'industrial': 2,
    'recreation_ground': 2,
}
URBAN_FEATURE_RADIUS_METERS = 1_500.0
PLACE_QUERY = '^(city|town|village)$'
LANDUSE_QUERY = '^(residential|commercial|retail|institutional|education|industrial|recreation_ground)$'

class CityDiscoveryError(ValueError):
    def __init__(self, code, status=422):
        self.code, self.status = code, status
        super().__init__(code)

def validate_bounds(bounds):
    if type(bounds) not in (list, tuple) or len(bounds) != 4:
        raise CityDiscoveryError('city_bounds_invalid')
    if any(type(x) not in (int, float) or not math.isfinite(x) for x in bounds):
        raise CityDiscoveryError('city_bounds_invalid')
    south, west, north, east = map(float, bounds)
    if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
        raise CityDiscoveryError('city_bounds_invalid')
    area = (north - south) * (east - west) * 111.2 ** 2 * math.cos(math.radians((south + north) / 2))
    if north - south > 3 or east - west > 3 or area > 40_000:
        raise CityDiscoveryError('city_bounds_too_large')
    return south, west, north, east

def city_query(bounds):
    south, west, north, east = validate_bounds(bounds)
    box = ','.join(format(x, '.8f') for x in (south, west, north, east))
    # Keep this a single, bounded request.  Settlement nodes provide stable
    # names; nearby landuse areas are only an OSM built-up heuristic used to
    # order exploration points.  They are never treated as mushroom density.
    return (
        f'[out:json][timeout:12][maxsize:16777216];'
        f'node["place"~"{PLACE_QUERY}"]({box});out body;'
        # Landuse ranking needs only tags and a centre. ``out body`` also
        # serialises every way's node IDs, overflowing the bounded response
        # for ordinary 10 km urban searches before any device work begins.
        f'way["landuse"~"{LANDUSE_QUERY}"]({box});out tags center;'
    )


def _distance_meters(lat1, lng1, lat2, lng2):
    """Bounded haversine distance for associating OSM areas with a city node."""

    earth_radius_meters = 6_371_008.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lng = math.radians(lng2 - lng1)
    # The city query rejects dateline-wrapping boxes, but normalising here
    # keeps this helper correct for hand-crafted fixtures and future callers.
    if delta_lng > math.pi:
        delta_lng -= 2 * math.pi
    elif delta_lng < -math.pi:
        delta_lng += 2 * math.pi
    a = (math.sin(delta_phi / 2) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lng / 2) ** 2)
    return 2 * earth_radius_meters * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))

def parse_city_response(payload, bounds, max_cities=20):
    south, west, north, east = validate_bounds(bounds)
    if type(max_cities) is not int or not 1 <= max_cities <= 100:
        raise CityDiscoveryError('city_limit_invalid')
    if (not isinstance(payload, dict) or payload.get('remark')
            or not isinstance(payload.get('elements'), list) or len(payload['elements']) > 10_000):
        raise CityDiscoveryError('city_provider_incomplete', 502)
    cities, seen = [], set()
    urban_features = []
    seen_urban_features = set()
    for element in payload['elements']:
        if not isinstance(element, dict):
            continue
        tags = element.get('tags')
        if not isinstance(tags, dict):
            continue

        # ``out center`` places the centroid of an OSM way in ``center``.
        # Only a small, explicit landuse allow-list is accepted so arbitrary
        # provider data cannot turn into an unbounded scoring surface.
        if element.get('type') == 'way' and tags.get('landuse') in URBAN_LANDUSE:
            center = element.get('center')
            if not isinstance(center, dict):
                continue
            lat, lng = center.get('lat'), center.get('lon')
            identifier = element.get('id')
            if (type(identifier) is not int or identifier < 1
                    or type(lat) not in (int, float) or type(lng) not in (int, float)
                    or not math.isfinite(lat) or not math.isfinite(lng)
                    or not south <= lat <= north or not west <= lng <= east):
                continue
            # Overpass can return the same way more than once when a query
            # is assembled from overlapping clauses. Count each OSM object
            # once so duplicated provider rows cannot bias route ordering.
            feature_key = (element.get('type'), identifier)
            if feature_key in seen_urban_features:
                continue
            seen_urban_features.add(feature_key)
            urban_features.append({
                'lat': float(lat), 'lng': float(lng),
                'landuse': tags['landuse'], 'weight': URBAN_LANDUSE[tags['landuse']],
            })
            continue

        if element.get('type') != 'node' or tags.get('place') not in PRIOR:
            continue
        name = tags.get('name:zh') or tags.get('name') or tags.get('name:en')
        lat, lng, identifier = element.get('lat'), element.get('lon'), element.get('id')
        if (not isinstance(name, str) or not name.strip() or len(name) > 100
                or any(ord(c) < 32 for c in name) or type(identifier) is not int or identifier < 1
                or type(lat) not in (int, float) or type(lng) not in (int, float)
                or not math.isfinite(lat) or not math.isfinite(lng)
                or not south <= lat <= north or not west <= lng <= east):
            continue
        key = (round(lat, 5), round(lng, 5))
        if key in seen:
            continue
        seen.add(key)
        cities.append({'id': f'osm-node-{identifier}', 'name': name.strip(), 'lat': lat, 'lng': lng,
                       'place': tags['place'], 'prior_score': PRIOR[tags['place']],
                       'density_source': 'unknown', 'prior_source': 'osm_settlement',
                       'game_density_verified': False})

    # Nearby built-up landuse is a route-ordering prior only.  Do not expose a
    # fake mushroom count: the explicit names make the distinction visible in
    # both API output and logs.  The cap keeps a dense OSM response cheap.
    for city in cities:
        nearby = [feature for feature in urban_features
                  if _distance_meters(city['lat'], city['lng'], feature['lat'], feature['lng'])
                  <= URBAN_FEATURE_RADIUS_METERS]
        weighted = sum(feature['weight'] for feature in nearby)
        city['urban_feature_count'] = len(nearby)
        city['urban_prior_score'] = min(100, city['prior_score'] * 10 + min(70, weighted * 2))
        city['urban_prior_source'] = 'osm_landuse' if nearby else 'osm_settlement'

    # OSM built-up signal first, then settlement type, then distance to the
    # query centre and stable node id.  No provider order or random seed leaks
    # into the plan, so repeated previews produce the same route.
    center_lat, center_lng = (south + north) / 2, (west + east) / 2
    scale = math.cos(math.radians(center_lat))
    cities.sort(key=lambda x: (-x['urban_prior_score'], -x['prior_score'],
        (x['lat'] - center_lat) ** 2 + ((x['lng'] - center_lng) * scale) ** 2, x['id']))
    return {'source': 'openstreetmap_overpass', 'attribution': '© OpenStreetMap contributors · ODbL',
            'bounds': list(bounds), 'cities': cities[:max_cities], 'available_count': len(cities),
            'urban_feature_count': len(urban_features),
            'warnings': ['settlement_prior_not_game_density', 'osm_urban_prior_not_game_density',
                         'city_node_not_verified_mushroom_hotspot'],
            'game_density_verified': False}

class CitySeedProvider:
    def __init__(self, *, transport=None, monotonic=time.monotonic):
        self.transport, self.monotonic = transport, monotonic
        self._cache = {}
        self._lock = asyncio.Lock()
        self._last_request = None

    async def discover(self, bounds, max_cities=20):
        bounds = validate_bounds(bounds)
        if type(max_cities) is not int or not 1 <= max_cities <= 100:
            raise CityDiscoveryError('city_limit_invalid')
        now = self.monotonic()
        cache = self._cache.get(bounds)
        if cache and 0 <= now - cache[0] < 3600:
            result = deepcopy(cache[1]); result['cities'] = result['cities'][:max_cities]
            result['cached'] = True; return result
        if self._lock.locked():
            raise CityDiscoveryError('city_discovery_busy', 409)
        async with self._lock:
            if self._last_request is not None and now - self._last_request < 30:
                raise CityDiscoveryError('city_discovery_rate_limited', 429)
            self._last_request = now
            try:
                async with asyncio.timeout(18):
                    async with httpx.AsyncClient(timeout=15, follow_redirects=False, transport=self.transport,
                            headers={'User-Agent': 'LocWarp-MushroomFinder/experimental (personal desktop city preview)'}) as client:
                        async with client.stream('POST', OVERPASS_URL, data={'data': city_query(bounds)}) as response:
                            if response.status_code == 429:
                                raise CityDiscoveryError('city_provider_rate_limited', 429)
                            if response.status_code != 200:
                                raise CityDiscoveryError('city_provider_unavailable', 503)
                            data = bytearray()
                            async for chunk in response.aiter_bytes():
                                if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                                    raise CityDiscoveryError('city_provider_response_too_large', 502)
                                data.extend(chunk)
                            payload = json.loads(data)
                result = parse_city_response(payload, bounds, 100)
                if len(self._cache) >= 16:
                    self._cache.pop(next(iter(self._cache)))
                self._cache[bounds] = (self.monotonic(), deepcopy(result))
                result['cities'] = result['cities'][:max_cities]; result['cached'] = False
                return result
            except (CityDiscoveryError, asyncio.CancelledError):
                raise
            except TimeoutError as exc:
                raise CityDiscoveryError('city_provider_timeout', 504) from exc
            except Exception as exc:
                raise CityDiscoveryError('city_provider_unavailable', 503) from exc
