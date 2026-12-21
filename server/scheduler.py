"""Background heartbeat watchdog and dead-worker job recovery."""

from __future__ import annotations

import asyncio
import logging
import time

from .config import DEAD_WORKER_REQUEUE_SEC, HEARTBEAT_TIMEOUT_SEC, SCHEDULER_TICK_SEC
from .db import get_conn, log_job_event

logger = logging.getLogger("jobqueue.scheduler")


def run_watchdog_sweep() -> dict[str, int]:
    """Loss of contact does not prove that an AEDT process has stopped."""
    now = time.time()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            offline = conn.execute(
                "UPDATE workers SET status='OFFLINE' WHERE status='ONLINE' AND last_heartbeat<?",
                (now - HEARTBEAT_TIMEOUT_SEC,),
            ).rowcount
            # Only execution-specific contact counts. An idle Worker may have
            # restarted with the same ID while the previous job was running.
            lost = conn.execute(
                """SELECT job_id, assigned_worker_host FROM jobs
                   WHERE status IN ('DISPATCHED','RUNNING','STAGE_OUT')
                     AND COALESCE(contact_at, dispatched_at, 0) < ?""",
                (now - max(DEAD_WORKER_REQUEUE_SEC, HEARTBEAT_TIMEOUT_SEC),),
            ).fetchall()
            for job in lost:
                conn.execute(
                    """UPDATE jobs SET reconcile_from=status, status='RECONCILING', reconcile_at=?
                       WHERE job_id=?""", (now, job["job_id"])
                )
                log_job_event(conn, job["job_id"], "RECONCILING",
                              f"{job['assigned_worker_host']} 上的作业心跳超时，仍保留整机资源，等待原执行回连或管理员核实")
    return {"marked_offline": offline, "reconciling": len(lost), "requeued": 0, "failed": 0}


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
