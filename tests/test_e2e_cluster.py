"""End-to-end verification tests for JobQueue Master, Zero-Residue Worker, and LSF CLI."""

from __future__ import annotations

import os
import select
import shlex
import socket
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path

import httpx
import pytest

from cluster_helpers import ADMIN_PASSWORD, configure_master, worker_key
import uvicorn

ROOT_DIR = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def cluster_env(tmp_path_factory, request):
    """Spin up an isolated Master server and a real Worker subprocess with a dedicated scratch root."""
    tmp_root = tmp_path_factory.mktemp("jq_e2e")
    patch = pytest.MonkeyPatch()
    request.addfinalizer(patch.undo)
    configure_master(patch, ["win-test-node-1"], custom=True)
    patch.setenv("JOBQUEUE_CLI_CONFIG_DIR", str(tmp_root / "cli-profile"))
    patch.delenv("JOBQUEUE_TOKEN", raising=False)
    patch.delenv("JOBQUEUE_SERVER", raising=False)
    data_dir = tmp_root / "master_data"
    demo_dir = tmp_root / "demo_projects"
    worker_scratch = tmp_root / "worker_scratch"
    worker_scratch.mkdir(parents=True, exist_ok=True)

    patch.setenv("JOBQUEUE_DATA_DIR", str(data_dir))
    patch.setenv("JOBQUEUE_DB_PATH", str(data_dir / "jobqueue.db"))
    patch.setenv("JOBQUEUE_DEMO_ROOT", str(demo_dir))
    patch.setenv("JOBQUEUE_HEARTBEAT_TIMEOUT", "15")

    # Import server modules and bind paths to tmp_root regardless of prior imports
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))
    from server import config as srv_config
    from server import db as srv_db
    from server import demo_templates as srv_demo
    from server import main as server_main

    staging_dir = data_dir / "staging"
    db_path = data_dir / "jobqueue.db"
    orig_attrs = {
        (srv_config, "DATA_DIR"): srv_config.DATA_DIR,
        (srv_config, "STAGING_DIR"): srv_config.STAGING_DIR,
        (srv_config, "DEMO_ROOT"): srv_config.DEMO_ROOT,
        (srv_config, "DB_PATH"): srv_config.DB_PATH,
        (srv_db, "DB_PATH"): srv_db.DB_PATH,
        (server_main, "STAGING_DIR"): server_main.STAGING_DIR,
        (server_main, "DEMO_ROOT"): server_main.DEMO_ROOT,
        (srv_demo, "DEMO_ROOT"): srv_demo.DEMO_ROOT,
    }
    srv_config.DATA_DIR = data_dir
    srv_config.STAGING_DIR = staging_dir
    srv_config.DEMO_ROOT = demo_dir
    srv_config.DB_PATH = db_path
    srv_db.DB_PATH = db_path
    server_main.STAGING_DIR = staging_dir
    server_main.DEMO_ROOT = demo_dir
    srv_demo.DEMO_ROOT = demo_dir

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    config = uvicorn.Config(server_main.app, host="127.0.0.1", port=port, log_level="warning")
    uv_server = uvicorn.Server(config)
    srv_thread = threading.Thread(target=uv_server.run, daemon=True)
    srv_thread.start()

    # Wait for Master HTTP readiness
    client = httpx.Client(base_url=base_url, timeout=10.0, trust_env=False)
    for _ in range(50):
        try:
            r = client.get("/")
            if r.status_code == 200:
                break
        except Exception:
            pass
        time.sleep(0.15)
    else:
        raise RuntimeError("Master server failed to start in test fixture")

    # Authenticate client as default admin
    login_res = client.post("/api/auth/login", headers={"X-JQ-Client": "cli"}, json={"username": "admin", "password": ADMIN_PASSWORD})
    assert login_res.status_code == 200, login_res.text
    admin_token = login_res.json()["user"]["api_token"]

    # Exercise the real daemon with an isolated lock name so a test invocation
    # never competes with a production Worker already running on this machine.
    worker_proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"from worker import worker; worker._INSTANCE_NAME += '.{tmp_root.name}'; worker.main()",
            "--server",
            base_url,
            "--scratch",
            str(worker_scratch),
            "--worker-id",
            "win-test-node-1",
            "--cores",
            "8",
            "--poll-interval",
            "0.4",
        ],
        cwd=ROOT_DIR,
        env={**os.environ, "JOBQUEUE_WORKER_KEY": worker_key("win-test-node-1")},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    # Wait until worker registers ONLINE
    for _ in range(50):
        workers = client.get("/api/workers").json()["workers"]
        if any(w["worker_id"] == "win-test-node-1" and w["status"] == "ONLINE" for w in workers):
            break
        time.sleep(0.2)
    else:
        raise RuntimeError("Worker failed to register with Master")

    try:
        yield {
            "base_url": base_url,
            "client": client,
            "admin_token": admin_token,
            "tmp_root": tmp_root,
            "worker_scratch": worker_scratch,
            "demo_dir": demo_dir,
        }
    finally:
        worker_proc.terminate()
        try:
            worker_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            worker_proc.kill()
        uv_server.should_exit = True
        srv_thread.join(timeout=5)
        client.close()
        for (mod, attr), val in orig_attrs.items():
            setattr(mod, attr, val)


def _wait_for_job(client: httpx.Client, job_id: int, timeout_s: float = 30.0) -> dict:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        res = client.get(f"/api/jobs/{job_id}").json()["job"]
        if res["status"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
            return res
        time.sleep(0.35)
    raise TimeoutError(f"Job {job_id} did not reach terminal state within {timeout_s}s")


def test_worker_registration_and_bootstrap_kits(cluster_env):
    client: httpx.Client = cluster_env["client"]
    workers = client.get("/api/workers").json()["workers"]
    assert len(workers) == 1
    w = workers[0]
    assert w["worker_id"] == "win-test-node-1"
    assert w["cpu_cores"] == 8
    assert w["logical_cores"] > 0
    # Registration primes the CPU counter. Read the next real heartbeat.
    for _ in range(40):
        snapshot = client.get("/api/overview").json()
        w = snapshot["workers"][0]
        if w["cpu_usage_percent"] is not None:
            break
        time.sleep(0.2)
    assert w["cpu_usage_percent"] is not None
    assert 0 <= w["cpu_usage_percent"] <= 100
    assert snapshot["overview"]["cpu_usage_percent"] == w["cpu_usage_percent"]
    assert w["ram_used_gb"] == round(w["total_ram_gb"] - w["free_ram_gb"], 2)
    assert snapshot["overview"]["ram_used_gb"] == w["ram_used_gb"]
    for solver in ("ansys", "sigrity", "ads", "hspice"):
        assert solver in w["solvers"]

    # Verify bootstrap downloads return valid zip / ps1
    r_wk = client.get("/api/bootstrap/worker_kit.zip")
    assert r_wk.status_code == 200 and len(r_wk.content) > 1000
    r_cli = client.get("/api/bootstrap/cli_kit.zip")
    assert r_cli.status_code == 200 and len(r_cli.content) > 1000
    r_ps1 = client.get("/api/bootstrap/install_worker.ps1")
    assert r_ps1.status_code == 200 and "worker_kit.zip" in r_ps1.text


@pytest.mark.parametrize(
    "solver,expected_ext",
    [
        ("hspice", ".lis"),
        ("ansys", ".s4p"),
        ("sigrity", ".snp"),
        ("ads", ".s2p"),
    ],
)
def test_demo_solvers_dispatch_writeback_and_zero_residue(cluster_env, solver: str, expected_ext: str):
    client: httpx.Client = cluster_env["client"]
    worker_scratch: Path = cluster_env["worker_scratch"]

    r = client.post(
        "/api/demo/create_and_submit",
        json={
            "solver": solver,
            "submit_user": "alice",
            "operator_host": "OP-WIN-SERVER",
            "queue": "high",
            "req_cores": 2,
            "req_ram_gb": 2.0,
            "solver_mode": "mock",
        },
    )
    assert r.status_code == 200, r.text
    job = r.json()["job"]
    jid = job["job_id"]

    final_job = _wait_for_job(client, jid, timeout_s=30.0)
    assert final_job["status"] == "SUCCEEDED"
    assert final_job["return_status"] == "WRITTEN_BACK"
    assert final_job["cleanup_verified"] is True

    # Confirm returned artifact actually wrote back into the operator's source directory
    op_dir = Path(final_job["operator_dir"])
    written_files = [p.name for p in op_dir.iterdir()]
    assert any(name.endswith(expected_ext) for name in written_files), f"Missing {expected_ext} in {written_files}"
    assert "_jobqueue_run_summary.json" in written_files

    # Confirm logs & online file preview work
    logs = client.get(f"/api/jobs/{jid}/logs").json()["logs"]
    assert len(logs) >= 4
    preview_target = next(f["path"] for f in final_job["returned_files"] if f["path"].endswith(expected_ext))
    prev = client.get(f"/api/jobs/{jid}/files/{preview_target}").json()
    assert not prev["is_binary"] and len(prev["content"]) > 20

    # Strict Zero-Residue Invariant on compute node scratch directory
    assert list(worker_scratch.iterdir()) == []


def test_bsub_cli_round_trip_and_remote_pull(cluster_env):
    base_url: str = cluster_env["base_url"]
    tmp_root: Path = cluster_env["tmp_root"]
    worker_scratch: Path = cluster_env["worker_scratch"]
    admin_token: str = cluster_env["admin_token"]

    remote_op_dir = tmp_root / "remote_operator_proj"
    remote_op_dir.mkdir(parents=True, exist_ok=True)
    (remote_op_dir / "channel_top.sp").write_text("* Remote CLI test\n.tran 1p 1n\n.end\n", encoding="utf-8")

    login_cmd = subprocess.run(
        [
            sys.executable,
            str(ROOT_DIR / "cli" / "bsub.py"),
            "login",
            "-u",
            "admin",
            "-p",
            ADMIN_PASSWORD,
            "--server",
            base_url,
        ],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        encoding="utf-8",
        timeout=15,
    )
    assert login_cmd.returncode == 0, login_cmd.stderr + login_cmd.stdout
    assert "API token saved" in login_cmd.stdout

    res = subprocess.run(
        [
            sys.executable,
            str(ROOT_DIR / "cli" / "bsub.py"),
            "submit",
            "--server",
            base_url,
            "-s",
            "hspice",
            "-d",
            str(remote_op_dir),
            "-e",
            "channel_top.sp",
            "--master-root", str(tmp_root / "master_data" / "staging"),
            "--worker-root", str(worker_scratch),
            "--work-dir", "signal/第1轮",
            "-n",
            "2",
            "--mode",
            "mock",
            "--wait",
            "--purge-staging",
        ],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        encoding="utf-8",
        timeout=40,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert "Returned" in res.stdout
    assert (remote_op_dir / "channel_top.lis").exists()
    assert (remote_op_dir / "channel_top_waveform.csv").exists()

    # Check bjobs & bhosts CLI commands with explicit --token
    jobs_cmd = subprocess.run(
        [sys.executable, str(ROOT_DIR / "cli" / "bsub.py"), "jobs", "--server", base_url, "--token", admin_token],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        encoding="utf-8",
        timeout=15,
    )
    assert jobs_cmd.returncode == 0 and "CLEAN" in jobs_cmd.stdout

    hosts_cmd = subprocess.run(
        [sys.executable, str(ROOT_DIR / "cli" / "bsub.py"), "hosts", "--server", base_url, "--token", admin_token],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        encoding="utf-8",
        timeout=15,
    )
    assert hosts_cmd.returncode == 0 and "ONLINE" in hosts_cmd.stdout
    assert str(worker_scratch) in hosts_cmd.stdout
    assert str(tmp_root / "master_data" / "staging") in hosts_cmd.stdout
    work_item, = (tmp_root / "master_data" / "staging").glob("u*/signal/第1轮/*")
    assert not list(work_item.iterdir())

    assert list(worker_scratch.iterdir()) == []


def test_bkill_cancellation_releases_resources_and_zero_residue(cluster_env):
    client: httpx.Client = cluster_env["client"]
    worker_scratch: Path = cluster_env["worker_scratch"]

    r = client.post(
        "/api/demo/create_and_submit",
        json={
            "solver": "ansys",
            "submit_user": "bob",
            "req_cores": 4,
            "req_ram_gb": 4.0,
        },
    )
    assert r.status_code == 200
    jid = r.json()["job"]["job_id"]

    # Wait until RUNNING on compute worker, then issue bkill
    for _ in range(40):
        st = client.get(f"/api/jobs/{jid}").json()["job"]["status"]
        if st == "RUNNING":
            break
        time.sleep(0.15)

    kill_res = client.post(f"/api/jobs/{jid}/cancel")
    assert kill_res.status_code == 200

    final_job = _wait_for_job(client, jid, timeout_s=20.0)
    assert final_job["status"] == "CANCELLED"
    assert final_job["cleanup_verified"] is True

    # Confirm cores were released back to 0 and scratch is completely empty
    workers = client.get("/api/workers").json()["workers"]
    assert workers[0]["allocated_cores"] == 0
    assert list(worker_scratch.iterdir()) == []


@pytest.mark.parametrize("logs_unavailable", [False, True])
def test_bkill_stops_silent_real_solver_and_child(cluster_env, tmp_path, monkeypatch, logs_unavailable):
    """Cancellation must not depend on stdout newlines or fresh solver logs."""
    client: httpx.Client = cluster_env["client"]
    if logs_unavailable:
        from fastapi import HTTPException
        from server import db

        def reject_logs(*args):
            raise HTTPException(503, "Log storage temporarily unavailable")

        monkeypatch.setattr(db, "append_job_logs", reject_logs)

    # Each process holds its own connection until killed. Closing the test end
    # also lets the scripts exit safely on assertion failure, without PID reuse.
    with socket.create_server(("127.0.0.1", 0)) as listener, ExitStack() as sockets:
        listener.settimeout(10)
        (tmp_path / "silent.py").write_text(
            f"""import socket, subprocess, sys
from pathlib import Path

with socket.create_connection(("127.0.0.1", {listener.getsockname()[1]}), timeout=30) as conn:
    parent = len(sys.argv) == 1
    if parent:
        Path("partial.out").write_text("incomplete")
        print("solver started", end="", flush=True)
        child = subprocess.Popen([sys.executable, __file__, "child"])
    conn.sendall(b"P" if parent else b"C")
    conn.recv(1)
""",
            encoding="utf-8",
        )
        if os.name == "nt":
            (tmp_path / "run.cmd").write_text(f'@"{sys.executable}" silent.py\n')
            entry = "run.cmd"
        else:
            (tmp_path / "run.sh").write_text(f"exec {shlex.quote(sys.executable)} silent.py\n")
            entry = "sh run.sh"

        submit = client.post("/api/jobs/submit_path", json={
            "operator_dir": str(tmp_path), "entry_file": entry,
            "solver": "custom", "solver_mode": "real", "req_cores": 2, "req_ram_gb": 1,
        })
        assert submit.is_success, submit.text
        jid = submit.json()["job"]["job_id"]
        live = {}
        for _ in range(2):
            conn = sockets.enter_context(listener.accept()[0])
            conn.settimeout(2)
            live[conn.recv(1)] = conn
        assert set(live) == {b"P", b"C"}
        # Both processes must stay alive while the worker flushes startup logs.
        assert not select.select(list(live.values()), [], [], 1.6)[0]
        if logs_unavailable:
            # Only the independent, execution-scoped heartbeat can advance contact_at.
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                running = client.get(f"/api/jobs/{jid}").json()["job"]
                if running["contact_at"] > running["started_at"]:
                    break
                time.sleep(0.1)
            else:
                pytest.fail("No execution heartbeat while log delivery failed")
            assert not db.get_job_logs(jid)
        assert client.get(f"/api/jobs/{jid}").json()["job"]["status"] == "RUNNING"
        assert client.post(f"/api/jobs/{jid}/cancel").is_success
        job = _wait_for_job(client, jid, timeout_s=8)
        assert job["status"] == "CANCELLED"
        assert job["exit_code"] == 130
        for conn in live.values():
            try:
                assert conn.recv(1) == b""
            except (ConnectionResetError, ConnectionAbortedError):
                pass  # Windows can reset the socket when terminating the process.

    assert job["cleanup_verified"] is True
    assert not list(cluster_env["worker_scratch"].iterdir())
    assert not job["result_zip_path"] and not job["returned_files"]
    assert not (tmp_path / "partial.out").exists()
    worker = client.get("/api/workers").json()["workers"][0]
    assert worker["allocated_cores"] == 0
    assert worker["allocated_ram_gb"] == 0
