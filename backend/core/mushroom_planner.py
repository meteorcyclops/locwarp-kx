"""Pure planning helpers for coordinate-based mushroom reconnaissance.

This module deliberately has no device, network, game, map-provider, or file
I/O.  It turns user supplied city seeds into a bounded, deterministic plan.
The first point for every selected city is a seed.  Refinement points then
cover the surrounding city area even when the seed had no confirmed target;
safe candidate evidence only changes their priority.  An unknown observation
never becomes an implicit zero or a confirmed target.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from typing import Any


EARTH_RADIUS_METERS = 6_371_008.8
DAY_SECONDS = 24 * 60 * 60

MAX_CITY_INPUT = 100
MAX_HISTORY_INPUT = 5_000
MAX_OBSERVATION_INPUT = 1_000
MAX_NAME_LENGTH = 200
MAX_ID_LENGTH = 200
MIN_CITY_SEED_SPACING_METERS = 250.0
# Adjacent city refinements can converge on the same GPS point (for example,
# two seeds 500 m apart with opposite 250 m offsets). Keep a small physical
# spacing guard in addition to the exact coordinate key.
MIN_PLAN_POINT_SPACING_METERS = 50.0

DEFAULT_OPTIONS = {
    "max_cities": 5,
    "max_points": 20,
    "points_per_city": 3,
    "offset_meters": 100.0,
    "max_duration_seconds": 600.0,
}

# Optional north/south refinement distance.  The bird's-eye view is about
# 370 m wide and 690 m tall at the game's default zoom (measured from a
# 250 m GPS step on reviewed screenshots), so a taller N/S step adds new
# ground instead of repeating the seed's view.  Absent means offset_meters.
OPTION_KEYS = frozenset(DEFAULT_OPTIONS) | {"offset_north_meters"}
BEARINGS_DEGREES = (0.0, 90.0, 180.0, 270.0)

# These states are never trusted for density ranking or refinement unlocking.
# In particular, an ``unknown`` frame cannot become positive merely because a
# stale or independently produced count happened to be attached to it.
UNKNOWN_OUTCOMES = frozenset(
    {"unknown", "ambiguous", "not_observed", "unavailable", "loading"}
)
INVALID_OUTCOMES = frozenset({"error", "stale", "failed"})
NON_GAME_DENSITY_SOURCES = frozenset(
    {
        "osm",
        "openstreetmap",
        "population",
        "demographic",
        "map",
        "map_data",
        "dry_run",
        "synthetic",
        "test",
    }
)


def _is_number(value: Any) -> bool:
    """Return true for JSON-like finite numbers, excluding bool."""

    return type(value) in (int, float) and math.isfinite(value)


def _number(value: Any, label: str) -> float:
    if not _is_number(value):
        raise ValueError(f"{label} must be a finite number")
    return float(value)


def _integer(value: Any, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer in [{minimum}, {maximum}]")
    return value


def _bounded_coordinate(lat: Any, lng: Any, label: str = "coordinate") -> tuple[float, float]:
    latitude = _number(lat, f"{label}.lat")
    longitude = _number(lng, f"{label}.lng")
    if not -90.0 <= latitude <= 90.0:
        raise ValueError(f"{label}.lat must be in [-90, 90]")
    if not -180.0 <= longitude <= 180.0:
        raise ValueError(f"{label}.lng must be in [-180, 180]")
    return latitude, longitude


def _normalise_longitude(longitude: float) -> float:
    """Wrap a longitude without ever returning a value outside [-180, 180]."""

    wrapped = (longitude + 180.0) % 360.0 - 180.0
    # Avoid a negative zero in generated JSON and stable hashes.
    return 0.0 if wrapped == 0.0 else wrapped


def _coordinate_key(lat: float, lng: float) -> tuple[float, float]:
    # Seven decimal places are comfortably below a metre at ordinary
    # latitudes, while also making +/-180 the same date-line coordinate.
    return round(lat, 7), round(_normalise_longitude(lng), 7)


def _distance_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Return a bounded geodesic distance for seed de-duplication."""

    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lng = math.radians(lng2 - lng1)
    if delta_lng > math.pi:
        delta_lng -= 2 * math.pi
    elif delta_lng < -math.pi:
        delta_lng += 2 * math.pi
    haversine = (math.sin(delta_phi / 2) ** 2
                 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lng / 2) ** 2)
    return 2 * EARTH_RADIUS_METERS * math.atan2(
        math.sqrt(haversine), math.sqrt(max(0.0, 1 - haversine))
    )


def _generated_city_id(name: str, lat: float, lng: float) -> str:
    payload = f"{name.casefold()}|{lat:.7f}|{_normalise_longitude(lng):.7f}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"city-{digest}"


def _validate_text(value: Any, label: str, *, max_length: int = MAX_ID_LENGTH) -> str:
    if type(value) is not str:
        raise ValueError(f"{label} must be a string")
    result = value.strip()
    if not result:
        raise ValueError(f"{label} must not be empty")
    if len(result) > max_length:
        raise ValueError(f"{label} is too long")
    return result


def _validate_options(options: dict | None) -> dict[str, int | float]:
    if options is None:
        raw: dict[str, Any] = {}
    elif type(options) is dict:
        raw = options
    else:
        raise ValueError("options must be a dict or None")

    unknown = set(raw) - OPTION_KEYS
    if unknown:
        raise ValueError(f"unknown options: {sorted(map(str, unknown))}")

    max_cities = _integer(
        raw.get("max_cities", DEFAULT_OPTIONS["max_cities"]),
        "options.max_cities",
        1,
        MAX_CITY_INPUT,
    )
    max_points = _integer(
        raw.get("max_points", DEFAULT_OPTIONS["max_points"]),
        "options.max_points",
        1,
        100,
    )
    points_per_city = _integer(
        raw.get("points_per_city", DEFAULT_OPTIONS["points_per_city"]),
        "options.points_per_city",
        1,
        5,
    )
    offset_meters = _number(
        raw.get("offset_meters", DEFAULT_OPTIONS["offset_meters"]),
        "options.offset_meters",
    )
    if not 0.0 <= offset_meters <= 1_000.0:
        raise ValueError("options.offset_meters must be in [0, 1000]")
    offset_north_meters = offset_meters
    if raw.get("offset_north_meters") is not None:
        offset_north_meters = _number(raw["offset_north_meters"], "options.offset_north_meters")
        if not 0.0 <= offset_north_meters <= 1_500.0:
            raise ValueError("options.offset_north_meters must be in [0, 1500]")
    max_duration_seconds = _number(
        raw.get("max_duration_seconds", DEFAULT_OPTIONS["max_duration_seconds"]),
        "options.max_duration_seconds",
    )
    if not 30.0 <= max_duration_seconds <= 3_600.0:
        raise ValueError("options.max_duration_seconds must be in [30, 3600]")

    return {
        "max_cities": max_cities,
        "max_points": max_points,
        "points_per_city": points_per_city,
        "offset_meters": offset_meters,
        "offset_north_meters": offset_north_meters,
        "max_duration_seconds": max_duration_seconds,
    }


def _validate_now(now: float | None) -> float:
    if now is None:
        return float(time.time())
    return _number(now, "now")


def _parse_cities(cities: list[dict]) -> tuple[list[dict[str, Any]], int]:
    if type(cities) is not list:
        raise ValueError("cities must be a list")
    if len(cities) > MAX_CITY_INPUT:
        raise ValueError(f"cities accepts at most {MAX_CITY_INPUT} entries")

    records: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    by_coordinate: dict[tuple[float, float], dict[str, Any]] = {}
    duplicates = 0

    for index, raw in enumerate(cities):
        if type(raw) is not dict:
            raise ValueError(f"cities[{index}] must be a dict")
        for key in ("name", "lat", "lng"):
            if key not in raw:
                raise ValueError(f"cities[{index}] missing {key}")

        name = _validate_text(raw["name"], f"cities[{index}].name", max_length=MAX_NAME_LENGTH)
        lat, lng = _bounded_coordinate(raw["lat"], raw["lng"], f"cities[{index}]")
        if "id" in raw:
            city_id = _validate_text(raw["id"], f"cities[{index}].id")
        else:
            city_id = _generated_city_id(name, lat, lng)

        id_key = city_id.casefold()
        coordinate_key = _coordinate_key(lat, lng)
        record = {
            "id": city_id,
            "name": name,
            "lat": lat,
            "lng": lng,
            "index": index,
            "aliases": {id_key},
        }

        existing_id = by_id.get(id_key)
        if existing_id is not None:
            if (
                existing_id["name"] != name
                or _coordinate_key(existing_id["lat"], existing_id["lng"]) != coordinate_key
            ):
                raise ValueError(f"conflicting duplicate city id: {city_id}")
            duplicates += 1
            continue

        existing_coordinate = by_coordinate.get(coordinate_key)
        if existing_coordinate is not None:
            # Coordinates are the stronger identity for planning.  Preserve
            # an alternate ID so its valid history can still inform the one
            # canonical city record.
            existing_coordinate["aliases"].add(id_key)
            duplicates += 1
            continue

        # OSM often contains a settlement node and a second node for the
        # same built-up area only a few metres away.  Treat those as one seed
        # even when their coordinates are not textually equal; otherwise the
        # first pass would send the phone to overlapping locations.
        existing_spatial = next(
            (
                candidate
                for candidate in records
                if _distance_meters(lat, lng, candidate["lat"], candidate["lng"])
                < MIN_CITY_SEED_SPACING_METERS
            ),
            None,
        )
        if existing_spatial is not None:
            existing_spatial["aliases"].add(id_key)
            duplicates += 1
            continue

        by_id[id_key] = record
        by_coordinate[coordinate_key] = record
        records.append(record)

    return records, duplicates


def _optional_coordinate(raw: dict, label: str) -> tuple[float, float] | None:
    """Validate the optional session-entry coordinate payload."""

    if "coordinate" not in raw:
        return None
    coordinate = raw["coordinate"]
    if type(coordinate) is not dict:
        raise ValueError(f"{label}.coordinate must be a dict")
    if "lat" not in coordinate or "lng" not in coordinate:
        raise ValueError(f"{label}.coordinate requires lat and lng")
    return _bounded_coordinate(coordinate["lat"], coordinate["lng"], f"{label}.coordinate")


def _history_scores(
    history: list[dict] | None,
    aliases: dict[str, str],
    now: float,
) -> tuple[dict[str, int], int]:
    if history is None:
        return {}, 0
    if type(history) is not list:
        raise ValueError("history must be a list or None")
    if len(history) > MAX_HISTORY_INPUT:
        raise ValueError(f"history accepts at most {MAX_HISTORY_INPUT} entries")

    values: dict[str, list[int]] = {}
    ignored = 0
    for index, raw in enumerate(history):
        if type(raw) is not dict:
            raise ValueError(f"history[{index}] must be a dict")
        if "city_id" not in raw:
            raise ValueError(f"history[{index}] missing city_id")
        city_id = _validate_text(raw["city_id"], f"history[{index}].city_id")
        if "observed_at" not in raw:
            raise ValueError(f"history[{index}] missing observed_at")
        observed_at = _number(raw["observed_at"], f"history[{index}].observed_at")

        density_count = raw.get("density_count")
        if density_count is not None and (
            type(density_count) is not int or density_count < 0
        ):
            raise ValueError(
                f"history[{index}].density_count must be a non-negative integer or None"
            )
        outcome = raw.get("outcome")
        if outcome is not None:
            outcome = _validate_text(outcome, f"history[{index}].outcome").casefold()
        _optional_coordinate(raw, f"history[{index}]")
        simulated = raw.get("simulated", False)
        if type(simulated) is not bool:
            raise ValueError(f"history[{index}].simulated must be a bool")
        evidence_source = raw.get("evidence_source")
        if evidence_source is not None:
            evidence_source = _validate_text(
                evidence_source, f"history[{index}].evidence_source"
            ).casefold()
        source = raw.get("density_source", raw.get("source"))
        if source is not None:
            source = _validate_text(source, f"history[{index}].source").casefold()
        density_verified = raw.get("density_verified")
        if density_verified is not None and type(density_verified) is not bool:
            raise ValueError(f"history[{index}].density_verified must be a bool")
        game_location_verified = raw.get("game_location_verified", False)
        if type(game_location_verified) is not bool:
            raise ValueError(
                f"history[{index}].game_location_verified must be a bool"
            )

        if density_count is None:
            ignored += 1
            continue
        # Synthetic dry-run frames are useful for exercising the state
        # machine, but must never seed a fresh real-world plan.  A real
        # session entry may explicitly identify its phone screenshot source;
        # other providers are not game density evidence.
        if simulated or evidence_source != "phone_screenshot":
            ignored += 1
            continue
        # A screenshot is not enough to teach the planner where a game
        # hotspot is.  The map/detail binding must be explicitly verified;
        # missing, stale, or false verification stays out of history.
        if game_location_verified is not True or density_verified is False:
            ignored += 1
            continue
        if source in NON_GAME_DENSITY_SOURCES:
            # OSM/population can be a useful exploration prior outside this
            # module, but it is never an observed in-game mushroom count.
            ignored += 1
            continue
        age = now - observed_at
        if age < 0 or age > DAY_SECONDS:
            ignored += 1
            continue
        if outcome in INVALID_OUTCOMES:
            ignored += 1
            continue
        # Unknown/ambiguous states never become trustworthy density, whether
        # their attached count is zero or positive.  This also prevents a
        # producer from smuggling a stale count through an unknown frame.
        if outcome in UNKNOWN_OUTCOMES or outcome in INVALID_OUTCOMES:
            ignored += 1
            continue

        canonical_id = aliases.get(city_id.casefold())
        if canonical_id is None:
            ignored += 1
            continue
        values.setdefault(canonical_id, []).append(density_count)

    return {city_id: max(counts) for city_id, counts in values.items()}, ignored


def _destination(lat: float, lng: float, distance_meters: float, bearing_degrees: float) -> tuple[float, float]:
    """Return a geodesic destination, safe near poles and the date line."""

    if distance_meters == 0.0:
        return lat, lng
    phi1 = math.radians(lat)
    lambda1 = math.radians(lng)
    theta = math.radians(bearing_degrees)
    angular_distance = distance_meters / EARTH_RADIUS_METERS

    sin_phi2 = (
        math.sin(phi1) * math.cos(angular_distance)
        + math.cos(phi1) * math.sin(angular_distance) * math.cos(theta)
    )
    phi2 = math.asin(max(-1.0, min(1.0, sin_phi2)))
    y = math.sin(theta) * math.sin(angular_distance) * math.cos(phi1)
    x = math.cos(angular_distance) - math.sin(phi1) * math.sin(phi2)
    lambda2 = lambda1 + math.atan2(y, x)

    latitude = max(-90.0, min(90.0, math.degrees(phi2)))
    longitude = _normalise_longitude(math.degrees(lambda2))
    if not math.isfinite(latitude) or not math.isfinite(longitude):
        raise ValueError("offset calculation produced a non-finite coordinate")
    return latitude, longitude


def _point(point_id: str, city: dict[str, Any], lat: float, lng: float, kind: str) -> dict[str, Any]:
    return {
        "id": point_id,
        "city_id": city["id"],
        "city_name": city["name"],
        "lat": lat,
        "lng": lng,
        "kind": kind,
        "score": city["score"],
    }


def _plan_id(created_at: float, cities: list[dict], points: list[dict], limits: dict) -> str:
    payload = {
        "created_at": created_at,
        "cities": cities,
        "points": points,
        "limits": limits,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "mushroom-plan-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20]


def preview_plan(
    cities: list[dict],
    options: dict | None = None,
    history: list[dict] | None = None,
    *,
    now: float | None = None,
) -> dict:
    """Build a bounded city-seed/refinement plan without performing I/O.

    ``points_per_city`` includes the seed itself.  Refinements are emitted in
    round-robin city order so a bounded plan gives each city surrounding
    coverage before adding a second direction to earlier cities.
    """

    created_at = _validate_now(now)
    limits = _validate_options(options)
    records, duplicate_count = _parse_cities(cities)

    aliases: dict[str, str] = {}
    for record in records:
        for alias in record["aliases"]:
            aliases[alias] = record["id"]

    scores, ignored_history = _history_scores(history, aliases, created_at)
    for record in records:
        record["score"] = scores.get(record["id"], 0)
        record["density_source"] = "history" if record["id"] in scores else "unknown"

    records.sort(key=lambda item: (-item["score"], item["index"]))
    city_limit = min(limits["max_cities"], limits["max_points"])
    selected = records[:city_limit]

    warnings: list[str] = []
    if duplicate_count:
        warnings.append("duplicate_cities_removed")
    if len(records) > len(selected):
        warnings.append("city_limit_applied")
    if ignored_history:
        warnings.append("stale_or_unreliable_history_ignored")
    if records and not scores:
        warnings.append("no_recent_density_history")

    city_output = [
        {
            "id": city["id"],
            "name": city["name"],
            "lat": city["lat"],
            "lng": city["lng"],
            "score": city["score"],
            "density_source": city["density_source"],
        }
        for city in selected
    ]

    seed_points = [
        _point(f"{city['id']}:seed", city, city["lat"], city["lng"], "seed")
        for city in selected
    ]
    refinement_candidates: list[dict] = []
    occupied = {_coordinate_key(point["lat"], point["lng"]) for point in seed_points}
    occupied_coordinates = [(point["lat"], point["lng"]) for point in seed_points]
    overlapping_refinements_removed = 0
    offset = limits["offset_meters"]
    requested_refinements = len(selected) * (limits["points_per_city"] - 1)
    polar_offset = False

    if offset > 0.0:
        for ordinal, bearing in enumerate(BEARINGS_DEGREES[: limits["points_per_city"] - 1], 1):
            for city in selected:
                if abs(city["lat"]) >= 89.0:
                    polar_offset = True
                step = limits["offset_north_meters"] if bearing in (0.0, 180.0) else offset
                lat, lng = _destination(city["lat"], city["lng"], step, bearing)
                coordinate_key = _coordinate_key(lat, lng)
                if (coordinate_key in occupied
                        or any(_distance_meters(lat, lng, other_lat, other_lng)
                               < MIN_PLAN_POINT_SPACING_METERS
                               for other_lat, other_lng in occupied_coordinates)):
                    overlapping_refinements_removed += 1
                    continue
                occupied.add(coordinate_key)
                occupied_coordinates.append((lat, lng))
                refinement_candidates.append(
                    _point(
                        f"{city['id']}:refinement-{ordinal}",
                        city,
                        lat,
                        lng,
                        "refinement",
                    )
                )
    elif requested_refinements:
        warnings.append("zero_offset_removed_refinements")

    if polar_offset:
        warnings.append("polar_offsets_wrapped_safely")
    if refinement_candidates:
        warnings.append("refinement_candidate_priority_with_city_fallback")
    if overlapping_refinements_removed:
        warnings.append("overlapping_refinements_removed")

    points = seed_points + refinement_candidates
    if len(points) > limits["max_points"]:
        warnings.append("point_limit_applied")
        points = points[: limits["max_points"]]

    if not selected:
        warnings.append("no_city_seeds")

    # Keep warning order deterministic even when several guards fired.
    warnings = list(dict.fromkeys(warnings))
    plan = {
        "plan_id": "",
        "created_at": created_at,
        "source": "user_seeds",
        "cities": city_output,
        "points": points,
        "limits": limits,
        "warnings": warnings,
    }
    plan["plan_id"] = _plan_id(created_at, city_output, points, limits)
    return plan


def _validate_plan(plan: dict) -> tuple[list[dict], int, bool]:
    if type(plan) is not dict:
        raise ValueError("plan must be a dict")
    limits = plan.get("limits")
    if type(limits) is not dict:
        raise ValueError("plan.limits must be a dict")
    max_points = _integer(limits.get("max_points"), "plan.limits.max_points", 1, 100)
    dry_run = plan.get("dry_run", False)
    if type(dry_run) is not bool:
        raise ValueError("plan.dry_run must be a bool")
    if limits.get("dry_run") is not None and type(limits["dry_run"]) is not bool:
        raise ValueError("plan.limits.dry_run must be a bool")
    dry_run = dry_run or plan.get("source") == "dry_run" or limits.get("dry_run") is True
    points = plan.get("points")
    if type(points) is not list:
        raise ValueError("plan.points must be a list")

    seen: set[str] = set()
    validated: list[dict] = []
    for index, raw in enumerate(points):
        if type(raw) is not dict:
            raise ValueError(f"plan.points[{index}] must be a dict")
        for key in ("id", "city_id", "city_name", "lat", "lng", "kind"):
            if key not in raw:
                raise ValueError(f"plan.points[{index}] missing {key}")
        point_id = _validate_text(raw["id"], f"plan.points[{index}].id")
        if point_id in seen:
            raise ValueError(f"duplicate plan point id: {point_id}")
        seen.add(point_id)
        city_id = _validate_text(raw["city_id"], f"plan.points[{index}].city_id")
        city_name = _validate_text(raw["city_name"], f"plan.points[{index}].city_name", max_length=MAX_NAME_LENGTH)
        lat, lng = _bounded_coordinate(raw["lat"], raw["lng"], f"plan.points[{index}]")
        kind = raw["kind"]
        if kind not in ("seed", "refinement"):
            raise ValueError(f"plan.points[{index}].kind must be seed or refinement")
        score = raw.get("score", 0)
        if not _is_number(score) or float(score) < 0:
            raise ValueError(f"plan.points[{index}].score must be finite and non-negative")
        validated.append(
            {
                "id": point_id,
                "city_id": city_id,
                "city_name": city_name,
                "lat": lat,
                "lng": lng,
                "kind": kind,
                "score": score,
            }
        )
    return validated, max_points, dry_run


def _validate_observations(observations: list[dict]) -> list[dict]:
    if type(observations) is not list:
        raise ValueError("observations must be a list")
    if len(observations) > MAX_OBSERVATION_INPUT:
        raise ValueError(f"observations accepts at most {MAX_OBSERVATION_INPUT} entries")

    result: list[dict] = []
    for index, raw in enumerate(observations):
        if type(raw) is not dict:
            raise ValueError(f"observations[{index}] must be a dict")
        for key in ("point_id", "city_id", "outcome", "density_count", "observed_at"):
            if key not in raw:
                raise ValueError(f"observations[{index}] missing {key}")
        point_id = _validate_text(raw["point_id"], f"observations[{index}].point_id")
        city_id = _validate_text(raw["city_id"], f"observations[{index}].city_id")
        outcome = _validate_text(raw["outcome"], f"observations[{index}].outcome").casefold()
        coordinate = _optional_coordinate(raw, f"observations[{index}]")
        evidence_source = raw.get("evidence_source", "phone_screenshot")
        evidence_source = _validate_text(
            evidence_source, f"observations[{index}].evidence_source"
        ).casefold()
        simulated = raw.get("simulated", False)
        if type(simulated) is not bool:
            raise ValueError(f"observations[{index}].simulated must be a bool")
        density_verified = raw.get("density_verified")
        if density_verified is not None and type(density_verified) is not bool:
            raise ValueError(f"observations[{index}].density_verified must be a bool")
        game_location_verified = raw.get("game_location_verified", False)
        if type(game_location_verified) is not bool:
            raise ValueError(
                f"observations[{index}].game_location_verified must be a bool"
            )
        navigation_roundtrip_verified = raw.get("navigation_roundtrip_verified", False)
        if type(navigation_roundtrip_verified) is not bool:
            raise ValueError(
                f"observations[{index}].navigation_roundtrip_verified must be a bool"
            )
        observed_icon_candidates = raw.get("observed_icon_candidates", [])
        if type(observed_icon_candidates) is not list or len(observed_icon_candidates) > 20:
            raise ValueError(
                f"observations[{index}].observed_icon_candidates must be a list of at most 20 entries"
            )
        density_count = raw["density_count"]
        if density_count is not None and (
            type(density_count) is not int or density_count < 0
        ):
            raise ValueError(
                f"observations[{index}].density_count must be a non-negative integer or None"
            )
        observed_at = _number(raw["observed_at"], f"observations[{index}].observed_at")
        result.append(
            {
                "point_id": point_id,
                "city_id": city_id,
                "outcome": outcome,
                "density_count": density_count,
                "observed_at": observed_at,
                "coordinate": coordinate,
                "evidence_source": evidence_source,
                "simulated": simulated,
                "density_verified": density_verified,
                "game_location_verified": game_location_verified,
                "navigation_roundtrip_verified": navigation_roundtrip_verified,
                "candidate_observed": bool(observed_icon_candidates),
            }
        )
    return result


def next_point(
    plan: dict,
    observations: list[dict],
    visited_ids: set[str],
) -> dict | None:
    """Return the next bounded city observation point.

    The function is stateless: callers mark the returned point in
    ``visited_ids`` (or provide an observation for it) before calling again.
    Observations for unknown point IDs are ignored, which lets a persisted log
    safely be replayed against a newer plan.  Malformed entries still fail
    closed with ``ValueError``.
    """

    points, max_points, dry_run = _validate_plan(plan)
    observations = _validate_observations(observations)
    if type(visited_ids) is not set:
        raise ValueError("visited_ids must be a set[str]")
    for value in visited_ids:
        if type(value) is not str or not value:
            raise ValueError("visited_ids must contain non-empty strings")

    # A malformed or oversized hand-built plan cannot cause more than the
    # configured number of points to be returned.
    allowed_points = points[:max_points]
    by_id = {point["id"]: point for point in allowed_points}
    consumed = {value for value in visited_ids if value in by_id}
    positive_cities: set[str] = set()
    candidate_cities: set[str] = set()
    # The phone's latest plan position.  Every choice below goes to the
    # nearest eligible point from here, so a few cities are not visited in
    # an alternating long-jump pattern.
    current: dict | None = None

    for observation in observations:
        point = by_id.get(observation["point_id"])
        if point is None:
            continue
        if observation["city_id"].casefold() != point["city_id"].casefold():
            continue
        consumed.add(point["id"])
        current = point
        count = observation["density_count"]
        evidence_allowed = (
            observation["evidence_source"] == "phone_screenshot"
            and observation["game_location_verified"] is True
            and observation["density_verified"] is not False
        )
        if observation["simulated"]:
            evidence_allowed = dry_run and observation["evidence_source"] in {
                "dry_run", "synthetic"
            }
        if observation["outcome"] in UNKNOWN_OUTCOMES or observation["outcome"] in INVALID_OUTCOMES:
            evidence_allowed = False
        if evidence_allowed and (
            (count is not None and count > 0) or observation["outcome"] == "found"
        ):
            positive_cities.add(point["city_id"].casefold())
        # A safely completed candidate inspection may prioritise nearby city
        # points without claiming a target match or geographic proof.  This is
        # deliberately separate from the stricter density/history evidence.
        if (
            not observation["simulated"]
            and observation["evidence_source"] == "phone_screenshot"
            and observation["navigation_roundtrip_verified"] is True
            and observation["candidate_observed"]
            and (observation["outcome"] == "found"
                 or observation["outcome"] in UNKNOWN_OUTCOMES)
        ):
            candidate_cities.add(point["city_id"].casefold())

    if len(consumed) >= max_points:
        return None

    def nearest(points: list[dict]) -> dict | None:
        if not points:
            return None
        if current is None:
            return dict(points[0])
        # 10 m buckets: a ring of offsets around one seed is equally near and
        # keeps its planned order instead of floating-point noise.
        return dict(min(points, key=lambda point: (
            round(_distance_meters(current["lat"], current["lng"], point["lat"], point["lng"]) / 10),
            allowed_points.index(point))))

    # Seed-first is a hard ordering rule, independent of whether some seed
    # was visited through an unknown or explicitly empty observation.  Among
    # the remaining seeds the nearest one comes next.
    seed = nearest([point for point in allowed_points
                    if point["kind"] == "seed" and point["id"] not in consumed])
    if seed is not None:
        return seed

    priority_cities = positive_cities | candidate_cities
    refinements = [point for point in allowed_points
                   if point["kind"] == "refinement" and point["id"] not in consumed]
    preferred = nearest([point for point in refinements
                         if point["city_id"].casefold() in priority_cities])
    if preferred is not None:
        return preferred
    # Candidate evidence affects ordering only.  A city seed with no target is
    # not proof that its surrounding map views are empty, so keep searching
    # all planned refinements instead of ending the selected run early.
    return nearest(refinements)


__all__ = ["next_point", "preview_plan"]
