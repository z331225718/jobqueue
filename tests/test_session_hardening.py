"""Account and credential regressions against isolated SQLite databases."""

from __future__ import annotations

import hashlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier, Event

import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from server import auth, config, db, main


ADMIN_PASSWORD = "JqLab-A7-f5Rp922"
USER_PASSWORD = "Member-69uPw5!f"
NEW_PASSWORD = "Changed-T2-rS6Ln5"
CLI_LOGIN = {"X-JQ-Client": "cli"}


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    data = tmp_path / "data"
    database = data / "isolated.sqlite3"
    demo = tmp_path / "demo"
    settings = {
        "JOBQUEUE_DATA_DIR": str(data),
        "JOBQUEUE_DB_PATH": str(database),
        "JOBQUEUE_DEMO_ROOT": str(demo),
        "JOBQUEUE_PROJECT_ROOT": str(tmp_path / "projects"),
        "JOBQUEUE_ADMIN_USER": "admin",
        "JOBQUEUE_ADMIN_PASS": ADMIN_PASSWORD,
        "JOBQUEUE_SECURE_COOKIE": "0",
        "JOBQUEUE_ALLOW_CUSTOM": "0",
        "JOBQUEUE_WORKER_KEYS": "{}",
        "JOBQUEUE_ALLOW_LEGACY_WORKERS": "0",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("JOBQUEUE_ALLOW_REGISTRATION", raising=False)
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "STAGING_DIR", data / "staging")
    monkeypatch.setattr(config, "DEMO_ROOT", demo)
    monkeypatch.setattr(config, "DB_PATH", database)
    monkeypatch.setattr(db, "DB_PATH", database)
    monkeypatch.setattr(main, "STAGING_DIR", data / "staging")
    monkeypatch.setattr(main, "DEMO_ROOT", demo)
    return database


@pytest.fixture()
def make_client(isolated_db):
    with TestClient(main.app), ExitStack() as clients:
        def create(**kwargs):
            client = TestClient(main.app, **kwargs)
            clients.callback(client.close)
            return client

        yield create


def login(client, username="admin", password=ADMIN_PASSWORD, **kwargs):
    return client.post("/api/auth/login", json={"username": username, "password": password}, **kwargs)


def create_user(admin, username="member", role="user"):
    return admin.post(
        "/api/users", json={"username": username, "password": USER_PASSWORD, "role": role},
    ).raise_for_status().json()["user"]


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_initial_admin_requires_a_strong_explicit_password(isolated_db, monkeypatch):
    monkeypatch.delenv("JOBQUEUE_ADMIN_PASS")
    with pytest.raises(RuntimeError, match="JOBQUEUE_ADMIN_PASS"):
        db.init_db()
    monkeypatch.setenv("JOBQUEUE_ADMIN_PASS", "admin123")
    with pytest.raises(RuntimeError, match="12"):
        db.init_db()
    monkeypatch.setenv("JOBQUEUE_ADMIN_PASS", ADMIN_PASSWORD)
    db.init_db()

    monkeypatch.setenv("JOBQUEUE_ADMIN_PASS", NEW_PASSWORD)
    with TestClient(main.app) as client:
        assert login(client, password=NEW_PASSWORD).status_code == 401
        assert login(client).status_code == 200


def test_legacy_admin_password_recovery_preserves_other_accounts(isolated_db, monkeypatch):
    def legacy_hash(password):
        salt = bytes(range(16))
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
        return f"pbkdf2_sha256$200000${salt.hex()}${digest.hex()}"

    default_hash = legacy_hash("admin123")
    old_admin_api = "jq_legacy_admin_token"
    old_admin_session = "legacy-admin-session"
    old_peer_session = "legacy-peer-session"
    now = time.time()
    with db.get_conn() as conn:
        conn.executescript("""
            CREATE TABLE users (
                user_id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE, display_name TEXT,
                password_hash TEXT, role TEXT, api_token TEXT UNIQUE, default_operator_host TEXT DEFAULT '',
                is_active INTEGER DEFAULT 1, created_at REAL, last_login_at REAL
            );
            CREATE TABLE sessions (
                token_hash TEXT PRIMARY KEY, user_id INTEGER, created_at REAL, expires_at REAL,
                user_agent TEXT DEFAULT ''
            );
        """)
        conn.executemany(
            "INSERT INTO users(username, display_name, password_hash, role, api_token, created_at) VALUES (?,?,?,?,?,?)",
            (
                ("admin", "Admin", default_hash, "admin", old_admin_api, now),
                ("member", "Member", legacy_hash(USER_PASSWORD), "user", "jq_legacy_peer_token", now),
            ),
        )
        conn.executemany(
            "INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
            ((auth.hash_session_token(token), uid, now, now + 3600)
             for uid, token in enumerate((old_admin_session, old_peer_session), 1)),
        )

    monkeypatch.delenv("JOBQUEUE_ADMIN_PASS")
    with pytest.raises(RuntimeError, match="内置默认密码"):
        db.init_db()
    assert db.get_user_auth_row("admin")["password_hash"] == default_hash

    monkeypatch.setenv("JOBQUEUE_ADMIN_PASS", ADMIN_PASSWORD)
    with TestClient(main.app) as client:
        assert login(client, password="admin123").status_code == 401
        assert login(client).status_code == 200
        assert client.get("/api/auth/me", headers=bearer(old_admin_session)).status_code == 401
        assert client.get("/api/auth/me", headers=bearer(old_admin_api)).status_code == 401
        peer = client.get("/api/auth/me", headers=bearer(old_peer_session))
        assert peer.raise_for_status().json()["user"]["username"] == "member"
        assert login(client, "member", USER_PASSWORD).status_code == 200


def test_registration_and_explicit_token_disclosure(make_client, monkeypatch):
    client = make_client()
    payload = {"username": "member", "password": USER_PASSWORD}
    assert client.get("/api/auth/settings").json() == {"registration_enabled": False, "min_password_length": 12}
    assert client.post("/api/auth/register", json=payload).status_code == 403
    monkeypatch.setenv("JOBQUEUE_ALLOW_REGISTRATION", "1")
    assert client.post("/api/auth/register", json={**payload, "password": "too short"}).status_code == 400
    registration = client.post("/api/auth/register", json=payload).raise_for_status().json()
    assert "api_token" not in registration["user"] and "session_token" not in registration
    assert client.post("/api/auth/register", json={**payload, "username": "Member"}).status_code == 409
    profile = client.post("/api/auth/profile", json={"display_name": "Member"}).raise_for_status().json()
    assert "api_token" not in profile["user"]
    assert client.post("/api/auth/token/reveal", json={"password": "incorrect"}).status_code == 400
    assert client.post("/api/auth/token/rotate").status_code == 400
    before = client.post("/api/auth/token/reveal", json={"password": USER_PASSWORD}).raise_for_status().json()
    after = client.post("/api/auth/token/rotate", json={"password": USER_PASSWORD}).raise_for_status().json()
    assert before["api_token"] != after["api_token"]

    cli = make_client()
    explicit = login(cli, "member", USER_PASSWORD, headers=CLI_LOGIN).raise_for_status().json()
    assert explicit["user"]["api_token"] == after["api_token"]
    cli_headers = bearer(after["api_token"])
    identity = cli.get("/api/auth/me", headers=cli_headers).raise_for_status().json()
    assert identity["session_context"] is None and "api_token" not in identity["user"]
    assert cli.post("/api/auth/token/reveal", headers=cli_headers, json={"password": USER_PASSWORD}).status_code == 403
    browser = login(client, "member", USER_PASSWORD, headers={"Origin": "http://testserver", **CLI_LOGIN})
    assert "api_token" not in browser.raise_for_status().json()["user"]
    bad_input = client.post("/api/auth/login", json={"username": "admin", "password": ["private-value"]})
    assert bad_input.status_code == 422 and "private-value" not in bad_input.text

    with db.get_conn() as conn:
        records = [tuple(record) for record in conn.execute("SELECT * FROM account_audit")]
    actions = {record[2] for record in records}
    assert {"cli_token_revealed", "cli_token_rotated", "password_recheck_failed", "profile_updated"} <= actions
    assert USER_PASSWORD not in str(records) and after["api_token"] not in str(records)


def test_browser_cookie_context_and_origin(make_client, monkeypatch):
    client = make_client(base_url="https://testserver")
    assert login(client, headers={"Origin": "https://unrelated.example"}).status_code == 403
    monkeypatch.setenv("JOBQUEUE_ALLOW_CUSTOM", "1")
    sign_in = login(client, headers={"Origin": "https://testserver"}).raise_for_status()
    admin_context = sign_in.json()["session_context"]
    assert sign_in.json()["user"]["allow_custom"] is True
    assert {"Secure", "HttpOnly", "SameSite=lax"} <= {part.strip() for part in sign_in.headers["set-cookie"].split(";")}
    assert "no-store" in sign_in.headers["cache-control"]
    create_user(client)

    origin = {"Origin": "https://testserver"}
    member = login(client, "member", USER_PASSWORD, headers=origin).raise_for_status().json()
    member_context = member["session_context"]
    assert member_context != admin_context and member["user"]["allow_custom"] is False
    assert client.get("/api/auth/me").json()["session_context"] == member_context
    stale = {**origin, auth.SESSION_CONTEXT_HEADER: admin_context}
    current = {**origin, auth.SESSION_CONTEXT_HEADER: member_context}
    for path, method, kwargs in (
        ("/api/auth/me", "GET", {"headers": stale}),
        ("/api/auth/profile", "POST", {"headers": origin, "json": {}}),
        ("/api/auth/logout", "POST", {"headers": stale}),
        (f"/api/jobs/987654/result.zip?session_context={admin_context}", "GET", {}),
    ):
        response = client.request(method, path, **kwargs)
        assert response.status_code == 409 and response.json()["detail"] == "SESSION_CHANGED"
    mismatched_origin = {**current, "Origin": "https://unrelated.example"}
    assert client.post("/api/auth/profile", headers=mismatched_origin, json={}).status_code == 403
    assert client.get(f"/api/jobs/987654/result.zip?session_context={member_context}").status_code == 404
    assert client.get("/api/auth/me", headers=bearer(member_context)).status_code == 401
    assert client.post("/api/auth/logout", headers=current).status_code == 200
    assert client.get("/api/auth/me").status_code == 401

    monkeypatch.setenv("JOBQUEUE_SECURE_COOKIE", "1")
    forced = login(make_client()).raise_for_status()
    assert "Secure" in forced.headers["set-cookie"]


def test_login_has_no_idle_or_absolute_timeout_even_after_restart(make_client):
    client = make_client()
    response = login(client).raise_for_status()
    cookie = response.headers["set-cookie"].lower()
    assert "max-age=" not in cookie and "expires=" not in cookie
    assert "httponly" in cookie and "samesite=lax" in cookie
    context = response.json()["session_context"]
    token_hash = auth.hash_session_token(client.cookies.get(auth.SESSION_COOKIE_NAME))
    last_seen = time.time() - 365 * 86400
    headers = {auth.SESSION_CONTEXT_HEADER: context}

    with db.get_conn() as conn:
        conn.execute("UPDATE sessions SET created_at=?, last_seen_at=? WHERE token_hash=?",
                     (last_seen, last_seen, token_hash))
        db.init_db()
        login(make_client()).raise_for_status()
        assert client.get("/api/auth/me", headers=headers).status_code == 200
        assert conn.execute("SELECT last_seen_at FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()[0] == last_seen

        activity = {**headers, auth.SESSION_ACTIVITY_HEADER: "1"}
        assert client.get("/api/auth/me", headers=activity).status_code == 200
        assert conn.execute("SELECT last_seen_at FROM sessions WHERE token_hash=?", (token_hash,)).fetchone()[0] > last_seen
    client.post("/api/auth/logout", headers=headers).raise_for_status()
    assert client.get("/api/auth/me").status_code == 401


def test_upgrade_keeps_active_sessions_without_reviving_expired_logins(make_client):
    live, expired, idle = make_client(), make_client(), make_client()
    now = time.time()
    with db.get_conn() as conn:
        for client, expiry, last_seen in ((live, now + 3600, now), (expired, now - 5, now), (idle, now + 3600, now - 3600)):
            login(client).raise_for_status()
            key = auth.hash_session_token(client.cookies.get(auth.SESSION_COOKIE_NAME))
            conn.execute("UPDATE sessions SET expires_at=?, last_seen_at=? WHERE token_hash=?", (expiry, last_seen, key))
    db.init_db()
    assert live.get("/api/auth/me").status_code == 200
    assert expired.get("/api/auth/me").status_code == 401
    assert idle.get("/api/auth/me").status_code == 401


def test_bearer_logout_revokes_the_selected_session_only(make_client):
    first, second = make_client(), make_client()
    cli_credentials = login(first, headers=CLI_LOGIN).raise_for_status().json()
    first_session = first.cookies.get(auth.SESSION_COOKIE_NAME)
    login(second).raise_for_status()

    assert second.get("/api/auth/me", headers=bearer(first_session)).status_code == 200
    logged_out = second.post("/api/auth/logout", headers=bearer(first_session)).raise_for_status()
    assert "set-cookie" not in logged_out.headers
    assert first.get("/api/auth/me").status_code == 401
    assert second.get("/api/auth/me", headers=bearer(first_session)).status_code == 401
    assert second.get("/api/auth/me").status_code == 200
    assert second.get("/api/auth/me", headers=bearer(cli_credentials["user"]["api_token"])).status_code == 200


@pytest.mark.parametrize("action", ["change", "reset", "promote", "demote", "disable"])
def test_security_changes_revoke_all_old_credentials(make_client, action):
    admin, first, second, cli = (make_client() for _ in range(4))
    login(admin).raise_for_status()
    target = create_user(admin, role="admin" if action == "demote" else "user")
    endpoint = f"/api/users/{target['user_id']}"
    logged = login(first, "member", USER_PASSWORD, headers=CLI_LOGIN).raise_for_status().json()
    old_cli = bearer(logged["user"]["api_token"])
    login(second, "member", USER_PASSWORD).raise_for_status()

    next_password = USER_PASSWORD
    if action == "change":
        next_password = NEW_PASSWORD
        response = first.post(
            "/api/auth/password", json={"current_password": USER_PASSWORD, "new_password": NEW_PASSWORD},
        ).raise_for_status()
        assert "Max-Age=0" in response.headers["set-cookie"]
    elif action == "reset":
        next_password = NEW_PASSWORD
        admin.patch(endpoint, json={"new_password": NEW_PASSWORD}).raise_for_status()
    else:
        change = {"promote": {"role": "admin"}, "demote": {"role": "user"}, "disable": {"is_active": False}}
        admin.patch(endpoint, json=change[action]).raise_for_status()
        if action == "disable":
            assert login(cli, "member", USER_PASSWORD).status_code == 403
            admin.patch(endpoint, json={"is_active": True}).raise_for_status()

    assert first.get("/api/auth/me").status_code == 401
    assert second.get("/api/auth/me").status_code == 401
    assert cli.get("/api/auth/me", headers=old_cli).status_code == 401
    assert admin.get("/api/users").status_code == 200
    renewed = login(first, "member", next_password, headers=CLI_LOGIN).raise_for_status().json()["user"]
    assert renewed["role"] == ("admin" if action == "promote" else "user")
    assert bearer(renewed["api_token"]) != old_cli


@pytest.mark.parametrize("mutation", ["reset", "disable_enable"])
def test_inflight_login_cannot_restore_revoked_credentials(make_client, monkeypatch, mutation):
    admin, member = make_client(), make_client()
    login(admin).raise_for_status()
    target = create_user(admin)
    endpoint = f"/api/users/{target['user_id']}"
    reached, proceed = Event(), Event()
    original = db.record_user_login_and_session

    def delayed_issue(**kwargs):
        if kwargs["user_id"] == target["user_id"]:
            reached.set()
            assert proceed.wait(10)
        return original(**kwargs)

    monkeypatch.setattr(db, "record_user_login_and_session", delayed_issue)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(login, member, "member", USER_PASSWORD, headers=CLI_LOGIN)
        try:
            assert reached.wait(10)
            if mutation == "reset":
                admin.patch(endpoint, json={"new_password": NEW_PASSWORD}).raise_for_status()
            else:
                admin.patch(endpoint, json={"is_active": False}).raise_for_status()
                admin.patch(endpoint, json={"is_active": True}).raise_for_status()
        finally:
            proceed.set()
        response = pending.result(timeout=10)
    assert response.status_code == 401
    assert "set-cookie" not in response.headers and "api_token" not in response.text
    next_password = NEW_PASSWORD if mutation == "reset" else USER_PASSWORD
    assert login(member, "member", next_password).status_code == 200


def test_concurrent_admin_changes_preserve_one_active_admin(make_client, monkeypatch):
    first, second = make_client(), make_client()
    first_id = login(first).raise_for_status().json()["user"]["user_id"]
    second_id = create_user(first, "second_admin", "admin")["user_id"]
    login(second, "second_admin", USER_PASSWORD).raise_for_status()
    assert first.patch(f"/api/users/{first_id}", json={"is_active": False}).status_code == 400
    pre_write = Barrier(2, timeout=10)
    original = db.admin_update_user

    def concurrent_update(*args, **kwargs):
        pre_write.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "admin_update_user", concurrent_update)
    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = [
            executor.submit(first.patch, f"/api/users/{second_id}", json={"role": "user"}),
            executor.submit(second.patch, f"/api/users/{first_id}", json={"role": "user"}),
        ]
        assert sorted(attempt.result(timeout=12).status_code for attempt in attempts) == [200, 401]
    assert len([row for row in db.list_users() if row["role"] == "admin" and row["is_active"]]) == 1


def test_password_limit_releases_success_and_retains_failed_attempts(make_client, monkeypatch):
    client = make_client()
    monkeypatch.setattr(db, "PASSWORD_ATTEMPTS_PER_ACCOUNT", 3)
    monkeypatch.setattr(db, "PASSWORD_ATTEMPTS_PER_SOURCE", 4)
    assert login(client, password="wrong").status_code == 401
    for _ in range(5):
        assert login(client).status_code == 200

    with db.get_conn() as conn:
        counters = conn.execute("SELECT scope, attempts FROM password_attempt_limits").fetchall()
        assert dict(counters) == {"login_source": 1, "login_account": 1}

    clients = [make_client() for _ in range(5)]
    with ThreadPoolExecutor(max_workers=len(clients)) as executor:
        attempts = [executor.submit(login, other, "unknown", "wrong") for other in clients]
        results = [result.result(timeout=10) for result in attempts]
    assert sorted(response.status_code for response in results) == [401, 401, 401, 429, 429]
    assert all(int(response.headers["Retry-After"]) > 0 for response in results if response.status_code == 429)
    assert login(client).status_code == 429
    with db.get_conn() as conn:
        conn.execute("UPDATE password_attempt_limits SET expires_at = 0")
    assert login(client).status_code == 200
