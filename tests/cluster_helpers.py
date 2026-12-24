"""Explicit test-only operator and compute-node credentials."""

import hashlib
import json


ADMIN_PASSWORD = "JqLab-A7-f5Rp922"


def worker_key(worker_id):
    return hashlib.sha256(f"test fixture {worker_id}".encode()).hexdigest()


def worker_headers(worker_id, execution_id=""):
    headers = {"X-JobQueue-Worker-ID": worker_id, "X-JobQueue-Worker-Key": worker_key(worker_id)}
    if execution_id:
        headers["X-JobQueue-Execution-ID"] = execution_id
    return headers


def configure_master(monkeypatch, workers=(), *, legacy=False, register=False, custom=False):
    monkeypatch.setenv("JOBQUEUE_ADMIN_USER", "admin")
    monkeypatch.setenv("JOBQUEUE_ADMIN_PASS", ADMIN_PASSWORD)
    monkeypatch.setenv("JOBQUEUE_WORKER_KEYS", json.dumps({wid: worker_key(wid) for wid in workers}))
    monkeypatch.setenv("JOBQUEUE_ALLOW_LEGACY_WORKERS", str(int(legacy)))
    monkeypatch.setenv("JOBQUEUE_ALLOW_REGISTRATION", str(int(register)))
    monkeypatch.setenv("JOBQUEUE_ALLOW_CUSTOM", str(int(custom)))
    for key in ("JOBQUEUE_STAGING_ROOTS", "JOBQUEUE_SCRATCH_ROOTS", "JOBQUEUE_PROJECT_ROOT", "JOBQUEUE_SECURE_COOKIE", "JOBQUEUE_PUBLIC_URL",
                "JOBQUEUE_LICENSE_LIMITS", "JOBQUEUE_RAM_RESERVE_GB"):
        monkeypatch.delenv(key, raising=False)
