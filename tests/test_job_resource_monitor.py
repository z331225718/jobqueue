"""Per-job measurements never fall back to whole-host utilization."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from worker import worker


def recorder():
    records = []

    def emit(line, stream):
        records.append((stream, json.loads(line)))

    return worker.JobResourceMonitor({"req_cores": 8}, emit), records


def test_resource_log_separates_settings_cpu_time_and_job_memory(monkeypatch):
    monitor, records = recorder()
    now = [100.0]
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(worker, "os", SimpleNamespace(name="nt"))
    gib = 2**30
    samples = iter([(0.5, gib, gib), (5.5, 2 * gib, 4 * gib), (10.5, 2 * gib, 4 * gib), (11, 0, 5 * gib)])
    monkeypatch.setattr(monitor, "_windows", lambda: next(samples))
    monitor.on_launch(SimpleNamespace(pid=42), SimpleNamespace(handle=1), 33, 95.56)
    assert records[0][1]["cpu_cores"] is None
    now[0] += 1
    monitor.sample()  # Too soon; must not even query the OS.
    now[0] += 1
    monitor.sample()
    assert records[-1] == ("resources", {
        "cores": 8, "ram_percent": 33, "total_ram_gb": 95.56,
        "cpu_cores": 2.5, "memory_kind": "job_commit", "memory_gb": 2, "peak_memory_gb": 4,
    })
    now[0] += 2
    monitor.sample()  # Identical record suppressed.
    assert len(records) == 2
    now[0] += 0.3
    monitor.close()
    monitor.close()
    assert len(records) == 3
    assert records[-1][1]["memory_gb"] == 0
    assert records[-1][1]["peak_memory_gb"] == 5


def test_missing_job_handle_cannot_measure_parent_or_platform(monkeypatch):
    monitor, records = recorder()
    monkeypatch.setattr(worker, "os", SimpleNamespace(name="nt"))
    monitor.on_launch(SimpleNamespace(pid=5), SimpleNamespace(handle=None), 25, 64)
    assert records[0][1]["ram_percent"] == 25
    for field in ("cpu_cores", "memory_kind", "memory_gb", "peak_memory_gb"):
        assert records[0][1][field] is None
    monkeypatch.setattr(monitor, "_windows", Mock(side_effect=OSError("no counter")))
    monitor.emit_log = Mock(side_effect=RuntimeError("unavailable"))
    monitor.close()
    monitor.emit_log.assert_called_once()


def test_linux_private_session_excludes_unrelated_processes(tmp_path, monkeypatch):
    monitor, records = recorder()
    for pid, pgid, session in [(5, 5, 5), (6, 5, 5), (7, 5, 8), (8, 8, 8)]:
        directory = tmp_path / str(pid)
        directory.mkdir()
        fields = ["0"] * 22
        fields[0:4] = ["S", "1", str(pgid), str(session)]
        fields[11:15] = ["100", "50", "30", "20"]
        fields[21] = "131072"
        (directory / "stat").write_text(f"{pid} (name) with spaces) " + " ".join(fields))
    monkeypatch.setattr(worker, "Path", lambda _: tmp_path)
    monkeypatch.setattr(worker, "os", SimpleNamespace(
        name="posix", sysconf={"SC_PAGE_SIZE": 4096, "SC_CLK_TCK": 100}.__getitem__,
    ))
    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform="linux"))
    monitor.on_launch(SimpleNamespace(pid=5), None, None, None)
    assert monitor._linux() == (4.0, 2**30, None)
    assert records[0][1]["memory_kind"] == "rss"
    assert records[0][1]["peak_memory_gb"] == 1
    assert records[0][1]["cores"] is None


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object accounting")
def test_windows_job_commit_includes_short_lived_child_after_exit(tmp_path):
    monitor, records = recorder()
    job = worker.WinJobObject()
    # Wait until attached before allocating 32 MiB in a child and exiting.
    script = tmp_path / "tree.py"
    script.write_text(
        "import subprocess, sys\n"
        "input()\n"
        "subprocess.run([sys.executable, '-c', 'data = bytearray(32 * 1024**2)'], check=True)\n"
    )
    with subprocess.Popen([sys.executable, str(script)], stdin=subprocess.PIPE) as proc:
        try:
            if not job.attach(proc.pid):
                pytest.skip("Host policy prevents assigning a nested Job Object")
            monitor.on_launch(proc, job, 25, 64)
            proc.communicate(input=b"go\n", timeout=12)
            assert proc.returncode == 0
            monitor.close()
            assert records[-1][1]["memory_kind"] == "job_commit"
            assert records[-1][1]["peak_memory_gb"] >= 0.03
            assert monitor.previous_cpu[1] > 0
        finally:
            job.terminate_and_close()


@pytest.mark.skipif(os.name != "nt" and not sys.platform.startswith("linux"), reason="Job counters unavailable")
def test_worker_reports_allocated_child_memory_before_completion(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBQUEUE_ALLOW_CUSTOM", "1")
    # A silent solver waits for the API to observe its memory, with no real
    # Master, commercial executable or production project involved.
    ack = tmp_path / "measurement-received"
    samples, messages = [], []
    client = Mock(spec=worker.MasterClient)
    entry = "run.cmd" if os.name == "nt" else "sh run.sh"

    def stage_input(url, dest, cancelled):
        with zipfile.ZipFile(dest, "w") as zf:
            if os.name == "nt":
                zf.writestr("run.cmd", f'@"{sys.executable}" memory.py\n')
            else:
                zf.writestr("run.sh", f"exec {shlex.quote(sys.executable)} memory.py\n")
            zf.writestr("memory.py", (
                "from pathlib import Path\n"
                "import time\n"
                "data = bytearray(32 * 1024**2)\n"
                f"ack = Path({str(ack)!r})\n"
                "for _ in range(120):\n"
                "    if ack.exists(): break\n"
                "    time.sleep(0.05)\n"
                "else: raise SystemExit(1)\n"
            ))

    def request(method, url, payload):
        for item in payload.get("lines", []):
            messages.append(item["line"])
            if item["stream"] == "resources":
                sample = json.loads(item["line"])
                samples.append(sample)
                if (sample["memory_gb"] or 0) >= 0.03 and sample["cpu_cores"] is not None:
                    ack.touch()
        return {"job": {}}

    client.download_file.side_effect = stage_input
    client.json_request.side_effect = request
    worker.execute_job(client, "test", tmp_path / "scratch", {}, {
        "job_id": 12, "solver": "custom", "solver_mode": "real", "entry_file": entry, "timeout_sec": 10,
    })
    if any("Job Object unavailable" in line for line in messages):
        pytest.skip("Host policy prevents assigning a nested Job Object")
    assert client.json_request.call_args.args[-1]["status"] == "SUCCEEDED", messages
    assert ack.exists()
    assert len(samples) >= 3
    assert samples[-1]["peak_memory_gb"] >= 0.03
