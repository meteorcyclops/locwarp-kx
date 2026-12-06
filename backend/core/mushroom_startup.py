"""Bounded startup admission without holding the service lock across I/O."""
import asyncio
import uuid

from core.device_automation import AutomationBusyError

PREFLIGHT_TIMEOUT_SECONDS = 30.0
PREFLIGHT_CANCEL_WAIT_SECONDS = 1.0


class MushroomStartup:
    def _reserve_startup(self, udid, operation, *, search_mode="verified"):
        """Called under the admission lock; the reservation precedes any await."""
        from core.mushroom_session import FinderError, _await
        try:
            lease = self.registry.acquire(udid)
        except Exception as exc:
            code = 'device_automation_busy' if isinstance(exc, AutomationBusyError) else 'scan_preflight_failed'
            raise FinderError(code, 409) from exc
        self._lease, self._udid, self._dry_run = lease, udid, False
        self._session_id = uuid.uuid4().hex
        self._observer = None
        self._search_mode = search_mode
        self._results, self._current = [], None
        self._current_point_phase, self._gps_write_attempts = None, 0
        self._last_observation_at = self._last_progress_at = None
        self._diagnostic_sequence = 0
        self._diagnostic_error = self._last_valid_observation = self._last_read_stage = None
        self._read_recovery_count = self._read_recovery_attempt = 0
        self._skipped_point_count = self._controller_reconnect_count = 0
        self._skipped_point_ids = []
        self._last_recovery_reason = None
        self._readiness = self._frame_bytes = None
        self._checkpoint_error = None
        self._stop, self._pause, self._resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self._started_at = self._started_monotonic = None
        self._finished_at = self._finished_monotonic = None
        self._failure_reason = self._cleanup_reason = None
        self._read_recovery_state = self._read_recovery_stage = None
        self._startup_cancel_reason = None
        self._emit('starting', 'phone_preparing')

        async def run():
            return await _await(operation())
        task = asyncio.create_task(run())
        self._preflight_task = task
        return task

    def _release_aborted_startup(self, task):
        # A timed-out coroutine may swallow cancellation. Keep its lease until
        # it really finishes, and never let an old callback touch a new owner.
        if task is not getattr(self, '_preflight_task', None) or not task.done():
            return
        if not task.cancelled():
            task.exception()
        if self._lease:
            self.registry.release(self._udid, self._lease)
            self._lease = None
        self._preflight_task = None
        self._cleanup_reason = None
        if self._state == 'stopping' or self._reason == 'scan_preflight_cancelled':
            self._emit('stopped', 'scan_preflight_cancelled')

    async def _abort_startup(self, task, reason):
        if task is not getattr(self, '_preflight_task', None):
            return
        self._startup_cancel_reason = reason
        self._stop.set()
        if not task.done() and not task.cancelling():
            task.cancel()
        task.add_done_callback(self._release_aborted_startup)
        await asyncio.wait({task}, timeout=PREFLIGHT_CANCEL_WAIT_SECONDS)
        self._release_aborted_startup(task)
        if task is getattr(self, '_preflight_task', None):
            self._cleanup_reason = 'scan_cleanup_unverified'
            self._emit('needs_attention', reason)

    async def _cancel_startup_request(self, task):
        if task is getattr(self, '_preflight_task', None):
            self._failure_reason = 'scan_preflight_cancelled'
            self._emit('needs_attention', 'scan_preflight_cancelled')
        await self._abort_startup(task, 'scan_preflight_cancelled')

    async def _await_startup(self, task):
        from core.mushroom_session import FinderError
        try:
            done, _ = await asyncio.wait({task}, timeout=PREFLIGHT_TIMEOUT_SECONDS)
            if not done:
                if task is getattr(self, '_preflight_task', None):
                    self._failure_reason = 'scan_preflight_timeout'
                    self._emit('needs_attention', 'scan_preflight_timeout')
                await self._abort_startup(task, 'scan_preflight_timeout')
                raise FinderError('scan_preflight_timeout', 503)
            if task is not getattr(self, '_preflight_task', None) or self._stop.is_set() or task.cancelled():
                raise FinderError('scan_preflight_cancelled', 409)
            return task.result()
        except asyncio.CancelledError:
            await self._cancel_startup_request(task)
            raise
        except Exception as exc:
            if task is getattr(self, '_preflight_task', None) and not self._stop.is_set():
                code = exc.code if isinstance(exc, FinderError) else 'scan_preflight_failed'
                self._failure_reason = code
                self._emit('needs_attention', code)
                await self._abort_startup(task, code)
            if isinstance(exc, FinderError):
                raise
            raise FinderError('scan_preflight_failed', 409) from exc

    def _claim_startup(self, task):
        """Called under lock, before handing a successful preflight to owner I/O."""
        from core.mushroom_session import FinderError
        if task is not getattr(self, '_preflight_task', None) or self._stop.is_set():
            raise FinderError('scan_preflight_cancelled', 409)
        self._preflight_task = None
