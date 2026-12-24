"""Workstation receipt contracts. All jobs and the simulated Worker live in the fixture's private database."""

import io
import json
from pathlib import Path
import zipfile

import pytest

from cluster_helpers import worker_headers

from test_dispatch_protocol import api, db, lease, lose_contact, machine
from server import via_receipt


NAME = "via-" + "a" * 32


def submit(api, mode="real", name=NAME, submit_mode="upload"):
    data = dict(job_name=name, submit_mode=submit_mode, solver="ansys", solver_mode=mode,
                entry_file="Initial.aedt", queue="high", req_cores=4, req_ram_gb=8.5,
                timeout_sec=7200, solver_version="2026.1" if mode == "real" else "",
                extra_args="board:Nominal:Setup1" if mode == "real" else "")
    response = api.post("/api/jobs/submit_upload", data=data, files=[("files", ("Initial.aedt", b"fixture"))])
    response.raise_for_status()
    return response.json()["job"]


def start(api, **kwargs):
    machine(api, "lab").raise_for_status()
    job = submit(api, **kwargs)
    lease_row = lease(api, "lab")
    assert lease_row["job_id"] == job["job_id"]
    url = f"/api/jobs/{job['job_id']}"
    key = worker_headers("lab", lease_row["execution_id"])
    api.post(url + "/started", headers=key, json={"worker_id": "lab"}).raise_for_status()
    summary = dict(job_id=job["job_id"], solver="ansys", status="SUCCEEDED", exit_code=0,
                   execution_engine="REAL" if job["solver_mode"] == "real" else "PROTOTYPE_MOCK")
    return url, key, summary


def publish(api, url, key, summary, outputs=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if summary is not None:
            raw = json.dumps(summary) if isinstance(summary, dict) else summary
            archive.writestr(via_receipt.SUMMARY, raw)
        if outputs is None:
            outputs = {"Initial.aedtresults/solution.bin": b"synthetic"}
        for name, data in outputs.items():
            archive.writestr(name, data)
    r = api.post(url + "/result", headers=key, files={"archive": ("result.zip", buf.getvalue())})
    r.raise_for_status()
    return r.json()["job"]


def complete(api, url, key, **changes):
    data = dict(worker_id="lab", status="SUCCEEDED", exit_code=0, cleanup_verified=True)
    data.update(changes)
    r = api.post(url + "/complete", headers=key, json=data)
    r.raise_for_status()
    return r.json()["job"]


def check_failure(api, url, result, field):
    assert result["status"] == "FAILED"
    assert result["error_message"].startswith(f"VIA_RECEIPT_INVALID[{field}] ")
    latest = api.get(url).json()
    assert latest["events"][-1]["detail"] == result["error_message"]
    assert latest["job"]["status"] == "FAILED"
    assert db.list_workers()[0]["allocated_cores"] == 0


@pytest.mark.parametrize("mode", ["mock", "real"])
def test_checked_success_survives_reconnect_and_lost_ack(api, mode):
    url, key, summary = start(api, mode=mode)
    staged = publish(api, url, key, summary)
    assert staged["status"] == "STAGE_OUT"
    lose_contact(summary["job_id"])
    result = complete(api, url, key)
    assert result["status"] == "SUCCEEDED" and result["exit_code"] == 0
    assert result["returned_files"] == staged["returned_files"]
    assert api.get(url + "/result.zip").is_success
    assert not db.list_workers()[0]["allocated_cores"]
    assert complete(api, url, key) == result
    assert db.list_workers()[0]["cleaned_jobs_count"] == 1
    assert len([x for x in api.get(url).json()["events"] if x["event"] == "SUCCEEDED"]) == 1
    for headers, wid, status in ((worker_headers("lab", "stale"), "lab", 409), (key, "other", 403)):
        r = api.post(url + "/complete", headers=headers, json=dict(worker_id=wid, status="SUCCEEDED", exit_code=0))
        assert r.status_code == status


@pytest.mark.parametrize("code", [None, False, "0", 0.0, 123, 2**63])
def test_invalid_exit_code_never_binds_as_success(api, code):
    url, key, summary = start(api)
    staged = publish(api, url, key, summary)
    failed = complete(api, url, key, exit_code=code)
    check_failure(api, url, failed, "exit_code")
    assert Path(staged["result_zip_path"]).is_file()
    assert complete(api, url, key, exit_code=code) == failed
    assert db.list_workers()[0]["cleaned_jobs_count"] == 1


def test_no_stage_out_or_result_cannot_succeed(api):
    url, key, _ = start(api)
    check_failure(api, url, complete(api, url, key), "stage_out")


@pytest.mark.parametrize(("changes", "field"), [
    (dict(job_id=-1), "job_id"), (dict(solver="other"), "solver"),
    (dict(execution_engine="PROTOTYPE_MOCK"), "execution_engine"),
    (dict(status="FAILED"), "status"), (dict(exit_code=False), "summary_exit_code"),
])
def test_summary_must_match_job_and_mode(api, changes, field):
    url, key, summary = start(api)
    publish(api, url, key, {**summary, **changes})
    check_failure(api, url, complete(api, url, key), field)


@pytest.mark.parametrize("raw", [None, "not json", '{"exit_code":123,"exit_code":0}', b"X" * (1024**2+1)])
def test_invalid_or_missing_summary(api, raw):
    url, key, _ = start(api)
    publish(api, url, key, raw)
    check_failure(api, url, complete(api, url, key), "summary")


@pytest.mark.parametrize(("outputs", "code"), [
    ({}, "outputs"), ({"_jobqueue_solver.log": b"log", "empty.s4p": b""}, "outputs"),
    ({"../unexpected": b"file"}, "returned_files"),
    ({"case.dat": b"file", "CASE.dat": b"other"}, "returned_files"),
    ({via_receipt.SUMMARY.upper(): b"duplicate"}, "returned_files"),
])
def test_unsafe_or_empty_files(api, outputs, code):
    url, key, summary = start(api)
    publish(api, url, key, summary, outputs)
    check_failure(api, url, complete(api, url, key), code)


@pytest.mark.parametrize("fault", ["lost", "mismatch", "changed_during_check", "lost_during_check"])
def test_publication_must_still_match_registered_files(api, fault, monkeypatch):
    url, key, summary = start(api)
    staged = publish(api, url, key, summary)

    def change_manifest():
        with db.get_conn() as conn:
            conn.execute("UPDATE jobs SET returned_files_json='[]' WHERE job_id=?", (summary["job_id"],))

    if fault == "lost":
        Path(staged["result_zip_path"]).unlink()
        code = "archive"
    elif fault == "mismatch":
        change_manifest()
        code = "returned_files"
    else:
        original = via_receipt.check_success

        def racing_check(*args):
            result = original(*args)
            if fault == "lost_during_check":
                Path(staged["result_zip_path"]).unlink()
            else:
                change_manifest()  # must not block on an active write transaction
            return result

        monkeypatch.setattr(via_receipt, "check_success", racing_check)
        code = "archive" if fault == "lost_during_check" else "stage_out"
    check_failure(api, url, complete(api, url, key), code)


def test_broken_upload_allows_worker_to_report_failure(api):
    url, key, _ = start(api)
    r = api.post(url + "/result", headers=key, files={"archive": ("result.zip", b"broken")})
    assert r.status_code == 400 and "VIA_RECEIPT_INVALID[archive]" in r.json()["detail"]
    assert api.get(url).json()["job"]["status"] == "RUNNING"
    failed = complete(api, url, key, status="FAILED", exit_code=None, error_message="upload failed")
    assert failed["status"] == "FAILED" and failed["error_message"] == "upload failed"
    assert not db.list_workers()[0]["allocated_cores"]


def test_cancellation_wins_even_when_success_has_no_results(api):
    url, key, _ = start(api)
    api.post(url + "/cancel").raise_for_status()
    assert complete(api, url, key)["status"] == "CANCELLED"


@pytest.mark.parametrize(("kwargs", "code"), [(dict(name="via-ordinary"), "0"), (dict(submit_mode="web_upload"), 0.0)])
def test_other_uploads_keep_the_existing_completion_protocol(api, kwargs, code):
    url, key, _ = start(api, **kwargs)
    result = complete(api, url, key, exit_code=code)
    assert result["status"] == "SUCCEEDED" and result["exit_code"] == 0


def test_exact_job_name_filter_applies_before_the_limit(api):
    first = submit(api)
    second = submit(api)
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        with conn:
            conn.executemany("""
                INSERT INTO jobs(job_name, submit_user, solver, entry_file, status, created_at)
                VALUES(?, 'admin', 'ansys', 'test.aedt', 'FAILED', 1)
            """, [(NAME + str(i),) for i in range(501)])

    def jobs(**params):
        return api.get("/api/jobs", params=params).json()["jobs"]

    assert len(jobs(limit=500)) == 500 and not any(j["job_name"] == NAME for j in jobs(limit=500))
    found = jobs(job_name=NAME, solver="ansys", limit=2)
    assert [j["job_id"] for j in found] == [second["job_id"], first["job_id"]]
    fields = ("job_name", "entry_file", "solver", "solver_mode", "req_cores", "req_ram_gb", "queue",
              "solver_version", "input_manifest", "extra_args", "timeout_sec", "job_id", "created_at", "status")
    assert all(found[1][k] == first[k] for k in fields)
    assert jobs(job_name=NAME, status="FAILED") == []
    assert jobs(job_name=NAME, solver="ads") == []
    assert jobs(job_name="via-%") == []
