"""Local image OCR and read-only phone observation, without a WDA runner.

Phone mode requires an already connected, identity-verified device and an
existing WDA service. It never discovers, reconnects, starts XCTest/apps,
creates WDA sessions, taps, or sends GPS. All streams opened here are owned
locally; the existing location tunnel is never closed.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import io
import json
import math
from pathlib import Path
import sys
import tempfile
import time
from collections.abc import Mapping

from PIL import Image, ImageOps

MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_OCR_BYTES = 1024 * 1024
OCR_TIMEOUT = 15
GAME = "com.nianticlabs.pikmin"

# The title is only refined after the full-frame details anchors have already
# been verified.  These are normalized top-left ROIs measured on the iPhone
# 393x852 logical details layout; the helper maps their results back to the
# original screenshot dimensions.  The second ROI is intentionally a slightly
# narrower horizontal view so that one crop's Vision segmentation cannot be
# treated as the only evidence.
MUSHROOM_TITLE_ROIS = (
    (0.10, 0.48, 0.80, 0.20),
    (0.12, 0.48, 0.76, 0.20),
)
TITLE_ROI_MIN_CONFIDENCE = 0.90
DETAILS_ANCHOR_ALIASES = {
    "workload": ("總工作量", "总工作量", "大家的合計工作力", "total workload"),
    "join": ("參加", "参加", "join"),
}


class ObservationError(RuntimeError):
    """Closed reason code only, never a raw device/transport exception."""


def image_metadata(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_IMAGE_BYTES:
        raise ObservationError("image_size_invalid")
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in {"PNG", "JPEG"} or image.width * image.height > MAX_PIXELS:
                raise ObservationError("image_format_invalid")
            if image.width < 100 or image.height < 100:
                raise ObservationError("image_dimensions_invalid")
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if image.getexif().get(274) in {5, 6, 7, 8}:
                width, height = height, width
            return {"width": width, "height": height,
                    "screenshot_hash": hashlib.sha256(data).hexdigest()}
    except ObservationError:
        raise
    except Exception as exc:
        raise ObservationError("image_decode_failed") from exc


def _prepare_ocr_frame(data, directory):
    """Write one orientation-normalized frame to an ephemeral directory."""

    metadata = image_metadata(data)
    # This is a private, ephemeral copy.  The caller's source bytes and frame
    # hash remain untouched and are returned as the evidence identity.
    with Image.open(io.BytesIO(data)) as image:
        if image.getexif().get(274, 1) == 1:
            # WDA PNGs are already upright. Avoid unnecessary encoding work;
            # this is not an OCR latency guarantee or a new freshness window.
            path = Path(directory) / ("frame.jpg" if image.format == "JPEG" else "frame.png")
            path.write_bytes(data)
            return path, metadata
        path = Path(directory) / "frame.png"
        image = ImageOps.exif_transpose(image)
        image.save(path, format="PNG")
        metadata.update(width=image.width, height=image.height)
    return path, metadata


def _validate_ocr_dimensions(result, metadata, *, reason="ocr_dimensions_mismatch"):
    if (not isinstance(result, dict) or result.get("width") != metadata["width"]
            or result.get("height") != metadata["height"]):
        raise ObservationError(reason)


async def _run_ocr_helper(helper, path, *, arguments=()):
    """Run the app-owned helper and return its JSON, without shell I/O."""

    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            str(helper), str(path), *tuple(str(value) for value in arguments),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=MAX_OCR_BYTES + 1)
        async with asyncio.timeout(OCR_TIMEOUT):
            stdout = await proc.stdout.read(MAX_OCR_BYTES + 1)
            if len(stdout) > MAX_OCR_BYTES:
                raise ObservationError("ocr_output_too_large")
            await proc.wait()
        if proc.returncode != 0:
            raise ObservationError("ocr_failed")
        try:
            result = json.loads(stdout)
        except Exception as exc:
            raise ObservationError("ocr_failed") from exc
        if not isinstance(result, dict):
            raise ObservationError("ocr_failed")
        return result
    except ObservationError:
        raise
    except asyncio.CancelledError:
        raise
    except TimeoutError as exc:
        raise ObservationError("ocr_timeout") from exc
    except Exception as exc:
        raise ObservationError("ocr_failed") from exc
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await asyncio.wait_for(proc.wait(), 2)


def _anchor_token(value):
    if not isinstance(value, str):
        return ""
    return "".join(value.casefold().split())


def _details_anchor_diagnostics(ocr):
    """Check only the full-frame, high-confidence details anchors."""

    found = {key: [] for key in DETAILS_ANCHOR_ALIASES}
    if not isinstance(ocr, Mapping) or not isinstance(ocr.get("lines"), list):
        return {"valid": False, "anchors": found}
    aliases = {
        key: tuple(_anchor_token(alias) for alias in values)
        for key, values in DETAILS_ANCHOR_ALIASES.items()
    }
    for line in ocr["lines"]:
        if not isinstance(line, Mapping):
            continue
        confidence = line.get("confidence")
        text = line.get("text")
        if (not isinstance(confidence, (int, float)) or isinstance(confidence, bool)
                or not math.isfinite(float(confidence))
                or float(confidence) < TITLE_ROI_MIN_CONFIDENCE
                or not isinstance(text, str)):
            continue
        compact = _anchor_token(text)
        for key, expected in aliases.items():
            if any(compact == alias or compact.startswith(alias) for alias in expected if alias):
                found[key].append(deepcopy(dict(line)))
    if found["workload"] and found["join"]:
        return {"valid": True, "anchors": found}
    from core.mushroom_idle_details import idle_navigation_evidence
    idle = idle_navigation_evidence(ocr)
    return idle if idle.get("valid") else {"valid": False, "anchors": found}


def _parsed_title(text):
    """Return the existing classifier's exact parsed size/type, if complete."""

    if not isinstance(text, str):
        return None
    try:
        # Reuse the classifier's explicit aliases and exclusion rules.  The
        # observer must not maintain a second, divergent mushroom vocabulary.
        from core.mushroom_probe import _compact, _parse_label

        status, parsed = _parse_label(_compact(text))
    except Exception:
        return None
    if status not in {"target", "non_target"} or not isinstance(parsed, Mapping):
        return None
    size, mushroom_type = parsed.get("size"), parsed.get("type")
    if not isinstance(size, str) or not isinstance(mushroom_type, str):
        return None
    return {
        "status": status,
        "size": size,
        "type": mushroom_type,
        "family": parsed.get("family"),
        "target": bool(parsed.get("target")),
    }


def _line_box(line):
    if not isinstance(line, Mapping):
        return None
    values = tuple(line.get(key) for key in ("x", "y", "width", "height"))
    if any(not isinstance(value, (int, float)) or isinstance(value, bool)
           or not math.isfinite(float(value)) for value in values):
        return None
    x, y, width, height = (float(value) for value in values)
    if (x < 0 or y < 0 or width <= 0 or height <= 0
            or x + width > 1.000001 or y + height > 1.000001):
        return None
    return x, y, width, height


def _overlap_ratio(left, right):
    left_box, right_box = _line_box(left), _line_box(right)
    if left_box is None or right_box is None:
        return 0.0
    lx, ly, lw, lh = left_box
    rx, ry, rw, rh = right_box
    overlap_width = max(0.0, min(lx + lw, rx + rw) - max(lx, rx))
    overlap_height = max(0.0, min(ly + lh, ry + rh) - max(ly, ry))
    overlap = overlap_width * overlap_height
    smaller = min(lw * lh, rw * rh)
    return overlap / smaller if smaller > 0 else 0.0


def _parsed_key(parsed):
    return (parsed.get("size"), parsed.get("type")) if isinstance(parsed, Mapping) else None


def _roi_arguments(roi):
    return ("--roi",) + tuple(f"{float(value):.2f}" for value in roi)


def _candidate_public(line, parsed, *, overlap_indices):
    return {
        "text": line.get("text"),
        "confidence": float(line["confidence"]),
        "bbox": [float(line[key]) for key in ("x", "y", "width", "height")],
        "parsed": deepcopy(dict(parsed)),
        "overlap_line_indices": list(overlap_indices),
    }


def _roi_candidates(roi_ocr, full_lines):
    if not isinstance(roi_ocr, Mapping) or not isinstance(roi_ocr.get("lines"), list):
        return [], "malformed_lines"
    candidates = []
    for line in roi_ocr["lines"]:
        if not isinstance(line, Mapping) or not isinstance(line.get("text"), str):
            continue
        confidence = line.get("confidence")
        if (not isinstance(confidence, (int, float)) or isinstance(confidence, bool)
                or not math.isfinite(float(confidence))
                or float(confidence) < TITLE_ROI_MIN_CONFIDENCE):
            continue
        if _line_box(line) is None:
            return [], "malformed_bbox"
        parsed = _parsed_title(line["text"])
        if parsed is None:
            continue
        overlaps = []
        for index, full_line in enumerate(full_lines):
            if not isinstance(full_line, Mapping):
                continue
            full_confidence = full_line.get("confidence")
            if (not isinstance(full_confidence, (int, float))
                    or isinstance(full_confidence, bool)
                    or not math.isfinite(float(full_confidence))
                    or float(full_confidence) >= TITLE_ROI_MIN_CONFIDENCE):
                continue
            full_parsed = _parsed_title(full_line.get("text"))
            if (_parsed_key(full_parsed) == _parsed_key(parsed)
                    and _overlap_ratio(line, full_line) >= 0.55):
                overlaps.append(index)
        if overlaps:
            candidates.append(_candidate_public(line, parsed, overlap_indices=overlaps))
    return candidates, None


async def _refine_details_title_from_path(
    full_ocr,
    *,
    path,
    metadata,
    helper,
    anchors_verified,
    anchor_diagnostics=None,
):
    """Refine one full-frame OCR result; all ROI work stays in memory."""

    diagnostics = {
        "status": "skipped",
        "reason": "details_anchors_unverified",
        "anchors_verified": bool(anchors_verified),
        "screenshot_hash": metadata["screenshot_hash"],
        "rois": [],
    }
    if isinstance(anchor_diagnostics, Mapping):
        diagnostics["full_frame_anchors"] = deepcopy(anchor_diagnostics.get("anchors", {}))
    if anchors_verified is not True:
        return deepcopy(full_ocr), diagnostics
    if not isinstance(full_ocr, Mapping) or not isinstance(full_ocr.get("lines"), list):
        diagnostics.update(status="error", reason="full_ocr_malformed")
        return deepcopy(full_ocr), diagnostics
    if full_ocr.get("width") != metadata["width"] or full_ocr.get("height") != metadata["height"]:
        diagnostics.update(status="error", reason="full_ocr_dimensions_mismatch")
        return deepcopy(full_ocr), diagnostics

    low_titles = []
    for index, line in enumerate(full_ocr["lines"]):
        if not isinstance(line, Mapping):
            continue
        confidence = line.get("confidence")
        parsed = _parsed_title(line.get("text"))
        if (parsed is not None and isinstance(confidence, (int, float))
                and not isinstance(confidence, bool)
                and math.isfinite(float(confidence))
                and float(confidence) < TITLE_ROI_MIN_CONFIDENCE
                and _line_box(line) is not None):
            low_titles.append((index, line, parsed))
    if not low_titles:
        diagnostics["reason"] = "no_low_confidence_title"
        return deepcopy(full_ocr), diagnostics

    consensus = []
    for roi in MUSHROOM_TITLE_ROIS:
        entry = {"roi": list(roi), "arguments": list(_roi_arguments(roi))}
        try:
            roi_ocr = await _run_ocr_helper(helper, path, arguments=_roi_arguments(roi))
            _validate_ocr_dimensions(roi_ocr, metadata)
            candidates, candidate_error = _roi_candidates(roi_ocr, full_ocr["lines"])
            entry["method"] = roi_ocr.get("method")
            entry["compute"] = roi_ocr.get("compute")
            entry["candidate_count"] = len(candidates)
            entry["candidates"] = deepcopy(candidates)
            if candidate_error is not None:
                entry.update(status="error", reason=candidate_error)
            elif len({_parsed_key(item["parsed"]) for item in candidates}) != 1:
                entry.update(status="conflict", reason="roi_multiple_parsed_titles")
            elif len(candidates) != 1:
                entry.update(status="no_candidate", reason="roi_title_not_confirmed")
            else:
                entry.update(status="candidate", reason="roi_title_candidate")
                consensus.append((roi, candidates[0]))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A refinement failure must not turn a previously valid full frame
            # into a false positive.  Keep the low-confidence line untouched
            # and expose only a closed diagnostic reason.
            reason = str(exc) if isinstance(exc, ObservationError) else "roi_ocr_failed"
            entry.update(status="error", reason=reason)
        diagnostics["rois"].append(entry)

    keys = {_parsed_key(candidate[1]["parsed"]) for candidate in consensus}
    if len(consensus) != len(MUSHROOM_TITLE_ROIS):
        diagnostics.update(status="not_refined", reason="roi_consensus_missing")
        return deepcopy(full_ocr), diagnostics
    if len(keys) != 1:
        diagnostics.update(status="conflict", reason="roi_parsed_title_conflict")
        return deepcopy(full_ocr), diagnostics

    selected = max((candidate[1] for candidate in consensus),
                   key=lambda item: item["confidence"])
    selected_key = _parsed_key(selected["parsed"])
    refined = deepcopy(dict(full_ocr))
    replaced = []
    for index, line, parsed in low_titles:
        if _parsed_key(parsed) != selected_key:
            continue
        if not any(index in candidate[1]["overlap_line_indices"] for candidate in consensus):
            continue
        replacement = dict(line)
        replacement.update(
            text=selected["text"],
            confidence=selected["confidence"],
            x=selected["bbox"][0],
            y=selected["bbox"][1],
            width=selected["bbox"][2],
            height=selected["bbox"][3],
        )
        refined["lines"][index] = replacement
        replaced.append({
            "line_index": index,
            "original": {
                "text": line.get("text"),
                "confidence": float(line["confidence"]),
                "bbox": [float(line[key]) for key in ("x", "y", "width", "height")],
            },
            "replacement": deepcopy(selected),
        })
    if not replaced:
        diagnostics.update(status="not_refined", reason="roi_overlap_not_found")
        return deepcopy(full_ocr), diagnostics
    diagnostics.update(
        status="refined",
        reason="roi_title_consensus",
        parsed_title={"size": selected_key[0], "type": selected_key[1]},
        replaced=replaced,
    )
    return refined, diagnostics


async def refine_details_title_ocr(data, full_ocr, *, helper=None, anchors_verified=False):
    """Run high-confidence title ROIs after an external details-anchor proof.

    The returned ``ocr`` preserves full-frame lines (including workload/join
    anchors), dimensions and the raw screenshot hash.  If the caller has not
    already verified details anchors, no ROI helper is started.
    """

    metadata = image_metadata(data)
    if helper is None:
        from core.petal_service import resolve_ocr_path
        helper = resolve_ocr_path()
    if helper is None:
        diagnostics = {
            "status": "error" if anchors_verified else "skipped",
            "reason": "ocr_helper_unavailable" if anchors_verified else "details_anchors_unverified",
            "anchors_verified": bool(anchors_verified),
            "screenshot_hash": metadata["screenshot_hash"],
            "rois": [],
        }
        return {"ocr": deepcopy(full_ocr), **metadata, "title_refinement": diagnostics}
    with tempfile.TemporaryDirectory(prefix="locwarp-mushroom-title-") as directory:
        path, metadata = _prepare_ocr_frame(data, directory)
        try:
            _validate_ocr_dimensions(full_ocr, metadata, reason="full_ocr_dimensions_mismatch")
        except ObservationError:
            diagnostics = {
                "status": "error",
                "reason": "full_ocr_dimensions_mismatch",
                "anchors_verified": bool(anchors_verified),
                "screenshot_hash": metadata["screenshot_hash"],
                "rois": [],
            }
            return {"ocr": deepcopy(full_ocr), **metadata, "title_refinement": diagnostics}
        refined, diagnostics = await _refine_details_title_from_path(
            full_ocr,
            path=path,
            metadata=metadata,
            helper=helper,
            anchors_verified=anchors_verified,
        )
        return {"ocr": refined, **metadata, "title_refinement": diagnostics}


async def _refine_idle_join_from_path(full, *, path, metadata, helper):
    """Refine the visible button text only after exact idle-layout evidence.

    Ticket artwork can be read as a leading character. Two independent ROIs
    must read the actual text at high confidence; no confidence is invented.
    This authorizes no tap and does not certify the mushroom title.
    """
    from core.mushroom_idle_details import idle_details_refinement_eligible
    if not idle_details_refinement_eligible(full).get("eligible"):
        return full, {"status": "skipped"}
    originals = [(i, line) for i, line in enumerate(full["lines"])
        if _anchor_token(line.get("text")) in {"參加", "参加", "砂參加"}
        and _line_box(line) is not None and .63 <= line["y"] <= .72]
    if len(originals) != 1:
        return full, {"status": "unverified"}
    index, original = originals[0]
    if original.get("confidence", 0) >= .90:
        return full, {"status": "already_readable"}
    candidates = []
    for roi in ((.50, .65, .13, .08), (.49, .64, .15, .10)):
        try:
            result = await _run_ocr_helper(helper, path, arguments=_roi_arguments(roi))
            _validate_ocr_dimensions(result, metadata)
            lines = [line for line in result.get("lines", []) if isinstance(line, Mapping)
                and _anchor_token(line.get("text")) in {"參加", "参加"}
                and isinstance(line.get("confidence"), (int, float)) and line["confidence"] >= .90
                and _overlap_ratio(line, original) >= .55]
            if len(lines) != 1:
                return full, {"status": "unverified"}
            candidates.append(lines[0])
        except ObservationError:
            return full, {"status": "unverified"}
    if len({_anchor_token(line["text"]) for line in candidates}) != 1:
        return full, {"status": "unverified"}
    refined = deepcopy(full)
    refined["lines"][index] = deepcopy(candidates[0])
    return refined, {"status": "refined", "agreement_count": 2,
        "screenshot_hash": metadata["screenshot_hash"], "original": original, "candidates": candidates}


async def _refine_callout_title_from_path(full, *, data, path, metadata, helper):
    """Read two title ROIs on a geometrically verified card; never invent confidence."""
    from core.mushroom_callout import callout_refinement_evidence, callout_evidence
    eligible = callout_refinement_evidence({"image_bytes": data, "ocr": full})
    if not eligible.get("eligible") or eligible.get("label_confidence", 0) >= .90:
        return full, {"status": "skipped"}
    index = eligible.get("title_index")
    if type(index) is not int or not 0 <= index < len(full["lines"]):
        return full, {"status": "unverified", "reason": "title_index_invalid"}
    original = full["lines"][index]
    box = _line_box(original)
    if box is None:
        return full, {"status": "unverified", "reason": "title_bbox_invalid"}
    x, y, width, height = box
    candidates = []
    for dx, dy in ((.02, .010), (.03, .016)):
        left, top = max(0., x - dx), max(0., y - dy)
        roi = (left, top, min(1., x + width + dx) - left, min(1., y + height + dy) - top)
        try:
            result = await _run_ocr_helper(helper, path,
                arguments=("--roi",) + tuple(f"{v:.6f}" for v in roi))
            _validate_ocr_dimensions(result, metadata)
            lines = [line for line in result.get("lines", []) if isinstance(line, Mapping)
                and _anchor_token(line.get("text")) == _anchor_token(original.get("text"))
                and type(line.get("confidence")) in (float, int)
                and math.isfinite(line["confidence"]) and .45 <= line["confidence"] <= 1
                and _overlap_ratio(line, original) >= .70]
            if len(lines) != 1:
                return full, {"status": "unverified", "reason": "callout_roi_consensus_missing"}
            candidates.append(lines[0])
        except ObservationError:
            return full, {"status": "unverified", "reason": "callout_roi_unavailable"}
    refined = deepcopy(full)
    refined["lines"][index] = deepcopy(min(candidates, key=lambda item: item["confidence"]))
    if not callout_evidence({"image_bytes": data, "ocr": refined}).get("valid"):
        return full, {"status": "unverified", "reason": "refined_card_geometry_unverified"}
    return refined, {"status": "refined", "agreement_count": 2,
        "screenshot_hash": metadata["screenshot_hash"], "original": deepcopy(original),
        "candidates": deepcopy(candidates)}


async def run_image_ocr(data, *, helper=None, refine_details=False, refine_callout=False):
    metadata = image_metadata(data)
    if helper is None:
        from core.petal_service import resolve_ocr_path
        helper = resolve_ocr_path()
    if helper is None:
        raise ObservationError("ocr_helper_unavailable")
    with tempfile.TemporaryDirectory(prefix="locwarp-mushroom-") as directory:
        path, metadata = _prepare_ocr_frame(data, directory)
        result = await _run_ocr_helper(helper, path)
        _validate_ocr_dimensions(result, metadata)
        response = {"ocr": result, **metadata}
        if refine_callout:
            result, card_diagnostics = await _refine_callout_title_from_path(result,
                data=data, path=path, metadata=metadata, helper=helper)
            response["ocr"] = result
            response["callout_title_refinement"] = card_diagnostics
        if refine_details:
            result, join_diagnostics = await _refine_idle_join_from_path(result, path=path, metadata=metadata, helper=helper)
            response["idle_join_refinement"] = join_diagnostics
            anchor_diagnostics = _details_anchor_diagnostics(result)
            refined, diagnostics = await _refine_details_title_from_path(
                result,
                path=path,
                metadata=metadata,
                helper=helper,
                anchors_verified=anchor_diagnostics["valid"],
                anchor_diagnostics=anchor_diagnostics,
            )
            response["ocr"] = refined
            response["title_refinement"] = diagnostics
        return response


def _transport_classes():
    if not getattr(sys, "frozen", False):
        script_dir = str(Path(__file__).resolve().parents[2] / "scripts")
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
    from petal_controller_transport import BorrowedUserspaceRsdTunnel, native_wda_client
    return BorrowedUserspaceRsdTunnel, native_wda_client


def map_candidate_result(detection):
    """A map icon is a candidate, never proof of size or GPS association."""
    from core.mushroom_targets import TARGET_SCOPE
    return {"outcome": "unknown", "screen_state": detection.get("screen_state", "unknown"),
            "reason": "element_icon_candidates_need_details" if detection.get("candidates") else detection.get("reason", "map_not_verified"),
            "items": [], "density_count": None, "icon_candidates": detection.get("candidates", []),
            "detection_elapsed_ms": detection.get("elapsed_ms"),
            "model_version": detection.get("model_version", "icon-candidate-prototype"),
            "reference_only": True, "target_scope": list(TARGET_SCOPE),
            "game_location_verified": False, "mushroom_exact_coordinates_verified": False}


async def inspect_screen(data, *, mode="auto", legacy=True, edge_candidates=False):
    metadata = image_metadata(data)
    if mode not in {"auto", "map", "details"}:
        raise ObservationError("inspection_mode_invalid")
    if mode != "details":
        try:
            from core.mushroom_icons import detect_element_icons
            detection = await asyncio.to_thread(detect_element_icons, data, legacy=legacy,
                                                **({"edge_candidates": True} if edge_candidates else {}))
            if detection.get("reason") == "reference_profiles_unavailable":
                # A missing/incompatible asset is not a negative map scan.
                # Refuse readiness before any automatic GPS movement.
                raise ObservationError("icon_profiles_unavailable")
        except ImportError as exc:
            if mode == "map":
                raise ObservationError("icon_profiles_unavailable") from exc
            detection = {"screen_state": "unknown", "candidates": []}
        if mode == "map" or detection.get("screen_state") == "map":
            return {**metadata, "icon_detection": detection,
                    "ocr": {"width": metadata["width"], "height": metadata["height"], "lines": []}}
    return await run_image_ocr(data, refine_details=mode == "details", refine_callout=mode == "details")


class PhoneMushroomObserver:
    def __init__(self, udid, app_state):
        self.udid, self.app_state = udid, app_state
        self.borrowed = self.dvt = self.screen = self.client = None
        self.connection = None
        self.cleanup_verified = True

    async def __aenter__(self):
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
        from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot
        from pymobiledevice3.services.wda import WdaServiceClient
        from api.device import get_wifi_controller_relay
        BorrowedTunnel, native_client = _transport_classes()
        try:
            connection = self.app_state.device_manager._connection_for(self.udid)
            if connection is None or connection.udid.casefold() != self.udid.casefold():
                raise ObservationError("device_not_connected")
            self.connection = connection
            relay = get_wifi_controller_relay(self.udid)
            if isinstance(relay, dict):
                self.borrowed = BorrowedTunnel(
                    relay_socket=relay["relay_socket"], rsd_address=relay["rsd_address"],
                    rsd_port=relay["rsd_port"], udid=self.udid)
                provider = await self.borrowed.aopen()
            else:
                provider = connection.lockdown
                if provider is None or str(getattr(provider, "udid", "")).casefold() != self.udid.casefold():
                    raise ObservationError("device_identity_unverified")
            self.client = (native_client(provider, provider.udid)
                           if hasattr(provider, "open_connection")
                           else WdaServiceClient(service_provider=provider, port=8100, timeout=3))
            await self.check()
            self.cleanup_verified = False
            self.dvt = DvtProvider(provider)
            await self.dvt.__aenter__()
            self.screen = Screenshot(self.dvt)
            await self.screen.__aenter__()
            return self
        except BaseException as exc:
            await self.__aexit__(None, None, None)
            if isinstance(exc, (ObservationError, asyncio.CancelledError)):
                raise
            raise ObservationError("phone_observer_unavailable") from exc

    async def check(self):
        current = self.app_state.device_manager._connection_for(self.udid)
        if current is not self.connection:
            raise ObservationError("device_connection_changed")
        try:
            async def get(path):
                result = await asyncio.wait_for(self.client._request_json("GET", path, None), 5)
                if not isinstance(result, dict) or "value" not in result:
                    raise ObservationError("controller_response_invalid")
                return result["value"]
            if await get("/wda/locked") is not False:
                raise ObservationError("device_locked_or_unknown")
            active = await get("/wda/activeAppInfo")
            if not isinstance(active, dict) or active.get("bundleId") != GAME:
                raise ObservationError("active_app_mismatch")
        except (ObservationError, asyncio.CancelledError):
            raise
        except Exception as exc:
            raise ObservationError("existing_controller_required") from exc

    async def observe(self, point, epoch, ack_at):
        await self.check()
        started = time.time()
        try:
            data = await asyncio.wait_for(self.screen.get_screenshot(), 8)
            captured = time.time()
            result = await inspect_screen(data)
            await self.check()
            result["context"] = {
                "source": "phone", "device_udid": self.udid,
                "expected_udid": self.udid, "location_epoch": epoch,
                "expected_epoch": epoch, "captured_at": captured,
                "gps_ack_at": ack_at, "app_verified": True,
            }
            result.update(capture_started_at=started, captured_at=captured,
                          location_epoch=epoch, device_udid=self.udid)
            return result
        except (ObservationError, asyncio.CancelledError):
            raise
        except Exception as exc:
            raise ObservationError("capture_failed") from exc

    async def __aexit__(self, *_):
        failed = False
        for attribute in ("screen", "dvt"):
            owned = getattr(self, attribute)
            if owned is not None:
                try:
                    await asyncio.wait_for(owned.__aexit__(None, None, None), 3)
                    setattr(self, attribute, None)
                except (Exception, asyncio.CancelledError):
                    failed = True
        if self.borrowed is not None:
            try:
                await asyncio.wait_for(self.borrowed.aclose(), 3)
                self.borrowed = None
            except (Exception, asyncio.CancelledError):
                failed = True
        self.cleanup_verified = not failed
        if failed:
            raise ObservationError("observer_cleanup_unverified")
        self.client = None
