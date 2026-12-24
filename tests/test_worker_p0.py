"""Offline Worker v2.5 protocol and resource checks; never launch a licensed solver."""

import errno
from io import BytesIO
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import uuid
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from worker import worker


def test_machine_lock_precedes_cleanup_and_releases_on_exit(tmp_path, monkeypatch):
    name = "JobQueue.test." + uuid.uuid4().hex
    monkeypatch.setattr(worker, "_INSTANCE_NAME", name)
    existing = tmp_path / "job_9_previous" / "in-use.aedt"
    existing.parent.mkdir()
    existing.write_text("in use")
    with worker._worker_instance_lock():
        child = subprocess.run([
            sys.executable, "-c", f"from worker import worker; worker._INSTANCE_NAME={name!r}; worker.main()",
            "--worker-id", "different-id", "--scratch", str(tmp_path), "--config", str(tmp_path / "cfg.json"),
            "--server", "http://127.0.0.1:1", "--once",
        ], cwd=ROOT_DIR, capture_output=True, timeout=6)
        assert child.returncode and b"already owns" in child.stderr
        assert existing.read_text() == "in use" and not (tmp_path / "cfg.json").exists()
    with worker._worker_instance_lock():
        pass


def test_discover_legacy_aedt_version_folder(tmp_path):
    exe = tmp_path / "v261/AnsysEM/ansysedt.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    solvers = worker.discover_solvers({"solvers": {"ansys": {"exe": str(exe)}}})
    assert solvers["ansys"]["version"] == "2026.1"


@pytest.mark.parametrize("name,rel,expected", [
    ("ansys", "AnsysEM/v232/Win64/ansysedt.exe", "2023.2"),
    ("ads", "Keysight/ADS2027/bin/hpeesofsim.exe", "2027"),
    ("sigrity", "Cadence/Sigrity2024.0/tools/bin/PowerSI.exe", "2024.0"),
])
def test_discover_reports_version_from_solver_exe_path(tmp_path, name, rel, expected):
    exe = tmp_path / rel
    exe.parent.mkdir(parents=True)
    exe.touch()
    solvers = worker.discover_solvers({"solvers": {name: {"exe": str(exe)}}})
    assert solvers[name]["version"] == expected
    assert solvers[name]["installed"] is True


def test_discover_always_reports_version_field(tmp_path):
    ansys = tmp_path / "custom/ansysedt.exe"
    ansys.parent.mkdir(parents=True)
    ansys.touch()
    hspice = tmp_path / "bin/hspice.exe"
    hspice.parent.mkdir(parents=True)
    hspice.touch()
    solvers = worker.discover_solvers({"solvers": {
        "ansys": {"exe": str(ansys)},
        "hspice": {"exe": str(hspice)},
    }})
    assert solvers["ansys"]["installed"] is True and solvers["ansys"]["version"] == ""
    assert solvers["hspice"]["installed"] is True and solvers["hspice"]["version"] == ""


@pytest.mark.parametrize("args", [
    '-MachineList "list=x"', 'model:Nominal -local', "-Auto", "-REMOTE", "/Distributed",
    '"-BatchOptions" test', "'-runscript'", '-logfile=other.log', "numcores=24", "TempDirectory=C:/tmp",
])
def test_reject_resource_overrides(args):
    with pytest.raises(ValueError):
        worker.validate_aedt_args(args)
    worker.validate_aedt_args('"Design Name:Nominal"')
    worker.validate_aedt_args("-Monitor")


@pytest.mark.parametrize("ram,total,expected", [
    (32, 95.56, 33), (4.1, 10, 41), (1, 100, 1), (99, 100, 99), (99.9, 100, 99),
    (0.5, 128, None), (16, 16, None), (1, None, None), (1, float("nan"), None),
])
def test_aedt_percent_floor(ram, total, expected):
    if expected is None:
        with pytest.raises(ValueError):
            worker._aedt_ram_percent(ram, total)
    else:
        assert worker._aedt_ram_percent(ram, total) == expected


class FakeMaster:
    def __init__(self):
        self.job = {
            "job_id": 77, "solver": "ansys", "solver_mode": "auto",
            "entry_file": "case.aedt", "req_cores": 1, "req_ram_gb": 32.0,
            "ram_reserve_gb": 10.0, "scratch_required_gb": 6.0, "execution_id": "attempt+1",
        }
        self.requests = []
        self.error_at = self.cancel_at = None
        self.metrics = []
        self.payload = {}

    def request(self, path, execution_id):
        assert execution_id == self.job["execution_id"]
        assert not urllib.parse.urlsplit(path).query
        self.requests.append(path)
        action = urllib.parse.urlsplit(path).path.split("/")[-1]
        if action == self.error_at:
            raise urllib.error.HTTPError(path, 409, "expired", {}, None)
        return action

    def json_request(self, method, path, payload, *, execution_id):
        action = self.request(path, execution_id)
        self.payload[action] = payload
        if action == "logs":
            self.metrics.extend(json.loads(item["line"]) for item in payload["lines"] if item["stream"] == "resources")
        cancelled = self.cancel_at == action
        return {"job": {"cancel_requested": cancelled}, "cancel_requested": cancelled}

    def download_file(self, path, dest, cancelled, *, execution_id):
        self.request(path, execution_id)
        with zipfile.ZipFile(dest, "w") as z:
            z.writestr("case.aedt", "fixture")

    def upload_file(self, path, name, archive, *, execution_id):
        self.request(path, execution_id)
        assert archive.is_file()

    def run(self, tmp_path, installed=True):
        solvers = {"ansys": {"exe": "not-a-real-solver.exe", "installed": installed}}
        worker.execute_job(self, "node", tmp_path, solvers, self.job)
        assert not list(tmp_path.iterdir())
        assert self.requests
        return [urllib.parse.urlsplit(p).path.split("/")[-1] for p in self.requests]


@pytest.fixture()
def master(monkeypatch):
    monkeypatch.setattr(worker, "system_volume", lambda _: False)
    monkeypatch.setattr(worker, "get_ram_gb", lambda: (95.56, 55))
    monkeypatch.setattr(worker, "get_cpu_counts", lambda: (8, 16))
    monkeypatch.setattr(worker, "get_disk_free_gb", lambda _: 8.0)
    return FakeMaster()


@pytest.mark.parametrize("cores,ram,percent", [(1, 32, 33), (8, 16, 16)])
def test_solver_receives_requested_resources(master, tmp_path, monkeypatch, cores, ram, percent):
    master.job.update(req_cores=cores, req_ram_gb=ram, extra_args="Example:Nominal")
    actual = subprocess.Popen
    calls = []

    def simulate(args, **kwargs):
        temp = Path(kwargs["env"]["TMP"])
        assert temp == Path(kwargs["cwd"]).parent / "tmp" and temp.is_dir()
        assert kwargs["env"]["TEMP"] == kwargs["env"]["TMPDIR"] == str(temp)
        assert args[args.index("-BatchOptions") + 1] == f"TempDirectory='{temp.as_posix()}'"
        calls.append(args)
        return actual([sys.executable, "-c", "pass"], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", simulate)
    actions = master.run(tmp_path)
    assert actions.index("input.zip") < actions.index("started") < actions.index("result") < actions.index("complete")
    assert master.payload["complete"]["status"] == "SUCCEEDED"
    assert calls[0][-6:] == [
        "-Auto", "-Machinelist", f"list=localhost:-1:{cores}:{percent}%:0", "-BatchSolve", "Example:Nominal", "case.aedt",
    ]
    assert master.metrics[0]["cores"] == cores and master.metrics[0]["ram_percent"] == percent
    assert master.metrics[0]["total_ram_gb"] == 95.56


def test_real_solver_keeps_running_after_an_hour_on_legacy_lease(master, tmp_path, monkeypatch):
    master.job.update(timeout_sec=3600)
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 1.0
    monkeypatch.setattr(worker, "time", clock)
    launch = subprocess.Popen

    def simulate(args, **kwargs):
        # Advance only the Worker's clock after launch. Subprocess and thread
        # waits still use real time, with no licensed solver in the test.
        proc = launch([sys.executable, "-c", "import time; time.sleep(0.6)"], **kwargs)
        clock.monotonic.return_value += 7200
        return proc

    monkeypatch.setattr(subprocess, "Popen", simulate)
    master.run(tmp_path)
    assert master.payload["complete"]["status"] == "SUCCEEDED"
    assert master.payload["complete"]["exit_code"] == 0


@pytest.mark.parametrize("old_timeout", [0, 3600])
def test_elapsed_time_cannot_cancel_mock_execution(master, tmp_path, monkeypatch, old_timeout):
    master.job.update(solver_mode="mock", timeout_sec=old_timeout)
    clock = Mock(wraps=worker.time)
    clock.monotonic.return_value = 0
    monkeypatch.setattr(worker, "time", clock)

    def simulate(*, check_cancelled, **kwargs):
        clock.monotonic.return_value = 48 * 3600
        assert not check_cancelled()
        return 0

    monkeypatch.setattr(worker, "_run_prototype_mock_solver", simulate)
    master.run(tmp_path)
    assert master.payload["complete"]["status"] == "SUCCEEDED"


@pytest.mark.parametrize("resource", ["memory", "missing", "disk", "cores"])
def test_resource_loss_during_staging_releases_without_launch(master, tmp_path, monkeypatch, resource):
    if resource in {"memory", "missing"}:
        after = 41.99 if resource == "memory" else None
        monkeypatch.setattr(worker, "get_ram_gb", Mock(side_effect=[(95.56, 55), (95.56, after)]))
    elif resource == "disk":
        monkeypatch.setattr(worker, "get_disk_free_gb", Mock(side_effect=[8.0, 0.99]))
    else:
        master.job["req_cores"] = 5
        monkeypatch.setattr(worker, "get_cpu_counts", Mock(side_effect=[(8, 16), (4, 8)]))
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected launch"))
    actions = master.run(tmp_path)
    assert "input.zip" in actions and actions[-1] == "release"
    assert not {"started", "complete", "result"}.intersection(actions)
    assert master.payload["release"]["reason"]
    assert master.payload["release"]["scratch_root"] == str(tmp_path)


@pytest.mark.parametrize("at", ["logs", "input.zip", "started"])
def test_fenced_execution_does_not_start_or_retry(master, tmp_path, monkeypatch, at):
    master.error_at = at
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected launch"))
    actions = master.run(tmp_path)
    assert actions.count(at) == 1
    assert not {"result", "release", "complete"}.intersection(actions)


@pytest.mark.parametrize("system", [True, None])
def test_real_aedt_never_stages_on_system_or_unverified_volume(master, tmp_path, monkeypatch, system):
    monkeypatch.setattr(worker, "system_volume", lambda _: system)
    actions = master.run(tmp_path)
    assert not {"started", "input.zip", "result"}.intersection(actions)
    assert "非系统盘" in master.payload["complete"]["error_message"]


def test_aedt_checks_the_actual_tmp_again_before_launch(master, tmp_path, monkeypatch):
    checked = []
    def volume(path):
        if path.name == "tmp":
            checked.append(path)
        return len(checked) >= 2

    monkeypatch.setattr(worker, "system_volume", volume)
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected launch"))
    actions = master.run(tmp_path)
    assert "input.zip" in actions and "started" not in actions
    assert checked[0] == checked[1] and "临时目录" in master.payload["complete"]["error_message"]


def test_auto_ansys_never_silently_falls_back_to_mock(master, tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_run_prototype_mock_solver", lambda **kw: pytest.fail("unexpected fallback"))
    actions = master.run(tmp_path, installed=False)
    assert "started" not in actions and "result" not in actions
    assert master.payload["complete"]["status"] == "FAILED"


def test_cancellation_before_final_start_is_acknowledged(master, tmp_path, monkeypatch):
    master.cancel_at = "started"
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected launch"))
    actions = master.run(tmp_path)
    assert "started" in actions and "result" not in actions
    assert master.payload["complete"]["status"] == "CANCELLED"


def test_disk_exhaustion_during_stage_in_returns_lease(master, tmp_path, monkeypatch):
    monkeypatch.setattr(master, "download_file", Mock(side_effect=OSError(errno.ENOSPC, "disk full")))
    actions = master.run(tmp_path)
    assert "started" not in actions and "complete" not in actions
    assert actions[-1] == "release"


def test_lost_execution_while_running_stops_only_its_process(master, tmp_path, monkeypatch):
    actual = subprocess.Popen
    calls = []

    def simulate(args, **kwargs):
        child = actual([sys.executable, "-c", "import time; time.sleep(8)"], **kwargs)
        calls.append(child)
        master.error_at = "logs"
        return child

    monkeypatch.setattr(subprocess, "Popen", simulate)
    actions = master.run(tmp_path)
    assert len(calls) == 1 and calls[0].poll() not in (0, None)
    assert actions[-1] == "logs" and not {"result", "complete", "release"}.intersection(actions)


def test_streaming_multipart_content_length(tmp_path, monkeypatch):
    archive = tmp_path / "output.zip"
    data = b"abcdef" * 400000
    archive.write_bytes(data)
    client = worker.MasterClient("http://127.0.0.1:1", worker_id="node", worker_key="x" * 40)

    def consume(req, timeout):
        assert not isinstance(req.data, bytes)
        parts = list(req.data)
        assert len(parts) >= 5 and max(map(len, parts)) <= 1024 * 1024
        assert b"".join(parts[1:-1]) == data
        assert int(req.get_header("Content-length")) == sum(map(len, parts))
        assert b'name="archive"' in parts[0] and b'filename="output.zip"' in parts[0]
        return BytesIO(b"{}")

    monkeypatch.setattr(client.opener, "open", consume)
    assert client.upload_file("/test", "archive", archive) == {}


@pytest.mark.parametrize("condition,expected_status,posts", [
    ("network", "SUCCEEDED", 2),
    ("published", "SUCCEEDED", 1),
    ("pending", "SUCCEEDED", 1),
    ("denied", "FAILED", 1),
    ("cancelled", "CANCELLED", 1),
    ("superseded", None, 1),
])
def test_result_delivery_respects_publication_state(master, tmp_path, monkeypatch, condition, expected_status, posts):
    master.job["solver_mode"] = "mock"
    solver = Mock(return_value=0)
    monkeypatch.setattr(worker, "_run_prototype_mock_solver", solver)
    if condition == "pending":
        # The Master can legitimately spend more than ten minutes writing results.
        clock = Mock(wraps=worker.time)
        clock.monotonic.side_effect = iter(range(0, 10**9, 3600)).__next__
        monkeypatch.setattr(worker, "time", clock)
    sent = []
    probes = []
    original = master.json_request

    def upload(path, name, archive, *, execution_id):
        master.request(path, execution_id)
        sent.append((archive, archive.read_bytes()))
        if len(sent) == 1:
            if condition == "network":
                raise ConnectionResetError(path)
            code = 403 if condition == "denied" else 503
            raise urllib.error.HTTPError(path, code, path, {}, None)
        assert sent[0] == sent[1]

    def request(method, path, payload, *, execution_id):
        reply = original(method, path, payload, execution_id=execution_id)
        if not sent or (probes and condition != "pending") or threading.current_thread() is not threading.main_thread():
            return reply
        if not path.endswith("/logs") or payload["lines"]:
            return reply
        probes.append(path)
        assert sent[0][0].is_file()
        if condition == "superseded":
            raise urllib.error.HTTPError(path, 409, path, {}, None)
        if condition == "pending" and len(probes) == 1:
            return {"status": "STAGE_OUT", "result_published": False}
        if condition in {"pending", "published"}:
            return {"status": "STAGE_OUT", "result_published": True}
        return {"status": "RUNNING", "result_published": False, "cancel_requested": condition == "cancelled"}

    monkeypatch.setattr(master, "upload_file", upload)
    monkeypatch.setattr(master, "json_request", request)
    actions = master.run(tmp_path)
    solver.assert_called_once()
    assert len(sent) == posts
    assert ("complete" in actions) == (expected_status is not None)
    if expected_status is not None:
        assert master.payload["complete"]["status"] == expected_status
        assert "execution_id" not in master.payload["complete"]["error_message"]
