"""Tracked background tasks across HTTP loops and sync-route worker threads."""
import asyncio
import inspect
import logging
import os
import threading

logger = logging.getLogger("inew.tasks")
_guard = threading.RLock()
_tasks = set()
_job_tasks = {}
SYNC_WORKER_LIMIT = 4
SYNC_WORKER_QUEUE_LIMIT = 16
_sync_worker_pending = 0
_sync_worker_loop = None
_sync_worker_thread = None
_sync_worker_ready = None
_worker_capacity_gate = None
_worker_capacity_limit = None
_admitted_tasks = 0
_capacity_waiters = set()


class _RemoteTaskHandle:
    """Thread-safe task controls for jobs hosted on the shared sync-route loop."""

    def __init__(self, task, loop):
        self._task = task
        self._loop = loop
        self._done = threading.Event()
        self._lock = threading.Lock()
        self._callbacks = []
        task.add_done_callback(self._finished)

    def _finished(self, task):
        with self._lock:
            callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback(self)
        self._done.set()

    def add_done_callback(self, callback):
        with self._lock:
            if not self._done.is_set():
                self._callbacks.append(callback)
                return
        callback(self)

    def done(self):
        return self._task.done()

    def cancelled(self):
        return self._task.cancelled()

    def cancel(self):
        if self.done():
            return False
        self._loop.call_soon_threadsafe(self._task.cancel)
        return True

    def exception(self):
        if not self._task.done():
            raise asyncio.InvalidStateError("Task is not done")
        return self._task.exception()

    def result(self, timeout=None):
        if not self._done.wait(timeout):
            raise TimeoutError("Background task did not finish before the deadline")
        return self._task.result()

    def wait(self, timeout=None):
        return self._done.wait(timeout)


def _run_sync_worker_loop(loop, ready):
    asyncio.set_event_loop(loop)
    ready.set()
    try:
        loop.run_forever()
    finally:
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()
        asyncio.set_event_loop(None)


def _get_sync_worker_loop():
    global _sync_worker_loop, _sync_worker_thread, _sync_worker_ready
    with _guard:
        if _sync_worker_loop is None or not _sync_worker_thread or not _sync_worker_thread.is_alive():
            loop = asyncio.new_event_loop()
            ready = threading.Event()
            thread = threading.Thread(target=_run_sync_worker_loop, args=(loop, ready),
                                     name="inew-job-workers", daemon=True)
            _sync_worker_loop, _sync_worker_thread, _sync_worker_ready = loop, thread, ready
            thread.start()
        loop, ready = _sync_worker_loop, _sync_worker_ready
    if not ready.wait(5):
        raise RuntimeError("Tác vụ nền chưa khởi động được trong thời hạn cho phép")
    return loop


def _capacity_gate_locked():
    """Return the shared worker semaphore; caller must hold ``_guard``."""
    global _worker_capacity_gate, _worker_capacity_limit
    limit = max(1, int(SYNC_WORKER_LIMIT))
    if (_worker_capacity_gate is None or
            (_worker_capacity_limit != limit and _admitted_tasks == 0)):
        _worker_capacity_gate = threading.BoundedSemaphore(limit)
        _worker_capacity_limit = limit
    return _worker_capacity_gate


def _reserve_task_slot(sync_route):
    """Bound admitted work across ASGI and sync-route event loops."""
    global _admitted_tasks, _sync_worker_pending
    with _guard:
        _capacity_gate_locked()
        if _admitted_tasks >= max(1, int(SYNC_WORKER_LIMIT)) + max(0, int(SYNC_WORKER_QUEUE_LIMIT)):
            return False
        _admitted_tasks += 1
        if sync_route:
            _sync_worker_pending += 1
        return True


def _release_task_slot(sync_route):
    global _admitted_tasks, _sync_worker_pending
    with _guard:
        _admitted_tasks = max(0, _admitted_tasks - 1)
        if sync_route:
            _sync_worker_pending = max(0, _sync_worker_pending - 1)


def _wake_capacity_waiters_locked():
    """Wake loop-owned events without touching them from another thread."""
    for loop, event in tuple(_capacity_waiters):
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            # A loop that has already closed cannot own runnable work; its
            # task's cancellation/finalization path will release admission.
            _capacity_waiters.discard((loop, event))


async def _acquire_worker_slot():
    loop = asyncio.get_running_loop()
    event = asyncio.Event()
    waiter = (loop, event)
    with _guard:
        gate = _capacity_gate_locked()
        if gate.acquire(blocking=False):
            return gate
        _capacity_waiters.add(waiter)
    try:
        while True:
            await event.wait()
            event.clear()
            with _guard:
                if gate.acquire(blocking=False):
                    _capacity_waiters.discard(waiter)
                    return gate
    except BaseException:
        with _guard:
            _capacity_waiters.discard(waiter)
        raise


def _release_worker_slot(gate):
    with _guard:
        gate.release()
        _wake_capacity_waiters_locked()


async def _bounded_work(coro, job_key):
    acquired = False
    try:
        gate = await _acquire_worker_slot()
        acquired = True
        if job_key:
            from app.services import job_registry as registry
            registry.observe(job_key, status="running")
        return await coro
    except asyncio.CancelledError:
        # A job can be cancelled while still waiting for the shared worker
        # semaphore. In that case its work coroutine never started, so close
        # it explicitly to avoid leaking an un-awaited coroutine object.
        if not acquired:
            coro.close()
        raise
    finally:
        if acquired:
            _release_worker_slot(gate)


def _create_sync_task(loop, coro, job_key):
    scheduled = asyncio.run_coroutine_threadsafe(_create_sync_task_in_loop(coro, job_key), loop)
    try:
        return _RemoteTaskHandle(scheduled.result(timeout=5), loop)
    except BaseException:
        scheduled.cancel()
        coro.close()
        raise


async def _create_sync_task_in_loop(coro, job_key):
    return asyncio.create_task(coro, name="inew-managed-job")


async def _managed(coro, job_key):
    from app.services import job_registry as registry
    worker = asyncio.create_task(coro)

    async def monitor():
        while not worker.done():
            if registry.heartbeat(job_key):
                worker.cancel()
                return
            await asyncio.sleep(2)

    watcher = asyncio.create_task(monitor())
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        worker.cancel()
        # Keep ownership while real subprocess/thread guards finish cleanup.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        state = registry.get(job_key)
        registry.observe(job_key, status="cancelled" if state and state["cancel_requested"] else "interrupted",
                         error="Đã dừng xử lý; các đầu ra hoàn tất được giữ lại")
        raise
    except Exception as exc:
        registry.observe(job_key, status="failed", error=str(exc))
        raise
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        state = registry.get(job_key)
        if state and state["status"] in registry.ACTIVE:
            # Only the original implementation may confirm successful output.
            registry.observe(job_key, status="interrupted", error="Tác vụ đã dừng; chưa có xác nhận hoàn tất từ hệ thống gốc")


def _close_unstarted_coroutine(coro):
    """Close work whose scheduled wrapper was cancelled before it ran."""
    try:
        if inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
            coro.close()
    except (AttributeError, RuntimeError):
        pass


def _finish_task_slot(sync_route, work):
    _close_unstarted_coroutine(work)
    _release_task_slot(sync_route)


def _remember(task, job_key=None, on_done=None):
    with _guard:
        _tasks.add(task)
        if job_key:
            _job_tasks[job_key] = task

    def finished(done):
        with _guard:
            _tasks.discard(done)
            if job_key and _job_tasks.get(job_key) is done:
                _job_tasks.pop(job_key, None)
        if not done.cancelled():
            error = done.exception()
            if error:
                logger.error("Background task failed: %s", error)
        elif job_key:
            # Cancellation can land before the scheduled wrapper starts. In
            # that case _managed never got a chance to release durable owner
            # state, so close the unstarted coroutine and terminalize it here.
            try:
                from app.services import job_registry as registry
                state = registry.get(job_key)
                if state and state["status"] in registry.ACTIVE:
                    registry.observe(
                        job_key,
                        status="cancelled" if state["cancel_requested"] else "interrupted",
                        error="Tác vụ bị dừng trước khi bắt đầu xử lý",
                    )
            except Exception:
                logger.exception("Could not clean up cancelled managed task %s", job_key)
        if on_done:
            on_done()

    task.add_done_callback(finished)
    return task


def spawn(coro, *, job_key=None, resume=False, claimed=False):
    """Schedule work under one bounded admission and concurrency budget.

    Sync routes use a shared worker loop, while async routes remain on their
    owning loop. Both lanes share the same capacity gate and admission counter.
    """
    try:
        loop = asyncio.get_running_loop()
        sync_route = False
    except RuntimeError:
        loop = None
        sync_route = True

    original_coro = coro
    prior_state = None
    registry = None
    if job_key:
        from app.services import job_registry as registry
        prior_state = registry.get(job_key)

    if not _reserve_task_slot(sync_route):
        coro.close()
        if job_key and prior_state:
            owned_reservation = prior_state.get("reservation_pid") == os.getpid()
            if claimed or owned_reservation:
                registry.rollback_claim(job_key, prior_state)
        raise RuntimeError("Hàng đợi tác vụ nền đã đầy; hãy đợi lượt hiện tại hoàn tất rồi thử lại")

    if job_key:
        try:
            if not claimed:
                registry.claim(job_key, resume=resume)
        except BaseException:
            coro.close()
            _release_task_slot(sync_route)
            raise
        try:
            registry.observe(job_key, status="queued")
        except Exception:
            logger.exception("Could not mark managed task as queued: %s", job_key)

    async def scheduled_work(work=coro):
        bounded = _bounded_work(work, job_key)
        if job_key:
            return await _managed(bounded, job_key)
        return await bounded

    coro = scheduled_work()

    if sync_route:
        try:
            loop = _get_sync_worker_loop()
            handle = _create_sync_task(loop, coro, job_key)
            return _remember(handle, job_key, lambda: _finish_task_slot(True, original_coro))
        except BaseException:
            _release_task_slot(True)
            coro.close()
            _close_unstarted_coroutine(original_coro)
            if job_key:
                registry.rollback_claim(job_key, prior_state)
            raise
    try:
        return _remember(loop.create_task(coro), job_key, lambda: _finish_task_slot(False, original_coro))
    except BaseException:
        _release_task_slot(False)
        coro.close()
        _close_unstarted_coroutine(original_coro)
        if job_key:
            registry.rollback_claim(job_key, prior_state)
        raise


def cancel_local(job_key):
    with _guard:
        task = _job_tasks.get(job_key)
    if task and not task.done():
        if isinstance(task, _RemoteTaskHandle):
            task.cancel()
        else:
            task.get_loop().call_soon_threadsafe(task.cancel)
        return True
    return False


async def shutdown_tasks(timeout=25):
    with _guard:
        current = [task for task in _tasks if not task.done()]
    for task in current:
        if isinstance(task, _RemoteTaskHandle):
            task.cancel()
        else:
            task.get_loop().call_soon_threadsafe(task.cancel)
    deadline = asyncio.get_running_loop().time()+timeout
    while any(not task.done() for task in current) and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(.1)
    remaining = sum(not task.done() for task in current)
    if remaining:
        logger.warning("%d workers still cleaning up; ownership retained until workers stop", remaining)
    return remaining


def close_sync_worker_loop(timeout=5):
    """Stop the shared loop after all queued and active jobs have drained."""
    global _sync_worker_loop, _sync_worker_thread, _sync_worker_ready
    with _guard:
        loop, thread = _sync_worker_loop, _sync_worker_thread
        if not loop or not thread:
            return True
        if _sync_worker_pending:
            return False
        loop.call_soon_threadsafe(loop.stop)
    thread.join(max(0.0, timeout))
    if thread.is_alive():
        return False
    with _guard:
        if _sync_worker_thread is thread:
            _sync_worker_loop = _sync_worker_thread = _sync_worker_ready = None
    return True


async def registry_worker_loop():
    from app.services import job_registry as registry
    while True:
        try:
            await reconcile_job_registry_once()
        except Exception:
            logger.exception("Job ownership recovery failed")
        await asyncio.sleep(10)


async def reconcile_job_registry_once():
    """Reconcile durable job state away from request handlers.

    The Jobs page is polled frequently. Keeping filesystem history scans and
    ownership recovery here makes reads cheap. Legacy history is synchronized
    once during application startup; live durable jobs are already written to
    the registry by their owners.
    """
    from app.services import job_registry as registry

    await asyncio.to_thread(registry.recover_dead_owners)
    await asyncio.to_thread(registry.recover_source_states)
    if registry.history_sync_due(60):
        from app.database import SessionLocal

        def sync_legacy_history():
            with SessionLocal() as db:
                return registry.sync_history(db)

        await asyncio.to_thread(sync_legacy_history)
        registry.mark_history_sync_completed()


async def run_blocking(function, *args, **kwargs):
    """Cancellation waits for real synchronous work, retaining its job ownership."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise
