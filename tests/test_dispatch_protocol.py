"""Black-box contracts for the P0 dispatcher. All tests use private SQLite and ZIPs."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import sys
import threading
import time
import zipfile

from fastapi.testclient import TestClient
import pytest

from cluster_helpers import ADMIN_PASSWORD, configure_master, worker_headers

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server import config, db, main, scheduler


@pytest.fixture
def api(tmp_path, monkeypatch):
    configure_master(monkeypatch, ["a", "b", "alias", "old", "current", "node", "lab",
                                   *(f"s{i}" for i in range(10))], legacy=True, register=True)
    for module, attr, value in (
        (config, "DATA_DIR", tmp_path / "data"), (config, "STAGING_DIR", tmp_path / "staging"),
        (main, "STAGING_DIR", tmp_path / "staging"), (config, "DEMO_ROOT", tmp_path / "demo"),
        (config, "DB_PATH", tmp_path / "test.db"), (db, "DB_PATH", tmp_path / "test.db"),
    ):
        monkeypatch.setattr(module, attr, value)
    monkeypatch.delenv("JOBQUEUE_LICENSE_LIMITS", raising=False)
    monkeypatch.delenv("JOBQUEUE_RAM_RESERVE_GB", raising=False)
    with TestClient(main.app) as client:
        client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).raise_for_status()
        yield client


def machine(api, wid, total=64, free=56, protocol=2, hostname=None):
    return api.post("/api/workers/register", headers=worker_headers(wid), json={
        "worker_id": wid, "hostname": hostname or wid, "cpu_cores": 32, "physical_cores": 8,
        "total_ram_gb": total, "free_ram_gb": free, "cpu_usage_percent": 10, "protocol": protocol,
        "scratch_roots": {r"D:\scratch": 60},
        "disk_volumes": [{"drive": "D:", "total_gb": 100, "free_gb": 60,
                          "is_system": False, "roots": [r"D:\scratch"]}],
        "scratch_free_gb": 60, "solvers": {"ansys": {"installed": True, "version": "2026.1"}},
    })


def submit(api, tmp_path, **kwargs):
    folder = tmp_path / "project"
    if folder.exists():
        folder = tmp_path / f"project-{len(list(tmp_path.glob('project*')))}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "board.aedt").write_text("test")
    req = dict(operator_dir=str(folder), entry_file="board.aedt", solver="ansys",
               req_cores=8, req_ram_gb=32, solver_version="v261")
    req.update(kwargs)
    return api.post("/api/jobs/submit_path", json=req)


@pytest.mark.parametrize("current_worker", [True, False])
def test_old_and_new_worker_leases_do_not_restore_an_hour_limit(api, tmp_path, current_worker):
    machine(api, "node").raise_for_status()
    job = submit(api, tmp_path, timeout_sec=3600).raise_for_status().json()["job"]
    assert job["timeout_sec"] == 0
    jid = job["job_id"]
    with db.get_conn() as conn:
        conn.execute("UPDATE jobs SET timeout_sec=3600 WHERE job_id=?", (jid,))
    db.init_db()
    assert db.get_job(jid)["timeout_sec"] == 0
    payload = {"protocol": 2}
    if current_worker:
        payload["unlimited_runtime"] = True
    response = api.post("/api/workers/node/lease", headers=worker_headers("node"), json=payload)
    leased = response.raise_for_status().json()["job"]
    assert leased["job_id"] == jid
    if current_worker:
        assert leased["timeout_sec"] == 0
    else:
        # Old daemons interpret 0 as "kill immediately" and missing as "one hour".
        assert leased["timeout_sec"] > 100 * 365 * 86400
    assert db.get_job(jid)["timeout_sec"] == 0


def lease(api, wid, protocol=2):
    r = api.post(f"/api/workers/{wid}/lease", headers=worker_headers(wid), json={"protocol": protocol})
    assert r.is_success, r.text
    return r.json()["job"]


def lose_contact(jid):
    with db.get_conn() as c:
        c.execute("UPDATE jobs SET contact_at=? WHERE job_id=?", (time.time() - 600, jid))
    scheduler.run_watchdog_sweep()
    job = db.get_job(jid)
    assert job["status"] == "RECONCILING"
    return job["reconcile_at"]


def test_duplicate_machine_and_concurrent_pulls_do_not_double_allocate(api, tmp_path):
    assert machine(api, "a", hostname="BOX").is_success
    assert machine(api, "alias", hostname=" box ").status_code == 409
    assert machine(api, "a", hostname="different").status_code == 409
    assert len(api.get("/api/workers").json()["workers"]) == 1
    for _ in range(2):
        assert submit(api, tmp_path).is_success
    with ThreadPoolExecutor(2) as pool:
        leased = list(pool.map(lambda _: lease(api, "a"), range(2)))
    assert sum(j is not None for j in leased) == 1
    assert db.list_workers()[0]["dispatch_ram_gb"] == 0
    assert "预留" in db.list_jobs(status="QUEUED")[0]["queue_reason"]
    assert machine(api, "b").is_success
    assert lease(api, "b")["assigned_worker_host"] == "b"


def test_global_match_preflight_release_and_no_stale_writes(api, tmp_path):
    for wid in ("a", "b"):
        machine(api, wid).raise_for_status()
        assert lease(api, wid) is None
    jid = submit(api, tmp_path, preferred_host="a").json()["job"]["job_id"]
    url = f"/api/jobs/{jid}"
    assert lease(api, "b") is None
    first = lease(api, "a")
    assert first["ram_reserve_gb"] == 6.4
    assert first["worker_core_limit"] == 8
    assert "execution_id" not in api.get(url).json()["job"]
    assert "execution_id" not in api.get("/api/jobs").json()["jobs"][0]
    old = worker_headers("a", first["execution_id"])
    assert api.get(url+"/input.zip", headers=worker_headers("a")).status_code == 409
    assert api.get(url+"/input.zip", headers=old).is_success
    release = {"worker_id": "a", "free_ram_gb": 3, "scratch_free_gb": 60, "reason": "low memory"}
    assert api.post(url+"/release", headers=old, json=release).json()["job"]["status"] == "QUEUED"
    assert not db.list_workers()[0]["allocated_cores"]
    new = worker_headers("b", lease(api, "b")["execution_id"])
    assert new != old
    assert api.post(url+"/started", headers=new, json={"worker_id": "a"}).status_code == 403
    assert api.post(url+"/started", headers=new, json={"worker_id": "b"}).is_success
    assert api.post(url+"/release", headers=new, json={**release, "worker_id":"b"}).status_code == 409
    assert api.post(url+"/logs", headers=old, json={"lines":[{"line":"stale"}]}).status_code == 409
    assert db.get_job_logs(jid) == []
    assert api.post(url+"/complete", headers=old, json={"worker_id":"a","status":"SUCCEEDED"}).status_code == 409
    buf = io.BytesIO()
    with zipfile.ZipFile(buf,"w") as z:
        z.writestr("result.txt","content")
    part = {"archive": ("result.zip", buf.getvalue())}
    assert api.post(url+"/result", headers=old, files=part).status_code == 409
    assert not (tmp_path / "project/result.txt").exists()
    assert not list((tmp_path / "staging").rglob("*.part"))
    assert api.post(url+"/result", headers=new, files=part).is_success
    assert (tmp_path / "project/result.txt").read_text() == "content"
    assert lease(api, "b") is None
    assert api.post(url+"/complete", headers=new, json={"worker_id":"b","status":"SUCCEEDED"}).is_success
    assert all(not w["allocated_cores"] for w in db.list_workers())


def test_disconnect_holds_machine_until_original_contact_or_confirmation(api, tmp_path):
    machine(api, "a")
    machine(api, "b")
    jid = submit(api, tmp_path).json()["job"]["job_id"]
    orig = lease(api, "a")
    key = worker_headers("a", orig["execution_id"])
    url = f"/api/jobs/{jid}"
    api.post(url+"/started", headers=key, json={"worker_id":"a"}).raise_for_status()
    lost = lose_contact(jid)
    assert lease(api, "b") is None
    assert api.delete("/api/workers/a").status_code == 409
    assert db.list_workers()[0]["allocated_cores"] == 8
    assert api.post(url+"/logs", json={"lines":[]}, headers=key).json()["status"] == "RUNNING"
    lost_again = lose_contact(jid)
    payload = {"action":"requeue","confirmed_stopped":True,"reconcile_at":lost}
    assert api.post(url+"/resolve", json=payload).status_code == 409
    payload["reconcile_at"] = lost_again
    assert api.post(url+"/resolve", json={**payload,"confirmed_stopped":False}).status_code == 400
    assert api.post(url+"/resolve", json=payload).json()["job"]["status"] == "QUEUED"
    assert lease(api, "b")["job_id"] == jid
    assert api.post(url+"/complete", headers=key, json={"status":"SUCCEEDED","worker_id":"a"}).status_code == 409
    assert db.get_job(jid)["assigned_worker_id"] == "b"


@pytest.mark.parametrize("phase", ["DISPATCHED", "RUNNING", "STAGE_OUT"])
def test_execution_heartbeat_keeps_job_live_without_logs_and_restores_its_phase(api, tmp_path, phase):
    machine(api, "a").raise_for_status()
    jid = submit(api, tmp_path).json()["job"]["job_id"]
    key = lease(api, "a")["execution_id"]
    if phase != "DISPATCHED":
        db.mark_job_started(jid, "a", key)
    if phase == "STAGE_OUT":
        assert db.begin_result_writeback(jid, key, worker_id="a")
    heartbeat = {"job_id": jid, "free_ram_gb": 42}
    url = "/api/workers/a/heartbeat"
    with db.get_conn() as conn:
        conn.execute("UPDATE jobs SET contact_at=0 WHERE job_id=?", (jid,))
    reply = api.post(url, headers=worker_headers("a", key), json=heartbeat)
    reply.raise_for_status()
    assert key not in reply.text
    scheduler.run_watchdog_sweep()
    assert db.get_job(jid)["status"] == phase
    assert not any(e["event"] == "RECONCILING" for e in db.get_job_events(jid))

    lost = lose_contact(jid)
    api.post(url, headers=worker_headers("a", key), json=heartbeat).raise_for_status()
    api.post(url, headers=worker_headers("a", key), json=heartbeat).raise_for_status()
    job = db.get_job(jid)
    assert job["status"] == phase and job["contact_at"] >= lost
    assert job["reconcile_from"] is None and job["reconcile_at"] is None
    assert [e["event"] for e in db.get_job_events(jid)].count("RECONNECTED") == 1
    assert db.list_workers()[0]["allocated_cores"] == 8
    assert db.get_job_logs(jid) == []


def test_idle_wrong_and_late_heartbeats_cannot_revive_an_execution(api, tmp_path):
    machine(api, "a").raise_for_status()
    machine(api, "b").raise_for_status()
    jid = submit(api, tmp_path, target_host="a").json()["job"]["job_id"]
    key = lease(api, "a")["execution_id"]
    db.mark_job_started(jid, "a", key)
    lost = lose_contact(jid)
    before = db.get_job(jid)["contact_at"]
    original = {"job_id": jid, "execution_id": key}
    for worker, payload, expected in [
        ("a", {}, 200), ("a", {"job_id": jid}, 409), ("a", {"execution_id": key}, 409),
        ("a", {**original, "execution_id": ""}, 409), ("b", original, 409),
        ("a", {**original, "execution_id": "stale"}, 409), ("a", {**original, "job_id": jid + 1}, 409),
    ]:
        headers = worker_headers(worker, payload.get("execution_id", ""))
        body = {k: v for k, v in payload.items() if k != "execution_id"}
        assert api.post(f"/api/workers/{worker}/heartbeat", headers=headers, json=body).status_code == expected
        job = db.get_job(jid)
        assert job["status"] == "RECONCILING" and job["contact_at"] == before
    db.resolve_execution(jid, "requeue", lost, "admin")
    with db.get_conn() as conn:
        conn.execute("UPDATE jobs SET blocked_until=0 WHERE job_id=?", (jid,))
    new_key = lease(api, "a")["execution_id"]
    assert new_key != key
    lose_contact(jid)
    assert api.post("/api/workers/a/heartbeat", headers=worker_headers("a", key), json={"job_id": jid}).status_code == 409
    assert db.get_job(jid)["status"] == "RECONCILING"
    replacement = {"job_id": jid}
    api.post("/api/workers/a/heartbeat", headers=worker_headers("a", new_key), json=replacement).raise_for_status()
    assert db.get_job(jid)["status"] == "DISPATCHED"
    api.post(f"/api/jobs/{jid}/complete", headers=worker_headers("a", new_key),
             json={"worker_id": "a", "status": "FAILED"}).raise_for_status()
    assert api.post("/api/workers/a/heartbeat", headers=worker_headers("a", new_key), json=replacement).status_code == 409
    assert db.get_job(jid)["status"] == "FAILED"


def test_jobs_need_complete_inputs_compatible_worker_and_live_samples(api, tmp_path):
    machine(api, "old", protocol=1)
    assert submit(api, tmp_path, extra_args="-MachineList list=localhost:-1:10:99%:0").status_code == 400
    assert submit(api, tmp_path, target_host="old", preferred_host="old").status_code == 400
    assert submit(api, tmp_path, req_cores=0).status_code == 400
    invalid = api.post("/api/jobs/submit_upload", data={"entry_file":"missing.aedt", "solver":"ansys"},
                       files=[("files", ("other.aedt", b"contents"))])
    assert invalid.status_code == 400
    assert len(db.list_jobs(status="QUEUED")) == 0
    jid = submit(api, tmp_path).json()["job"]["job_id"]
    assert lease(api, "old", protocol=1) is None
    assert "v2.5" in db.get_job(jid)["queue_reason"]
    machine(api, "current", free=30)
    assert lease(api, "current") is None
    assert "可派" in db.get_job(jid)["queue_reason"]
    api.post("/api/workers/current/heartbeat", headers=worker_headers("current"), json={"free_ram_gb": 56})
    with db.get_conn() as c:
        c.execute("UPDATE workers SET ram_sample_at=0 WHERE worker_id='current'")
    assert lease(api, "current") is None
    api.post("/api/workers/current/heartbeat", headers=worker_headers("current"), json={"free_ram_gb":56})
    assert lease(api, "current")["job_id"] == jid


@pytest.mark.parametrize("archive", [False, True])
def test_packaging_upload_does_not_block_other_job_heartbeats(api, tmp_path, monkeypatch, archive):
    machine(api, "node").raise_for_status()
    jid = submit(api, tmp_path).json()["job"]["job_id"]
    key = lease(api, "node")["execution_id"]
    db.mark_job_started(jid, "node", key)
    packing, contacted = threading.Event(), threading.Event()
    method = "sanitize_uploaded_zip_and_manifest" if archive else "pack_uploaded_files_to_zip"
    pack = getattr(main.storage, method)

    def slow_pack(*args):
        packing.set()
        assert contacted.wait(3), "Master blocked job contact during upload packaging"
        return pack(*args)

    monkeypatch.setattr(main.storage, method, slow_pack)
    files = {"files": ("test.aedt", b"project")}
    if archive:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("test.aedt", "project")
        files = {"archive": ("test.zip", buf.getvalue())}
    with ThreadPoolExecutor(1) as pool:
        upload = pool.submit(api.post, "/api/jobs/submit_upload", files=files,
                             data={"entry_file": "test.aedt", "solver": "ansys", "solver_mode": "mock"})
        assert packing.wait(3)
        api.post(f"/api/jobs/{jid}/logs", headers=worker_headers("node", key), json={"lines": []}).raise_for_status()
        contacted.set()
        result = upload.result()
        assert result.is_success, result.text


@pytest.mark.parametrize("layout", [False, True])
def test_web_aedt_and_optional_database_are_staged_side_by_side(api, tmp_path, layout):
    entry = "板卡 A.AEDT"
    project = {entry: b"selected"}
    if layout:
        project.update({"板卡 A.aedb/edb.def": b"definition", "板卡 A.aedb/模型/data.bin": b"cells"})
    response = api.post("/api/jobs/submit_upload", data={
        "submit_mode": "web_upload", "solver": "ansys", "solver_mode": "mock",
        "timeout_sec": 10, "entry_file": entry, "relative_paths": json.dumps(list(project), ensure_ascii=False),
    }, files=[("files", (Path(path).name, data)) for path, data in project.items()])
    assert response.is_success, response.text
    job = response.json()["job"]
    assert job["entry_file"] == entry and job["timeout_sec"] == 0
    with zipfile.ZipFile(tmp_path / "staging" / str(job["job_id"]) / "input.zip") as staged:
        assert {path: staged.read(path) for path in staged.namelist()} == project


def test_web_folder_preserves_nested_entry_and_returns_download(api, tmp_path):
    entry = "设计/模型 B/主板 1.aedt"
    project = {"设计/模型 A/主板 1.aedt": b"other", entry: b"selected"}
    response = api.post("/api/jobs/submit_upload", data={
        "submit_mode": "web_upload", "solver": "ansys", "solver_mode": "mock",
        "entry_file": entry,
        "relative_paths": json.dumps([f"仿真 工程/{path}" for path in project], ensure_ascii=False),
    }, files=[("files", (Path(path).name, data)) for path, data in project.items()])
    assert response.is_success, response.text
    job = response.json()["job"]
    assert job["submit_mode"] == "web_upload" and job["operator_dir"] == ""
    assert job["entry_file"] == entry
    with zipfile.ZipFile(tmp_path / "staging" / str(job["job_id"]) / "input.zip") as staged:
        assert {path: staged.read(path) for path in staged.namelist()} == project

    machine(api, "node").raise_for_status()
    key = worker_headers("node", lease(api, "node")["execution_id"])
    url = f"/api/jobs/{job['job_id']}"
    api.post(url + "/started", headers=key, json={"worker_id": "node"}).raise_for_status()
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        archive.writestr("result.txt", "simulated")
    uploaded = api.post(url + "/result", headers=key, files={"archive": ("result.zip", result.getvalue())})
    uploaded.raise_for_status()
    assert uploaded.json()["job"]["return_status"] == "READY_FOR_DOWNLOAD"


def test_cancel_during_staging_never_requeues(api, tmp_path):
    machine(api, "a")
    jid = submit(api, tmp_path).json()["job"]["job_id"]
    job = lease(api, "a")
    api.post(f"/api/jobs/{jid}/cancel").raise_for_status()
    api.post(f"/api/jobs/{jid}/release", headers=worker_headers("a", job["execution_id"]),
             json={"worker_id":"a","reason":"no RAM"}).raise_for_status()
    assert db.get_job(jid)["status"] == "CANCELLED"
    assert not db.list_workers()[0]["allocated_cores"]
    assert lease(api, "a") is None


def test_rolling_upgrade_asks_for_registration_and_preserves_old_attempt(api, tmp_path):
    machine(api, "old", protocol=1).raise_for_status()
    api.headers.update(worker_headers("old"))
    job = submit(api, tmp_path, solver_mode="mock", solver_version="").json()["job"]
    url = f"/api/jobs/{job['job_id']}"
    assert lease(api, "old", 1)["execution_id"] == ""
    assert api.post(url + "/started", json={"worker_id":"old"}).is_success
    assert api.post("/api/workers/old/lease", json={"protocol":2}).status_code == 404
    machine(api, "old").raise_for_status()
    assert lease(api, "old") is None
    # Heartbeats of the restarted daemon do not acknowledge the original process.
    lose_contact(job["job_id"])
    assert api.post(url + "/logs", json={"lines":[]}).json()["status"] == "RUNNING"
    assert api.post(url + "/complete", json={"worker_id":"old","status":"FAILED"}).is_success
    assert not db.list_workers()[0]["allocated_cores"]


def test_ten_nodes_serve_two_users_once_and_preserve_capacity(api, tmp_path):
    nodes = [f"s{i}" for i in range(10)]
    for wid in nodes:
        machine(api, wid).raise_for_status()
        assert not lease(api, wid)
    for _ in range(11):
        submit(api, tmp_path).raise_for_status()
    api.post("/api/auth/register", json={"username":"second","password":"temporary-test"}).raise_for_status()
    other = submit(api, Path(api.get("/api/overview").json()["demo_root"])).json()["job"]
    assert other["submit_user"] == "second"
    with ThreadPoolExecutor(10) as pool:
        batch = list(pool.map(lambda wid: lease(api, wid), nodes[::-1]))
    assert all(batch)
    assert len({j["job_id"] for j in batch}) == len({j["execution_id"] for j in batch}) == 10
    assert other["job_id"] in {j["job_id"] for j in batch}
    assert len(db.list_jobs(status="QUEUED")) == 2
    first = batch[0]
    wid = first["assigned_worker_id"]
    assert lease(api, wid) is None
    api.post(f"/api/jobs/{first['job_id']}/complete", headers=worker_headers(wid, first["execution_id"]),
             json={"worker_id":wid,"status":"FAILED"}).raise_for_status()
    assert lease(api, wid)
    assert len(db.list_jobs(status="QUEUED")) == 1
