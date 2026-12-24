"""The dashboard and node cards must describe the same machine measurements."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from cluster_helpers import ADMIN_PASSWORD, configure_master, worker_headers
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from server import config, db, main


@pytest.fixture()
def client(tmp_path, monkeypatch):
    configure_master(monkeypatch, ["a", "b", "threads", "limited", "other", "online", "paused", "lost", "new", "old"], legacy=True)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "STAGING_DIR", tmp_path / "staging")
    monkeypatch.setattr(config, "DEMO_ROOT", tmp_path / "demo")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "DB_PATH", config.DB_PATH)
    monkeypatch.setattr(main, "get_lan_ips", lambda: [])
    with TestClient(main.app) as api:
        assert api.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).is_success
        yield api


def register(client, name, cores=8, cpu=25, total=32, free=16, limit=None):
    response = client.post("/api/workers/register", headers=worker_headers(name), json={
        "worker_id": name, "hostname": name, "cpu_cores": limit or cores,
        "physical_cores": cores, "logical_cores": cores * 2,
        "cpu_usage_percent": cpu, "total_ram_gb": total, "free_ram_gb": free,
        "scratch_free_gb": 32, "solvers": {"hspice": {"mock_supported": True}},
    })
    assert response.is_success, response.text


def snapshot(client):
    data = client.get("/api/overview").json()
    return data["overview"], {w["worker_id"]: w for w in data["workers"]}


def test_usage_is_weighted_and_independent_of_reservations(client, tmp_path):
    register(client, "a")
    register(client, "b", cores=4, cpu=85, total=64, free=56)
    job = db.create_job(
        job_name="test", submit_user="admin", operator_host="", operator_dir="", submit_mode="upload",
        queue="normal", solver="hspice", solver_mode="mock", entry_file="run.sp", extra_args="",
        req_cores=5, req_ram_gb=2, target_host="a", return_mode="outputs_only", timeout_sec=60,
    )
    package = tmp_path / "input.zip"
    package.write_bytes(b"test")
    db.set_job_input_package(job["job_id"], str(package), {"run.sp": {"size": 4}})
    assert db.lease_job_for_worker("a")
    overview, workers = snapshot(client)
    assert overview["cores_total"] == 12
    assert overview["cpu_usage_percent"] == 45
    assert workers["a"]["available_cores"] == 3  # 6 idle, but 5 of 8 reserved
    assert workers["b"]["available_cores"] == 0  # only 0.6 core idle
    assert overview["cores_available"] == 3
    assert workers["a"]["ram_used_gb"] == 16
    assert workers["a"]["ram_usage_percent"] == 50
    assert overview["ram_total_gb"] == 96
    assert overview["ram_used_gb"] == 24
    assert overview["ram_usage_percent"] == 25
    assert overview["ram_allocated_gb"] == 2

    assert client.post("/api/workers/b/heartbeat", headers=worker_headers("b"), json={
        "cpu_usage_percent": 0, "total_ram_gb": 16, "free_ram_gb": 0,
    }).is_success
    overview, workers = snapshot(client)
    assert workers["b"]["cpu_usage_percent"] == 0
    assert workers["b"]["ram_usage_percent"] == 100
    assert overview["cores_available"] == 7
    assert overview["ram_total_gb"] == 48
    assert overview["ram_used_gb"] == 32


def test_physical_cores_and_lower_worker_limits_cap_capacity(client):
    register(client, "threads", limit=16)
    register(client, "limited", limit=3)
    overview, workers = snapshot(client)
    assert overview["cores_total"] == 11
    assert workers["threads"]["available_cores"] == 6
    assert workers["limited"]["available_cores"] == 3
    assert overview["cores_available"] == 9


def test_logical_fallback_keeps_machine_size_separate_from_quota(client):
    assert client.post("/api/workers/register", headers=worker_headers("limited"), json={
        "worker_id": "limited", "hostname": "limited", "logical_cores": 8, "cpu_cores": 2,
        "cpu_usage_percent": 50, "total_ram_gb": 32, "free_ram_gb": 16,
    }).is_success
    register(client, "other", cores=8, cpu=0)
    overview, workers = snapshot(client)
    assert workers["limited"]["available_cores"] == 2
    assert overview["cpu_usage_percent"] == 25
    assert overview["cores_total"] == 10


def test_drained_and_offline_are_excluded_from_pool(client):
    for name in ("online", "paused", "lost"):
        register(client, name)
    assert client.post("/api/workers/paused/drain", json={"drained": True}).is_success
    with db.get_conn() as conn:
        conn.execute("UPDATE workers SET status = 'OFFLINE' WHERE worker_id = 'lost'")
    overview, workers = snapshot(client)
    assert overview["cores_total"] == 8
    assert overview["cores_available"] == 6
    assert overview["ram_total_gb"] == 32
    assert overview["ram_used_gb"] == 16
    assert workers["paused"]["cpu_usage_percent"] == 25
    assert workers["paused"]["ram_usage_percent"] == 50
    assert workers["paused"]["available_cores"] == 0
    assert workers["lost"]["cpu_usage_percent"] is None
    assert workers["lost"]["ram_used_gb"] is None


def test_legacy_reregistration_clears_cpu_and_stale_metrics_expire(client, monkeypatch):
    register(client, "new")
    register(client, "old")
    assert client.post("/api/workers/register", headers=worker_headers("old"), json={
        "worker_id": "old", "hostname": "old", "cpu_cores": 16, "total_ram_gb": 32, "free_ram_gb": 4,
    }).is_success
    overview, workers = snapshot(client)
    assert workers["old"]["cpu_usage_percent"] is None
    assert workers["old"]["available_cores"] is None
    assert overview["cpu_usage_percent"] is None
    assert overview["cores_available"] is None
    assert overview["ram_used_gb"] == 44

    monkeypatch.setattr(db, "HEARTBEAT_TIMEOUT_SEC", -1)
    for worker in client.get("/api/workers").json()["workers"]:
        assert worker["cpu_usage_percent"] is None
        assert worker["ram_usage_percent"] is None
        assert worker["ram_used_gb"] is None
        assert worker["available_cores"] is None


def test_partial_heartbeat_preserves_omitted_sample_and_clears_explicit_null(client):
    register(client, "a")
    assert client.post("/api/workers/a/heartbeat", headers=worker_headers("a"), json={"free_ram_gb": None}).is_success
    overview, _ = snapshot(client)
    assert overview["cpu_usage_percent"] == 25
    assert overview["ram_used_gb"] is None
    assert client.post("/api/workers/a/heartbeat", headers=worker_headers("a"), json={"cpu_usage_percent": None, "free_ram_gb": 24}).is_success
    overview, _ = snapshot(client)
    assert overview["cpu_usage_percent"] is None
    assert overview["ram_used_gb"] == 8


def test_invalid_heartbeat_does_not_overwrite_last_sample(client):
    register(client, "a")
    for metrics in ({"cpu_usage_percent": -1}, {"cpu_usage_percent": 101}, {"free_ram_gb": -1}):
        assert client.post("/api/workers/a/heartbeat", headers=worker_headers("a"), json=metrics).status_code == 422
    overview, _ = snapshot(client)
    assert overview["cpu_usage_percent"] == 25
    assert overview["ram_used_gb"] == 16


def test_inconsistent_or_unpaired_memory_is_not_reported_as_idle(client):
    register(client, "a")
    for metrics in ({"total_ram_gb": 8}, {"free_ram_gb": 10}):
        assert client.post("/api/workers/a/heartbeat", headers=worker_headers("a"), json=metrics).is_success
        overview, workers = snapshot(client)
        assert workers["a"]["ram_used_gb"] is None
        assert overview["ram_total_gb"] == 8
        assert overview["ram_usage_percent"] is None
    assert client.post("/api/workers/a/heartbeat", headers=worker_headers("a"), json={"free_ram_gb": 2}).is_success
    assert snapshot(client)[0]["ram_used_gb"] == 6
