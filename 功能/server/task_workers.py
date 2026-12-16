"""Per-workspace executors for persisted jobs. SQLite owns the queued/running claim."""
from concurrent.futures import ThreadPoolExecutor
import logging
import threading


_LOCK = threading.Lock()
_STOPPED = object()
_LOG = logging.getLogger(__name__)


def shutdown_workers(db):
    """Stop accepting work, cancel every waiting queue, then join current jobs."""
    with _LOCK:
        pools = getattr(db, "_task_pools", None) or {}
        db._task_pools = None
    for pool in pools.values():
        pool.shutdown(wait=False, cancel_futures=True)
    for pool in pools.values():
        pool.shutdown(wait=True)


class JobWorkers:
    def __init__(self, name, limit):
        self.name = name
        self.limit = limit

    def submit(self, worker, db, job, *args, refresh=None):
        # A pool can pull a waiting item while shutdown is draining another pool.
        # Also guard the case where submit enqueues but thread startup fails.
        accepted = False

        def run():
            with _LOCK:
                if not accepted or db._task_pools is None:
                    return _STOPPED
            return worker(db, job, *args)

        def finished(future):
            if future.cancelled():
                error = None
            else:
                error = future.exception()
                if error is None and future.result() is not _STOPPED:
                    return
            job_id = job["id"]
            if error is None:
                db.transition_job(job_id, "queued", "cancelled")
            else:
                # The job handlers record expected errors themselves. A crash after
                # claiming may have submitted work, so require reconciliation.
                _LOG.error("%s worker crashed for %s (%s)", self.name, job_id, type(error).__name__)
                if (db.transition_job(job_id, "queued", "failed")
                        or db.transition_job(job_id, "running", "unknown")):
                    db.update_job(job_id, error=f"工作线程异常（{type(error).__name__}），请核对任务结果。")
            if refresh:
                refresh(job)

        with _LOCK:
            if not hasattr(db, "_task_pools"):
                db._task_pools = {}
            pools = db._task_pools
            if pools is None:
                raise RuntimeError("工作台正在关闭")
            if self not in pools:
                pools[self] = ThreadPoolExecutor(max_workers=self.limit, thread_name_prefix=self.name)
            future = pools[self].submit(run)
            accepted = True
            future.add_done_callback(finished)
