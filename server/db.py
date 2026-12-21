"""SQLite WAL persistence, atomic job leasing, and cluster state queries."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import placement, via_receipt
from .config import DB_PATH, HEARTBEAT_TIMEOUT_SEC, QUEUE_PRIORITY, ensure_directories

ACTIVE_ALLOC_STATUSES = ("DISPATCHED", "RUNNING", "STAGE_OUT", "RECONCILING")
TERMINAL_STATUSES = ("SUCCEEDED", "FAILED", "CANCELLED")


class DispatchConflict(ValueError):
    """The submitted execution no longer owns the job or node."""


class RegistrationRequired(LookupError):
    """Ask a polling Worker for a fresh capability report."""


def _connect() -> sqlite3.Connection:
    ensure_directories()
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Create schema if missing and seed job IDs starting at 1001."""
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS workers (
                worker_id TEXT PRIMARY KEY,
                hostname TEXT NOT NULL,
                ip_address TEXT NOT NULL,
                os_info TEXT NOT NULL DEFAULT 'Windows',
                cpu_cores INTEGER NOT NULL,
                total_ram_gb REAL NOT NULL,
                free_ram_gb REAL NOT NULL DEFAULT 0.0,
                scratch_root TEXT NOT NULL DEFAULT '',
                scratch_free_gb REAL NOT NULL DEFAULT 0.0,
                solvers_json TEXT NOT NULL DEFAULT '{}',
                tags_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'ONLINE',
                allocated_cores INTEGER NOT NULL DEFAULT 0,
                allocated_ram_gb REAL NOT NULL DEFAULT 0.0,
                last_heartbeat REAL NOT NULL,
                registered_at REAL NOT NULL,
                cleaned_jobs_count INTEGER NOT NULL DEFAULT 0,
                last_cleanup_path TEXT NOT NULL DEFAULT '',
                last_cleanup_at REAL
            );

            CREATE TABLE IF NOT EXISTS jobs (
                job_id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_name TEXT NOT NULL,
                submit_user TEXT NOT NULL,
                operator_host TEXT NOT NULL DEFAULT '',
                operator_dir TEXT NOT NULL DEFAULT '',
                submit_mode TEXT NOT NULL DEFAULT 'upload',
                queue TEXT NOT NULL DEFAULT 'normal',
                priority INTEGER NOT NULL DEFAULT 50,
                solver TEXT NOT NULL,
                solver_mode TEXT NOT NULL DEFAULT 'auto',
                entry_file TEXT NOT NULL,
                extra_args TEXT NOT NULL DEFAULT '',
                req_cores INTEGER NOT NULL DEFAULT 2,
                req_ram_gb REAL NOT NULL DEFAULT 4.0,
                target_host TEXT NOT NULL DEFAULT '',
                return_mode TEXT NOT NULL DEFAULT 'outputs_only',
                timeout_sec INTEGER NOT NULL DEFAULT 3600,
                status TEXT NOT NULL DEFAULT 'QUEUED',
                return_status TEXT NOT NULL DEFAULT 'PENDING',
                assigned_worker_id TEXT,
                assigned_worker_host TEXT,
                input_zip_path TEXT NOT NULL DEFAULT '',
                input_manifest_json TEXT NOT NULL DEFAULT '{}',
                result_zip_path TEXT NOT NULL DEFAULT '',
                returned_files_json TEXT NOT NULL DEFAULT '[]',
                exit_code INTEGER,
                error_message TEXT NOT NULL DEFAULT '',
                cleanup_verified INTEGER NOT NULL DEFAULT 0,
                cleanup_detail TEXT NOT NULL DEFAULT '',
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                retry_count INTEGER NOT NULL DEFAULT 0,
                max_retries INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                dispatched_at REAL,
                started_at REAL,
                finished_at REAL,
                returned_at REAL
            );

            CREATE TABLE IF NOT EXISTS job_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                ts REAL NOT NULL,
                stream TEXT NOT NULL DEFAULT 'stdout',
                line TEXT NOT NULL,
                FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS job_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                ts REAL NOT NULL,
                event TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                api_token TEXT NOT NULL UNIQUE,
                default_operator_host TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                last_login_at REAL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                user_agent TEXT NOT NULL DEFAULT '',
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_status_prio ON jobs(status, priority DESC, created_at ASC);
            CREATE INDEX IF NOT EXISTS idx_jobs_name_id ON jobs(job_name, job_id);
            CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs(job_id, id);
            CREATE INDEX IF NOT EXISTS idx_job_events_job_id ON job_events(job_id, id);
            CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);
            """
        )
        # Existing installations have a NOT NULL free_ram_gb but no sample times.
        # Only an actual resource report (not job logs or leases) refreshes a sample.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(workers)")}
        for name, sql_type in (
            ("physical_cores", "INTEGER"),
            ("logical_cores", "INTEGER"),
            ("cpu_usage_percent", "REAL"),
            ("cpu_sample_at", "REAL"),
            ("ram_sample_at", "REAL"),
            ("disk_sample_at", "REAL"),
            ("poll_at", "REAL"),
            ("busy_since", "REAL"),
            ("protocol", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if name not in columns:
                conn.execute(f"ALTER TABLE workers ADD COLUMN {name} {sql_type}")
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
        for name, sql_type in (
            ("preferred_host", "TEXT NOT NULL DEFAULT ''"),
            ("solver_version", "TEXT NOT NULL DEFAULT ''"),
            ("blocked_worker_id", "TEXT NOT NULL DEFAULT ''"),
            ("blocked_until", "REAL"),
            ("execution_id", "TEXT NOT NULL DEFAULT ''"),
            ("contact_at", "REAL"),
            ("reconcile_from", "TEXT"),
            ("reconcile_at", "REAL"),
        ):
            if name not in columns:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {sql_type}")
        conn.execute(
            """UPDATE jobs SET contact_at=? WHERE contact_at IS NULL
               AND status IN ('DISPATCHED','RUNNING','STAGE_OUT')""", (time.time(),)
        )

        # Seed job_id sequence to start at 1001 for an authentic LSF look
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='jobs'").fetchone()
        if row is None:
            conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('jobs', 1000)")
        elif row["seq"] < 1000:
            conn.execute("UPDATE sqlite_sequence SET seq = 1000 WHERE name='jobs'")

        # Seed default admin account if users table is empty
        user_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
        if user_cnt == 0:
            from .auth import generate_api_token, hash_password

            admin_user = os.environ.get("JOBQUEUE_ADMIN_USER", "admin").strip() or "admin"
            admin_pass = os.environ.get("JOBQUEUE_ADMIN_PASS", "admin123")
            conn.execute(
                """
                INSERT INTO users (
                    username, display_name, password_hash, role, api_token,
                    default_operator_host, is_active, created_at
                ) VALUES (?, ?, ?, 'admin', ?, '', 1, ?)
                """,
                (admin_user, "系统管理员", hash_password(admin_pass), generate_api_token(), time.time()),
            )


def _machine_cores(worker: dict[str, Any]) -> int:
    # cpu_cores may be a user-provided scheduling quota.
    return worker["physical_cores"] or worker["logical_cores"] or worker["cpu_cores"]


def _decode_worker(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["solvers"] = json.loads(d.pop("solvers_json") or "{}")
    d["tags"] = json.loads(d.pop("tags_json") or "[]")
    cutoff = time.time() - HEARTBEAT_TIMEOUT_SEC
    offline = d["status"] == "OFFLINE"
    if offline or (d["cpu_sample_at"] or 0) < cutoff:
        d["cpu_usage_percent"] = None
    total = d["total_ram_gb"]
    used = None
    if not offline and (d["ram_sample_at"] or 0) >= cutoff and total > 0 and 0 <= d["free_ram_gb"] <= total:
        used = round(total - d["free_ram_gb"], 2)
    d["ram_used_gb"] = used
    d["ram_usage_percent"] = round(100 * used / total, 2) if used is not None else None

    # OS usage already includes running jobs. Subtracting reservations again
    # from idle capacity would count the same work twice.
    machine_cores = _machine_cores(d)
    capacity = min(machine_cores, d["cpu_cores"])
    d["core_capacity"] = capacity
    d["ram_reserve_gb"] = placement.ram_reserve_gb(d)
    d["dispatch_ram_gb"] = None if used is None else (
        max(0, round(d["free_ram_gb"] - d["ram_reserve_gb"], 3))
        if d["status"] == "ONLINE" and not d["allocated_cores"] else 0
    )
    if (d["disk_sample_at"] or 0) < cutoff:
        d["scratch_free_gb"] = 0.0
    d["available_cores"] = None
    if d["status"] == "DRAINED":
        d["available_cores"] = 0
    elif d["cpu_usage_percent"] is not None:
        idle = int(machine_cores * (100 - d["cpu_usage_percent"]) / 100)
        d["available_cores"] = min(idle, max(0, capacity - d["allocated_cores"]))
    return d


def _decode_job(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    # The attempt token is furnished only to the Worker that won the lease.
    d.pop("execution_id", None)
    d["input_manifest"] = json.loads(d.pop("input_manifest_json") or "{}")
    d["returned_files"] = json.loads(d.pop("returned_files_json") or "[]")
    d["cleanup_verified"] = bool(d["cleanup_verified"])
    d["cancel_requested"] = bool(d["cancel_requested"])
    return d


def recompute_worker_allocations(conn: sqlite3.Connection, worker_id: str | None = None) -> None:
    """Recompute worker allocated_cores and allocated_ram_gb from active jobs to prevent drift."""
    if worker_id:
        worker_ids = [worker_id]
    else:
        worker_ids = [r["worker_id"] for r in conn.execute("SELECT worker_id FROM workers").fetchall()]

    for wid in worker_ids:
        agg = conn.execute(
            """
            SELECT
                COALESCE(SUM(req_cores), 0) AS cores,
                COALESCE(SUM(req_ram_gb), 0.0) AS ram
            FROM jobs
            WHERE assigned_worker_id = ?
              AND status IN ('DISPATCHED', 'RUNNING', 'STAGE_OUT', 'RECONCILING')
            """,
            (wid,),
        ).fetchone()
        conn.execute(
            "UPDATE workers SET allocated_cores = ?, allocated_ram_gb = ? WHERE worker_id = ?",
            (int(agg["cores"]), float(agg["ram"]), wid),
        )


def log_job_event(conn: sqlite3.Connection, job_id: int, event: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO job_events(job_id, ts, event, detail) VALUES (?, ?, ?, ?)",
        (job_id, time.time(), event, detail),
    )


def upsert_worker_register(payload: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    wid = str(payload["worker_id"])
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT * FROM workers WHERE worker_id = ?",
                (wid,),
            ).fetchone()
            host = payload["hostname"].strip().lower()
            if not host or not wid.strip():
                raise DispatchConflict("节点名与 Worker ID 不能为空")
            if existing and existing["hostname"].strip().lower() != host:
                raise DispatchConflict("Worker ID 已被其他主机使用")
            duplicate = conn.execute(
                "SELECT worker_id FROM workers WHERE lower(trim(hostname))=? AND worker_id<>?",
                (host, wid),
            ).fetchone()
            if duplicate:
                raise DispatchConflict(f"同一主机已注册为 {duplicate['worker_id']}，请使用原 ID 或移除空闲旧节点")
            status = "DRAINED" if (existing and existing["status"] == "DRAINED") else "ONLINE"
            cleaned_count = existing["cleaned_jobs_count"] if existing else 0
            last_cleanup_path = existing["last_cleanup_path"] if existing else ""
            last_cleanup_at = existing["last_cleanup_at"] if existing else None

            conn.execute(
                """
                INSERT INTO workers (
                    worker_id, hostname, ip_address, os_info, cpu_cores, total_ram_gb,
                    free_ram_gb, scratch_root, scratch_free_gb, solvers_json, tags_json,
                    status, allocated_cores, allocated_ram_gb, last_heartbeat, registered_at,
                    cleaned_jobs_count, last_cleanup_path, last_cleanup_at,
                    physical_cores, logical_cores, cpu_usage_percent, cpu_sample_at, ram_sample_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0.0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    hostname = excluded.hostname,
                    ip_address = excluded.ip_address,
                    os_info = excluded.os_info,
                    cpu_cores = excluded.cpu_cores,
                    physical_cores = excluded.physical_cores,
                    logical_cores = excluded.logical_cores,
                    cpu_usage_percent = excluded.cpu_usage_percent,
                    cpu_sample_at = excluded.cpu_sample_at,
                    ram_sample_at = excluded.ram_sample_at,
                    total_ram_gb = excluded.total_ram_gb,
                    free_ram_gb = excluded.free_ram_gb,
                    scratch_root = excluded.scratch_root,
                    scratch_free_gb = excluded.scratch_free_gb,
                    solvers_json = excluded.solvers_json,
                    tags_json = excluded.tags_json,
                    status = ?,
                    last_heartbeat = excluded.last_heartbeat
                """,
                (
                    wid,
                    host,
                    payload.get("ip_address", "unknown"),
                    payload.get("os_info", "Windows"),
                    int(payload["cpu_cores"]),
                    float(payload["total_ram_gb"]),
                    float(payload.get("free_ram_gb") or 0),
                    payload.get("scratch_root", ""),
                    float(payload.get("scratch_free_gb", 0.0)),
                    json.dumps(payload.get("solvers", {}), ensure_ascii=False),
                    json.dumps(payload.get("tags", []), ensure_ascii=False),
                    status,
                    now,
                    now,
                    cleaned_count,
                    last_cleanup_path,
                    last_cleanup_at,
                    payload.get("physical_cores"),
                    payload.get("logical_cores"),
                    payload.get("cpu_usage_percent"),
                    now if payload.get("cpu_usage_percent") is not None else None,
                    now if payload.get("free_ram_gb") is not None else None,
                    status,
                ),
            )
            conn.execute(
                "UPDATE workers SET protocol=?, poll_at=NULL, disk_sample_at=?, busy_since=? WHERE worker_id=?",
                (payload.get("protocol", 1), now if "scratch_free_gb" in payload else None,
                 now if (payload.get("cpu_usage_percent") or 0) >= 90 else None, wid),
            )
            recompute_worker_allocations(conn, wid)
            row = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (wid,)).fetchone()
            conn.execute("COMMIT")
            return _decode_worker(row)  # type: ignore[return-value]
        except Exception:
            conn.execute("ROLLBACK")
            raise


def update_worker_heartbeat(worker_id: str, payload: dict[str, Any]) -> tuple[dict[str, Any], bool] | None:
    """Update machine metrics and acknowledge only the execution explicitly reported."""
    now = time.time()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
            if existing is None:
                conn.execute("ROLLBACK")
                return None
            cancel_requested = False
            if payload.get("job_id") and payload.get("execution_id"):
                contact = _record_job_contact(conn, payload["job_id"], payload["execution_id"], worker_id)
                if contact is None:
                    raise DispatchConflict("作业已不存在")
                cancel_requested = bool(contact[0]["cancel_requested"])
            new_status = "DRAINED" if existing["status"] == "DRAINED" else "ONLINE"
            cpu_at = existing["cpu_sample_at"]
            ram_at = existing["ram_sample_at"]
            busy_since = existing["busy_since"]
            if "cpu_usage_percent" in payload:
                if (payload["cpu_usage_percent"] or 0) < 90:
                    busy_since = None
                elif not busy_since or (cpu_at or 0) < now - HEARTBEAT_TIMEOUT_SEC:
                    busy_since = now
                cpu_at = now if payload["cpu_usage_percent"] is not None else None
            if "free_ram_gb" in payload:
                ram_at = now if payload["free_ram_gb"] is not None else None
            elif payload.get("total_ram_gb") not in (None, existing["total_ram_gb"]):
                ram_at = None  # A new capacity cannot be paired with an older free-memory sample.
            solvers_json = (
                json.dumps(payload["solvers"], ensure_ascii=False)
                if "solvers" in payload and payload["solvers"] is not None
                else existing["solvers_json"]
            )
            conn.execute(
                """
                UPDATE workers SET
                    cpu_usage_percent = ?, cpu_sample_at = ?, ram_sample_at = ?,
                    total_ram_gb = COALESCE(?, total_ram_gb),
                    free_ram_gb = COALESCE(?, free_ram_gb),
                    scratch_free_gb = COALESCE(?, scratch_free_gb),
                    disk_sample_at = ?, busy_since = ?,
                    ip_address = COALESCE(?, ip_address),
                    solvers_json = ?,
                    status = ?,
                    last_heartbeat = ?
                WHERE worker_id = ?
                """,
                (
                    payload.get("cpu_usage_percent", existing["cpu_usage_percent"]),
                    cpu_at,
                    ram_at,
                    payload.get("total_ram_gb"),
                    payload.get("free_ram_gb"),
                    payload.get("scratch_free_gb"),
                    now if payload.get("scratch_free_gb") is not None else existing["disk_sample_at"],
                    busy_since,
                    payload.get("ip_address"),
                    solvers_json,
                    new_status,
                    now,
                    worker_id,
                ),
            )
            row = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
            conn.execute("COMMIT")
            return _decode_worker(row), cancel_requested
        except Exception:
            conn.execute("ROLLBACK")
            raise


def set_worker_drain(worker_id: str, drained: bool) -> dict[str, Any] | None:
    now = time.time()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
            if existing is None:
                conn.execute("ROLLBACK")
                return None
            if drained:
                new_status = "DRAINED"
            else:
                # Restore ONLINE only if heartbeat is fresh, else OFFLINE until next heartbeat
                new_status = "ONLINE" if (now - float(existing["last_heartbeat"])) <= 25.0 else "OFFLINE"
            conn.execute("UPDATE workers SET status = ? WHERE worker_id = ?", (new_status, worker_id))
            row = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
            conn.execute("COMMIT")
            return _decode_worker(row)
        except Exception:
            conn.execute("ROLLBACK")
            raise


def delete_worker(worker_id: str) -> bool:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            active = conn.execute(
                "SELECT COUNT(*) AS cnt FROM jobs WHERE assigned_worker_id = ? AND status IN ('DISPATCHED', 'RUNNING', 'STAGE_OUT', 'RECONCILING')",
                (worker_id,),
            ).fetchone()["cnt"]
            if active > 0:
                raise ValueError("Cannot remove worker while it has active running jobs.")
            cur = conn.execute("DELETE FROM workers WHERE worker_id = ?", (worker_id,))
            conn.execute("COMMIT")
            return cur.rowcount > 0
        except Exception:
            conn.execute("ROLLBACK")
            raise


def list_workers() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _workers(conn)


def create_job(
    *,
    job_name: str,
    submit_user: str,
    operator_host: str,
    operator_dir: str,
    submit_mode: str,
    queue: str,
    solver: str,
    solver_mode: str,
    entry_file: str,
    extra_args: str,
    req_cores: int,
    req_ram_gb: float,
    target_host: str,
    return_mode: str,
    timeout_sec: int,
    preferred_host: str = "",
    solver_version: str = "",
) -> dict[str, Any]:
    now = time.time()
    prio = QUEUE_PRIORITY.get(queue, 50)
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                INSERT INTO jobs (
                    job_name, submit_user, operator_host, operator_dir, submit_mode,
                    queue, priority, solver, solver_mode, entry_file, extra_args,
                    req_cores, req_ram_gb, target_host, return_mode, timeout_sec,
                    status, return_status, created_at, preferred_host, solver_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', 'PENDING', ?, ?, ?)
                """,
                (
                    job_name,
                    submit_user,
                    operator_host,
                    operator_dir,
                    submit_mode,
                    queue,
                    prio,
                    solver,
                    solver_mode,
                    entry_file,
                    extra_args,
                    max(1, int(req_cores)),
                    max(0.5, float(req_ram_gb)),
                    target_host.strip(),
                    return_mode,
                    max(10, int(timeout_sec)),
                    now,
                    preferred_host.strip(),
                    solver_version.strip(),
                ),
            )
            job_id = int(cur.lastrowid)
            log_job_event(
                conn,
                job_id,
                "SUBMITTED",
                f"Submitted by {submit_user}@{operator_host or 'web'} via {submit_mode} ({solver}/{solver_mode}, {req_cores}C/{req_ram_gb}GB)",
            )
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            conn.execute("COMMIT")
            return _decode_job(row)  # type: ignore[return-value]
        except Exception:
            conn.execute("ROLLBACK")
            raise


def fail_input_package(job_id: int, detail: str) -> None:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            changed = conn.execute(
                """UPDATE jobs SET status='FAILED', exit_code=-1, error_message=?, finished_at=?,
                   cleanup_verified=1, cleanup_detail='Never dispatched to compute node'
                   WHERE job_id=? AND status='QUEUED' AND input_zip_path=''""",
                (detail, time.time(), job_id),
            )
            if changed.rowcount:
                log_job_event(conn, job_id, "FAILED", f"输入准备失败 · {detail}")


def set_job_input_package(job_id: int, input_zip_path: str, input_manifest: dict[str, Any]) -> None:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            job = conn.execute("SELECT solver, entry_file FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if not input_manifest or not Path(input_zip_path).is_file():
                raise ValueError("输入包为空或不存在")
            if job["solver"] != "custom" and job["entry_file"] not in input_manifest:
                key = Path(job["entry_file"]).as_posix().casefold()
                candidates = [p for p in input_manifest if p.casefold() == key]
                if len(candidates) != 1:
                    raise ValueError("输入包中缺少唯一入口文件")
                conn.execute("UPDATE jobs SET entry_file=? WHERE job_id=? AND input_zip_path=''", (candidates[0], job_id))
            conn.execute(
                "UPDATE jobs SET input_zip_path = ?, input_manifest_json = ? WHERE job_id = ? AND status='QUEUED' AND input_zip_path=''",
                (input_zip_path, json.dumps(input_manifest, ensure_ascii=False), job_id),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _active_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        """SELECT job_id, assigned_worker_id, assigned_worker_host, submit_user, solver, solver_mode
           FROM jobs WHERE status IN ('DISPATCHED', 'RUNNING', 'STAGE_OUT', 'RECONCILING')"""
    )]


def _workers(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    # Older databases can contain multiple IDs for one machine. Show and
    # schedule only the registration that is currently responsible for it.
    rows = conn.execute("""
        SELECT * FROM workers
        ORDER BY (allocated_cores > 0) DESC, (status='DRAINED') DESC, last_heartbeat DESC, worker_id
    """)
    nodes: dict[str, dict[str, Any]] = {}
    for row in rows:
        worker = _decode_worker(row)
        if worker:
            nodes.setdefault(worker["hostname"].strip().casefold(), worker)
    return sorted(nodes.values(), key=lambda w: (w["status"] != "ONLINE", w["hostname"]))


def lease_job_for_worker(worker_id: str, protocol: int = 1) -> dict[str, Any] | None:
    """Choose globally, commit only the caller's match under the SQLite writer lock."""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            now = time.time()
            worker = conn.execute("SELECT * FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
            if worker is None or worker["protocol"] < protocol:
                raise RegistrationRequired(worker_id)
            if worker["status"] != "ONLINE" or worker["protocol"] != protocol:
                return None
            # Polling never makes a missing hardware report fresh.
            conn.execute("UPDATE workers SET poll_at=? WHERE worker_id=?", (now, worker_id))
            waiting = [_decode_job(row) for row in conn.execute(
                "SELECT * FROM jobs WHERE status='QUEUED' AND cancel_requested=0 AND input_zip_path<>''"
            )]
            if not waiting:
                return None
            nodes = _workers(conn)
            picks = placement.plan(waiting, nodes, _active_jobs(conn), now)
            chosen = next((job for job in waiting if picks.get(job["job_id"]) == worker_id), None)
            if chosen is None:
                return None

            jid = chosen["job_id"]
            execution_id = secrets.token_hex(16) if protocol >= 2 else ""
            try:
                scratch = placement.scratch_required_gb(chosen)
            except OSError:
                return None
            conn.execute(
                """UPDATE jobs SET status='DISPATCHED', assigned_worker_id=?, assigned_worker_host=?,
                       dispatched_at=?, execution_id=?, contact_at=?, blocked_worker_id='', blocked_until=NULL
                   WHERE job_id=? AND status='QUEUED' AND cancel_requested=0""",
                (worker_id, worker["hostname"], now, execution_id, now, jid),
            )
            recompute_worker_allocations(conn, worker_id)
            node = next(w for w in nodes if w["worker_id"] == worker_id)
            reason = "严格指定" if chosen["target_host"] else "自动选机"
            if chosen["preferred_host"]:
                preferred = chosen["preferred_host"].casefold()
                reason = "偏好主机" if preferred in (worker_id.casefold(), worker["hostname"].casefold()) else "偏好主机不可用或已分配，自动改派"
            log_job_event(conn, jid, "DISPATCHED", (
                f"{reason} · {worker['hostname']} · 整机独占 · "
                f"可派 {node['core_capacity']} 核 / {node['dispatch_ram_gb']:g} GB"
            ))
            result = _decode_job(conn.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone())
            result.update(execution_id=execution_id, ram_reserve_gb=node["ram_reserve_gb"],
                          worker_core_limit=node["core_capacity"], scratch_required_gb=scratch)
            return result


def _assert_attempt(row: sqlite3.Row, execution_id: str, worker_id: str | None = None) -> str:
    if (row["status"] not in ACTIVE_ALLOC_STATUSES or row["execution_id"] != execution_id
            or (worker_id is not None and row["assigned_worker_id"] != worker_id)):
        raise DispatchConflict("执行编号、执行节点或任务状态已变化")
    return row["reconcile_from"] if row["status"] == "RECONCILING" else row["status"]


def _resume(conn: sqlite3.Connection, row: sqlite3.Row, phase: str) -> None:
    if row["status"] == "RECONCILING":
        log_job_event(conn, row["job_id"], "RECONNECTED", "原执行重新连接")
    conn.execute(
        "UPDATE jobs SET status=?, reconcile_from=NULL, reconcile_at=NULL, contact_at=? WHERE job_id=?",
        (phase, time.time(), row["job_id"]),
    )


def _record_job_contact(conn: sqlite3.Connection, job_id: int, execution_id: str,
                        worker_id: str | None = None) -> tuple[sqlite3.Row, str] | None:
    """Log batches and execution heartbeats share the same ownership and recovery checks."""
    row = conn.execute(
        """SELECT job_id, status, reconcile_from, execution_id, cancel_requested, assigned_worker_id,
                  result_zip_path FROM jobs WHERE job_id = ?""",
        (job_id,),
    ).fetchone()
    if row is None:
        return None
    phase = _assert_attempt(row, execution_id, worker_id)
    _resume(conn, row, phase)
    return row, phase


def input_for_execution(job_id: int, execution_id: str) -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            return None
        _assert_attempt(row, execution_id)
        return row["input_zip_path"]


def mark_job_started(job_id: int, worker_id: str, execution_id: str = "") -> dict[str, Any] | None:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                return None
            phase = _assert_attempt(row, execution_id, worker_id)
            if phase != "DISPATCHED":
                raise DispatchConflict("该任务已确认启动，不可再次启动")
            if row["cancel_requested"]:
                return _decode_job(row)
            _resume(conn, row, "RUNNING")
            conn.execute("UPDATE jobs SET started_at=? WHERE job_id=?", (time.time(), job_id))
            log_job_event(conn, job_id, "RUNNING", f"Execution started on {row['assigned_worker_host']}")
            return _decode_job(conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone())


def _requeue(conn: sqlite3.Connection, row: sqlite3.Row, reason: str, retry: bool) -> None:
    conn.execute(
        """UPDATE jobs SET status='QUEUED', assigned_worker_id=NULL, assigned_worker_host=NULL,
           dispatched_at=NULL, started_at=NULL, execution_id='', contact_at=NULL,
           reconcile_from=NULL, reconcile_at=NULL, blocked_worker_id=?, blocked_until=?,
           retry_count=retry_count+? WHERE job_id=?""",
        (row["assigned_worker_id"], time.time() + 15, int(retry), row["job_id"]),
    )
    log_job_event(conn, row["job_id"], "REQUEUED", reason)


def release_before_start(job_id: int, execution_id: str, worker_id: str, reason: str,
                         free_ram_gb: float | None, scratch_free_gb: float | None) -> dict[str, Any] | None:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                return None
            if not execution_id or _assert_attempt(row, execution_id, worker_id) != "DISPATCHED":
                raise DispatchConflict("仅允许启动前复检退回")
            now = time.time()
            conn.execute(
                """UPDATE workers SET free_ram_gb=COALESCE(?,free_ram_gb), ram_sample_at=?,
                   scratch_free_gb=COALESCE(?,scratch_free_gb), disk_sample_at=? WHERE worker_id=?""",
                (free_ram_gb, now if free_ram_gb is not None else None,
                 scratch_free_gb, now if scratch_free_gb is not None else None, worker_id),
            )
            if row["cancel_requested"]:
                conn.execute(
                    """UPDATE jobs SET status='CANCELLED', finished_at=?, exit_code=130,
                       reconcile_from=NULL, reconcile_at=NULL WHERE job_id=?""", (now, job_id)
                )
                log_job_event(conn, job_id, "CANCELLED", "启动复检阶段收到取消")
            else:
                _requeue(conn, row, f"{worker_id} 复检退回 · {reason}", False)
            recompute_worker_allocations(conn, worker_id)
            return _decode_job(conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone())


def resolve_execution(job_id: int, action: str, reconcile_at: float, admin: str) -> dict[str, Any] | None:
    """Only an explicit operator check may release an uncontactable execution."""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                return None
            if row["status"] != "RECONCILING" or row["reconcile_at"] != reconcile_at:
                raise DispatchConflict("待核实记录已变化，请刷新后重新确认")
            note = f"{admin} 已确认 {row['assigned_worker_host']} 的原执行已停止"
            if row["cancel_requested"] or action == "fail":
                status = "CANCELLED" if row["cancel_requested"] else "FAILED"
                conn.execute(
                    """UPDATE jobs SET status=?, error_message=?, finished_at=?, reconcile_from=NULL,
                       reconcile_at=NULL WHERE job_id=?""", (status, note, time.time(), job_id)
                )
                log_job_event(conn, job_id, status, note)
            else:
                if action != "requeue" or row["reconcile_from"] == "STAGE_OUT":
                    raise DispatchConflict("已进入结果回写，不能重新排队")
                if not Path(row["input_zip_path"]).is_file():
                    raise DispatchConflict("输入包不存在，不能重新排队")
                _requeue(conn, row, note, True)
            recompute_worker_allocations(conn, row["assigned_worker_id"])
            return _decode_job(conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone())


def append_job_logs(job_id: int, lines: list[dict[str, Any]], execution_id: str = "") -> dict[str, Any] | None:
    now = time.time()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            contact = _record_job_contact(conn, job_id, execution_id)
            if contact is None:
                conn.execute("ROLLBACK")
                return None
            row, phase = contact
            if row["assigned_worker_id"]:
                conn.execute(
                    """
                    UPDATE workers
                    SET last_heartbeat = ?,
                        status = CASE WHEN status = 'OFFLINE' THEN 'ONLINE' ELSE status END
                    WHERE worker_id = ?
                    """,
                    (now, row["assigned_worker_id"]),
                )
            if lines:
                conn.executemany(
                    "INSERT INTO job_logs(job_id, ts, stream, line) VALUES (?, ?, ?, ?)",
                    [
                        (
                            job_id,
                            float(item.get("ts", now)),
                            str(item.get("stream", "stdout")),
                            str(item.get("line", "")),
                        )
                        for item in lines
                    ],
                )
            conn.execute("COMMIT")
            return {"status": phase, "cancel_requested": bool(row["cancel_requested"]),
                    "result_published": bool(row["result_zip_path"])}
        except Exception:
            conn.execute("ROLLBACK")
            raise


def begin_result_writeback(job_id: int, execution_id: str = "") -> bool:
    """Serialize result publication against cancel_job before writing any operator files."""
    with get_conn() as conn:
        changed = conn.execute(
            """
            UPDATE jobs SET status='STAGE_OUT', reconcile_from=NULL, reconcile_at=NULL, contact_at=?
            WHERE job_id=? AND execution_id=? AND cancel_requested=0 AND
                  (status='RUNNING' OR (status='RECONCILING' AND reconcile_from='RUNNING'))
            """,
            (time.time(), job_id, execution_id),
        )
        return changed.rowcount == 1


def set_job_result_archive(
    job_id: int,
    result_zip_path: str,
    returned_files: list[dict[str, Any]],
    return_status: str,
    writeback_detail: str = "",
    execution_id: str = "",
) -> dict[str, Any] | None:
    now = time.time()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None
            if _assert_attempt(row, execution_id) != "STAGE_OUT":
                raise DispatchConflict("此执行不能回写结果")
            _resume(conn, row, "STAGE_OUT")
            returned_at = now if return_status == "WRITTEN_BACK" else row["returned_at"]
            conn.execute(
                """
                UPDATE jobs SET
                    status = CASE WHEN status IN ('SUCCEEDED', 'FAILED', 'CANCELLED') THEN status ELSE 'STAGE_OUT' END,
                    result_zip_path = ?,
                    returned_files_json = ?,
                    return_status = ?,
                    returned_at = ?
                WHERE job_id = ?
                """,
                (
                    result_zip_path,
                    json.dumps(returned_files, ensure_ascii=False),
                    return_status,
                    returned_at,
                    job_id,
                ),
            )
            detail = f"{len(returned_files)} files staged ({return_status})"
            if writeback_detail:
                detail += f" - {writeback_detail}"
            log_job_event(conn, job_id, "STAGE_OUT", detail)
            updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            conn.execute("COMMIT")
            return _decode_job(updated)
        except Exception:
            conn.execute("ROLLBACK")
            raise


def complete_job(
    job_id: int,
    *,
    worker_id: str,
    final_status: str,
    exit_code: int | None,
    error_message: str,
    cleanup_verified: bool,
    cleanup_detail: str,
    scratch_path_cleaned: str = "",
    execution_id: str = "",
    integer_exit_code: bool = True,
) -> dict[str, Any] | None:
    with get_conn() as conn:
        # Validate the submitted ZIP outside SQLite's write lock. A Worker
        # already cleaned its scratch space before calling /complete. If its
        # evidence is invalid, record a terminal failure and free the machine
        # instead of rejecting the call and leaving an orphaned allocation.
        proof = None
        stamp = None
        problem = ""
        if final_status == "SUCCEEDED":
            before = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if before and via_receipt.applies(before) and not integer_exit_code:
                exit_code = None
            if (before and via_receipt.applies(before) and not before["cancel_requested"]
                    and before["status"] not in TERMINAL_STATUSES):
                phase = _assert_attempt(before, execution_id, worker_id)
                proof = (phase, before["result_zip_path"], before["returned_files_json"], before["return_status"])
                stamp = via_receipt.archive_stamp(before["result_zip_path"])
                problem = via_receipt.check_success(before, phase, exit_code)
        now = time.time()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None
            via = via_receipt.applies(row)
            if (via and execution_id and row["execution_id"] == execution_id
                    and row["assigned_worker_id"] == worker_id and row["status"] in TERMINAL_STATUSES
                    and row["exit_code"] == exit_code
                    and (row["status"] == final_status or (
                        final_status == "SUCCEEDED" and row["status"] == "FAILED"
                        and row["error_message"].startswith(via_receipt.INVALID)))):
                # Lost HTTP response. Do not increment cleanup counters or
                # require a retained ZIP after the operator acknowledged it.
                conn.execute("COMMIT")
                return _decode_job(row)
            phase = _assert_attempt(row, execution_id, worker_id)
            effective_status = final_status
            invalid_success = False
            if row["cancel_requested"]:
                effective_status = "CANCELLED"
            elif via and final_status == "SUCCEEDED":
                if proof != (phase, row["result_zip_path"], row["returned_files_json"], row["return_status"]):
                    problem = via_receipt.invalid("stage_out", "核验期间结果发布状态改变，请核对原作业")
                elif not problem and (stamp is None or stamp != via_receipt.archive_stamp(row["result_zip_path"])):
                    problem = via_receipt.invalid("archive", "核验期间 result.zip 已变化或丢失，请核对原作业")
                if problem:
                    invalid_success = True
                    effective_status = "FAILED"
                    error_message = problem

            conn.execute(
                """
                UPDATE jobs SET
                    status = ?,
                    reconcile_from = NULL,
                    reconcile_at = NULL,
                    exit_code = ?,
                    error_message = ?,
                    cleanup_verified = ?,
                    cleanup_detail = ?,
                    finished_at = COALESCE(finished_at, ?)
                WHERE job_id = ?
                """,
                (
                    effective_status,
                    exit_code,
                    error_message,
                    1 if cleanup_verified else 0,
                    cleanup_detail,
                    now,
                    job_id,
                ),
            )
            if worker_id:
                recompute_worker_allocations(conn, worker_id)
                if cleanup_verified:
                    conn.execute(
                        """
                        UPDATE workers SET
                            cleaned_jobs_count = cleaned_jobs_count + 1,
                            last_cleanup_path = ?,
                            last_cleanup_at = ?
                        WHERE worker_id = ?
                        """,
                        (scratch_path_cleaned or cleanup_detail, now, worker_id),
                    )
            log_job_event(
                conn,
                job_id,
                effective_status,
                error_message if invalid_success else
                f"exit_code={exit_code}, cleanup_verified={cleanup_verified} ({cleanup_detail})",
            )
            updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            conn.execute("COMMIT")
            return _decode_job(updated)
        except Exception:
            conn.execute("ROLLBACK")
            raise


def cancel_job(job_id: int) -> dict[str, Any] | None:
    now = time.time()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None
            if row["status"] in TERMINAL_STATUSES or "STAGE_OUT" in (row["status"], row["reconcile_from"]) or row["cancel_requested"]:
                conn.execute("COMMIT")
                return _decode_job(row)
            if row["status"] == "QUEUED":
                conn.execute(
                    """
                    UPDATE jobs SET
                        status = 'CANCELLED',
                        cancel_requested = 1,
                        cleanup_verified = 1,
                        cleanup_detail = 'Never dispatched to compute node',
                        finished_at = ?
                    WHERE job_id = ?
                    """,
                    (now, job_id),
                )
                log_job_event(conn, job_id, "CANCELLED", "Cancelled while QUEUED")
            else:
                conn.execute("UPDATE jobs SET cancel_requested = 1 WHERE job_id = ?", (job_id,))
                log_job_event(conn, job_id, "CANCEL_REQUESTED", "Kill signal queued for compute node")
            updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            conn.execute("COMMIT")
            return _decode_job(updated)
        except Exception:
            conn.execute("ROLLBACK")
            raise


def acknowledge_job_return(job_id: int, return_status: str = "PULLED_BY_CLI", purged_staging: bool = False) -> dict[str, Any] | None:
    now = time.time()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None
            conn.execute(
                "UPDATE jobs SET return_status = ?, returned_at = ? WHERE job_id = ?",
                (return_status, now, job_id),
            )
            log_job_event(
                conn,
                job_id,
                "RETURN_ACK",
                f"Operator acknowledged result delivery ({return_status}, staging_purged={purged_staging})",
            )
            updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            conn.execute("COMMIT")
            return _decode_job(updated)
        except Exception:
            conn.execute("ROLLBACK")
            raise


def diagnose_queue_reason(job: dict[str, Any], workers: list[dict[str, Any]],
                          active: list[dict[str, Any]] | None = None) -> str:
    return placement.reason(job, workers, active or [], time.time())


def get_job(job_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        job = _decode_job(row)
        if job and job["status"] == "QUEUED":
                job["queue_reason"] = diagnose_queue_reason(job, _workers(conn), _active_jobs(conn))
        elif job:
            job["queue_reason"] = ""
        return job


def list_jobs(
    *,
    submit_user: str | None = None,
    status: str | None = None,
    solver: str | None = None,
    limit: int = 100,
    job_name: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if submit_user:
        clauses.append("submit_user = ?")
        params.append(submit_user)
    if status and status != "ALL":
        clauses.append("status = ?")
        params.append(status)
    if solver and solver != "ALL":
        clauses.append("solver = ?")
        params.append(solver)
    if job_name is not None:
        clauses.append("job_name = ?")
        params.append(job_name)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(max(1, min(500, limit)))
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM jobs {where_sql} ORDER BY job_id DESC LIMIT ?",
            params,
        ).fetchall()
        jobs = [_decode_job(r) for r in rows]
        if any(j and j["status"] == "QUEUED" for j in jobs):
            workers = _workers(conn)
            active = _active_jobs(conn)
            for j in jobs:
                if j:
                    j["queue_reason"] = diagnose_queue_reason(j, workers, active) if j["status"] == "QUEUED" else ""
        else:
            for j in jobs:
                if j:
                    j["queue_reason"] = ""
        return [j for j in jobs if j]


def get_job_logs(job_id: int, after_id: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, ts, stream, line FROM job_logs WHERE job_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
            (job_id, after_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def get_job_events(job_id: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, ts, event, detail FROM job_events WHERE job_id = ? ORDER BY id ASC",
            (job_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_cluster_overview(workers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if workers is None:
        workers = list_workers()
    online = [w for w in workers if w["status"] == "ONLINE"]
    total_cores = sum(w["core_capacity"] for w in online)
    total_ram = sum(w["total_ram_gb"] for w in online)

    # Do not silently treat a missing sample as an idle machine.
    cpu_pct = available = used_ram = ram_pct = None
    if all(w["cpu_usage_percent"] is not None for w in online):
        available = sum(w["available_cores"] for w in online)
        machine_cores = sum(_machine_cores(w) for w in online)
        if machine_cores:
            busy = sum(w["cpu_usage_percent"] * _machine_cores(w) for w in online)
            cpu_pct = round(busy / machine_cores, 2)
    if all(w["ram_used_gb"] is not None for w in online):
        used_ram = round(sum(w["ram_used_gb"] for w in online), 2)
        if total_ram:
            ram_pct = round(100 * used_ram / total_ram, 2)

    with get_conn() as conn:
        counts_rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
        status_counts = {r["status"]: int(r["cnt"]) for r in counts_rows}

        cleanup_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_done,
                COALESCE(SUM(CASE WHEN cleanup_verified = 1 THEN 1 ELSE 0 END), 0) AS verified_done
            FROM jobs
            WHERE status IN ('SUCCEEDED', 'FAILED', 'CANCELLED') AND assigned_worker_id IS NOT NULL
            """
        ).fetchone()

        return {
            "nodes_total": len(workers),
            "nodes_online": len(online),
            "nodes_drained": sum(1 for w in workers if w and w["status"] == "DRAINED"),
            "nodes_offline": sum(1 for w in workers if w and w["status"] == "OFFLINE"),
            "cores_total": total_cores,
            "cores_used": sum(w["allocated_cores"] for w in online),
            "cores_available": available,
            "cpu_usage_percent": cpu_pct,
            "ram_total_gb": round(total_ram, 2),
            "ram_used_gb": used_ram,
            "ram_usage_percent": ram_pct,
            "ram_allocated_gb": round(sum(w["allocated_ram_gb"] for w in online), 2),
            "jobs_queued": status_counts.get("QUEUED", 0),
            "jobs_running": status_counts.get("DISPATCHED", 0)
            + status_counts.get("RUNNING", 0)
            + status_counts.get("STAGE_OUT", 0)
            + status_counts.get("RECONCILING", 0),
            "jobs_succeeded": status_counts.get("SUCCEEDED", 0),
            "jobs_failed": status_counts.get("FAILED", 0),
            "jobs_cancelled": status_counts.get("CANCELLED", 0),
            "cleanup_audited_total": int(cleanup_row["total_done"]),
            "cleanup_verified_total": int(cleanup_row["verified_done"]),
        }


# ---------------------------------------------------------------------------
# User Accounts & Sessions
# ---------------------------------------------------------------------------


def _decode_user(row: sqlite3.Row | None, *, include_api_token: bool = False) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d.pop("password_hash", None)
    if not include_api_token:
        d.pop("api_token", None)
    d["is_active"] = bool(d.get("is_active", 1))
    return d


def create_user(
    *,
    username: str,
    display_name: str,
    password_hash: str,
    role: str,
    api_token: str,
    default_operator_host: str = "",
) -> dict[str, Any]:
    now = time.time()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                INSERT INTO users (
                    username, display_name, password_hash, role, api_token,
                    default_operator_host, is_active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (username, display_name, password_hash, role, api_token, default_operator_host, now),
            )
            uid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
            conn.execute("COMMIT")
            return _decode_user(row, include_api_token=True)  # type: ignore[return-value]
        except Exception:
            conn.execute("ROLLBACK")
            raise


def get_user_auth_row(username: str) -> dict[str, Any] | None:
    """Return raw user record including password_hash for login verification."""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        return dict(row) if row is not None else None


def get_user_by_id(user_id: int, *, include_api_token: bool = False) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return _decode_user(row, include_api_token=include_api_token)


def get_user_by_api_token(api_token: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE api_token = ? AND is_active = 1",
            (api_token,),
        ).fetchone()
        return _decode_user(row, include_api_token=True)


def get_user_by_session_hash(token_hash: str) -> dict[str, Any] | None:
    now = time.time()
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT u.*
            FROM sessions s
            JOIN users u ON s.user_id = u.user_id
            WHERE s.token_hash = ? AND s.expires_at > ? AND u.is_active = 1
            """,
            (token_hash, now),
        ).fetchone()
        return _decode_user(row, include_api_token=True)


def record_user_login_and_session(
    *,
    user_id: int,
    token_hash: str,
    expires_at: float,
    user_agent: str = "",
) -> dict[str, Any] | None:
    now = time.time()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("UPDATE users SET last_login_at = ? WHERE user_id = ?", (now, user_id))
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO sessions(token_hash, user_id, created_at, expires_at, user_agent) VALUES (?, ?, ?, ?, ?)",
                (token_hash, user_id, now, expires_at, user_agent[:200]),
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            conn.execute("COMMIT")
            return _decode_user(row, include_api_token=True)
        except Exception:
            conn.execute("ROLLBACK")
            raise


def delete_session(token_hash: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def delete_user_sessions(user_id: int) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def list_users() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT u.*,
                   (SELECT COUNT(*) FROM jobs j WHERE j.submit_user = u.username) AS job_count
            FROM users u
            ORDER BY CASE u.role WHEN 'admin' THEN 0 ELSE 1 END, u.user_id ASC
            """
        ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            u = _decode_user(r, include_api_token=False)
            if u:
                result.append(u)
        return result


def update_user_profile(
    user_id: int,
    *,
    display_name: str | None = None,
    default_operator_host: str | None = None,
) -> dict[str, Any] | None:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None
            new_disp = display_name if display_name is not None else row["display_name"]
            new_host = default_operator_host if default_operator_host is not None else row["default_operator_host"]
            conn.execute(
                "UPDATE users SET display_name = ?, default_operator_host = ? WHERE user_id = ?",
                (new_disp, new_host, user_id),
            )
            updated = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            conn.execute("COMMIT")
            return _decode_user(updated, include_api_token=True)
        except Exception:
            conn.execute("ROLLBACK")
            raise


def update_user_password(user_id: int, new_password_hash: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("UPDATE users SET password_hash = ? WHERE user_id = ?", (new_password_hash, user_id))
        return cur.rowcount > 0


def rotate_user_api_token(user_id: int, new_api_token: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute("UPDATE users SET api_token = ? WHERE user_id = ?", (new_api_token, user_id))
            if cur.rowcount == 0:
                conn.execute("ROLLBACK")
                return None
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            conn.execute("COMMIT")
            return _decode_user(row, include_api_token=True)
        except Exception:
            conn.execute("ROLLBACK")
            raise


def admin_update_user(
    user_id: int,
    *,
    role: str | None = None,
    is_active: bool | None = None,
    display_name: str | None = None,
    new_password_hash: str | None = None,
    rotated_token_on_disable: str | None = None,
) -> dict[str, Any] | None:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None
            next_role = role if role is not None else row["role"]
            next_active = (1 if is_active else 0) if is_active is not None else row["is_active"]
            next_disp = display_name if display_name is not None else row["display_name"]
            next_pw = new_password_hash if new_password_hash is not None else row["password_hash"]
            next_tok = rotated_token_on_disable if (is_active is False and rotated_token_on_disable) else row["api_token"]
            conn.execute(
                """
                UPDATE users
                SET role = ?, is_active = ?, display_name = ?, password_hash = ?, api_token = ?
                WHERE user_id = ?
                """,
                (next_role, next_active, next_disp, next_pw, next_tok, user_id),
            )
            if is_active is False:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            updated = conn.execute(
                """
                SELECT u.*, (SELECT COUNT(*) FROM jobs j WHERE j.submit_user = u.username) AS job_count
                FROM users u WHERE u.user_id = ?
                """,
                (user_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return _decode_user(updated, include_api_token=False)
        except Exception:
            conn.execute("ROLLBACK")
            raise
