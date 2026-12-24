"""Worker credentials and dispatch policy with an isolated Master and scratch space."""

import io
import json
from pathlib import Path
import zipfile

import pytest
from fastapi.testclient import TestClient

from cluster_helpers import ADMIN_PASSWORD, configure_master, worker_headers, worker_key
from server import auth, config, db, main
from worker import worker


@pytest.fixture
def api(tmp_path, monkeypatch):
    configure_master(monkeypatch, ["node-a", "node-b"])
    for module, attr, value in (
        (config, "DATA_DIR", tmp_path),
        (config, "STAGING_DIR", tmp_path / "staging"),
        (config, "DEMO_ROOT", tmp_path / "demo"),
        (db, "DB_PATH", tmp_path / "test.db"),
        (main, "STAGING_DIR", tmp_path / "staging"),
    ):
        monkeypatch.setattr(module, attr, value)
    with TestClient(main.app, base_url="https://testserver") as client:
        yield client


def _node_payload(worker_id, protocol=2):
    return {
        "worker_id": worker_id, "hostname": worker_id, "protocol": protocol, "cpu_cores": 8,
        "cpu_usage_percent": 10, "total_ram_gb": 32, "free_ram_gb": 26,
        "scratch_free_gb": 100, "solvers": {"hspice": {"mock_supported": True}},
    }


def _register(api, worker_id, protocol=2):
    return api.post("/api/workers/register", json=_node_payload(worker_id, protocol), headers=worker_headers(worker_id))


def _lease(api, worker_id="node-a", protocol=2):
    reply = api.post(f"/api/workers/{worker_id}/lease", json={"protocol": protocol}, headers=worker_headers(worker_id))
    return reply.raise_for_status().json()["job"]


def _archive(filename):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(filename, "fixture")
    return stream.getvalue()


def _queue_job(tmp_path, *, submitter="admin", solver="hspice", mode="mock", target="node-a", preferred="", queue="normal"):
    job = db.create_job(
        job_name="fixture", submit_user=submitter, operator_host="", operator_dir="", submit_mode="upload",
        queue=queue, solver=solver, solver_mode=mode, entry_file="case.sp", extra_args="", req_cores=2,
        req_ram_gb=2, target_host=target, preferred_host=preferred, return_mode="outputs_only", timeout_sec=60,
    )
    job_id = job["job_id"]
    archive = _archive("case.sp")
    directory = tmp_path / "staging" / str(job_id)
    directory.mkdir()
    package = directory / "input.zip"
    package.write_bytes(archive)
    db.set_job_input_package(job_id, str(package), {"case.sp": {"size": 7}})
    return job_id, archive


def _account(username, role="user"):
    db.create_user(username=username, display_name=username, role=role, password_hash=auth.hash_password(ADMIN_PASSWORD))
    return db.get_user_auth_row(username)


def test_register_heartbeat_and_lease_require_matching_node_credentials(api):
    operator = _account("engineer")
    user_auth = {"Authorization": f"Bearer {operator['api_token']}"}
    assert api.get("/api/auth/me", headers=user_auth).is_success

    register = "/api/workers/register"
    heartbeat = "/api/workers/node-a/heartbeat"
    lease = "/api/workers/node-a/lease"
    wrong_key = {**worker_headers("node-a"), "X-JobQueue-Worker-Key": worker_key("node-b")}
    for headers in ({}, user_auth, wrong_key, worker_headers("unlisted")):
        assert api.post(register, json=_node_payload("node-a"), headers=headers).status_code == 401
        assert api.post(heartbeat, json={}, headers=headers).status_code == 401
        assert api.post(lease, json={"protocol": 2}, headers=headers).status_code == 401

    headers = worker_headers("node-a")
    assert api.post(heartbeat, json={}, headers=headers).status_code == 404
    assert api.post(lease, json={"protocol": 2}, headers=headers).status_code == 404
    assert api.post(register, json=_node_payload("node-b"), headers=headers).status_code == 403
    assert _register(api, "node-a").is_success
    assert api.post(heartbeat, json={}, headers=worker_headers("node-b")).status_code == 403
    assert api.post(lease, json={"protocol": 2}, headers=worker_headers("node-b")).status_code == 403
    assert api.post(heartbeat, json={}, headers=headers).is_success
    assert _lease(api) is None


@pytest.mark.parametrize("keys", [
    None, "{", "[]", '{"node-a":"short"}',
    json.dumps({"node-a": worker_key("node-a"), "node-b": worker_key("node-a")}),
    f'{{"node-a":"{worker_key("node-a")}","node-a":"{worker_key("node-b")}"}}',
])
def test_missing_or_invalid_keys_disable_worker_access(api, monkeypatch, keys):
    if keys is None:
        monkeypatch.delenv("JOBQUEUE_WORKER_KEYS")
    else:
        monkeypatch.setenv("JOBQUEUE_WORKER_KEYS", keys)
    assert _register(api, "node-a").status_code == 401
    assert db.list_workers() == []


def test_worker_job_requests_require_owner_and_current_execution(api, tmp_path):
    assert _register(api, "node-a").is_success
    assert _register(api, "node-b").is_success
    job_id, archive = _queue_job(tmp_path)
    execution_id = _lease(api)["execution_id"]
    job = f"/api/jobs/{job_id}"
    current = worker_headers("node-a", execution_id)
    wrong_owner = worker_headers("node-b", execution_id)
    stale = worker_headers("node-a", "stale")
    operator = _account("engineer")
    user_auth = {"Authorization": f"Bearer {operator['api_token']}", "X-JobQueue-Execution-ID": execution_id}

    def verify_denied(method, action, status, headers, **kwargs):
        response = api.request(method, f"{job}/{action}", headers=headers, **kwargs)
        assert response.status_code == status, response.text

    worker_id = "node-b"
    report = {"worker_id": worker_id, "status": "FAILED"}
    for action, method, kwargs in (
        ("input.zip", "GET", {}),
        ("started", "POST", {"json": {"worker_id": worker_id}}),
        ("release", "POST", {"json": {"worker_id": worker_id, "reason": "Fixture"}}),
        ("logs", "POST", {"json": {"lines": [{"line": "unauthorized"}]}}),
        ("complete", "POST", {"json": report}),
    ):
        verify_denied(method, action, 401, user_auth, **kwargs)
        verify_denied(method, action, 409, wrong_owner, **kwargs)
        if "worker_id" in kwargs.get("json", {}):
            verify_denied(method, action, 403, current, **kwargs)
            kwargs["json"]["worker_id"] = "node-a"
        verify_denied(method, action, 409, stale, **kwargs)
        verify_denied(method, action, 409, worker_headers("node-a"), params={"execution_id": execution_id}, **kwargs)

    heartbeat = "/api/workers/node-a/heartbeat"
    assert api.post(heartbeat, headers=stale, json={"job_id": job_id}).status_code == 409
    assert api.post(heartbeat, headers=current, json={}).status_code == 409
    assert api.post(heartbeat, headers=worker_headers("node-a"), json={
        "job_id": job_id, "execution_id": execution_id,
    }).status_code == 409
    assert api.post("/api/workers/node-b/heartbeat", headers=wrong_owner, json={"job_id": job_id}).status_code == 409
    assert api.post(heartbeat, headers=current, json={"job_id": job_id}).is_success

    for _ in range(2):
        downloaded = api.get(f"{job}/input.zip", headers=current)
        assert downloaded.is_success and downloaded.content == archive
        assert "no-store" in downloaded.headers["Cache-Control"]
    assert api.post(f"{job}/started", headers=current, json={"worker_id": "node-a"}).is_success
    assert api.post(f"{job}/logs", headers=current, json={"lines": [{"line": "authorized"}]}).is_success
    assert [line["line"] for line in db.get_job_logs(job_id)] == ["authorized"]

    files = {"archive": ("result.zip", _archive("out.txt"))}
    verify_denied("POST", "result", 401, user_auth, files=files)
    verify_denied("POST", "result", 409, wrong_owner, files=files)
    verify_denied("POST", "result", 409, stale, files=files)
    assert api.post(f"{job}/result", files=files, headers=current).is_success
    completed = api.post(f"{job}/complete", headers=current, json={"worker_id": "node-a", "status": "SUCCEEDED"})
    assert completed.is_success and completed.json()["job"]["status"] == "SUCCEEDED"
    assert "execution_id" not in completed.json()["job"]


def test_released_job_gets_new_execution_when_leased_to_same_node(api, tmp_path):
    assert _register(api, "node-a").is_success
    job_id, _ = _queue_job(tmp_path)
    first = worker_headers("node-a", _lease(api)["execution_id"])
    job = f"/api/jobs/{job_id}"
    assert api.post(f"{job}/release", headers=first, json={
        "worker_id": "node-a", "reason": "Preflight", "free_ram_gb": 26, "scratch_free_gb": 100,
    }).is_success
    with db.get_conn() as conn:
        conn.execute("UPDATE jobs SET blocked_until=0 WHERE job_id=?", (job_id,))
    second = worker_headers("node-a", _lease(api)["execution_id"])
    assert first != second
    assert api.get(f"{job}/input.zip", headers=first).status_code == 409
    assert api.get(f"{job}/input.zip", headers=second).is_success


def test_legacy_protocol_requires_explicit_enablement_and_node_credentials(api, tmp_path, monkeypatch):
    assert _register(api, "node-a", protocol=1).status_code == 403
    monkeypatch.setenv("JOBQUEUE_ALLOW_LEGACY_WORKERS", "1")
    assert api.post("/api/workers/register", json=_node_payload("node-a", 1)).status_code == 401
    assert _register(api, "node-a", protocol=1).is_success
    assert _register(api, "node-b").is_success
    job_id, _ = _queue_job(tmp_path)
    assert _lease(api, protocol=1)["execution_id"] == ""
    url = f"/api/jobs/{job_id}/input.zip"
    assert api.get(url).status_code == 401
    assert api.get(url, headers=worker_headers("node-b")).status_code == 409
    assert api.get(url, headers=worker_headers("node-a")).is_success
    monkeypatch.delenv("JOBQUEUE_ALLOW_LEGACY_WORKERS")
    assert api.get(url, headers=worker_headers("node-a")).status_code == 409
    assert api.post("/api/workers/node-a/heartbeat", json={}, headers=worker_headers("node-a")).status_code == 404


def test_worker_without_provisioned_credentials_cannot_reserve_a_queue_slot(api, tmp_path):
    db.upsert_worker_register(_node_payload("old-worker"))
    assert _register(api, "node-a").is_success
    job_id, _ = _queue_job(tmp_path, target="", preferred="old-worker")
    assert _lease(api)["job_id"] == job_id


def test_queued_custom_policy_and_disabled_owner_are_checked_on_dispatch(api, tmp_path, monkeypatch):
    assert _register(api, "node-a").is_success
    _account("operator")
    _account("disabled")
    _account("second-admin", "admin")
    with db.get_conn() as conn:
        conn.execute("UPDATE users SET is_active=0 WHERE username='disabled'")
    _queue_job(tmp_path, submitter="disabled", queue="high")
    _queue_job(tmp_path, submitter="operator", solver="custom", mode="real", queue="high")
    _queue_job(tmp_path, solver="custom", mode="mock", queue="high")
    custom, _ = _queue_job(tmp_path, submitter="second-admin", solver="custom", mode="real", queue="high")
    standard, _ = _queue_job(tmp_path)

    leased = _lease(api)
    assert leased["job_id"] == standard
    assert api.post(f"/api/jobs/{standard}/complete", headers=worker_headers("node-a", leased["execution_id"]),
                    json={"worker_id": "node-a", "status": "FAILED"}).is_success
    assert _lease(api) is None
    monkeypatch.setenv("JOBQUEUE_ALLOW_CUSTOM", "1")
    leased_custom = _lease(api)
    assert leased_custom["job_id"] == custom

    with db.get_conn() as conn:
        conn.execute("UPDATE users SET role='user' WHERE username='second-admin'")
    reply = api.post(f"/api/jobs/{custom}/started", headers=worker_headers("node-a", leased_custom["execution_id"]),
                     json={"worker_id": "node-a"})
    assert reply.status_code == 403
    assert db.get_job(custom)["status"] == "DISPATCHED"


def test_public_worker_downloads_never_include_provisioned_secrets(api):
    response = api.get("/api/bootstrap/worker_kit.zip")
    assert response.is_success
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        entries = [archive.read(name) for name in archive.namelist()]
    for route in ("/api/bootstrap/worker.py", "/api/bootstrap/install_worker.ps1"):
        response = api.get(route)
        assert response.is_success
        entries.append(response.content)
    assert all(worker_key("node-a").encode() not in entry and worker_key("node-b").encode() not in entry for entry in entries)


@pytest.mark.parametrize("url", [
    "http://master.example:0", "http://master/?auth=foo", "http://master/#fragment",
    "http://local host.example", "http://127.0.0.1@master.example", "ftp://127.0.0.1",
])
def test_worker_rejects_invalid_master_before_building_transport(url, monkeypatch):
    monkeypatch.setattr(worker.urllib.request, "build_opener", lambda *args: pytest.fail("Transport created"))
    with pytest.raises(ValueError, match="HTTPS"):
        worker.MasterClient(url, worker_id="node-a", worker_key=worker_key("node-a"))


@pytest.mark.parametrize(("url", "expected"), [
    ("https://master.example:8000/", "https://master.example:8000"),
    ("http://master.example:8000/", "http://master.example:8000"),
    ("http://192.0.2.5:8000", "http://192.0.2.5:8000"),
    ("http://[2001:db8::1]:8000", "http://[2001:db8::1]:8000"),
    ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
    ("http://localhost:8000", "http://127.0.0.1:8000"),
    ("http://[::1]:8000", "http://[::1]:8000"),
])
def test_worker_allows_https_and_lan_http(url, expected):
    client = worker.MasterClient(url, worker_id="node-a", worker_key=worker_key("node-a"))
    assert client.base_url == expected
    redirect = next(handler for handler in client.opener.handlers
                    if isinstance(handler, worker.urllib.request.HTTPRedirectHandler))
    assert redirect.redirect_request(None, None, 302, "Redirect", {}, "http://master.example") is None


def test_worker_installer_uses_the_actual_http_or_https_address(api):
    path = "/api/bootstrap/install_worker.ps1"
    response = api.get(f"http://testserver{path}")
    assert response.is_success and "http://testserver" in response.text
    response = api.get(f"http://127.0.0.1:8000{path}")
    assert response.is_success and "http://127.0.0.1:8000" in response.text
    response = api.get(path)
    assert response.is_success and "https://testserver" in response.text
    assert "-MaximumRedirection 0" in response.text


def test_worker_sends_authentication_headers_on_every_transport(tmp_path, monkeypatch):
    client = worker.MasterClient("https://testserver", worker_id="node-a", worker_key=worker_key("node-a"))
    observed = []

    def respond(req, timeout):
        headers = {name.lower(): value for name, value in req.header_items()}
        assert "?" not in req.full_url
        assert headers["x-jobqueue-worker-id"] == "node-a"
        assert headers["x-jobqueue-worker-key"] == worker_key("node-a")
        assert headers["x-jobqueue-execution-id"] == "run-1"
        observed.append(req.full_url)
        return io.BytesIO(b"{}")

    monkeypatch.setattr(client.opener, "open", respond)
    package = tmp_path / "package.zip"
    client.json_request("POST", "/api/jobs/1/logs", {"lines": []}, execution_id="run-1")
    client.download_file("/api/jobs/1/input.zip", package, execution_id="run-1")
    client.upload_file("/api/jobs/1/result", "archive", package, execution_id="run-1")
    assert len(observed) == 3


@pytest.mark.parametrize(("allowed", "mode"), [(False, "real"), (True, "mock"), (True, "real")])
def test_worker_custom_policy_and_solver_environment(tmp_path, monkeypatch, allowed, mode):
    monkeypatch.setenv("JOBQUEUE_ALLOW_CUSTOM", str(int(allowed)))
    monkeypatch.setenv("JOBQUEUE_WORKER_KEY", worker_key("node-a"))
    monkeypatch.setenv("JOBQUEUE_WORKER_KEYS", json.dumps({"node-a": worker_key("node-a")}))
    monkeypatch.setenv("SOLVER_LICENSE_TEST", "test fixture")
    completed = []
    launches = []

    class FakeMaster:
        def json_request(self, method, path, payload):
            if path.endswith("/complete"):
                completed.append(payload)
            return {"job": {}}

        def download_file(self, path, dest, cancelled):
            dest.write_bytes(_archive("case.sp"))

    def inspect_launch(command, **kwargs):
        assert kwargs["shell"]
        assert not any(name.upper().startswith("JOBQUEUE_") for name in kwargs["env"])
        assert kwargs["env"]["SOLVER_LICENSE_TEST"] == "test fixture"
        cwd = Path(kwargs["cwd"])
        assert cwd.relative_to(tmp_path).parts[1:] == ("work", "board", "run-1")
        assert all(Path(kwargs["env"][name]) == cwd.parents[2] / "tmp" for name in ("TEMP", "TMP", "TMPDIR"))
        assert (cwd.parents[2] / "tmp").is_dir()
        launches.append(command)
        raise OSError("Test has inspected the process environment")

    monkeypatch.setattr(worker.subprocess, "Popen", inspect_launch)
    worker.execute_job(FakeMaster(), "node-a", tmp_path, {}, {
        "worker_root": str(tmp_path), "work_dir": "board/run-1",
        "job_id": 1, "solver": "custom", "solver_mode": mode, "entry_file": "fixture-command",
    })
    assert len(launches) == int(allowed and mode == "real")
    assert len(completed) == 1 and completed[0]["status"] == "FAILED"
    if not launches:
        assert "JOBQUEUE_ALLOW_CUSTOM=1" in completed[0]["error_message"]
