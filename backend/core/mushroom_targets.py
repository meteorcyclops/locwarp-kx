"""Canonical five-element target scope for the mushroom OCR probe.

The generic :func:`core.mushroom_probe.classify_ocr` remains the single
text/screen/context parser.  This module is a deliberately small policy
wrapper for the current user scope: only ``large`` fire, crystal, water, poison,
and electric mushrooms are targets.  It performs no device, GPS, tap, process,
filesystem, or network I/O.

The wrapper is conservative about negative list results.  A valid details
screen can prove that its one displayed mushroom is outside this scope.  A
list can prove that only out-of-scope entries are visible only when the generic
probe has supplied a reliable complete-list ``density_count``; an incomplete
list remains ``unknown`` because an unread target may be below the fold.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from core.mushroom_probe import classify_ocr


TARGET_SCOPE: tuple[str, ...] = ("fire", "crystal", "water", "poison", "electric")


def _is_scoped_target(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and item.get("size") == "large"
        and item.get("type") in TARGET_SCOPE
    )


def _public_result(base: dict[str, Any]) -> dict[str, Any]:
    """Copy the generic result and add the stable target-scope declaration."""

    result = deepcopy(base)
    result["target_scope"] = list(TARGET_SCOPE)
    return result


def classify_target_scope(
    ocr: dict,
    *,
    context: dict | None = None,
    now: float | None = None,
) -> dict:
    """Classify OCR under the canonical large five-element policy.

    All generic parsing and freshness gates are delegated to
    :func:`classify_ocr`.  Only the item ``target`` flags and the resulting
    positive/negative policy are narrowed here.  Out-of-scope color labels
    remain visible in ``items`` with ``target=False``.  Electric is in scope
    only when the generic parser has already produced an exact, high-confidence
    large electric label.
    """

    base = classify_ocr(ocr, context=context, now=now)
    if not isinstance(base, dict):
        # The production generic classifier always returns a dict; retaining a
        # safe unknown shape makes this boundary fail closed if a test adapter
        # or future implementation violates that internal contract.
        return {
            "outcome": "unknown",
            "screen_state": "unknown",
            "reason": "classifier_result_malformed",
            "items": [],
            "density_count": None,
            "model_version": "mushroom-targets-v1",
            "target_scope": list(TARGET_SCOPE),
        }

    result = _public_result(base)
    raw_items = base.get("items")
    if isinstance(raw_items, list):
        items: list[dict[str, Any]] = []
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                # The generic classifier never emits this, but an invalid
                # item must not become an affirmative target by coercion.
                continue
            item = deepcopy(raw_item)
            item["target"] = _is_scoped_target(item)
            items.append(item)
        result["items"] = items
    else:
        # Preserve the generic unknown boundary if its item payload is bad.
        result["items"] = []
        result["outcome"] = "unknown"
        result["reason"] = "classifier_items_malformed"
        result["density_count"] = None
        return result

    # Generic unknown/no_target results already carry the correct screen,
    # context, bbox and freshness reason.  Do not reinterpret a blocked or
    # malformed frame as a scope-level negative.
    if result.get("outcome") != "found":
        return result

    scoped_items = [item for item in result["items"] if item.get("target") is True]
    if scoped_items:
        # A positive scoped target is valid even when a list is not
        # complete: presence is enough; completeness is only needed for a
        # negative claim.
        return result

    screen_state = result.get("screen_state")
    if screen_state == "mushroom_details":
        result["outcome"] = "no_target"
        result["reason"] = (
            "no_target_details_phone_out_of_scope"
            if str(result.get("reason", "")).endswith("_phone")
            else "no_target_details_out_of_scope"
        )
        return result

    if screen_state == "mushroom_list":
        density_count = result.get("density_count")
        complete = (
            isinstance(density_count, int)
            and not isinstance(density_count, bool)
            and density_count == len(result["items"])
        )
        if complete:
            result["outcome"] = "no_target"
            result["reason"] = (
                "no_target_complete_list_phone_out_of_scope"
                if str(result.get("reason", "")).endswith("_phone")
                else "no_target_complete_list_out_of_scope"
            )
        else:
            # Generic found means an out-of-scope Large item was seen, but the
            # list was not proven complete.  Do not turn that into a false
            # negative for the requested elements.
            result["outcome"] = "unknown"
            result["reason"] = "out_of_scope_incomplete_list"
            result["density_count"] = None
        return result

    result["outcome"] = "unknown"
    result["reason"] = "out_of_scope_screen_unverified"
    result["items"] = []
    result["density_count"] = None
    return result


# Compatibility for existing controller/session callers and integrations.
classify_four_elements = classify_target_scope


__all__ = ["TARGET_SCOPE", "classify_target_scope", "classify_four_elements"]
