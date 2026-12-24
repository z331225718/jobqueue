"""Hardware measurement and worker heartbeat regression tests."""

import io
import itertools
import json
import struct
import sys
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from worker import worker


def test_windows_counts_core_records_separately_from_logical_threads(monkeypatch):
    records = b"".join(struct.pack("<II", 0, length).ljust(length, b"\0") for length in (48, 64))

    def read_records(relation, buffer, size):
        assert relation == 0
        if buffer is None:
            size._obj.value = len(records)
            return False
        buffer.raw = records
        return True

    kernel = SimpleNamespace(GetActiveProcessorCount=lambda _: 4, GetLogicalProcessorInformationEx=read_records)
    monkeypatch.setattr(worker, "os", SimpleNamespace(name="nt", cpu_count=lambda: 4))
    monkeypatch.setattr(worker.ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    assert worker.get_cpu_counts() == (2, 4)
    records = bytes(8)  # Reject corrupt zero-length records.
    assert worker.get_cpu_counts() == (None, 4)


def test_cpu_usage_needs_two_valid_samples(monkeypatch):
    ticks = iter([(0, 0), (60, 100), (60, 200), (160, 300), (160, 300), None, (0, 1), (1, 4)])
    monkeypatch.setattr(worker, "_cpu_times", lambda: next(ticks))
    samples = worker.cpu_usage_samples(16)
    assert list(itertools.islice(samples, 8)) == [None, 40.0, 100.0, 0.0, None, None, None, 66.7]


def test_large_windows_host_never_reports_just_one_processor_group(monkeypatch):
    monkeypatch.setattr(worker, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(worker, "_cpu_times", lambda: pytest.fail("single group sample"))
    monkeypatch.setattr(worker, "_windows_group_cpu_samples", lambda: iter([None, 31.5]))
    samples = worker.cpu_usage_samples(128)
    assert [next(samples), next(samples), next(samples)] == [None, 31.5, None]


def test_linux_telemetry_and_unavailable_memory(monkeypatch):
    monkeypatch.setattr(worker, "os", SimpleNamespace(name="posix", cpu_count=lambda: 4))
    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform="linux"))
    files = {
        "cpuinfo": "\n\n".join(f"physical id : {i // 2}\ncore id : 0" for i in range(4)),
        "meminfo": "MemTotal: 33554432 kB\nMemFree: 4194304 kB\nMemAvailable: 8388608 kB",
    }
    monkeypatch.setattr(Path, "read_text", lambda path: files[path.name])
    monkeypatch.setattr(worker, "open", lambda *a, **kw: io.StringIO("cpu 10 5 5 50 10 5 5 10 5 5\n"), raising=False)
    assert worker.get_cpu_counts() == (2, 4)
    assert worker.get_ram_gb() == (32.0, 8.0)
    assert worker._cpu_times() == (60, 100)

    files.update(meminfo="MemTotal: 33554432 kB", cpuinfo="processor : 0")
    assert worker.get_ram_gb() == (None, None)
    assert worker.get_cpu_counts() == (None, 4)


@pytest.mark.parametrize("physical,override,expected", [(8, 0, 8), (8, 4, 4), (None, 0, 16)])
def test_worker_reports_machine_metrics_during_job(tmp_path, monkeypatch, physical, override, expected):
    monkeypatch.setenv("JOBQUEUE_WORKER_KEY", "test" * 10)
    monkeypatch.setattr(worker, "_INSTANCE_NAME", "JobQueue.test." + tmp_path.name)
    registration = {}
    heartbeats = []
    idle = []
    running, updated = threading.Event(), threading.Event()

    def request(method, path, payload, *, execution_id=""):
        if path.endswith("/register"):
            registration.update(payload)
        if path.endswith("/lease"):
            assert payload["unlimited_runtime"] is True
            return {"job": {"job_id": 1, "execution_id": "current", "solver": "ansys", "entry_file": "demo.aedt"}}
        if path.endswith("/heartbeat") and not running.is_set():
            idle.append(payload)
        elif path.endswith("/heartbeat"):
            assert "execution_id" not in payload
            heartbeats.append((payload, execution_id))
            if len(heartbeats) >= 2:
                updated.set()
        return {}

    def execute(*args):
        running.set()
        assert updated.wait(timeout=2)

    ticks = itertools.count()
    monkeypatch.setattr(worker, "load_config", lambda _: {"heartbeat_interval_sec": 0.01})
    monkeypatch.setattr(worker, "MasterClient", lambda _, **kw: SimpleNamespace(json_request=request))
    monkeypatch.setattr(worker, "execute_job", execute)
    monkeypatch.setattr(worker, "get_cpu_counts", lambda: (physical, 16))
    monkeypatch.setattr(worker, "_cpu_times", lambda: ((n := next(ticks)) * 25, n * 100))
    monkeypatch.setattr(worker, "get_ram_gb", lambda: (32, 10) if not registration else (32, 6))
    monkeypatch.setattr(worker, "get_primary_ip", lambda: "127.0.0.1")
    monkeypatch.setattr(worker.sys, "argv", ["worker.py", "--once", "--cores", str(override), "--scratch", str(tmp_path)])
    worker.main()

    assert any(str(tmp_path) in v["roots"] for v in registration["disk_volumes"])
    assert registration["cpu_cores"] == expected
    assert registration["protocol"] == 2
    assert registration["physical_cores"] == physical and registration["logical_cores"] == 16
    assert registration["cpu_usage_percent"] is None
    assert registration["free_ram_gb"] == 10 and f"v{worker.WORKER_VERSION}" in registration["tags"]
    assert idle and all("job_id" not in sample and "execution_id" not in sample for sample in [registration, *idle])
    for sample, execution_id in heartbeats:
        assert sample["job_id"] == 1 and execution_id == "current"
        assert any(str(tmp_path) in v["roots"] for v in sample["disk_volumes"])
        assert sample["cpu_usage_percent"] == 75.0
        assert sample["total_ram_gb"] == 32 and sample["free_ram_gb"] == 6


def test_worker_kit_and_local_config_share_heartbeat_interval():
    from server.bootstrap import build_worker_kit_zip

    local = json.loads(Path(worker.__file__).with_name("worker_config.json").read_text(encoding="utf-8"))
    with zipfile.ZipFile(io.BytesIO(build_worker_kit_zip("http://localhost"))) as kit:
        packaged = json.loads(kit.read("jobqueue_worker/worker_config.json"))
    for cfg in (worker.DEFAULT_CONFIG, local, packaged):
        assert cfg["heartbeat_interval_sec"] == 2.0
