"""Private Master and Worker storage, with no writes to machine-wide storage roots."""
from concurrent.futures import ThreadPoolExecutor
import errno
import io
import os
from pathlib import Path
import tempfile
import zipfile

import pytest

from cluster_helpers import worker_headers
from test_dispatch_protocol import api, lease, machine, submit
from test_multiuser_isolation import engineer
from server import config, db, workspaces
from worker import worker


@pytest.fixture
def volumes(api, monkeypatch, tmp_path):
    roots = (tmp_path / "main", tmp_path / "仿真 & data")
    monkeypatch.setenv("JOBQUEUE_STAGING_ROOTS", os.pathsep.join(map(str, roots)))
    return roots


def upload(client, root="", entry="top.sp", **fields):
    return client.post("/api/jobs/submit_upload", params={"master_root": str(root)},
                       data={"entry_file": entry, "solver_mode": "mock", **fields},
                       files={"files": (entry, b"simulation")})


def register(api, wid, disks):
    api.post("/api/workers/register", headers=worker_headers(wid), json={
        "worker_id": wid, "hostname": wid, "protocol": 2, "cpu_cores": 8, "physical_cores": 8,
        "total_ram_gb": 64, "free_ram_gb": 56, "cpu_usage_percent": 10, "scratch_roots": disks,
        "scratch_free_gb": max(disks.values()), "solvers": {"hspice": {"mock_supported": True}},
    }).raise_for_status()


def large_zip(name):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(name, b"1234" * 300_000)
    return stream.getvalue()


def test_input_and_result_use_the_chosen_disk_including_multipart_spooling(api, volumes, monkeypatch):
    primary, selected = volumes
    actual_spools = []
    real_spool = tempfile.SpooledTemporaryFile

    def spool(*args, **kwargs):
        stream = real_spool(*args, **kwargs)
        actual_spools.append((kwargs["dir"], stream))
        return stream

    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", spool)
    disk = r"F:\queue scratch"
    register(api, "a", {disk: 56.0})
    alice = engineer(api, "alice")
    overview = alice.get("/api/overview").raise_for_status().json()
    assert {Path(m["root"]) for m in overview["master_roots"]} == set(volumes)
    assert overview["workers"][0]["scratch_roots"] == {disk: 56.0}
    assert not primary.exists() and not selected.exists()
    response = alice.post("/api/jobs/submit_upload", params={"master_root": str(selected)},
                          data={"entry_file": "top.sp", "work_dir": r"工程 A\第二轮", "worker_root": disk},
                          files={"archive": ("input.zip", large_zip("top.sp"))})
    job = response.raise_for_status().json()["job"]
    jid = job["job_id"]
    base = selected / f"u{db.get_user_auth_row('alice')['user_id']}" / "工程 A" / "第二轮"
    folder = base / str(jid)
    assert job["master_dir"] == str(base) and job["work_dir"] == "工程 A/第二轮"
    assert Path(job["input_zip_path"]) == folder / "input.zip"
    assert list(folder.iterdir()) == [folder / "input.zip"]
    assert alice.get("/api/jobs?summary=1").json()["jobs"][0]["worker_root"] == disk
    assigned = lease(api, "a")
    assert assigned["worker_root"] == disk and assigned["work_dir"] == job["work_dir"]
    auth = worker_headers("a", assigned["execution_id"])
    url = f"/api/jobs/{jid}"
    api.post(url + "/started", headers=auth, json={"worker_id": "a"}).raise_for_status()

    # A configuration change cannot redirect a retry or the subsequent cleanup.
    monkeypatch.setenv("JOBQUEUE_STAGING_ROOTS", str(primary))
    result = large_zip("top.lis")
    api.post(url + "/result", headers=auth, files={"archive": ("result.zip", result)}).raise_for_status()
    api.post(url + "/complete", headers=auth, json={"worker_id": "a", "status": "SUCCEEDED", "exit_code": 0}).raise_for_status()
    assert [p for p, _ in actual_spools] == [selected, folder]
    assert all(f._rolled and f.closed for _, f in actual_spools)
    assert not (folder / "input.zip").exists()
    assert (folder / "result.zip").read_bytes() == result == alice.get(url + "/result.zip").content
    alice.post(url + "/ack_return", json={"purge_staging": True}).raise_for_status()
    assert not list(folder.iterdir()) and not primary.exists()


def test_same_project_names_and_simultaneous_uploads_are_isolated(api, volumes):
    alice, bob = engineer(api, "alice"), engineer(api, "bob")
    requests = [(alice, volumes[0]), (bob, volumes[0]), (alice, volumes[1]), (alice, volumes[0])]

    def send(pair):
        return upload(*pair, work_dir="productA").raise_for_status().json()["job"]

    with ThreadPoolExecutor(4) as pool:
        jobs = list(pool.map(send, requests))
    paths = [Path(j["input_zip_path"]) for j in jobs]
    assert len(set(paths)) == 4
    assert paths[0].parents[1] != paths[1].parents[1]
    assert all(p.is_relative_to(root) and p.is_file() for p, (_, root) in zip(paths, requests))
    url = f"/api/jobs/{jobs[0]['job_id']}"
    assert bob.get(url).status_code == 403
    alice.post(url + "/cancel").raise_for_status()
    assert not paths[0].exists() and all(p.exists() for p in paths[1:])


def test_unregistered_or_invalid_workspace_is_never_used(api, volumes, tmp_path):
    outside = tmp_path / "outside"
    for root in (outside, volumes[0].parent, volumes[1] / "unlisted"):
        assert upload(api, root).status_code == 400
    for name in ("../outside", "C:/temp", r"\\server\folder", "A/../../x", "a//b", "a/CON.csv", "x" * 101):
        assert upload(api, volumes[0], work_dir=name).status_code == 400
    assert upload(api, volumes[0], worker_root=str(outside)).status_code == 400
    assert upload(api, volumes[0], master_root=str(volumes[1])).status_code == 400
    assert not outside.exists() and not db.list_jobs()


def test_automatic_choice_space_preflight_and_manual_choice_no_fallback(api, volumes, monkeypatch, tmp_path):
    small, big = volumes
    monkeypatch.setattr(workspaces, "_free", lambda p: workspaces.RESERVE + 8 if p == small else 6 * workspaces.GB)
    assert upload(api, small).status_code == 507
    assert submit(api, tmp_path, master_root=str(small / "other")).status_code == 400
    assert not db.list_jobs() and not small.exists()
    auto = upload(api).raise_for_status().json()["job"]
    assert Path(auto["input_zip_path"]).is_relative_to(big)
    direct = submit(api, tmp_path, master_root=str(big), work_dir="hfss").raise_for_status().json()["job"]
    assert Path(direct["input_zip_path"]).is_relative_to(big) and direct["work_dir"] == "hfss"
    assert not list(config.STAGING_DIR.iterdir())


def test_auto_avoids_system_disk_and_preserves_user_files(tmp_path, monkeypatch):
    roots = [tmp_path / "D", tmp_path / "E"]
    monkeypatch.delenv("JOBQUEUE_STAGING_ROOTS", raising=False)
    monkeypatch.delenv("JOBQUEUE_SCRATCH_ROOTS", raising=False)
    monkeypatch.delenv("JOBQUEUE_DATA_DIR", raising=False)
    monkeypatch.setattr(config, "STAGING_DIR", config.BASE_DIR / "data" / "staging")
    monkeypatch.setattr(workspaces, "fixed_data_roots", lambda purpose: [r / purpose for r in roots])
    monkeypatch.setattr(worker, "fixed_data_roots", lambda purpose: [r / purpose for r in roots])
    assert workspaces.roots() == [r / "staging" for r in roots]
    first, second = worker._scratch_roots("", {}, "pc")
    assert [first, second] == [r / "scratch" for r in roots]
    assert worker._scratch_roots(str(second), {}, "pc") == [second]
    assert worker._scratch_roots("", {"scratch_roots": [str(first)]}, "pc") == [first]
    mine = first / "job_1_01234567"
    stale = first / "job_2_fedcba98"
    mine.mkdir()
    stale.mkdir()
    (stale / ".jobqueue-scratch").touch()
    worker.sweep_stale_scratch(first)
    assert mine.exists() and not stale.exists()
    monkeypatch.setenv("JOBQUEUE_SCRATCH_ROOTS", os.pathsep.join([str(second), str(first)]))
    assert worker._scratch_roots("", {}, "pc") == [second, first]


def test_only_selected_node_disk_counts_and_fresh_heartbeat_can_unblock(api, volumes):
    wanted, other = r"D:\scratch", r"E:\scratch"
    register(api, "a", {wanted: 0.5, other: 100})
    register(api, "b", {other: 120})
    machine(api, "old").raise_for_status()
    assert upload(api, volumes[0], worker_root=wanted, target_host="b").status_code == 400
    job = upload(api, volumes[0], worker_root=wanted, work_dir="board").raise_for_status().json()["job"]
    for wid in ("a", "b", "old"):
        assert lease(api, wid) is None
    assert "临时盘" in db.list_jobs()[0]["queue_reason"]
    api.post("/api/workers/a/heartbeat", headers=worker_headers("a"), json={
        "scratch_free_gb": 100, "scratch_roots": {wanted: 40, other: 100}
    }).raise_for_status()
    attempt = lease(api, "a")
    assert attempt["job_id"] == job["job_id"]
    api.post(f"/api/jobs/{job['job_id']}/release", headers=worker_headers("a", attempt["execution_id"]),
             json={"worker_id": "a", "free_ram_gb": 56, "reason": "low disk",
                   "scratch_root": wanted, "scratch_free_gb": 0.2}).raise_for_status()
    node = next(w for w in db.list_workers() if w["worker_id"] == "a")
    assert node["scratch_roots"] == {wanted: 0.2, other: 100} and node["scratch_free_gb"] == 100


def test_preexisting_job_folder_is_never_overwritten_or_cleaned(api, volumes):
    user_id = db.get_user_auth_row("admin")["user_id"]
    first = upload(api, volumes[0]).raise_for_status().json()["job"]
    old_folder = volumes[0] / f"u{user_id}" / str(first["job_id"] + 1)
    old_folder.mkdir()
    archive = old_folder / "input.zip"
    archive.write_bytes(b"old installation")
    assert upload(api, volumes[0]).status_code == 409
    assert archive.read_bytes() == b"old installation"


def test_result_out_of_space_is_reported_without_a_partial_archive(api, volumes, monkeypatch):
    register(api, "a", {r"D:\scratch": 60})
    job = upload(api, volumes[1]).raise_for_status().json()["job"]
    url = f"/api/jobs/{job['job_id']}"
    headers = worker_headers("a", lease(api, "a")["execution_id"])
    api.post(url + "/started", headers=headers, json={"worker_id": "a"}).raise_for_status()

    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, "full")

    with monkeypatch.context() as patch:
        patch.setattr(tempfile, "NamedTemporaryFile", fail)
        response = api.post(url + "/result", files={"archive": ("a.zip", b"test")}, headers=headers)
    assert response.status_code == 507 and "空间不足" in response.json()["detail"]
    assert db.get_job(job["job_id"])["status"] == "RUNNING"
    assert list(Path(job["input_zip_path"]).parent.iterdir()) == [Path(job["input_zip_path"])]


def test_ansys_tmp_checks_on_submit_dispatch_and_updated_disk_reports(api, volumes):
    system, data = r"C:\work", r"F:\work"

    def heartbeat(free, location=False):
        payload = dict(scratch_roots={system: 400.0, data: free}, disk_volumes=[
            {"drive": "C:", "total_gb": 500, "free_gb": 400, "is_system": True, "roots": [system]},
            {"drive": "F:", "total_gb": 100, "free_gb": free, "is_system": location, "roots": [data]},
        ])
        api.post("/api/workers/a/heartbeat", headers=worker_headers("a"), json=payload).raise_for_status()

    machine(api, "a").raise_for_status()
    heartbeat(0.25)
    alice = engineer(api, "tmptest")
    worker_info, = alice.get("/api/overview").json()["workers"]
    assert worker_info["ansys_tmp_roots"] == [data]
    assert worker_info["disk_volumes"][0]["is_system"] is True
    assert worker_info["disk_volumes"][1]["total_gb"] == 100
    for mode in ("auto", "real"):
        response = upload(alice, volumes[0], "top.aedt", solver="ansys", solver_mode=mode, worker_root=system)
        assert response.status_code == 400 and "TMP" in response.json()["detail"]
    assert not db.list_jobs()
    job = upload(alice, volumes[0], "top.aedt", solver="ansys", solver_mode="auto").raise_for_status().json()["job"]
    # Free space on the OS volume is not available to AEDT.
    assert lease(api, "a") is None and "临时盘" in db.list_jobs()[0]["queue_reason"]
    heartbeat(80, None)
    assert lease(api, "a") is None and "TMP" in db.list_jobs()[0]["queue_reason"]
    assert upload(api, volumes[0], "top.aedt", solver="ansys", solver_mode="real", target_host="a").status_code == 400
    heartbeat(80)
    leased = lease(api, "a")
    assert leased["job_id"] == job["job_id"]
    api.post(f"/api/jobs/{job['job_id']}/release", headers=worker_headers("a", leased["execution_id"]),
             json={"worker_id": "a", "free_ram_gb": 56, "reason": "low disk",
                   "scratch_root": data, "scratch_free_gb": 0.2}).raise_for_status()
    updated = api.get("/api/overview").json()["workers"][0]
    assert [disk["free_gb"] for disk in updated["disk_volumes"]] == [400, 0.2]


def test_missing_volume_sample_is_never_treated_as_verified(api, volumes):
    machine(api, "a").raise_for_status()
    api.post("/api/workers/a/heartbeat", headers=worker_headers("a"), json={"scratch_free_gb": 56}).raise_for_status()
    assert not api.get("/api/overview").json()["workers"][0]["ansys_tmp_roots"]
    upload(api, volumes[0], "top.aedt", solver="ansys", solver_mode="auto").raise_for_status()
    assert lease(api, "a") is None and "TMP" in db.list_jobs()[0]["queue_reason"]
    bad = {"disk_volumes": [{"drive": "D:", "total_gb": 30, "free_gb": 70}]}
    assert api.post("/api/workers/a/heartbeat", headers=worker_headers("a"), json=bad).status_code == 422


def test_tmp_automatic_preference_and_per_disk_usage(tmp_path, monkeypatch):
    system, data = tmp_path / "windows", tmp_path / "other"
    system.mkdir()
    data.mkdir()
    monkeypatch.setattr(worker, "system_volume", lambda path: path == system)
    monkeypatch.setattr(worker, "get_disk_free_gb", lambda path: 700 if path == system else 50)
    assert worker._choose_scratch([system, data], {"solver": "ansys"}) == data
    assert worker._choose_scratch([system, data], {"solver": "hspice"}) == data
    assert worker._choose_scratch([system, data], {"solver": "hspice", "worker_root": str(system)}) == system
    measured = worker.disk_volumes([data], data)
    current, = [v for v in measured if v["active"]]
    assert current["roots"] == [str(data)]
    assert 0 < current["free_gb"] <= current["total_gb"]
