"""Tests for multi-user authentication, registration, RBAC, job ownership, and API token security."""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

import pytest

from cluster_helpers import ADMIN_PASSWORD, configure_master, worker_headers
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from server import config as srv_config
from server import db as srv_db
from server import demo_templates as srv_demo
from server import main as srv_main


@pytest.fixture()
def auth_client(monkeypatch, tmp_path):
    """Provide an isolated SQLite DB and TestClient for authentication & RBAC tests."""
    configure_master(monkeypatch, ["worker1"], register=True, custom=True, legacy=True)
    tmp = tmp_path
    data_dir = tmp / "data"
    staging_dir = data_dir / "staging"
    demo_dir = tmp / "demo"
    db_path = data_dir / "jobqueue.db"

    monkeypatch.setattr(srv_config, "DATA_DIR", data_dir)
    monkeypatch.setattr(srv_config, "STAGING_DIR", staging_dir)
    monkeypatch.setattr(srv_config, "DEMO_ROOT", demo_dir)
    monkeypatch.setattr(srv_config, "DB_PATH", db_path)
    monkeypatch.setattr(srv_db, "DB_PATH", db_path)
    monkeypatch.setattr(srv_main, "STAGING_DIR", staging_dir)
    monkeypatch.setattr(srv_main, "DEMO_ROOT", demo_dir)
    monkeypatch.setattr(srv_demo, "DEMO_ROOT", demo_dir)

    with TestClient(srv_main.app) as client:
        yield client, tmp


def test_unauthenticated_requests_rejected(auth_client):
    client, _ = auth_client
    # Static UI stays reachable so login gate renders
    assert client.get("/").status_code == 200
    # Protected operator endpoints reject without login
    assert client.get("/api/overview").status_code == 401
    assert client.get("/api/workers").status_code == 401
    assert client.get("/api/jobs").status_code == 401
    assert client.post("/api/jobs/submit_path", json={"operator_dir": ".", "entry_file": "a.sp"}).status_code == 401
    assert client.get("/api/users").status_code == 401


def test_admin_login_me_logout_and_password_change(auth_client):
    client, _ = auth_client
    bad = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert bad.status_code == 401

    ok = client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert ok.status_code == 200
    body = ok.json()
    assert body["user"]["username"] == "admin"
    assert body["user"]["role"] == "admin"
    assert "api_token" not in body["user"] and "session_token" not in body

    me = client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["user"]["username"] == "admin"

    # Change password
    pw_res = client.post("/api/auth/password", json={"current_password": ADMIN_PASSWORD, "new_password": "JqUpdated_21!xyz"})
    assert pw_res.status_code == 200

    # Logout clears session
    client.post("/api/auth/logout")
    assert client.get("/api/auth/me").status_code == 401

    # Old password fails, new password works
    assert client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "admin", "password": "JqUpdated_21!xyz"}).status_code == 200


def test_registration_ownership_and_rbac_isolation(auth_client):
    client, tmp = auth_client
    base_url = str(client.base_url)

    alice_c = TestClient(srv_main.app, base_url=base_url)
    bob_c = TestClient(srv_main.app, base_url=base_url)

    # Register alice
    r_a = alice_c.post(
        "/api/auth/register",
        json={"username": "alice", "password": "Seed-Account_28!xyz", "display_name": "Alice SI"},
    )
    assert r_a.status_code == 200
    assert r_a.json()["user"]["role"] == "user"

    # Duplicate username blocked
    dup = bob_c.post("/api/auth/register", json={"username": "alice", "password": "Seed-Account_28!xyz"})
    assert dup.status_code == 409

    # Register bob
    r_b = bob_c.post("/api/auth/register", json={"username": "bob", "password": "Seed-Account_28!xyz"})
    assert r_b.status_code == 200

    # Alice submits a job attempting to spoof submit_user="bob"; server must force "alice"
    proj_dir = Path(alice_c.get("/api/overview").json()["demo_root"]) / "alice_sim"
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "top.sp").write_text("* test\n.end\n", encoding="utf-8")

    sub = alice_c.post(
        "/api/jobs/submit_path",
        json={
            "submit_user": "bob",
            "operator_dir": str(proj_dir),
            "solver": "hspice",
            "entry_file": "top.sp",
        },
    )
    assert sub.status_code == 200
    job = sub.json()["job"]
    assert job["submit_user"] == "alice"
    jid = job["job_id"]

    # Bob cannot cancel Alice's job, cannot access admin users or drain workers
    assert bob_c.post(f"/api/jobs/{jid}/cancel").status_code == 403
    assert bob_c.get("/api/users").status_code == 403
    assert bob_c.post("/api/workers/any-node/drain", json={"drained": True}).status_code == 403

    # Alice CAN cancel her own job
    assert alice_c.post(f"/api/jobs/{jid}/cancel").status_code == 200

    # Admin can view users and also manage any job
    admin_c = TestClient(srv_main.app, base_url=base_url)
    assert admin_c.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 200
    users = admin_c.get("/api/users").json()["users"]
    usernames = {u["username"] for u in users}
    assert {"admin", "alice", "bob"}.issubset(usernames)


@pytest.mark.parametrize("cancel_at", ["before_upload", "before_publish", "after_publish"])
def test_cancel_and_result_writeback_are_mutually_exclusive(auth_client, monkeypatch, cancel_at):
    client, tmp = auth_client
    client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).raise_for_status()
    project = tmp / "project"
    project.mkdir()
    result = project / "solution.dat"
    result.write_bytes(b"original")
    worker = {"worker_id": "worker1", "hostname": "node1", "cpu_usage_percent": 1,
              "free_ram_gb": 12, "scratch_free_gb": 32}
    client.headers.update(worker_headers("worker1"))
    client.post("/api/workers/register", json=worker).raise_for_status()
    submitted = client.post("/api/jobs/submit_path", json={
        "operator_dir": str(project), "entry_file": "test.cmd", "solver": "custom",
        "req_cores": 1, "req_ram_gb": 1,
    })
    jid = submitted.json()["job"]["job_id"]
    url = f"/api/jobs/{jid}"
    assert client.post("/api/workers/worker1/lease").json()["job"]["job_id"] == jid
    client.post(f"{url}/started", json={"worker_id": "worker1"}).raise_for_status()
    if cancel_at == "before_upload":
        for _ in range(2):
            assert client.post(f"{url}/cancel").json()["job"]["cancel_requested"]
        assert client.post(f"{url}/logs", json={"lines": []}).json()["cancel_requested"]
        events = client.get(url).json()["events"]
        assert sum(event["event"] == "CANCEL_REQUESTED" for event in events) == 1
    elif cancel_at == "before_publish":
        begin = srv_db.begin_result_writeback

        def cancel_before_publish(job_id, execution_id, *args, **kwargs):
            srv_db.cancel_job(job_id)
            return begin(job_id, execution_id, *args, **kwargs)

        monkeypatch.setattr(srv_db, "begin_result_writeback", cancel_before_publish)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(result.name, b"new")
    uploaded = client.post(f"{url}/result", files={"archive": ("result.zip", buf.getvalue())})
    if cancel_at == "after_publish":
        assert uploaded.is_success
        assert client.post(f"{url}/cancel").status_code == 409
        assert result.read_bytes() == b"new"
    else:
        assert uploaded.status_code == 409
        assert result.read_bytes() == b"original"
        assert not list(srv_main.STAGING_DIR.rglob("result.zip*"))

    # A stale success report must not undo a cancellation that won the race.
    completed = client.post(f"{url}/complete", json={
        "worker_id": "worker1", "status": "SUCCEEDED", "exit_code": 0,
    }).json()["job"]
    assert completed["status"] == ("SUCCEEDED" if cancel_at == "after_publish" else "CANCELLED")


def test_api_token_rotation_and_admin_disable_revocation(auth_client):
    client, _ = auth_client
    base_url = str(client.base_url)

    reg = client.post("/api/auth/register", json={"username": "charlie", "password": "Seed-Account_28!xyz"})
    assert reg.status_code == 200
    tok1 = client.post("/api/auth/token/reveal", json={"password": "Seed-Account_28!xyz"}).json()["api_token"]

    # Bearer token works without cookies
    anon = TestClient(srv_main.app, base_url=base_url)
    assert anon.get("/api/overview", headers={"Authorization": f"Bearer {tok1}"}).status_code == 200

    # Rotate token -> old token stops working, new token works
    rot = client.post("/api/auth/token/rotate", json={"password": "Seed-Account_28!xyz"})
    assert rot.status_code == 200
    tok2 = rot.json()["api_token"]
    assert tok2 != tok1
    assert anon.get("/api/overview", headers={"Authorization": f"Bearer {tok1}"}).status_code == 401
    assert anon.get("/api/overview", headers={"Authorization": f"Bearer {tok2}"}).status_code == 200

    # Admin disables charlie -> both cookie session and API token are revoked immediately
    admin_c = TestClient(srv_main.app, base_url=base_url)
    assert admin_c.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 200
    charlie_row = next(u for u in admin_c.get("/api/users").json()["users"] if u["username"] == "charlie")

    dis = admin_c.patch(f"/api/users/{charlie_row['user_id']}", json={"is_active": False})
    assert dis.status_code == 200 and dis.json()["user"]["is_active"] is False

    assert client.get("/api/auth/me").status_code == 401
    assert anon.get("/api/overview", headers={"Authorization": f"Bearer {tok2}"}).status_code == 401
    assert anon.post("/api/auth/login", json={"username": "charlie", "password": "Seed-Account_28!xyz"}).status_code == 403
