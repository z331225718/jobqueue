"""Background heartbeat watchdog and dead-worker job recovery."""

from __future__ import annotations

import asyncio
import logging
import time

from .config import DEAD_WORKER_REQUEUE_SEC, HEARTBEAT_TIMEOUT_SEC, SCHEDULER_TICK_SEC
from .db import get_conn, log_job_event, recompute_worker_allocations

logger = logging.getLogger("jobqueue.scheduler")


def run_watchdog_sweep() -> dict[str, int]:
    """Check worker heartbeats and requeue/fail orphaned jobs from dead nodes."""
    now = time.time()
    marked_offline = 0
    requeued = 0
    failed = 0

    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            stale_workers = conn.execute(
                """
                SELECT worker_id, hostname, last_heartbeat
                FROM workers
                WHERE status = 'ONLINE' AND (? - last_heartbeat) > ?
                """,
                (now, HEARTBEAT_TIMEOUT_SEC),
            ).fetchall()

            for w in stale_workers:
                conn.execute("UPDATE workers SET status = 'OFFLINE' WHERE worker_id = ?", (w["worker_id"],))
                marked_offline += 1
                logger.warning("Worker %s (%s) marked OFFLINE (heartbeat timeout)", w["hostname"], w["worker_id"])

            orphaned_jobs = conn.execute(
                """
                SELECT j.job_id, j.assigned_worker_id, j.assigned_worker_host,
                       j.retry_count, j.max_retries, j.cancel_requested, w.last_heartbeat
                FROM jobs j
                JOIN workers w ON j.assigned_worker_id = w.worker_id
                WHERE j.status IN ('DISPATCHED', 'RUNNING', 'STAGE_OUT')
                  AND w.status = 'OFFLINE'
                  AND (? - w.last_heartbeat) > ?
                """,
                (now, DEAD_WORKER_REQUEUE_SEC),
            ).fetchall()

            affected_workers: set[str] = set()
            for j in orphaned_jobs:
                jid = int(j["job_id"])
                wid = str(j["assigned_worker_id"])
                affected_workers.add(wid)
                if j["cancel_requested"]:
                    conn.execute(
                        """
                        UPDATE jobs SET
                            status = 'CANCELLED',
                            error_message = 'Compute node went offline after cancel request',
                            finished_at = ?
                        WHERE job_id = ?
                        """,
                        (now, jid),
                    )
                    log_job_event(conn, jid, "CANCELLED", f"Worker {j['assigned_worker_host']} offline")
                elif int(j["retry_count"]) < int(j["max_retries"]):
                    conn.execute(
                        """
                        UPDATE jobs SET
                            status = 'QUEUED',
                            assigned_worker_id = NULL,
                            assigned_worker_host = NULL,
                            dispatched_at = NULL,
                            started_at = NULL,
                            retry_count = retry_count + 1
                        WHERE job_id = ?
                        """,
                        (jid,),
                    )
                    log_job_event(
                        conn,
                        jid,
                        "NODE_LOST_REQUEUED",
                        f"Compute node {j['assigned_worker_host']} lost heartbeat; job re-queued",
                    )
                    requeued += 1
                else:
                    conn.execute(
                        """
                        UPDATE jobs SET
                            status = 'FAILED',
                            error_message = ?,
                            finished_at = ?
                        WHERE job_id = ?
                        """,
                        (f"Compute node {j['assigned_worker_host']} lost heartbeat", now, jid),
                    )
                    log_job_event(conn, jid, "FAILED", f"Compute node {j['assigned_worker_host']} lost heartbeat")
                    failed += 1

            for wid in affected_workers:
                recompute_worker_allocations(conn, wid)

            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    return {"marked_offline": marked_offline, "requeued": requeued, "failed": failed}


async def watchdog_loop(stop_event: asyncio.Event) -> None:
    """Periodic watchdog task running inside FastAPI lifespan."""
    while not stop_event.is_set():
        try:
            run_watchdog_sweep()
        except Exception as exc:
            logger.exception("Watchdog sweep error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=SCHEDULER_TICK_SEC)
        except asyncio.TimeoutError:
            pass
