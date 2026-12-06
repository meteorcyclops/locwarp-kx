"""Explicit iPhone-only WDA session, no app launch/termination or GPS APIs.

Caller must visually validate each target on a fresh frame. This is a developer
primitive, not an autonomous controller; never expose raw coordinates to OCR.
"""
import asyncio
import math
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path

from petal_select_smoke import TARGET_DEVICE, RUNNER, checked_target, gate, request
from petal_targets import checked_switch_target
from petal_wda_runner import _cleanup, _runner_done_error, _wait_for_ready
from petal_controller_transport import (
    BorrowedUserspaceRsdTunnel,
    ControllerFault,
    native_wda_client,
    ensure_controller_unowned,
)
from petal_probe import capture
from pymobiledevice3.remote.native_tunnel import NativeRemotedTunnel
from pymobiledevice3.services.dvt.testmanaged.xcuitest import TestConfig, XCUITestService
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot


SCREEN_WIDTH_POINTS = 393
SCREEN_HEIGHT_POINTS = 852
SCREEN_WIDTH_PIXELS = 1179
SCREEN_HEIGHT_PIXELS = 2556
MAX_CATALOG_SCROLL_DELTA = .20
MIN_CATALOG_CONFIDENCE = .9
CATALOG_CONTENT_REGION = (.05, .30, .95, .99)  # visible evidence; tap gate is narrower


class ScrollPreflightUnavailable(RuntimeError):
    """The screen gate failed BEFORE any scroll request was dispatched."""
    petal_scroll_not_dispatched = True

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _header_matches(first, other):
    """Compare the fixed bottle thumbnail, excluding the changing badge."""
    values = (first, other)
    if any(not isinstance(value, list) or len(value) != 48 for value in values):
        return False
    if any(isinstance(item, bool) or not isinstance(item, (int, float))
           or not math.isfinite(item) for value in values for item in value):
        return False
    differences = [abs(a - b) for a, b in zip(first, other)]
    return sum(differences) / 48 <= 12 and max(differences) <= 65


def planting_notice(ocr):
    lines = ocr["lines"]
    return (any(x["text"] == "其他玩家的畫面也可以看見已種植的花朵" and x["confidence"] >= .9 for x in lines)
            and any("多多種花吧" in x["text"] and x["confidence"] >= .9 for x in lines))


class PetalDevice:
    def __init__(self, client, session, screen, ocr, task):
        self.client, self.session, self.screen, self.ocr, self.task = client, session, screen, ocr, task
        self.last_action_frame = -math.inf
        self.actions_enabled = True
        self.stop_requested = lambda: False
        self.view_epoch = 0

    async def check(self):
        if self.task.done():
            raise _runner_done_error(self.task)
        await gate(self.client)

    async def observe(self, path):
        await self.check()
        return await capture(self.screen, self.ocr, Path(path))

    async def observe_catalog_base(self, path):
        """One screenshot/OCR pass; catalog owns one shared badge refinement.

        The ordinary capture remains unchanged. Running it before catalog OCR
        repeated multiple ROI subprocesses and could age a frame past the
        action deadline before any gesture was even considered.
        """
        from petal_probe import run_ocr, read_menu, sheet_evidence, selected_card
        await self.check()
        started = time.time()
        tick = time.perf_counter()
        image_bytes = await asyncio.wait_for(self.screen.get_screenshot(), 8)
        captured = time.time()
        Path(path).write_bytes(image_bytes)
        ocr = await run_ocr(self.ocr, Path(path))
        menu = read_menu(ocr)
        menu.update(sheet_evidence(ocr, path))
        menu['selected'] = selected_card(menu, ocr, path)
        menu['selection_evidence'] = 'unique_card_highlight' if menu['selected'] else None
        menu['header_full_frame_remaining'] = menu.get('header_remaining')
        menu['header_conflict'] = False
        finished = time.time()
        timing = dict(capture_started=started, captured_at=captured,
                      analysis_started=captured, analysis_finished=finished,
                      capture_duration_ms=(captured-started)*1000,
                      analysis_duration_ms=(finished-captured)*1000,
                      ocr_duration_ms=(finished-captured)*1000,
                      total_duration_ms=(time.perf_counter()-tick)*1000)
        return dict(observed_at=started, view_epoch=self.view_epoch,
                    ocr=ocr, menu=menu, **timing, timing=dict(timing))

    def _fresh(self, reading):
        try:
            observed_at = reading["observed_at"]
            ocr = reading["ocr"]
            age = time.time() - observed_at
            dimensions_ok = (ocr.get("width") == SCREEN_WIDTH_PIXELS
                             and ocr.get("height") == SCREEN_HEIGHT_PIXELS)
        except (AttributeError, KeyError, TypeError):
            raise ValueError("stale_or_unverified_action")
        queue_revision = getattr(self, "queue_revision", None)
        if 'view_epoch' in reading and reading['view_epoch'] != self.view_epoch:
            raise ValueError('stale_or_unverified_action')
        if "queue_revision" in reading and callable(queue_revision):
            try:
                current_revision = queue_revision()
            except Exception as exc:
                raise ValueError("queue_revision_changed") from exc
            if reading["queue_revision"] != current_revision:
                raise ValueError("queue_revision_changed")
        if (self.stop_requested() or not self.actions_enabled or not math.isfinite(age) or not 0 <= age <= 5
                or observed_at <= self.last_action_frame or not dimensions_ok):
            raise ValueError("stale_or_unverified_action")

    async def _dispatch(self, reading, action, payload):
        self._fresh(reading)
        self.last_action_frame = reading["observed_at"]
        self.view_epoch += 1  # Every accepted gesture invalidates prior geometry.
        try:
            route = f"/session/{self.session}/actions" if action == "actions" else f"/session/{self.session}/wda/{action}"
            await request(self.client, "POST", route, payload)
        except BaseException:
            self.actions_enabled = False  # uncertain delivery must not be replayed
            raise
        return time.time()

    async def tap_label(self, reading, *, target, source):
        # No raw coordinates API. A running, complete, selected ordinary-flower
        # menu plus fresh inventory is mandatory, not merely a red header.
        await self.check()
        if (reading["menu"].get("planting") is not True
                or reading["menu"].get("evidence") != "red_panel_and_stop_square"):
            raise ValueError("running_menu_unverified")
        point = checked_switch_target(reading, target=target, source=source,
                               now=time.time(), size={"width": 393, "height": 852},
                               allow_missing_header=getattr(self, "allow_headerless_switch", False))
        return await self._dispatch(reading, "tap", point)

    @staticmethod
    def _high_confidence(value):
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and MIN_CATALOG_CONFIDENCE <= value <= 1)

    @staticmethod
    def _normalized_region(value):
        if (not isinstance(value, (list, tuple)) or len(value) != 4
                or any(isinstance(item, bool) or not isinstance(item, (int, float))
                       or not math.isfinite(item) for item in value)):
            return None
        x0, y0, x1, y1 = value
        if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
            return None
        return x0, y0, x1, y1

    @classmethod
    def _catalog_card_geometry(cls, name, card, *, region=None):
        if not isinstance(name, str) or not name or not isinstance(card, Mapping):
            return None
        # The dictionary key is the identity. Optional parser id/name fields
        # must agree with it rather than silently retargeting a tap.
        if ("id" in card and card.get("id") != name) or ("name" in card and card.get("name") != name):
            return None
        tap = card.get("tap")
        bbox = card.get("bbox")
        if (not isinstance(tap, (list, tuple)) or len(tap) != 2
                or any(isinstance(item, bool) or not isinstance(item, (int, float))
                       or not math.isfinite(item) for item in tap)):
            return None
        tx, ty = tap
        if not (0 <= tx <= 1 and 0 <= ty <= 1):
            return None
        if (not isinstance(bbox, (list, tuple)) or len(bbox) != 4
                or any(isinstance(item, bool) or not isinstance(item, (int, float))
                       or not math.isfinite(item) for item in bbox)):
            return None
        left, top, right, bottom = bbox
        content_left, content_top, content_right, content_bottom = (
            CATALOG_CONTENT_REGION if region is None else region)
        if not (content_left <= left < right <= content_right
                and content_top <= top < bottom <= content_bottom):
            return None
        if not (content_left <= tx <= content_right and content_top <= ty <= content_bottom
                and left <= tx <= right and top <= ty <= bottom):
            return None
        # The parser supplies this independently from the mutable stock OCR.
        # A missing/low count must not make a safe scroll impossible.
        if not cls._high_confidence(card.get("identity_confidence")):
            return None
        return {"tap": (tx, ty), "bbox": (left, top, right, bottom), "card": card}

    @classmethod
    def _catalog_snapshot(cls, reading, *, require_scroll=False):
        try:
            catalog = reading["catalog"]
        except (KeyError, TypeError):
            raise ValueError("catalog_unverified")
        if not isinstance(catalog, Mapping) or catalog.get("valid") is not True:
            raise ValueError("catalog_unverified")
        scroll_region = cls._normalized_region(catalog.get("scroll_region"))
        cards = catalog.get("cards")
        selected = catalog.get("selected")
        if not isinstance(cards, Mapping) or not cards:
            raise ValueError("catalog_unverified")
        if selected is not None and (not isinstance(selected, str) or not selected or selected not in cards):
            raise ValueError("catalog_selection_unverified")
        if require_scroll:
            if scroll_region is None or catalog.get("scroll_safe") is not True:
                raise ValueError("catalog_scroll_unverified")
            region = scroll_region
        else:
            # A missing/unsafe scroll gutter is irrelevant to a current-page
            # tap. Keep the return value useful to callers without allowing
            # the narrow gutter to become the card content region.
            region = CATALOG_CONTENT_REGION
        geometries = {}
        for name, card in cards.items():
            geometry = cls._catalog_card_geometry(name, card, region=CATALOG_CONTENT_REGION)
            if geometry is None:
                raise ValueError("catalog_geometry_unverified")
            geometries[name] = geometry
        return catalog, region, geometries

    async def scroll_catalog(self, frame, direction):
        """Scroll one verified catalog gutter by at most .20 screen height.

        ``direction="up"`` seeks the catalog top (finger moves down), while
        ``direction="down"`` seeks the bottom (finger moves up).

        ``catalog.scroll_region`` is expressed in normalized screenshot
        coordinates.  The current parser supplies a narrow, pixel-proved
        edge gutter (for example ``[.032,.55,.048,.84]``), not a card area.
        The parser must attest that one of the two screen-edge gutters is blank;
        card geometry is checked again so a malformed frame cannot route a drag
        through a flower button. A failed POST permanently disables actions.
        """
        self._fresh(frame)
        try:
            await self.check()
        except Exception as exc:
            code = getattr(exc, 'code', None) or str(exc)
            if code in {'active_app_mismatch', 'device_locked_or_unknown'}:
                # A foreground/lock transition invalidates the old geometry.
                # Runtime may re-read, but cannot replay this frame or infer
                # that an already dispatched POST is safe to retry.
                self.view_epoch += 1
                raise ScrollPreflightUnavailable(code) from exc
            raise
        if direction not in ("up", "down"):
            raise ValueError("catalog_scroll_direction_unverified")
        _catalog, region, geometries = self._catalog_snapshot(frame, require_scroll=True)
        safe_x = None
        center_x = (region[0]+region[2])/2
        candidates = [center_x] if (.025 <= center_x <= .055 or .945 <= center_x <= .975) and region[2]-region[0] <= .04 else []
        for candidate in candidates:
            if not (region[0] <= candidate <= region[2]):
                continue
            if all(not (geometry["bbox"][0] <= candidate <= geometry["bbox"][2])
                   for geometry in geometries.values()):
                safe_x = candidate
                break
        if safe_x is None:
            raise ValueError("catalog_scroll_gutter_unverified")
        delta = min(MAX_CATALOG_SCROLL_DELTA, region[3]-region[1]-.04)
        if delta < .08:
            raise ValueError('catalog_scroll_region_unverified')
        center = (region[1] + region[3]) / 2
        # Finger motion is opposite to content motion: to seek the catalog
        # top, drag the finger down; to seek the bottom, drag it up.
        if direction == "up":
            start_y, end_y = center - delta / 2, center + delta / 2
        else:
            start_y, end_y = center + delta / 2, center - delta / 2
        if not (0 <= end_y < 1 and 0 < start_y <= 1
                and region[1] <= min(start_y, end_y)
                and max(start_y, end_y) <= region[3]):
            raise ValueError("catalog_scroll_region_unverified")
        return await self._dispatch(frame, "actions", {"actions": [{
            "type": "pointer", "id": "catalog-scroll", "parameters": {"pointerType": "touch"},
            "actions": [
                {"type": "pointerMove", "duration": 0,
                 "x": round(safe_x * SCREEN_WIDTH_POINTS),
                 "y": round(start_y * SCREEN_HEIGHT_POINTS)},
                {"type": "pointerDown", "button": 0},
                {"type": "pause", "duration": 150},
                {"type": "pointerMove", "duration": 1200,
                 "x": round(safe_x * SCREEN_WIDTH_POINTS),
                 "y": round(end_y * SCREEN_HEIGHT_POINTS)},
                {"type": "pause", "duration": 250},
                {"type": "pointerUp", "button": 0},
            ]}]})

    async def tap_catalog_label(self, frame, target, source, *, idle=False):
        """Tap an exact current catalog card, never a cached ordinary-flower point.

        ``idle`` is the queue pre-selection while the player is not planting:
        it requires explicit not-planting evidence instead of planting, and
        every other card, header and freshness gate is unchanged.
        """
        self._fresh(frame)
        await self.check()
        if (not isinstance(target, str) or not target or not isinstance(source, str) or not source
                or target == source):
            raise ValueError("catalog_target_unverified")
        _catalog, region, geometries = self._catalog_snapshot(frame)
        if frame.get("catalog_target_verified") is not True:
            raise ValueError("catalog_target_unverified")
        menu = frame.get("menu") if isinstance(frame, Mapping) else None
        if not isinstance(menu, Mapping) or menu.get("planting") is not (not idle):
            raise ValueError("catalog_selection_unverified")
        catalog_selected = _catalog.get("selected")
        menu_selected = menu.get("selected")
        if catalog_selected not in (None, source) or menu_selected != source:
            raise ValueError("catalog_selection_unverified")
        source_proof = frame.get("catalog_source")
        if not isinstance(source_proof, Mapping) or source_proof.get("name") != source:
            raise ValueError("catalog_header_mismatch")
        if not _header_matches(source_proof.get("header_signature"),
                               _catalog.get("header_signature")):
            raise ValueError("catalog_header_mismatch")
        source_count = source_proof.get("count")
        header = menu.get("header_remaining")
        if (type(source_count) is not int or source_count < 0
                or type(header) is not int or header != source_count
                or menu.get("header_conflict") is True
                or menu.get("header_roi_remaining") != header
                or not self._high_confidence(menu.get("header_roi_confidence"))):
            raise ValueError("catalog_header_mismatch")
        source_card = geometries.get(source)
        target_geometry = geometries.get(target)
        if target_geometry is None:
            raise ValueError("catalog_target_unverified")
        target_data = target_geometry["card"]
        if target_data.get('action_safe') is not True:
            raise ValueError('catalog_target_unverified')
        if (not self._high_confidence(target_data.get("confidence"))
                or target_data.get("count_confirmed") is not True
                or type(target_data.get("count")) is not int or target_data.get("count") < 0):
            raise ValueError("catalog_stock_unverified")
        # A visible source card is an additional cross-check.  When the target
        # page is reached by a bounded scroll, the source card may be offscreen;
        # the fresh header proof above is then the only permitted source proof.
        if source_card is not None:
            source_data = source_card["card"]
            if (not self._high_confidence(source_data.get("confidence"))
                    or source_data.get("count_confirmed") is not True
                    or type(source_data.get("count")) is not int
                    or source_data.get("count") != source_count):
                raise ValueError("catalog_stock_unverified")
        x, y = target_geometry["tap"]
        if not .50 <= y <= .89:
            raise ValueError('catalog_target_unverified')
        return await self._dispatch(frame, "tap", {
            "x": x * SCREEN_WIDTH_POINTS, "y": y * SCREEN_HEIGHT_POINTS})

    async def reveal_four_colors(self, reading):
        """One deliberate inventory scroll; never click the obscured blue label."""
        await self.check()
        menu = reading["menu"]
        if menu.get("valid") is not True or type(menu.get("planting")) is not bool:
            raise ValueError("inventory_scroll_unverified")
        for flower, cx in (("白色花瓣", .20), ("黃色花瓣", .50), ("紅色花瓣", .80)):
            card = menu["cards"].get(flower)
            if not card:
                raise ValueError("inventory_scroll_unverified")
            x, y = card["tap"]
            if abs(x-cx) > .045 or not .36 < y < .74:
                raise ValueError("inventory_scroll_unverified")
        first_y = menu["cards"]["白色花瓣"]["tap"][1]
        delta = .60 - first_y
        if abs(delta) < .025:
            raise ValueError("inventory_scroll_not_needed")
        # W3C pointerMove duration controls movement speed. The legacy drag
        # API's duration only holds BEFORE dragging and can fling past a row.
        start_y = .60 if delta > 0 else .80
        return await self._dispatch(reading, "actions", {"actions": [{
            "type": "pointer", "id": "petal-scroll", "parameters": {"pointerType": "touch"},
            "actions": [
                {"type": "pointerMove", "duration": 0, "x": round(.65*393), "y": round(start_y*852)},
                {"type": "pointerDown", "button": 0},
                {"type": "pause", "duration": 150},
                {"type": "pointerMove", "duration": 1500, "x": round(.65*393), "y": round((start_y+delta)*852)},
                {"type": "pause", "duration": 350},
                {"type": "pointerUp", "button": 0},
            ]}]})

    async def expand_sheet(self, reading):
        # Drag from the manually inspected collapsed sheet's upper edge, above
        # the stop/accelerator buttons; never clicks either button.
        await self.check()
        menu = reading["menu"]
        if (type(menu.get("planting")) is not bool or menu.get("valid") is not False
                or not isinstance(menu.get("sheet_y"), (int, float))
                or not .56 < menu["sheet_y"] < .63):
            raise ValueError("collapsed_sheet_unverified")
        return await self._dispatch(reading, "dragfromtoforduration",
                                   {"fromX": .5 * 393, "fromY": .485 * 852,
                                    "toX": .5 * 393, "toY": .12 * 852, "duration": .5})

    async def open_menu(self, reading):
        await self.check()
        if reading["menu"].get("sheet_y") is not None:
            raise ValueError("already_in_sheet")
        labels = {x["text"] for x in reading["ocr"]["lines"] if x["confidence"] >= .9}
        home = {"飾品一覽", "商店"} <= labels
        planting_map = {"種植的花朵總數", "目前的獲得數量", "距離下一枚金幣："} <= labels
        if not home and not planting_map:
            raise ValueError("game_map_unverified")
        return await self._dispatch(reading, "tap", {"x": .85 * 393, "y": .713 * 852})

    async def set_planting(self, reading, *, running, consuming_test_authorized=False):
        """Explicit calibration only. This is not called by automatic policy."""
        if not consuming_test_authorized or type(running) is not bool:
            raise ValueError("consuming_test_not_authorized")
        await self.check()
        self._fresh(reading)
        menu = reading["menu"]
        if menu.get("planting") is running:
            return None  # never toggle a desired state away
        evidence = "white_panel_and_play_triangle" if running else "red_panel_and_stop_square"
        if type(menu.get("planting")) is not bool or menu.get("evidence") != evidence:
            raise ValueError("planting_button_unverified")
        y = menu.get("sheet_y")
        if not isinstance(y, (int,float)) or not (.22 < y < .25 or .58 < y < .61):
            raise ValueError("uncalibrated_button_position")
        if running:
            flower = menu.get("selected")
            if menu.get("valid") is not True or flower not in ("白色花瓣", "黃色花瓣"):
                raise ValueError("ordinary_selection_unverified")
            count = menu["cards"][flower].get("count")
            if (menu.get("header_conflict") or type(count) is not int or count < 10
                    or count != menu.get("header_remaining")):
                raise ValueError("insufficient_or_unverified_stock")
        return await self._dispatch(reading, "tap", {"x": .403 * 393, "y": (y-.015) * 852})

    async def handle_start_notice(self, reading, *, confirm, consuming_test_authorized=False):
        if not consuming_test_authorized or type(confirm) is not bool or not planting_notice(reading["ocr"]):
            raise ValueError("unrecognized_or_unauthorized_notice")
        await self.check()
        wanted = "確定" if confirm else "取消"
        lines = reading["ocr"]["lines"]
        buttons = [x for x in lines if x["text"] == wanted and x["confidence"] >= .9
                   and .72 < x["y"] < .77 and (.60 < x["x"] < .73 if confirm else .23 < x["x"] < .37)]
        if len(buttons) != 1:
            raise ValueError("notice_button_unverified")
        button = buttons[0]
        return await self._dispatch(reading, "tap", {
            "x": (button["x"]+button["width"]/2)*393,
            "y": (button["y"]+button["height"]/2)*852})


async def _finish_owned_controller(client, session, task, tunnel):
    """Keep cleanup alive across cancellation; every constituent I/O is bounded.

    A stop may arrive while DELETE is in flight. Shield the *entire* owned
    cleanup, not just runner cancellation, so our tunnel is still released.
    """
    async def cleanup():
        session_error = False
        try:
            if session and client:
                await request(client, "DELETE", f"/session/{session}")
        except Exception:
            session_error = True
        finally:
            report = await _cleanup(task, tunnel)
        return session_error or any(v in ("cleanup_timeout", "close_error") for v in report.values())

    child = asyncio.create_task(cleanup())
    cancelled = False
    while not child.done():
        try:
            await asyncio.shield(child)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    try:
        failed = child.result()
    except BaseException:
        failed = True
    return failed, cancelled


@asynccontextmanager
async def connect(
    udid,
    ocr,
    *,
    budget=60,
    report=None,
    relay_socket=None,
    rsd_address=None,
    rsd_port=None,
):
    # None is reserved for the supervisor-owned watcher. All individual I/O
    # remains bounded; cancellation tears down only this WDA session/tunnel.
    if udid != TARGET_DEVICE or (budget is not None and not 1 <= budget <= 600):
        raise ValueError("unapproved_device_or_budget")
    tunnel, task, client, session = None, None, None, None
    started = time.monotonic()
    stage, yielded = "native_tunnel", False
    failure = None
    # Keep this separate from the report snapshot.  A passive foreground wait
    # can be interrupted by the outer connection budget while the in-flight
    # WDA request is being cancelled; the final fault should retain the last
    # known wait reason only for that specific outer timeout.
    last_wait_reason = None
    borrowed_values = (relay_socket, rsd_address, rsd_port)
    borrowed = all(value is not None for value in borrowed_values)
    controller_transport = "wifi_worker_rsd" if borrowed else "native_rsd"

    def checkpoint(value, *, wait_reason=None):
        nonlocal stage, last_wait_reason
        stage = value
        if value == "foreground" and wait_reason in (
            "waiting_for_game_foreground", "waiting_for_device_unlock"
        ):
            last_wait_reason = wait_reason
        else:
            # A successful foreground check or any later stage must not carry
            # a stale passive-wait reason into a different failure.
            last_wait_reason = None
        if report:
            report({"controller_stage": stage, "controller_transport": controller_transport,
                    "controller_elapsed_seconds": round(time.monotonic()-started, 2),
                    # None deliberately clears a prior passive-wait reason in
                    # the next diagnostic snapshot.
                    "controller_wait_reason": wait_reason})

    budget_scope = asyncio.timeout(budget)
    try:
        async with budget_scope:
            if any(value is not None for value in borrowed_values) and not all(
                value is not None for value in borrowed_values
            ):
                raise RuntimeError("borrowed_relay_unavailable")
            checkpoint("native_tunnel")
            tunnel = (
                BorrowedUserspaceRsdTunnel(
                    relay_socket=relay_socket,
                    rsd_address=rsd_address,
                    rsd_port=rsd_port,
                    udid=udid,
                )
                if all(value is not None for value in borrowed_values)
                else NativeRemotedTunnel(serial=udid)
            )
            rsd = await asyncio.wait_for(tunnel.aopen(), 15)
            checkpoint("identity")
            if rsd.udid != udid:
                raise RuntimeError("identity_mismatch")
            client = native_wda_client(rsd, udid)
            checkpoint("controller_probe")
            await ensure_controller_unowned(client)
            checkpoint("runner_config")
            config = await asyncio.wait_for(TestConfig.create_for(rsd, runner_bundle_id=RUNNER), 10)
            checkpoint("runner_start")
            task = asyncio.create_task(XCUITestService(rsd).run(config))
            clock = asyncio.get_running_loop().time
            checkpoint("runner_wait")
            status = await _wait_for_ready(client, task, deadline=clock()+25, clock=clock)
            checkpoint("wda_ready")
            if status.get("sessionId"):
                raise RuntimeError("existing_session_do_not_replace")
            # XCTest may briefly foreground its runner while attaching. Wait
            # passively for the game/unlock state; never launch, steal
            # foreground, or fail a supervisor-owned connection at 8 seconds.
            checkpoint("foreground")
            while True:
                if task.done():
                    raise _runner_done_error(task)
                try:
                    await gate(client)
                except Exception as exc:
                    code = getattr(exc, "code", None) or str(exc)
                    if code == "active_app_mismatch":
                        wait_reason = "waiting_for_game_foreground"
                    elif code == "device_locked_or_unknown":
                        wait_reason = "waiting_for_device_unlock"
                    else:
                        # Do not let a preceding passive wait reason describe
                        # a real WDA/I/O failure that happened before budget
                        # expiry.
                        checkpoint("foreground")
                        raise
                    checkpoint("foreground", wait_reason=wait_reason)
                    await asyncio.sleep(1)
                    continue
                if task.done():
                    raise _runner_done_error(task)
                checkpoint("foreground")
                break
            checkpoint("session")
            created = await request(client, "POST", "/session", {"capabilities": {"alwaysMatch": {
                "shouldTerminateApp": False, "forceAppLaunch": False, "waitForIdleTimeout": 0}}})
            session = created.get("sessionId") or created.get("value", {}).get("sessionId")
            if not isinstance(session, str) or not session.replace("-", "").isalnum():
                raise RuntimeError("invalid_session")
            size = (await request(client, "GET", f"/session/{session}/window/size"))["value"]
            if size != {"width": 393, "height": 852}:
                raise RuntimeError("uncalibrated_screen")
            checkpoint("screen")
            async with DvtProvider(rsd) as dvt, Screenshot(dvt) as screen:
                checkpoint("ready")
                yielded = True
                yield PetalDevice(client, session, screen, Path(ocr), task)
    except BaseException as exc:
        failure = exc
        if isinstance(exc, Exception) and not yielded:
            failure = ControllerFault(stage, exc, time.monotonic()-started)
            failure.diagnostics["controller_transport"] = controller_transport
            # ``TimeoutError`` also comes from inner wait_for() calls.  The
            # timeout context knows whether *its own* deadline fired, so use
            # that signal instead of elapsed-time guesses or exception text.
            if (
                isinstance(exc, TimeoutError)
                and budget_scope.expired()
                and stage == "foreground"
                and last_wait_reason in (
                    "waiting_for_game_foreground", "waiting_for_device_unlock"
                )
            ):
                failure.diagnostics["controller_wait_reason"] = last_wait_reason
            failure.__cause__ = exc
    finally:
        cleanup_failed, cancelled = await _finish_owned_controller(client, session, task, tunnel)
        if cleanup_failed:
            if isinstance(failure, Exception):
                # Retain the original stage/error; cleanup is additional evidence.
                failure.petal_cleanup_error = "cleanup_unverified"
            else:
                failure = ControllerFault("cleanup", RuntimeError("cleanup_unverified"), time.monotonic()-started)
                failure.diagnostics["controller_transport"] = controller_transport
                failure.petal_cleanup_error = "cleanup_unverified"
        if failure is not None:
            raise failure
        if cancelled:
            raise asyncio.CancelledError()
        # Remote process exit remains unverified; only task/session/tunnel ended.
