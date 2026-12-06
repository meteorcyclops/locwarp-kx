"""Supervise passive reads without mistaking cancellation for quiescence."""
import asyncio

READ_CANCEL_GRACE_SECONDS = 1.0


async def bounded_passive_read(service, operation, timeout):
    """Only capture/status reads belong here, never gestures or GPS dispatch.

    A stuck read is reported promptly, but its owner stays alive and retains
    the device lease until the child actually finishes. Stop has its own
    bounded wait; neither deadline nor HTTP cancellation proves quiescence.
    """
    from core.mushroom_session import FinderError, _await

    async def run():
        return await _await(operation())

    task = asyncio.create_task(run())
    interrupted = False
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if done:
            return task.result()
    except asyncio.CancelledError:
        interrupted = True
    if not task.done() and not task.cancelling():
        task.cancel()
    try:
        await asyncio.wait({task}, timeout=READ_CANCEL_GRACE_SECONDS)
    except asyncio.CancelledError:
        interrupted = True
    unresponsive = not task.done()
    if unresponsive:
        service._failure_reason = 'read_operation_unresponsive'
        service._cleanup_reason = 'scan_cleanup_unverified'
        service._last_recovery_reason = 'read_operation_unresponsive'
        service._read_recovery_stage = service._last_read_stage
        service._read_recovery_state = 'failed'
        service._emit('needs_attention', 'read_operation_unresponsive')
        # Do not re-cancel or await the child indefinitely.  A passive read
        # that swallows cancellation is still owned by this service, so hand
        # it to the service-level orphan fence.  The fence keeps the observer
        # context/lease until the child quiesces, while the scan task and HTTP
        # stop path get a bounded terminal result.
        service._retain_orphan_read(task)
    if task.done() and not task.cancelled():
        task.exception()
    if unresponsive:
        raise FinderError('read_operation_unresponsive', 503)
    if interrupted:
        raise asyncio.CancelledError()
    raise TimeoutError()
