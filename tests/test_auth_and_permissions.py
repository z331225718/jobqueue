"""Tests for multi-user authentication, registration, RBAC, job ownership, and API token security."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from server import config as srv_config
from server import db as srv_db
from server import demo_templates as srv_demo
from server import main as srv_main


@pytest.fixture()
def auth_client(monkeypatch):
    """Provide an isolated SQLite DB and TestClient for authentication & RBAC tests."""
    tmp = Path(tempfile.mkdtemp(prefix="jq_auth_test_"))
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

    ok = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["user"]["username"] == "admin"
    assert body["user"]["role"] == "admin"
    assert body["user"]["api_token"].startswith("jq_")

    me = client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["user"]["username"] == "admin"

    # Change password
    pw_res = client.post("/api/auth/password", json={"current_password": "admin123", "new_password": "newpass99"})
    assert pw_res.status_code == 200

    # Logout clears session
    client.post("/api/auth/logout")
    assert client.get("/api/auth/me").status_code == 401

    # Old password fails, new password works
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "admin", "password": "newpass99"}).status_code == 200


def test_registration_ownership_and_rbac_isolation(auth_client):
    client, tmp = auth_client
    base_url = str(client.base_url)

    alice_c = TestClient(srv_main.app, base_url=base_url)
    bob_c = TestClient(srv_main.app, base_url=base_url)

    # Register alice
    r_a = alice_c.post(
        "/api/auth/register",
        json={"username": "alice", "password": "password123", "display_name": "Alice SI"},
    )
    assert r_a.status_code == 200
    assert r_a.json()["user"]["role"] == "user"

    # Duplicate username blocked
    dup = bob_c.post("/api/auth/register", json={"username": "alice", "password": "password123"})
    assert dup.status_code == 409

    # Register bob
    r_b = bob_c.post("/api/auth/register", json={"username": "bob", "password": "password123"})
    assert r_b.status_code == 200

    # Alice submits a job attempting to spoof submit_user="bob"; server must force "alice"
    proj_dir = tmp / "alice_sim"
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
    assert admin_c.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    users = admin_c.get("/api/users").json()["users"]
    usernames = {u["username"] for u in users}
    assert {"admin", "alice", "bob"}.issubset(usernames)


def test_api_token_rotation_and_admin_disable_revocation(auth_client):
    client, _ = auth_client
    base_url = str(client.base_url)

    reg = client.post("/api/auth/register", json={"username": "charlie", "password": "password123"})
    assert reg.status_code == 200
    tok1 = reg.json()["user"]["api_token"]

    # Bearer token works without cookies
    anon = TestClient(srv_main.app, base_url=base_url)
    assert anon.get("/api/overview", headers={"Authorization": f"Bearer {tok1}"}).status_code == 200

    # Rotate token -> old token stops working, new token works
    rot = client.post("/api/auth/token/rotate")
    assert rot.status_code == 200
    tok2 = rot.json()["api_token"]
    assert tok2 != tok1
    assert anon.get("/api/overview", headers={"Authorization": f"Bearer {tok1}"}).status_code == 401
    assert anon.get("/api/overview", headers={"Authorization": f"Bearer {tok2}"}).status_code == 200

    # Admin disables charlie -> both cookie session and API token are revoked immediately
    admin_c = TestClient(srv_main.app, base_url=base_url)
    assert admin_c.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    charlie_row = next(u for u in admin_c.get("/api/users").json()["users"] if u["username"] == "charlie")

    dis = admin_c.patch(f"/api/users/{charlie_row['user_id']}", json={"is_active": False})
    assert dis.status_code == 200 and dis.json()["user"]["is_active"] is False

    assert client.get("/api/auth/me").status_code == 401
    assert anon.get("/api/overview", headers={"Authorization": f"Bearer {tok2}"}).status_code == 401
    assert anon.post("/api/auth/login", json={"username": "charlie", "password": "password123"}).status_code == 403
