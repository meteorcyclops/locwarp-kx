#!/usr/bin/env python3
"""Supervisor-only petal worker. JSON status out, stop command in. No GPS."""
import argparse
import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.petal_watch import PetalWatch, TARGET_DEVICE, WatchFault, FLOWERS, ControllerLost
import petal_ocr_windows


def emit(payload):
    print(json.dumps(payload, ensure_ascii=False, allow_nan=False), flush=True)


def worker_event(payload, state):
    """Shared pure protocol boundary, also exercised by the offline simulator."""
    if payload.get("type") in ("catalog", "queue_applied", "inventory"):
        return payload
    state["last"] = payload["state"]
    return {**payload, "type": "final"} if payload["state"] in ("off", "needs_attention") else payload


def _thread_stdin_lines(loop, limit=32768):
    """Windows: Proactor cannot attach a child's synchronous stdin handle as a
    pipe, so a daemon thread reads lines and hands them to the loop.  A daemon
    thread never holds up the worker's exit while stdin stays open."""
    queue = asyncio.Queue()

    def pump():
        try:
            while line := sys.stdin.buffer.readline(limit):
                loop.call_soon_threadsafe(queue.put_nowait, line)
        except (OSError, ValueError):
            pass
        with contextlib.suppress(RuntimeError):  # loop already closed
            loop.call_soon_threadsafe(queue.put_nowait, b"")

    threading.Thread(target=pump, name="petal-stdin", daemon=True).start()
    return queue.get


async def commands(stop, controls=None):
    transport = None
    if os.name == "nt":
        readline = _thread_stdin_lines(asyncio.get_running_loop())
    else:
        reader = asyncio.StreamReader(limit=32768)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin)
        readline = reader.readline
    try:
        while not stop.is_set():
            line = await readline()
            if not line:
                stop.set()  # parent exited; do not keep touching the phone
                return
            try:
                payload = json.loads(line)
                if payload.get("command") == "stop":
                    stop.set()
                elif controls is not None and payload.get("command") == "queue":
                    queue = payload.get("queue")
                    if isinstance(queue, dict) and type(queue.get("revision")) is int:
                        controls["queue"] = queue
                elif controls is not None and payload.get("command") == "scan":
                    scan_id = payload.get("scan_id")
                    if isinstance(scan_id, str) and len(scan_id) == 32:
                        controls["scan_id"] = scan_id
            except (ValueError, AttributeError):
                stop.set()
    finally:
        if transport is not None:
            transport.close()


# A lost controller (no capture for CAPTURE_RECONNECT_SECONDS, nothing in
# flight) is rebuilt like a fresh start: owned cleanup, then a new connect.
# Bounded so a phone that is really gone ends in a visible needs_attention.
RECONNECT_LIMIT = 3
RECONNECT_WINDOW_SECONDS = 1800
RECONNECT_PAUSE_SECONDS = 5

# Field cases 2026-10-26 18:36 and 20:22: the reconnect's own connect failed
# once (runner_wait connection_refused; native_tunnel right after the Mac
# woke) and that single failure ended the watcher.  Inside a reconnect, a
# failed connect is retried with growing pauses for a bounded time, which
# also covers a phone that is locked until the player unlocks it.  Faults a
# retry cannot fix, or that the safety rules forbid repeating, stay terminal.
RECONNECT_CONNECT_PAUSES = (10, 30, 60)
RECONNECT_CONNECT_DEADLINE_SECONDS = 600
RECONNECT_CONNECT_MAX_ATTEMPTS = 12
_NO_RETRY_REASONS = frozenset({"existing_session_do_not_replace", "identity_mismatch", "uncalibrated_screen",
                               "cleanup_unverified", "runner_missing", "controller_cleanup_failed"})
_NO_RETRY_ERRORS = frozenset({"runner_signature_invalid", "runner_missing", "permission_denied"})


class _ReconnectConnectFailed(Exception):
    """A reconnect's connect step failed before any watcher session existed."""

    def __init__(self, fault):
        super().__init__(str(fault))
        self.fault = fault


def retryable_connect_fault(fault):
    if str(fault) in _NO_RETRY_REASONS or getattr(fault, "petal_cleanup_error", None):
        return False
    diagnostics = getattr(fault, "diagnostics", None) or {}
    if diagnostics.get("controller_stage") == "cleanup":
        return False
    return not ({diagnostics.get("controller_error"), diagnostics.get("controller_last_error")} & _NO_RETRY_ERRORS)


async def run(args):
    from petal_device_control import connect
    from petal_controller_transport import ControllerFault
    stop = asyncio.Event()
    from core.petal_catalog import default_queue, sanitize_catalog, empty_catalog
    controls = {"queue": json.loads(args.queue_json) if getattr(args, "queue_json", None) else default_queue(),
                "scan_id": getattr(args, "scan_id", None), "scan_only": getattr(args, "scan_only", False)}
    controls['catalog'] = sanitize_catalog(json.loads(args.catalog_json)) if getattr(args,'catalog_json',None) else empty_catalog()
    loop = asyncio.get_running_loop()
    if os.name != "nt":  # Windows stops the worker with TerminateProcess
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
    reader_task = asyncio.create_task(commands(stop, controls))
    state = {"last": "starting"}
    watch = None

    def publish(payload):
        emit(worker_event(payload, state))

    async def session():
        reconnects = []
        episode_started = 0.0
        episode_attempts = 0

        def attempt_number():
            # Lost-controller episodes in the window, plus connect retries
            # inside the current episode: one rising count for the log.
            return len(reconnects) - 1 + episode_attempts

        while True:
            try:
                await session_once(reconnecting=bool(reconnects))
                return
            except ControllerLost:
                if stop.is_set():
                    return
                now = time.monotonic()
                reconnects[:] = [at for at in reconnects if now - at < RECONNECT_WINDOW_SECONDS]
                if len(reconnects) >= RECONNECT_LIMIT:
                    raise WatchFault("controller_lost") from None
                reconnects.append(now)
                episode_started, episode_attempts = now, 1
                pause = RECONNECT_PAUSE_SECONDS
            except _ReconnectConnectFailed as failed:
                if stop.is_set():
                    return
                fault = failed.fault
                if (not retryable_connect_fault(fault) or episode_attempts >= RECONNECT_CONNECT_MAX_ATTEMPTS
                        or time.monotonic() - episode_started >= RECONNECT_CONNECT_DEADLINE_SECONDS):
                    fault.diagnostics = {**getattr(fault, "diagnostics", {}),
                                         "controller_reconnect_attempt": attempt_number()}
                    raise fault from None
                episode_attempts += 1
                pause = RECONNECT_CONNECT_PAUSES[min(episode_attempts - 2, len(RECONNECT_CONNECT_PAUSES) - 1)]
            publish({"type":"status", "state":"waiting", "reason":"controller_reconnecting",
                     "diagnostics":{"controller_reconnect_attempt": attempt_number()}})
            try:
                await asyncio.wait_for(stop.wait(), pause)
                return
            except TimeoutError:
                pass

    async def session_once(*, reconnecting=False):
        nonlocal watch
        publish({"type":"status", "state":"starting" if not reconnecting else "waiting",
                 "reason":"checking_controller" if not reconnecting else "controller_reconnecting"})
        # Owner-only temporary storage, one rolling screenshot, no archive.
        with tempfile.TemporaryDirectory(prefix="locwarp-petals-") as folder:
            def controller_progress(diagnostics):
                wait_reason = diagnostics.get("controller_wait_reason")
                publish({"type":"status", "state":"waiting" if wait_reason or reconnecting else "starting",
                         "reason":wait_reason or ("controller_reconnecting" if reconnecting
                                                  else "checking_controller"),
                         "diagnostics": diagnostics})
            connected = False
            try:
                async with connect(
                    TARGET_DEVICE,
                    args.ocr,
                    budget=None,
                    report=controller_progress,
                    relay_socket=getattr(args, "relay_socket", None),
                    rsd_address=getattr(args, "rsd_address", None),
                    rsd_port=getattr(args, "rsd_port", None),
                ) as phone:
                    connected = True
                    if stop.is_set():
                        return
                    from petal_catalog_probe import observe_catalog
                    phone.observe_catalog = lambda path: observe_catalog(phone, path)
                    phone.observe_catalog_inventory = lambda path: observe_catalog(phone, path, inventory_only=True)
                    phone.observe_catalog_navigation = lambda path: observe_catalog(phone, path, inventory_only=True, refine_names=False)
                    watch = PetalWatch(phone, Path(folder)/"screen.png", publish, stop, controls=controls)
                    try:
                        await watch.run()
                    finally:
                        # This session belongs exclusively to the watcher. Never
                        # leak its two-frame headerless permission to manual tools.
                        phone.allow_headerless_switch = False
            except ControllerFault as fault:
                # Only a reconnect's connect step may be retried; anything after
                # a session existed (including its cleanup) stays terminal.
                if reconnecting and not connected:
                    raise _ReconnectConnectFailed(fault) from fault
                raise

    task = asyncio.create_task(session())
    stopped = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait((task, stopped, reader_task), return_when=asyncio.FIRST_COMPLETED)
        # A completed fault wins over a simultaneous stop; don't turn a real
        # failure into a misleading successful shutdown.
        if task not in done and (stopped in done or reader_task in done):
            stop.set()
            publish({"type":"status", "state":"stopping", "reason":"stopping_actions_only"})
            task.cancel()
            try:
                await asyncio.wait_for(task, 20)
            except asyncio.CancelledError:
                pass
            except TimeoutError as exc:
                raise ControllerFault("cleanup", RuntimeError("cleanup_unverified"), 20) from exc
            publish({"type":"status", "state":"off", "reason":
                     "stopped_action_unverified" if watch and watch.action_uncertain else "stopped_actions_only"})
        else:
            await task
            if state["last"] != "needs_attention":
                publish({"type":"status", "state":"off", "reason":"stopped_actions_only"})
    except asyncio.CancelledError:
        if not stop.is_set():
            raise
        # A scan observes the same stop Event and may finish its cancellation
        # concurrently with the stop waiter. Its owned cleanup has completed.
        publish({"type":"status","state":"off","reason":
                 "stopped_action_unverified" if watch and watch.action_uncertain else "stopped_actions_only"})
    except Exception as exc:
        # No exception repr: transport errors can contain device endpoints or UI.
        known = {"device_locked_or_unknown", "active_app_mismatch", "existing_session_do_not_replace",
                 "uncalibrated_screen", "identity_mismatch", "cleanup_unverified"}
        reason = str(exc) if isinstance(exc, (WatchFault, ControllerFault)) or str(exc) in known else "controller_unavailable"
        payload = {"type":"status", "state":"needs_attention", "reason":reason}
        if isinstance(exc, ControllerFault):
            payload["diagnostics"] = exc.diagnostics
        if getattr(exc, "petal_cleanup_error", None) == "cleanup_unverified":
            payload["diagnostics"] = {**payload.get("diagnostics", {}),
                                      "controller_cleanup_error": "cleanup_unverified"}
        publish(payload)
    finally:
        for child in (reader_task, stopped, task):
            if not child.done():
                child.cancel()
        await asyncio.gather(reader_task, stopped, task, return_exceptions=True)


async def check_controller(args):
    """Explicit non-consuming acceptance check, never runs the watch policy.

    Starts only our control runner/session, reads one screenshot, then closes.
    No scrolling, flower selection, planting, app launch, or GPS commands.
    """
    from petal_device_control import connect
    from petal_controller_transport import ControllerFault
    result = None
    try:
        with tempfile.TemporaryDirectory(prefix="locwarp-petal-check-") as folder:
            async with connect(
                TARGET_DEVICE,
                args.ocr,
                budget=60,
                report=lambda d: emit({"type":"controller_check", **d}),
                relay_socket=getattr(args, "relay_socket", None),
                rsd_address=getattr(args, "rsd_address", None),
                rsd_port=getattr(args, "rsd_port", None),
            ) as phone:
                # Exercise the same read-only inventory pipeline as the real
                # watcher, including single-digit/zero badge refinement.
                from petal_catalog_probe import observe_catalog
                frame = await asyncio.wait_for(observe_catalog(phone, Path(folder)/"screen.png"), 12)
                # PetalWatch.observe overlays the verified catalog cards on
                # raw full-frame OCR. Report that same view, not stale raw
                # counts that preceded ROI/zero refinement. No policy runs.
                menu = dict(frame["menu"])
                catalog = frame.get("catalog", {})
                if catalog.get("valid") is True:
                    menu.update(valid=True,
                                cards={**menu.get("cards", {}), **catalog["cards"]},
                                selected=catalog.get("selected"))
                result = {"ok": True, "type": "controller_check", "frame_observed": True,
                          "menu_valid": menu.get("valid") is True, "planting": menu.get("planting"),
                          "selected": menu.get("selected"),
                          "inventory": {f: menu.get("cards", {}).get(f, {}).get("count") for f in FLOWERS},
                          "planting_evidence": menu.get("evidence"),
                          "count_confirmed": {f: menu.get("cards", {}).get(f, {}).get("count_confirmed") is True for f in FLOWERS},
                          "touch_commands": 0, "gps_commands": 0, "planting_commands": 0}
        # Success is emitted only after the owned session/runner/tunnel cleanup.
        emit({**result, "cleanup": "completed"})
        return 0
    except Exception as exc:
        emit({"ok": False, "type": "controller_check", "reason": str(exc)
              if isinstance(exc, ControllerFault) else "controller_check_failed",
              "diagnostics": {**(exc.diagnostics if isinstance(exc, ControllerFault) else {}),
                              **({"controller_cleanup_error":"cleanup_unverified"}
                                 if getattr(exc, "petal_cleanup_error", None) else {})},
              "touch_commands": 0, "gps_commands": 0, "planting_commands": 0})
        return 1


def worker_main(argv=None):
    # The service parses these lines as UTF-8; a Windows pipe would otherwise
    # use the ANSI code page and fail on the Chinese flower names.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--petal-watch-worker", action="store_true")
    parser.add_argument("--ocr", type=Path)
    parser.add_argument("--udid", default=TARGET_DEVICE, choices=[TARGET_DEVICE])
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--queue-json")
    parser.add_argument("--catalog-json")
    parser.add_argument("--scan-id")
    parser.add_argument("--scan-only", action="store_true")
    parser.add_argument("--relay-socket")
    parser.add_argument("--rsd-address")
    parser.add_argument("--rsd-port", type=int)
    parser.add_argument("--check-controller", action="store_true",
                        help="non-consuming one-frame controller check, no watch loop or touch")
    args = parser.parse_args(argv)
    if args.self_test:
        # Frozen dependency gate without connecting to a device.
        import petal_device_control
        import petal_catalog_probe
        from core.petal_catalog_runtime import CatalogRuntime
        from PIL import Image
        payload = {"ok":True,"mode":"petal-watch-worker","protocol":1,"threshold":5,"order":FLOWERS}
        if sys.platform == "win32":
            ocr_ready, ocr_reason = petal_ocr_windows.availability()
            payload["windows_ocr"] = "ready" if ocr_ready else ocr_reason
        emit(payload)
        return 0
    if petal_ocr_windows.is_builtin(args.ocr):
        ocr_ready, ocr_reason = petal_ocr_windows.availability()
        if not ocr_ready:
            emit({"type":"status","state":"needs_attention","reason":ocr_reason or "ocr_helper_missing"})
            return 1
    elif not args.ocr or not args.ocr.is_file() or not os.access(args.ocr, os.X_OK):
        emit({"type":"status","state":"needs_attention","reason":"ocr_helper_missing"})
        return 1
    logging.basicConfig(level=logging.ERROR, stream=sys.stderr)
    if args.check_controller:
        return asyncio.run(check_controller(args))
    asyncio.run(run(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(worker_main())
