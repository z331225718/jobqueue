"""End-to-end access checks with two engineers, an operator and one authorized Worker."""

from concurrent.futures import ThreadPoolExecutor
import io
from pathlib import Path
import threading
import zipfile

from fastapi.testclient import TestClient
import pytest

from cluster_helpers import ADMIN_PASSWORD, worker_headers
from test_dispatch_protocol import api, lease, machine
from server import config, db, launch, main, projects, storage


def engineer(admin, username):
    credentials = {"username": username, "password": "Lab-account-64!test"}
    admin.post("/api/users", json=credentials).raise_for_status()
    client = TestClient(main.app)
    client.post("/api/auth/login", json=credentials).raise_for_status()
    return client


def test_multipart_authentication_happens_before_parsing(api):
    guest = TestClient(main.app)
    malformed = {"Content-Type": "multipart/form-data"}
    for path in ("/api/jobs/submit_upload", "/api/jobs/1001/result"):
        response = guest.post(path, headers=malformed, content=b"invalid")
        assert response.status_code == 401
        assert "no-store" in response.headers["Cache-Control"]
    too_large = {"Content-Length": str(storage.MAX_ARCHIVE_UNCOMPRESSED_BYTES + 10 * 1024**2)}
    assert api.post("/api/jobs/submit_upload", headers=too_large, content=b"").status_code == 413


def project(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "board.aedt").write_text("test")
    return {"operator_dir": str(path), "entry_file": "board.aedt", "solver": "ansys", "solver_version": "v261"}


def test_queue_ownership_before_limit_and_every_result_route(api):
    alice, bob = engineer(api, "alice"), engineer(api, "bob")
    url = "/api/jobs/submit_upload"
    params = {"entry_file": "secret.sp", "solver_mode": "mock", "job_name": "same", "submit_user": "admin"}
    files = {"files": ("secret.sp", b"test")}
    job = alice.post(url, data=params, files=files).raise_for_status().json()["job"]
    assert job["submit_user"] == "alice"
    bob.post(url, data=params, files=files).raise_for_status()
    path = f"/api/jobs/{job['job_id']}"
    summary = alice.get("/api/jobs?job_name=same&summary=1&limit=1").json()["jobs"]
    assert [row["job_id"] for row in summary] == [job["job_id"]]
    assert not {"input_zip_path", "result_zip_path", "input_manifest", "returned_files"} & summary[0].keys()
    assert summary[0]["returned_file_count"] == 0 and not summary[0]["has_result_zip"]
    assert alice.post(path + "/ack_return", json={"purge_staging": True}).status_code == 409
    assert len(api.get("/api/jobs?job_name=same").json()["jobs"]) == 2
    assert bob.get("/api/jobs?submit_user=alice").json() == {"jobs": []}
    for endpoint in ("", "/logs", "/result.zip", "/files/output.txt"):
        assert bob.get(path + endpoint).status_code == 403
    for endpoint in ("/cancel", "/ack_return"):
        assert bob.post(path + endpoint, json={}).status_code == 403
    assert alice.get(path + "/result.zip").status_code == 404
    assert alice.get(path + "/files/output.txt").status_code == 404
    assert "no-store" in alice.get(path).headers["Cache-Control"]
    assert Path(job["input_zip_path"]).is_file()
    assert api.post(path + "/cancel").json()["job"]["status"] == "CANCELLED"
    assert not Path(job["input_zip_path"]).exists()


def test_personal_projects_and_demo_names_are_isolated(api, tmp_path, monkeypatch):
    monkeypatch.setenv("JOBQUEUE_PROJECT_ROOT", str(tmp_path / "profiles"))
    alice, bob = engineer(api, "alice"), engineer(api, "bob")
    a, b = [c.get("/api/fs/browse").raise_for_status().json() for c in (alice, bob)]
    root = Path(a["current_path"])
    assert root.parent == tmp_path / "profiles" and root.is_dir()
    assert str(root) != b["current_path"] and not a["parent_path"] and not a["shortcuts"]
    assert alice.get("/api/overview").json()["demo_root"] == str(root)
    body = project(root / "private")
    for blocked in (root, root.parent, config.DATA_DIR, root / "private"):
        assert bob.get("/api/fs/browse", params={"path": str(blocked)}).status_code == 403
    assert bob.post("/api/jobs/submit_path", json=body).status_code == 403
    assert alice.post("/api/jobs/submit_path", json=body).status_code == 200
    assert api.post("/api/jobs/submit_path", json=dict(body, operator_dir=str(config.DATA_DIR))).status_code == 403
    assert bob.post("/api/jobs/submit_upload", data={"operator_dir": str(root), "entry_file": "x.sp",
                    "submit_mode": "server_path"}, files={"files": ("x.sp", b"test")}).status_code == 400
    monkeypatch.setenv("JOBQUEUE_ALLOW_CUSTOM", "1")
    assert alice.post("/api/jobs/submit_path", json=dict(body, solver="custom")).status_code == 403
    with ThreadPoolExecutor(3) as pool:
        jobs = list(pool.map(lambda c: c.post("/api/demo/create_and_submit", json={}).raise_for_status()
                             .json()["job"], [alice, alice, bob]))
    paths = [Path(j["operator_dir"]) for j in jobs]
    assert len(set(paths)) == 3 and all(path.is_dir() for path in paths)
    assert all(path.is_relative_to(root) for path in paths[:2])
    assert paths[2].is_relative_to(b["current_path"])


def test_concurrent_server_paths_exclude_ancestors_and_release_after_cancel(api, tmp_path):
    base = tmp_path / "parallel"
    bodies = [project(base), project(base / "subdir")]
    start = threading.Barrier(6)

    def submit(index):
        start.wait(timeout=10)
        return api.post("/api/jobs/submit_path", json=bodies[index % 2])

    with ThreadPoolExecutor(6) as pool:
        responses = list(pool.map(submit, range(6)))
    assert sorted(r.status_code for r in responses) == [200, 409, 409, 409, 409, 409]
    job, = api.get("/api/jobs").json()["jobs"]
    api.post(f"/api/jobs/{job['job_id']}/cancel").raise_for_status()
    assert not Path(job["input_zip_path"]).exists()
    api.post("/api/jobs/submit_path", json=bodies[0]).raise_for_status()


@pytest.mark.parametrize("old_record", [False, True])
def test_writeback_rechecks_owner_and_preserves_download(api, tmp_path, old_record, monkeypatch):
    machine(api, "a").raise_for_status()
    alice = engineer(api, "alice")
    profile = alice.get("/api/auth/me").json()["user"]
    folder = projects.personal_directory(profile, create=True) / "case"
    job = alice.post("/api/jobs/submit_path", json=project(folder)).raise_for_status().json()["job"]
    url = f"/api/jobs/{job['job_id']}"
    assigned = lease(api, "a")
    headers = worker_headers("a", assigned["execution_id"])
    api.post(url + "/started", json={"worker_id": "a"}, headers=headers).raise_for_status()
    if old_record:
        with db.get_conn() as conn:
            conn.execute("UPDATE jobs SET writeback_user_id=NULL WHERE job_id=?", (job["job_id"],))
    else:
        api.patch(f"/api/users/{profile['user_id']}", json={"is_active": False}).raise_for_status()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("output.txt", "result")
    files = {"archive": ("result.zip", buf.getvalue())}
    with monkeypatch.context() as m:
        m.setattr(storage, "MAX_ARCHIVE_BYTES", 2)
        assert api.post(url + "/result", files=files, headers=headers).status_code == 400
    assert api.post(url + "/result", files={"archive": ("bad.zip", b"")}, headers=headers).status_code == 400
    response = api.post(url + "/result", files=files, headers=headers).raise_for_status()
    assert response.json()["job"]["return_status"] == "WRITEBACK_FAILED"
    assert not (folder / "output.txt").exists()
    assert api.get(url + "/result.zip").content == buf.getvalue()
    summary = api.get("/api/jobs?summary=1").json()["jobs"][0]
    assert summary["has_result_zip"] and summary["returned_file_count"] == 1
    assert api.post(url + "/ack_return", json={"purge_staging": True}).status_code == 409
    assert api.get(url + "/result.zip").content == buf.getvalue()
    assert not list((main.STAGING_DIR / str(job["job_id"])).glob("*.part"))


def test_disabled_account_and_revoked_node_not_reported_as_schedulable(api, monkeypatch):
    machine(api, "a").raise_for_status()
    alice = engineer(api, "alice")
    uid = alice.get("/api/auth/me").json()["user"]["user_id"]
    job = alice.post("/api/demo/create_and_submit", json={}).raise_for_status().json()["job"]
    api.patch(f"/api/users/{uid}", json={"is_active": False}).raise_for_status()
    assert "已停用" in api.get("/api/jobs").json()["jobs"][0]["queue_reason"]
    assert "已停用" in api.get(f"/api/jobs/{job['job_id']}").json()["job"]["queue_reason"]
    assert lease(api, "a") is None
    monkeypatch.setenv("JOBQUEUE_WORKER_KEYS", "{}")
    assert api.get("/api/overview").json()["workers"][0]["status"] == "OFFLINE"


def test_public_kits_are_credential_free_and_use_the_https_address(api, monkeypatch):
    token = api.post("/api/auth/token/reveal", json={"password": ADMIN_PASSWORD}).raise_for_status().json()["api_token"]
    monkeypatch.setenv("JOBQUEUE_PUBLIC_URL", "https://master.example.test:8443/")
    for package in ["cli", "worker"]:
        resp = api.get(f"/api/bootstrap/{package}_kit.zip").raise_for_status()
        with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
            payload = b"".join(archive.read(p) for p in archive.namelist())
            assert "cli_config.json" not in [Path(p).name for p in archive.namelist()]
            if package == "cli":
                assert "jobqueue_cli/server/storage.py" in archive.namelist()
                assert b"JOBQUEUE_SERVER=" not in archive.read("jobqueue_cli/bjobs.bat")
            assert token.encode() not in payload and ADMIN_PASSWORD.encode() not in payload
            assert b"https://master.example.test:8443" in payload
    monkeypatch.delenv("JOBQUEUE_PUBLIC_URL")
    assert api.get("/api/bootstrap/cli_kit.zip", headers={"Host": "bad&host"}).status_code == 400


def test_non_loopback_listener_requires_tls_and_pair_must_exist(monkeypatch, tmp_path):
    for key in ("JOBQUEUE_TLS_CERTFILE", "JOBQUEUE_TLS_KEYFILE"):
        monkeypatch.delenv(key, raising=False)
    assert launch.tls_options("127.0.0.1") == launch.tls_options("::1") == {}
    with pytest.raises(SystemExit):
        launch.tls_options("0.0.0.0")
    cert, key = tmp_path / "server.crt", tmp_path / "server.key"
    cert.touch()
    monkeypatch.setenv("JOBQUEUE_TLS_CERTFILE", str(cert))
    with pytest.raises(SystemExit):
        launch.tls_options("localhost")
    key.touch()
    monkeypatch.setenv("JOBQUEUE_TLS_KEYFILE", str(key))
    assert launch.tls_options("0.0.0.0") == {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}


def test_fresh_and_previously_uninitialized_databases_prompt_again(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "init.db")
    monkeypatch.setattr(db, "DB_PATH", config.DB_PATH)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "init_data")
    monkeypatch.setattr(config, "STAGING_DIR", tmp_path / "init_data" / "staging")
    monkeypatch.setattr(config, "DEMO_ROOT", tmp_path / "init_demo")
    monkeypatch.delenv("JOBQUEUE_ADMIN_PASS", raising=False)
    assert launch._empty_installation()
    with pytest.raises(RuntimeError, match="JOBQUEUE_ADMIN_PASS"):
        db.init_db()
    assert launch._empty_installation()
    monkeypatch.setenv("JOBQUEUE_ADMIN_PASS", ADMIN_PASSWORD)
    db.init_db()
    assert not launch._empty_installation()
