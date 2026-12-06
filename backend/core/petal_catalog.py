"""Bounded catalog and revisioned opt-in queue.

The catalog is deliberately a *logical* index.  A worker may observe tap and
bounding-box geometry while it is on a page, but those values are ephemeral
action evidence and must never become durable inventory state.  Durable
entries therefore contain only bounded identity/count evidence and a logical
location (page/rank/y/neighbor anchors) that can be used to explain a scan or
resume a read-only traversal.

No function in this module talks to a device or to GPS.
"""
from copy import deepcopy
import math
import re
import time
from collections.abc import Mapping

ORDINARY = ("白色花瓣", "黃色花瓣", "紅色花瓣", "藍色花瓣")
MAX_FLOWERS = 240
MAX_PAGES = 160
MAX_SCAN_SECONDS = 600
MAX_NEIGHBORS = 4
MAX_UNRESOLVED_SLOTS = MAX_FLOWERS
MAX_PAGE_INDEX = MAX_PAGES - 1
MAX_VIEW_RANK = MAX_FLOWERS - 1
MAX_TIMESTAMP = 1_000_000_000_000.0
COUNT_TTL_SECONDS = 12 * 60 * 60
CATALOG_SAVE_SECONDS = 60
# Live evidence must not claim a future observation.  The value is named so a
# platform adapter can make any clock policy explicit without changing the
# merge rules.
MAX_FUTURE_SECONDS = 0.0
_NAME = re.compile(r"^[白黃紅藍紫粉橘]色[\u3400-\u9fff]{1,22}$")
# Literal labels observed on the calibrated catalog, without a color prefix.
# Do not accept arbitrary Chinese UI prose as a flower identity.
_UNCOLORED_NAMES = frozenset({'粉蝶花', '向日葵'})
_SCAN_ID = re.compile(r"^[a-f0-9]{1,32}$")
_REASON = re.compile(r"[a-z_]{1,80}")


def flower_name(value):
    return value if isinstance(value, str) and (value in _UNCOLORED_NAMES or _NAME.fullmatch(value)) else None


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _bounded_number(value):
    return number(value) and abs(float(value)) <= MAX_TIMESTAMP


def _observation_is_stale(observed_at, now=None):
    """Return whether a count is reference-only at ``now``.

    ``now`` is intentionally optional.  The accumulator and older callers use
    ``sanitize_catalog`` as a bounded serializer, often with a fake clock; the
    service supplies its injected clock when loading and exposing a catalog so
    the public API always applies the TTL.
    """

    if not _bounded_number(observed_at):
        return True
    if now is None:
        return False
    if not _bounded_number(now):
        return False
    return float(now) - float(observed_at) > COUNT_TTL_SECONDS


def _safe_observation_time(value, now=None):
    """Validate an inventory timestamp without accepting unbounded/future data."""

    if not _bounded_number(value):
        return None
    value = float(value)
    if value < 0:
        return None
    if now is not None and _bounded_number(now) and value > float(now) + MAX_FUTURE_SECONDS:
        return None
    return value


def catalog_age_seconds(value, now=None):
    """Return the non-negative age of a catalog scan, or ``None``."""

    if now is None:
        now = time.time()
    current = now if _bounded_number(now) else None
    updated = value.get("updated_at") if isinstance(value, Mapping) else None
    if current is None or not _bounded_number(updated):
        return None
    return max(0.0, float(current) - float(updated))


def _scan_id(value):
    return value if isinstance(value, str) and _SCAN_ID.fullmatch(value) else None


def _bounded_int(value, maximum):
    return value if type(value) is int and 0 <= value <= maximum else None


def _bounded_y(value):
    return value if number(value) and 0 <= float(value) <= 1 else None


def empty_coverage(scan_id=None, evidence_at=None):
    """Return the conservative coverage contract for a catalog.

    ``complete`` is derived, never trusted from worker input.  In particular,
    reaching the bottom alone is not enough to make a scan complete.
    """

    return dict(
        scan_id=_scan_id(scan_id),
        top_confirmed=False,
        bottom_confirmed=False,
        unresolved_slots=[],
        slot_evidence=False,
        seen_slots=0,
        recognized_slots=0,
        empty_slots=0,
        continuity_gaps=0,
        views=[],
        pages_seen=0,
        evidence_at=evidence_at if _bounded_number(evidence_at) else None,
        complete=False,
    )


def _neighbor_names(value, *, exclude=None):
    """Sanitize a small list of identity anchors, never arbitrary OCR text."""

    if not isinstance(value, (list, tuple)):
        return []
    result, seen = [], set()
    for item in value[:MAX_NEIGHBORS]:
        name = flower_name(item)
        if name is None or name == exclude or name in seen:
            continue
        seen.add(name)
        result.append(name)
    return result


def _location_value(value, *, default_scan_id=None, default_evidence_at=None):
    """Sanitize one logical location; tap/bbox/x values are ignored."""

    if not isinstance(value, Mapping):
        return None
    page = value.get("page_index", value.get("page"))
    rank = value.get("view_rank", value.get("rank", value.get("view")))
    row = value.get("row")
    if rank is None:
        rank = row
    label_y = value.get("label_y", value.get("row_y"))
    if label_y is None:
        # A worker may provide a normalized label center directly.  A tap is
        # accepted only as an input hint and only its y is copied to the
        # logical schema; x and the original tap object are never retained.
        tap = value.get("tap")
        if isinstance(tap, (list, tuple)) and len(tap) == 2:
            label_y = tap[1]
    neighbors = value.get("neighbor_names", value.get("neighbors", value.get("anchors")))
    column = value.get("column")
    result = {}
    if _bounded_int(page, MAX_PAGE_INDEX) is not None:
        result["page_index"] = page
        # ``page`` is the compact row-ledger spelling used by the topology
        # helper.  Retain both bounded aliases for additive compatibility.
        result["page"] = page
    if _bounded_int(rank, MAX_VIEW_RANK) is not None:
        result["view_rank"] = rank
        result["row"] = row if _bounded_int(row, MAX_VIEW_RANK) is not None else rank
    if _bounded_int(column, 2) is not None:
        result["column"] = column
    if _bounded_y(label_y) is not None:
        result["label_y"] = float(label_y)
    cleaned_neighbors = _neighbor_names(neighbors)
    if cleaned_neighbors:
        result["neighbor_names"] = cleaned_neighbors
        result["anchors"] = list(cleaned_neighbors)
    scan_id = _scan_id(value.get("scan_id", default_scan_id))
    if scan_id is not None:
        result["scan_id"] = scan_id
    evidence_at = value.get("evidence_at", value.get("observed_at", default_evidence_at))
    if _bounded_number(evidence_at):
        result["evidence_at"] = evidence_at
    return result or None


def _location_from_card(frame, name, card, *, page_index=None, view_rank=None,
                        scan_id=None, evidence_at=None, names_by_y=None):
    """Build a location from explicit logical fields and safe page geometry."""

    catalog = frame.get("catalog") if isinstance(frame, Mapping) else None
    if not isinstance(catalog, Mapping):
        catalog = {}
    explicit = card.get("location") if isinstance(card, Mapping) else None
    if not isinstance(explicit, Mapping):
        explicit = card if isinstance(card, Mapping) else {}
    page = explicit.get("page_index", explicit.get("page"))
    if page is None:
        page = page_index
    if page is None:
        page = catalog.get("page_index", catalog.get("page"))
    if page is None and isinstance(frame, Mapping):
        page = frame.get("page_index", frame.get("page"))
    rank = explicit.get("view_rank", explicit.get("rank", explicit.get("view")))
    if rank is None:
        rank = view_rank
    if rank is None and isinstance(names_by_y, Mapping):
        rank = names_by_y.get(name)
    label_y = explicit.get("label_y")
    if label_y is None:
        tap = explicit.get("tap")
        if isinstance(tap, (list, tuple)) and len(tap) == 2:
            label_y = tap[1]
    if label_y is None:
        bbox = explicit.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            # The y center is useful as a logical anchor; no x coordinate is
            # ever persisted.
            label_y = (bbox[1] + bbox[3]) / 2 if number(bbox[1]) and number(bbox[3]) else None
    neighbors = explicit.get("neighbor_names", explicit.get("neighbors"))
    if neighbors is None and isinstance(names_by_y, Mapping):
        ordered = list(names_by_y)
        try:
            index = ordered.index(name)
            neighbors = ordered[max(0, index - 2): index + 3]
        except ValueError:
            neighbors = []
    if isinstance(neighbors, (list, tuple)):
        neighbors = [candidate for candidate in neighbors if candidate != name]
    return _location_value(
        dict(page_index=page, view_rank=rank, label_y=label_y,
             neighbor_names=neighbors, scan_id=scan_id,
             evidence_at=evidence_at),
        default_scan_id=scan_id, default_evidence_at=evidence_at,
    )


def _slot_key(slot):
    if not isinstance(slot, Mapping):
        return None
    return tuple(slot.get(key) for key in ("page_index", "view_rank", "row", "column", "label_y", "scan_id"))


_SLOT_STATES = frozenset({"read", "unread", "empty", "obscured", "clipped"})


def _sanitize_unresolved_slot(value, *, scan_id=None, evidence_at=None):
    """Retain topology row/slot evidence without arbitrary OCR text."""

    if not isinstance(value, Mapping):
        return None
    location = _location_value(value, default_scan_id=scan_id,
                               default_evidence_at=evidence_at) or {}
    state = value.get("state")
    if not isinstance(state, str) or state not in _SLOT_STATES:
        state = "unresolved"
    result = dict(location)
    result["state"] = state
    # Topology may retain a recognized name as an anchor for a slot; unknown
    # or malformed text stays null rather than escaping the flower-name gate.
    name = flower_name(value.get("name"))
    if not any(key in location for key in ("page_index", "view_rank", "row", "column", "label_y")) and name is None:
        return None
    result["name"] = name
    return result


def sanitize_coverage(value, *, scan_id=None, evidence_at=None):
    """Sanitize bounded coverage proof without trusting ``complete`` input."""

    result = empty_coverage(scan_id=scan_id, evidence_at=evidence_at)
    if not isinstance(value, Mapping):
        return result
    candidate_scan = _scan_id(value.get("scan_id"))
    if candidate_scan is not None:
        # The catalog scan id is authoritative when the two are both present.
        result["scan_id"] = _scan_id(scan_id) or candidate_scan
    for key in ("top_confirmed", "bottom_confirmed"):
        if type(value.get(key)) is bool:
            result[key] = value[key]
    if type(value.get("slot_evidence")) is bool:
        result["slot_evidence"] = value["slot_evidence"]
    for key, maximum in (("seen_slots", MAX_FLOWERS), ("recognized_slots", MAX_FLOWERS),
                         ("empty_slots", MAX_FLOWERS), ("continuity_gaps", MAX_PAGES)):
        bounded = _bounded_int(value.get(key), maximum)
        if bounded is not None:
            result[key] = bounded
    pages_seen = _bounded_int(value.get("pages_seen", value.get("page_count")), MAX_PAGES)
    if pages_seen is not None:
        result["pages_seen"] = pages_seen
    stamp = value.get("evidence_at", value.get("updated_at", evidence_at))
    if _bounded_number(stamp):
        result["evidence_at"] = stamp
    slots = value.get("unresolved_slots")
    if isinstance(slots, (list, tuple)):
        seen = set()
        cleaned = []
        for raw in slots[:MAX_UNRESOLVED_SLOTS]:
            slot = _sanitize_unresolved_slot(raw, scan_id=result["scan_id"],
                                             evidence_at=result["evidence_at"])
            if slot is None:
                continue
            key = _slot_key(slot)
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(slot)
        result["unresolved_slots"] = cleaned
    views = value.get("views")
    if isinstance(views, (list, tuple)):
        cleaned_views = []
        for raw in views[:MAX_PAGES]:
            if not isinstance(raw, Mapping):
                continue
            page = _bounded_int(raw.get("page", raw.get("page_index")), MAX_PAGE_INDEX)
            offset = raw.get("offset")
            if (page is None or type(offset) is not int
                    or not -MAX_FLOWERS <= offset <= MAX_FLOWERS):
                continue
            anchors = _neighbor_names(raw.get("anchors", raw.get("neighbor_names")))
            cleaned_views.append(dict(page=page, offset=offset, anchors=anchors))
        result["views"] = cleaned_views
    result["complete"] = bool(
        result["top_confirmed"] and result["bottom_confirmed"]
        and result.get("slot_evidence", False)
        and not result["unresolved_slots"]
        and result.get("continuity_gaps", 0) == 0
    )
    return result


def empty_catalog():
    return dict(state="idle", reason="not_scanned", page_count=0, updated_at=None,
                live_updated_at=None, scan_id=None, entries=[], coverage=empty_coverage())


def default_queue():
    return dict(revision=0, entries=[dict(flower_id=x, reserve=0) for x in ORDINARY],
                repeat=True, applied_revision=None)


def validate_queue(value, catalog, *, expected_revision=None):
    if not isinstance(value, dict) or type(value.get("revision")) is not int or value["revision"] < 0:
        raise ValueError("invalid_queue")
    if expected_revision is not None and value["revision"] != expected_revision:
        raise ValueError("queue_revision_conflict")
    entries = value.get("entries")
    if not isinstance(entries, list) or len(entries) > MAX_FLOWERS or type(value.get("repeat")) is not bool:
        raise ValueError("invalid_queue")
    raw_entries = catalog.get("entries", []) if isinstance(catalog, Mapping) else []
    allowed = set(ORDINARY)
    for entry in raw_entries if isinstance(raw_entries, list) else []:
        if not isinstance(entry, Mapping):
            continue
        # ``identity_verified`` is durable identity evidence.  ``verified``
        # remains accepted for old preferences, but a stale/partial merge
        # explicitly sets it false and therefore cannot make old count data
        # look current or green.
        identity_verified = entry.get("identity_verified")
        if identity_verified is None:
            identity_verified = entry.get("verified") is True
        if identity_verified is True and flower_name(entry.get("id")):
            allowed.add(entry["id"])
    seen, cleaned = set(), []
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError("invalid_queue")
        name, reserve = flower_name(item.get("flower_id")), item.get("reserve")
        if (name is None or name not in allowed or name in seen or type(reserve) is not int
                or not 0 <= reserve <= 10000):
            raise ValueError("unverified_or_duplicate_flower")
        seen.add(name)
        cleaned.append(dict(flower_id=name, reserve=reserve))
    return dict(revision=value["revision"], entries=cleaned, repeat=value["repeat"], applied_revision=None)


def load_queue(value, catalog):
    """Load persisted queue preferences while retaining every valid entry.

    API updates remain strict through :func:`validate_queue`; on-disk data is
    older and may contain one malformed or now-unverified row.  Dropping only
    those rows preserves the user's usable queue and makes the recovery
    visible to the supervisor through the returned diagnostic count.
    """

    if not isinstance(value, Mapping):
        return default_queue(), 0
    revision = value.get("revision")
    repeat = value.get("repeat")
    raw_entries = value.get("entries")
    if type(revision) is not int or revision < 0 or type(repeat) is not bool:
        return default_queue(), 0
    if not isinstance(raw_entries, list):
        return default_queue(), 0

    raw_catalog_entries = catalog.get("entries", []) if isinstance(catalog, Mapping) else []
    allowed = set(ORDINARY)
    for item in raw_catalog_entries if isinstance(raw_catalog_entries, list) else []:
        if not isinstance(item, Mapping):
            continue
        identity_verified = item.get("identity_verified")
        if identity_verified is None:
            identity_verified = item.get("verified") is True
        name = flower_name(item.get("id"))
        if identity_verified is True and name is not None:
            allowed.add(name)

    cleaned, seen, dropped = [], set(), 0
    for item in raw_entries[:MAX_FLOWERS]:
        if not isinstance(item, Mapping):
            dropped += 1
            continue
        name, reserve = flower_name(item.get("flower_id")), item.get("reserve")
        if (name is None or name not in allowed or name in seen
                or type(reserve) is not int or not 0 <= reserve <= 10000):
            dropped += 1
            continue
        seen.add(name)
        cleaned.append(dict(flower_id=name, reserve=reserve))
    if len(raw_entries) > MAX_FLOWERS:
        dropped += len(raw_entries) - MAX_FLOWERS
    return (dict(revision=revision, entries=cleaned, repeat=repeat,
                 applied_revision=None), dropped)


def sanitize_catalog(value, now=None):
    if not isinstance(value, dict) or value.get("state") not in {
            "idle", "scanning", "complete", "partial", "failed"}:
        raise ValueError("invalid_catalog")
    result = empty_catalog()
    raw_page_count = value.get("page_count")
    page_count = (max(0, min(MAX_PAGES, raw_page_count))
                  if type(raw_page_count) is int else 0)
    result.update(state=value["state"], page_count=page_count)
    reason = value.get("reason")
    result["reason"] = reason if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,80}", reason) else "catalog_unverified"
    scan_id = value.get("scan_id")
    result["scan_id"] = _scan_id(scan_id)
    result["updated_at"] = _safe_observation_time(value.get("updated_at"), now=now)
    live_updated_at = value.get("live_updated_at")
    result["live_updated_at"] = _safe_observation_time(live_updated_at, now=now)
    result["coverage"] = sanitize_coverage(value.get("coverage"), scan_id=result["scan_id"],
                                            evidence_at=result["updated_at"])
    seen = set()
    raw_entries = value.get("entries", [])
    if not isinstance(raw_entries, (list, tuple)):
        raw_entries = []
    for item in raw_entries[:MAX_FLOWERS]:
        if not isinstance(item, Mapping):
            continue
        name = flower_name(item.get("id"))
        if name is None or name in seen or item.get("name") != name:
            continue
        seen.add(name)
        count, confidence = item.get("count"), item.get("confidence")
        count = count if type(count) is int and 0 <= count <= 1000000 else None
        confidence = confidence if number(confidence) and 0 <= confidence <= 1 else 0
        identity_confidence = item.get("identity_confidence", confidence)
        identity_confidence = (identity_confidence if number(identity_confidence)
                               and 0 <= identity_confidence <= 1 else 0)
        identity_verified = item.get("identity_verified")
        if type(identity_verified) is not bool:
            # Legacy entries used the two-frame ``verified`` bit.  Keep their
            # durable identity usable, but do not infer current coverage.
            identity_verified = item.get("verified") is True
        count_verified = item.get("count_verified")
        if type(count_verified) is not bool:
            count_verified = item.get("verified") is True and count is not None
        current = item.get("current")
        if type(current) is not bool:
            # An entry in a worker snapshot is current evidence for that scan;
            # service-side partial merges explicitly rewrite old entries false.
            current = True
        observed_at = _safe_observation_time(item.get("observed_at"), now=now)
        count_stale = _observation_is_stale(observed_at, now)
        # ``count_stale`` is derived when a clock is supplied.  Retaining a
        # previously-derived true value is safe for serializers that do not
        # have a clock, while identity evidence is deliberately untouched.
        if now is None and item.get("count_stale") is True:
            count_stale = True
        if count_stale:
            current = False
            count_verified = False
        location = _location_value(item.get("location"), default_scan_id=result["scan_id"],
                                   default_evidence_at=observed_at)
        if location is None:
            entry_scan_id = _scan_id(item.get("scan_id"))
            if entry_scan_id is not None:
                location = {"scan_id": entry_scan_id}
        if location is not None and "neighbor_names" in location:
            location["neighbor_names"] = [neighbor for neighbor in location["neighbor_names"]
                                           if neighbor != name]
            location["anchors"] = list(location["neighbor_names"])
            if not location["neighbor_names"]:
                location.pop("neighbor_names", None)
                location.pop("anchors", None)
        verified = bool(identity_verified and count_verified and current
                        and confidence >= .9 and count is not None)
        entry = dict(id=name, name=name, ordinary=name in ORDINARY,
            count=count, confidence=confidence, identity_confidence=identity_confidence,
            identity_verified=bool(identity_verified), count_verified=bool(count_verified),
            current=bool(current), verified=verified, observed_at=observed_at,
            count_stale=bool(count_stale))
        if location is not None:
            entry["location"] = location
        result["entries"].append(entry)
    if result["state"] == "complete" and not result["coverage"]["complete"]:
        # Never allow a legacy/forged complete bit to override missing top,
        # bottom, or unresolved-slot proof.
        result["state"] = "partial"
        result["reason"] = "coverage_incomplete"
    return result


def _stale_entry(entry):
    """Keep durable identity/evidence while removing current-count proof."""

    result = deepcopy(entry)
    result["current"] = False
    result["count_verified"] = False
    result["verified"] = False
    return result


def merge_catalog(previous, incoming, now=None):
    """Merge a scan result without deleting a previously known inventory.

    A partial/failed/empty scan is not evidence that old flowers disappeared.
    Entries not observed by the incoming scan are retained as stale logical
    records, while their current-count proof is revoked.  Identity evidence
    remains durable so a queue configured for a previously recognized rare
    flower is not silently reset.
    """

    try:
        old = sanitize_catalog(previous, now=now)
    except (TypeError, ValueError):
        old = empty_catalog()
    try:
        fresh = sanitize_catalog(incoming, now=now)
    except (TypeError, ValueError):
        return old
    old_by_name = {
        item["id"]: item for item in old.get("entries", [])
        if isinstance(item, Mapping) and flower_name(item.get("id"))
    }
    fresh_names = set()
    merged = []
    for item in fresh.get("entries", []):
        if not isinstance(item, Mapping):
            continue
        name = item.get("id")
        if not flower_name(name) or name in fresh_names:
            continue
        fresh_names.add(name)
        current = deepcopy(item)
        previous_item = old_by_name.get(name)
        # An unreadable count on a partial page must not erase the prior count
        # into a false zero, but it must also not retain current eligibility.
        if (previous_item is not None and current.get("count") is None
                and previous_item.get("count") is not None):
            current["count"] = previous_item.get("count")
            current["confidence"] = previous_item.get("confidence", 0)
            current["count_verified"] = False
            current["current"] = False
            current["verified"] = False
        if previous_item is not None and not current.get("location") and previous_item.get("location"):
            current["location"] = deepcopy(previous_item["location"])
        if previous_item is not None and previous_item.get("identity_verified") is True:
            current["identity_verified"] = True
        current["verified"] = bool(
            current.get("identity_verified") is True
            and current.get("count_verified") is True
            and current.get("current") is True
            and type(current.get("count")) is int
            and current.get("confidence", 0) >= .9
        )
        current["count_stale"] = bool(current.get("count_stale", False))
        merged.append(current)
    # Preserve old identity/index records through partial, failed, empty, and
    # interrupted scans.  An entry already observed under the same scan id is
    # still evidence from that in-progress traversal, even when a subsequent
    # progress frame is a smaller prefix.  Older-scan entries are explicitly
    # stale, never silently dropped.
    incoming_scan_id = fresh.get("scan_id")
    for name, item in old_by_name.items():
        if name not in fresh_names:
            location = item.get("location") if isinstance(item, Mapping) else None
            observed_scan_id = location.get("scan_id") if isinstance(location, Mapping) else None
            if (incoming_scan_id is not None and observed_scan_id == incoming_scan_id
                    and not item.get("count_stale")):
                merged.append(deepcopy(item))
            else:
                merged.append(_stale_entry(item))
    fresh["entries"] = merged[:MAX_FLOWERS]
    old_live = old.get("live_updated_at")
    fresh_live = fresh.get("live_updated_at")
    if _bounded_number(old_live) and (
            not _bounded_number(fresh_live) or float(old_live) > float(fresh_live)):
        fresh["live_updated_at"] = old_live
    return fresh


def merge_inventory(catalog, cards, observed_at=None, now=None):
    """Merge fresh, confirmed live counts into existing catalog entries.

    Inventory is observation evidence, not identity discovery.  Unknown cards
    are ignored, and a live update only changes count fields; scan coverage and
    logical locations remain exactly as they were.  The return value is
    ``(catalog, changed, changed_names)`` so the service can throttle durable
    writes and public telemetry without maintaining a second index.
    """

    try:
        result = sanitize_catalog(catalog, now=now)
    except (TypeError, ValueError):
        result = empty_catalog()
    if not isinstance(cards, Mapping):
        return result, False, []
    payload_stamp = _safe_observation_time(observed_at, now=now)
    by_name = {
        item.get("id"): item
        for item in result.get("entries", [])
        if isinstance(item, Mapping) and flower_name(item.get("id"))
    }
    changed_names = []
    latest_stamp = result.get("live_updated_at")
    for name, raw_card in list(cards.items())[:MAX_FLOWERS]:
        if not flower_name(name) or not isinstance(raw_card, Mapping):
            continue
        if raw_card.get("count_confirmed") is not True:
            continue
        count = raw_card.get("count")
        if type(count) is not int or not 0 <= count <= 1_000_000:
            continue
        # If a card explicitly carries an invalid stamp, do not silently
        # attribute it to the enclosing frame.  This avoids refreshing an old
        # entry with a malformed per-card observation.
        if "observed_at" in raw_card:
            stamp = _safe_observation_time(raw_card.get("observed_at"), now=now)
        else:
            stamp = payload_stamp
        if stamp is None:
            continue
        entry = by_name.get(name)
        if entry is None:
            continue
        previous_stamp = entry.get("observed_at")
        if _bounded_number(previous_stamp) and stamp <= float(previous_stamp):
            continue
        count_stale = _observation_is_stale(stamp, now)
        entry["count"] = count
        entry["observed_at"] = stamp
        entry["count_verified"] = not count_stale
        entry["count_stale"] = count_stale
        entry["current"] = not count_stale
        entry["verified"] = bool(
            entry.get("identity_verified") is True
            and entry.get("count_verified") is True
            and entry.get("confidence", 0) >= .9
        )
        changed_names.append(name)
        if latest_stamp is None or stamp > float(latest_stamp):
            latest_stamp = stamp
    if changed_names:
        result["live_updated_at"] = latest_stamp
    return result, bool(changed_names), changed_names


def begin_catalog_scan(previous, scan_id, now):
    """Start a scan while retaining prior identity/index evidence as stale."""

    result = merge_catalog(previous, empty_catalog(), now=now)
    result.update(
        state="scanning", reason="scan_requested", page_count=0,
        updated_at=now if _bounded_number(now) else None, scan_id=_scan_id(scan_id),
        coverage=empty_coverage(scan_id=scan_id, evidence_at=now),
    )
    result["entries"] = [_stale_entry(item) for item in result.get("entries", [])]
    return result


def mark_catalog_partial(value, reason="scan_interrupted", *, evidence_at=None, now=None):
    """Mark a catalog partial while retaining current-scan observations.

    Entries observed during this scan carry the scan id in their logical
    location.  They remain current after an interrupted/partial traversal;
    entries from an older scan are retained for identity but become stale
    reference values.
    """

    try:
        result = sanitize_catalog(value, now=now)
    except (TypeError, ValueError):
        result = empty_catalog()
    safe_reason = reason if isinstance(reason, str) and _REASON.fullmatch(reason) else "catalog_unverified"
    result["state"] = "partial"
    result["reason"] = safe_reason
    safe_evidence_at = _safe_observation_time(evidence_at, now=now)
    if safe_evidence_at is not None:
        result["updated_at"] = safe_evidence_at
        result["coverage"]["evidence_at"] = safe_evidence_at
    result["coverage"]["top_confirmed"] = False
    result["coverage"]["bottom_confirmed"] = False
    result["coverage"]["complete"] = False
    scan_id = result.get("scan_id")
    retained = []
    for item in result.get("entries", []):
        location = item.get("location") if isinstance(item, Mapping) else None
        observed_scan = location.get("scan_id") if isinstance(location, Mapping) else None
        if scan_id is not None and observed_scan == scan_id and not item.get("count_stale"):
            kept = deepcopy(item)
            kept["current"] = True
            kept["count_verified"] = bool(kept.get("count_verified"))
            kept["verified"] = bool(
                kept.get("identity_verified") is True
                and kept.get("count_verified") is True
                and type(kept.get("count")) is int
                and kept.get("confidence", 0) >= .9
            )
            retained.append(kept)
        else:
            retained.append(_stale_entry(item))
    result["entries"] = retained
    return result


class CatalogAccumulator:
    """Coordinates are deliberately never retained in a persisted catalog."""
    def __init__(self, scan_id, now):
        self.value = empty_catalog()
        self.value.update(state="scanning", reason="seeking_top", scan_id=_scan_id(scan_id), updated_at=now,
                          coverage=empty_coverage(scan_id=scan_id, evidence_at=now))
        self.entries = {}
        self.evidence = {}
        self.identity_evidence = {}
        self._seen_names = set()

    def observe(self, frame, *, page_index=None, view_rank=None):
        if not isinstance(frame, Mapping):
            return
        stamp = frame.get("observed_at")
        if not _bounded_number(stamp):
            return
        catalog = frame.get("catalog", {})
        cards = catalog.get("cards", {}) if isinstance(catalog, Mapping) else {}
        if not isinstance(cards, Mapping):
            return
        y_values = {}
        for candidate, candidate_card in cards.items():
            if flower_name(candidate) is None or not isinstance(candidate_card, Mapping):
                continue
            tap = candidate_card.get("tap")
            y = candidate_card.get("label_y")
            if y is None and isinstance(tap, (list, tuple)) and len(tap) == 2:
                y = tap[1]
            if _bounded_y(y) is not None:
                y_values[candidate] = float(y)
        ordered = sorted(y_values, key=lambda candidate: (y_values[candidate], candidate))
        names_by_y = {candidate: index for index, candidate in enumerate(ordered)}
        for name, card in cards.items():
            if (flower_name(name) is None or not isinstance(card, Mapping)
                    or (name not in self.entries and len(self.entries) >= MAX_FLOWERS)):
                continue
            count, conf = card.get("count"), card.get("confidence", 0)
            valid = type(count) is int and count >= 0 and number(conf) and .9 <= conf <= 1
            previous = self.evidence.get(name)
            # Two different captures must agree before rare inventory is usable.
            confirmed = bool(valid and previous and previous[0] < stamp and previous[1] == count)
            self.evidence[name] = (stamp, count)
            identity_confidence = card.get("identity_confidence", conf)
            identity_valid = (number(identity_confidence)
                              and .9 <= identity_confidence <= 1)
            prior_identity = self.identity_evidence.get(name)
            identity_confirmed = bool(
                identity_valid and prior_identity and prior_identity[0] < stamp
                and prior_identity[1] == name
            )
            self.identity_evidence[name] = (stamp, name)
            location = _location_from_card(
                frame, name, card, page_index=page_index,
                view_rank=view_rank, scan_id=self.value.get("scan_id"),
                evidence_at=stamp, names_by_y=names_by_y,
            )
            previous_entry = self.entries.get(name, {})
            identity_verified = identity_confirmed or bool(previous_entry.get("identity_verified"))
            # Existing ordinary cards often do not expose a separate identity
            # confidence.  Their strict two-frame count proof is also identity
            # proof; rare cards use the explicit identity confidence when given.
            if not identity_valid and name in ORDINARY:
                identity_verified = identity_verified or confirmed
            count_verified = confirmed
            self._seen_names.add(name)
            entry = dict(id=name, name=name, ordinary=name in ORDINARY,
                count=count if valid else None, confidence=conf if valid else 0,
                identity_confidence=identity_confidence if identity_valid else 0,
                identity_verified=identity_verified, count_verified=count_verified,
                current=True, observed_at=stamp,
                verified=bool(identity_verified and count_verified and valid))
            if location is not None:
                entry["location"] = location
            self.entries[name] = entry
        self.value["updated_at"] = stamp
        coverage = self.value.get("coverage") or empty_coverage(self.value.get("scan_id"))
        coverage["scan_id"] = self.value.get("scan_id")
        coverage["evidence_at"] = stamp
        if isinstance(page_index, int) and 0 <= page_index < MAX_PAGES:
            coverage["pages_seen"] = max(coverage.get("pages_seen", 0), page_index + 1)
        elif self.entries:
            coverage["pages_seen"] = max(coverage.get("pages_seen", 0), 1)
        self.value["coverage"] = sanitize_coverage(coverage, scan_id=self.value.get("scan_id"),
                                                     evidence_at=stamp)

    def update_coverage(self, coverage=None, **updates):
        """Update bounded traversal proof without allowing tap geometry in it."""

        current = deepcopy(self.value.get("coverage") or empty_coverage(self.value.get("scan_id")))
        if isinstance(coverage, Mapping):
            current.update(coverage)
        current.update(updates)
        current = sanitize_coverage(current, scan_id=self.value.get("scan_id"),
                                    evidence_at=self.value.get("updated_at"))
        self.value["coverage"] = current
        return deepcopy(current)

    def record_view(self, first, second=None, page_index=None, *,
                    unresolved_slots=None, top_confirmed=None,
                    bottom_confirmed=None):
        """Record one settled logical page from one or two fresh frames.

        Runtime capture normally has a first and second frame to prove that a
        page stopped moving.  Accepting the pair here keeps that proof and the
        identity index in one bounded API while remaining compatible with the
        old ``observe(frame)`` callers.  ``unresolved_slots`` is optional
        parser/topology evidence; absent means unknown, not zero unresolved.
        """

        self.observe(first, page_index=page_index)
        if second is not None:
            self.observe(second, page_index=page_index)
        updates = {}
        if unresolved_slots is not None:
            updates["unresolved_slots"] = unresolved_slots
        if top_confirmed is not None:
            updates["top_confirmed"] = top_confirmed
        if bottom_confirmed is not None:
            updates["bottom_confirmed"] = bottom_confirmed
        if page_index is not None and type(page_index) is int and 0 <= page_index < MAX_PAGES:
            updates["pages_seen"] = max(
                int(self.value.get("coverage", {}).get("pages_seen", 0)),
                page_index + 1,
            )
        if updates:
            self.update_coverage(**updates)
        return self.snapshot()

    # A descriptive alias is useful for callers that model a page as a view;
    # both names intentionally share the same strict implementation.
    record_page = record_view

    def snapshot(self):
        # Re-run the same bounded serializer used at the service boundary so a
        # worker-provided card/location can never leak tap/bbox/raw geometry in
        # an intermediate progress message either.
        payload = {
            **self.value,
            "entries": deepcopy(list(self.entries.values())),
            "coverage": deepcopy(self.value.get("coverage", empty_coverage())),
        }
        return sanitize_catalog(payload)


def page_signature(frame):
    # Counts change while planting; geometry/name, not numbers, detects movement.
    if not isinstance(frame, Mapping):
        return None
    catalog = frame.get("catalog", {})
    cards = catalog.get("cards", {}) if isinstance(catalog, Mapping) else {}
    if not isinstance(cards, Mapping):
        return None
    result = []
    for name, card in cards.items():
        if flower_name(name) is None or not isinstance(card, Mapping):
            return None
        y = card.get("label_y")
        if y is None and isinstance(card.get("location"), Mapping):
            y = card["location"].get("label_y", card["location"].get("row_y"))
        tap = card.get("tap")
        if y is None and isinstance(tap, (list, tuple)) and len(tap) == 2:
            y = tap[1]
        if not _bounded_y(y):
            return None
        result.append((name, round(float(y), 2)))
    return tuple(sorted(result)) if result else None


def header_matches(first, other):
    # Signature comes only from the fixed bottle image, not the changing badge.
    return (isinstance(first, list) and isinstance(other, list) and len(first) == len(other) == 48
            and all(number(x) for x in first + other)
            and sum(abs(a-b) for a,b in zip(first, other))/48 <= 12
            and max(abs(a-b) for a,b in zip(first, other)) <= 65)
