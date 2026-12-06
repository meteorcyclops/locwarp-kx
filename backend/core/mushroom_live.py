"""App-owned calibration and explicit single-device revisit operations."""
import asyncio
import math
from copy import deepcopy
import time
import uuid

from core.mushroom_observer import ObservationError, image_metadata


REVISIT_WAIT_SECONDS = 12.0
REVISIT_STOP_WAIT_SECONDS = 1.0


class MushroomLiveOperations:
    def has_calibration(self, udid):
        if self.controller_factory is None or self.calibration_store is None:
            return False
        try:
            return self.calibration_store.get(udid) is not None
        except (ValueError, OSError):
            return False

    def _calibrated_devices(self):
        try:
            return self.calibration_store.devices() if self.calibration_store else []
        except (ValueError, OSError):
            return []

    def _public_frame(self, frame):
        """A frame endpoint serves bytes with desktop auth, never file paths."""
        data = frame.get("image_bytes")
        metadata = image_metadata(data)
        self._frame_bytes = data
        candidates = frame.get("icon_candidates", frame.get("icon_detection", {}).get("candidates", []))
        self._readiness = {
            "state": frame.get("screen_state", "unknown"),
            "frame_hash": metadata["screenshot_hash"],
            "width": metadata["width"], "height": metadata["height"],
            "captured_at": frame.get("captured_at", time.time()),
            "candidates": deepcopy(candidates),
            "details_result": deepcopy(frame.get("details_result")),
        }

    async def prepare(self, udid, *, confirmed=False):
        from core.mushroom_session import FinderError, _await
        async with self._lock:
            if self._task is not None and not self._task.done() or self._operation_busy or self._lease:
                raise FinderError("mushroom_busy", 409)
            if confirmed is not True:
                raise FinderError("confirmation_required")
            if self.controller_factory is None:
                raise FinderError("managed_controller_unavailable", 503)
            startup = self._reserve_startup(udid, lambda: (self.inspection_preflight or self.preflight)(udid))
        try:
            await self._await_startup(startup)
            async with self._lock:
                self._claim_startup(startup)
                self._udid, self._dry_run = udid, False
                self._current, self._readiness, self._frame_bytes = None, None, None
                self._stop, self._pause, self._resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
                self._commands = asyncio.Queue(maxsize=1)
                self._calibration_command_busy = False
                self._emit("starting", "preparing_phone_controller_no_gps")
                self._task = asyncio.create_task(self._run_preparation())
                return self.status()
        except asyncio.CancelledError:
            await self._cancel_startup_request(startup)
            raise

    async def _run_preparation(self):
        pending = None
        try:
            # Human-guided, bounded owner lifetime. No GPS is needed to learn
            # map/detail navigation, and no gameplay action is ever requested.
            async with asyncio.timeout(600):
                # The controller derives its uncalibrated draft from the
                # owned map/details capture pair; do not invent evidence here.
                self._observer = self.controller_factory(self._udid, None)
                async with self._observer as controller:
                    self._public_frame(await controller.prepare_frame())
                    self._emit("calibrating", "choose_map_candidate")
                    while not self._stop.is_set():
                        action, arguments, pending = await self._commands.get()
                        if action == "refresh":
                            self._public_frame(await controller.prepare_frame())
                            self._emit("calibrating", "frame_refreshed")
                        elif action == "probe":
                            self._public_frame(await controller.probe_candidate(**arguments))
                            self._emit("calibrating", "choose_details_return_button")
                        elif action == "manual-probe":
                            self._public_frame(await controller.probe_manual_candidate(**arguments, confirmed=True))
                            self._emit("calibrating", "choose_details_return_button")
                        elif action == "return":
                            result = await controller.calibrate_return(**arguments)
                            self._public_frame(result["frame"])
                            self.calibration_store.save(self._udid, result["profile"])
                            self._emit("calibrated", "map_details_return_verified")
                        if not pending.done():
                            pending.set_result(None)
                        pending = None
                        if action == "return":
                            break
        except asyncio.CancelledError:
            self._emit("stopped", "calibration_stopped_no_gps_restore")
        except TimeoutError:
            self._emit("needs_attention", "calibration_time_budget_exhausted")
        except ObservationError as exc:
            self._emit("needs_attention", str(exc))
        except Exception:
            self._emit("needs_attention", "calibration_failed")
        finally:
            from core.mushroom_session import FinderError
            if pending is not None and not pending.done():
                pending.set_exception(FinderError(self._reason, 409))
            while not self._commands.empty():
                _, _, future = self._commands.get_nowait()
                if not future.done():
                    future.set_exception(FinderError("calibration_stopped", 409))
            if self._observer is not None and getattr(self._observer, "cleanup_verified", True) is False:
                self._emit("needs_attention", "observer_cleanup_unverified")
            elif self._lease:
                self.registry.release(self._udid, self._lease)
                self._lease = None

    async def calibration_command(self, session_id, action, **arguments):
        from core.mushroom_session import FinderError
        if (session_id != self._session_id or self._state != "calibrating"
                or self._task is None or self._task.done()):
            raise FinderError("calibration_session_changed", 409)
        if action not in {"refresh", "probe", "manual-probe", "return"}:
            raise FinderError("calibration_action_invalid")
        if self._calibration_command_busy:
            raise FinderError("calibration_action_pending", 409)
        self._calibration_command_busy = True
        future = asyncio.get_running_loop().create_future()
        self._calibration_pending_future = future

        def completed(done):
            # HTTP timeout/cancellation does not cancel a delivered command.
            # Only its completion releases admission, never a stale session.
            if not done.cancelled():
                done.exception()
            if (self._session_id == session_id
                    and getattr(self, "_calibration_pending_future", None) is future):
                self._calibration_command_busy = False
                self._calibration_pending_future = None

        try:
            try:
                self._commands.put_nowait((action, arguments, future))
            except asyncio.QueueFull as exc:
                # Unexpected queued work is still owned by this worker. Do not
                # accept more commands until that worker reaches a terminal state.
                future.cancel()
                self._task.add_done_callback(completed)
                raise FinderError("calibration_action_pending", 409) from exc
            future.add_done_callback(completed)
            # A timed-out HTTP request must not cause an action retry. The
            # worker completes or fails once, and status remains authoritative.
            done, _ = await asyncio.wait((future,), timeout=45)
            if not done:
                raise TimeoutError
            future.result()
            if action == "return":
                await asyncio.wait_for(asyncio.shield(self._task), 15)
            return self.status()
        except TimeoutError as exc:
            raise FinderError("calibration_action_pending_check_status", 409) from exc
        finally:
            if not future.cancelled() and future.done():
                completed(future)

    async def revisit(self, udid, record_id, *, confirmed=False, acknowledge_gps_risk=False, request_id=None):
        """One explicitly confirmed write; request lifetime never owns GPS I/O."""
        from core.mushroom_session import FinderError
        # UUID spelling is case-insensitive; alternate casing is not a new
        # user intent and must not bypass the single-dispatch receipt.
        request_id = request_id.lower() if request_id is not None else str(uuid.uuid4())
        async with self._lock:
            if confirmed is not True or acknowledge_gps_risk is not True:
                raise FinderError("gps_risk_acknowledgment_required")
            self._retry_rejected_revisit_commits()
            receipts = getattr(self, "_revisit_requests", {})
            prior = receipts.get(request_id) if request_id else None
            if prior is not None:
                if prior["record_id"] != record_id or prior["device_udid"].casefold() != udid.casefold():
                    raise FinderError("revisit_request_conflict", 409)
                if prior["state"] == "acknowledged":
                    return deepcopy(prior)
                if prior["state"] == "rejected":
                    raise FinderError(prior["reason"], 409)
                raise FinderError("revisit_pending_check_status" if prior["state"] in {"preparing", "dispatching"}
                                  else "revisit_delivery_uncertain", 503)
            if self._task is not None and not self._task.done() or self._operation_busy or self._lease:
                raise FinderError("mushroom_busy", 409)
            record = self.store.get(record_id) if self.store is not None else None
            coordinate = record.get("coordinate") if isinstance(record, dict) else None
            if (not record or record.get("simulated") is not False
                    or record.get("evidence_source") != "phone_screenshot"
                    or not isinstance(coordinate, dict)
                    or any(type(coordinate.get(key)) not in (int, float)
                           or not math.isfinite(coordinate[key]) or abs(coordinate[key]) > limit
                           for key, limit in (("lat", 90), ("lng", 180)))):
                raise FinderError("observation_not_revisitable", 409)
            if not self.preflight or not self.write_point:
                raise FinderError("live_channel_unavailable", 503)
            coordinate = {key: coordinate[key] for key in ("lat", "lng")}
            point = {"id": record_id, "city_id": record.get("city_id", "history"),
                     "city_name": record.get("city_name", "已儲存觀測點"), **coordinate}
            startup = self._reserve_startup(udid, lambda: self.preflight(udid))
            self._operation_busy = True
            self._revisit_operation = {"protocol_version": 2, "request_id": request_id, "record_id": record_id, "device_udid": udid,
                "source_device_udid": record.get("device_udid"), "coordinate": coordinate,
                "state": "preparing", "reason": "revisit_preparing",
                "mushroom_exact_coordinates_verified": False, "target_reverified": False}
            if request_id:
                receipts[request_id] = self._revisit_operation
                self._revisit_requests = receipts
        try:
            await self._await_startup(startup)
            async with self._lock:
                self._claim_startup(startup)
                # Commit an intent before the owned task can dispatch GPS.
                self._persist_revisit(self._revisit_operation)
                point["revisit_request_id"] = request_id
                # No await between admission handoff and the owned task.
                task = asyncio.create_task(self._run_revisit(udid, point))
                self._revisit_task = task
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        except BaseException as exc:
            # Cancellation can also land between a completed preflight and
            # the lock-protected handoff. That reservation still needs abort.
            if startup is self._preflight_task:
                await self._cancel_startup_request(startup)
            elif self._lease:
                # The handoff claimed ownership, but durable intent failed:
                # no writer task exists and therefore no GPS was dispatched.
                self.registry.release(udid, self._lease)
                self._lease = None
            # Startup cancellation retains its own lease if it cannot quiesce.
            self._operation_busy = False
            reason = exc.code if isinstance(exc, FinderError) else self._reason
            self._revisit_operation.update(state="rejected", reason=reason)
            self._queue_rejected_revisit_commit(self._revisit_operation)
            raise
        # A disconnected caller or UI timeout must not cancel or repeat GPS.
        done, _ = await asyncio.wait({task}, timeout=REVISIT_WAIT_SECONDS)
        if not done:
            raise FinderError("revisit_pending_check_status", 503)
        return task.result()

    async def _run_revisit(self, udid, point):
        from core.mushroom_session import FinderError, _await
        operation = self._revisit_operation
        lease = self._lease
        operation.update(state="dispatching", reason="revisit_gps_dispatching")
        self._emit("starting", "revisit_gps_dispatching")
        dispatched = False
        try:
            # Protocol 2 separates an inert prepared intent from permission
            # to dispatch. A crash with only preparing on disk proves no GPS.
            self._persist_revisit(operation)
            with self.registry.write_context(udid, lease):
                dispatched = True
                ack = await _await(self.write_point(udid, point))
            if (not isinstance(ack, dict) or type(ack.get("gps_ack_at")) not in (int, float)
                    or not math.isfinite(ack["gps_ack_at"])
                    or type(ack.get("position_sequence")) is not int or ack["position_sequence"] < 1):
                raise FinderError("gps_ack_unverified", 503)
            operation.update(state="acknowledged", reason="observation_point_revisited_target_not_reverified",
                             gps_ack_at=ack["gps_ack_at"], position_sequence=ack["position_sequence"])
            self._persist_revisit(operation)
            self._emit("stopped", operation["reason"])
            return deepcopy(operation)
        except BaseException as exc:
            # A failed dispatch-intent commit precedes all GPS. A failure
            # after dispatch cannot prove the device was unaffected.
            failure = "revisit_delivery_uncertain" if dispatched else "revisit_journal_unavailable"
            operation.update(state="uncertain" if dispatched else "rejected", reason=failure)
            try:
                self._persist_revisit(operation)
            except FinderError:
                # A known-no-GPS rejection can be safely persisted later;
                # an actually dispatched intent remains unresolved.
                if not dispatched:
                    self._queue_rejected_revisit_commit(operation)
            self._failure_reason = failure
            self._emit("needs_attention", failure)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise FinderError(failure, 503) from exc
        finally:
            # This executes only after the actual writer terminates, never
            # merely because its HTTP waiter was cancelled/timed out.
            # A settled transport is not proof that an uncertain device
            # effect has quiesced. Keep the reservation as an explicit
            # recovery barrier; neither stop nor a fresh request may bypass it.
            if operation["state"] in {"acknowledged", "rejected"}:
                self.registry.release(udid, lease)
                if self._lease == lease:
                    self._lease = None
                self._operation_busy = False
            else:
                self._operation_busy = True
                self._cleanup_reason = "revisit_delivery_uncertain"

    async def _stop_revisit(self):
        from core.mushroom_session import FinderError
        task = getattr(self, "_revisit_task", None)
        operation = getattr(self, "_revisit_operation", None) or {}
        if operation.get("state") == "uncertain" and self._lease:
            raise FinderError("revisit_delivery_uncertain", 503)
        if task is None or task.done():
            return False
        self._stop.set()
        # There is no safe undo/cancel once GPS has been dispatched. Retain
        # ownership until completion, while bounding each stop request.
        done, _ = await asyncio.wait({task}, timeout=REVISIT_STOP_WAIT_SECONDS)
        if not done:
            self._emit("needs_attention", "revisit_pending_check_status")
            raise FinderError("revisit_pending_check_status", 503)
        if operation.get("state") == "uncertain":
            raise FinderError("revisit_delivery_uncertain", 503)
        return True
