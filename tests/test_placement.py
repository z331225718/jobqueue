"""Deterministic queue placement without a running Master or Worker."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.placement import HEARTBEAT_TIMEOUT_SEC, plan, ram_reserve_gb, reason, scratch_required_gb

NOW = 10_000


@pytest.fixture()
def job(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBQUEUE_RAM_RESERVE_GB", raising=False)
    monkeypatch.delenv("JOBQUEUE_LICENSE_LIMITS", raising=False)
    package = tmp_path / "input.zip"
    package.write_bytes(b"ready")
    return {
        "job_id": 1, "created_at": NOW - 60, "submit_user": "a", "solver": "ansys", "solver_mode": "auto",
        "req_cores": 8, "req_ram_gb": 32, "input_zip_path": str(package),
        "input_manifest": {"design.aedt": {"size": 1024 ** 3}},
    }


def worker(name="one", **changes):
    return {
        "worker_id": name, "hostname": name, "protocol": 2, "status": "ONLINE",
        "cpu_usage_percent": 12, "cpu_cores": 16, "physical_cores": 8, "logical_cores": 16,
        "total_ram_gb": 64, "free_ram_gb": 58, "scratch_free_gb": 100,
        "scratch_roots": {r"D:\scratch": changes.get("scratch_free_gb", 100)},
        "disk_volumes": [{"drive": "D:", "is_system": False, "roots": [r"D:\scratch"]}],
        "last_heartbeat": NOW, "poll_at": NOW, "cpu_sample_at": NOW, "ram_sample_at": NOW,
        "solvers": {"ansys": {"installed": True, "exe": r"C:\Ansys Inc\v261\AnsysEM\ansysedt.exe"}},
        **changes,
    }


def test_physical_hosts_are_exclusive_including_unconfirmed_executions(job):
    first = worker()
    alias = worker("alias", hostname=" ONE ")
    second = dict(job, job_id=2, solver="custom")
    assert len(plan([job, second], [first, alias], [], NOW)) == 1
    active = [dict(job, status="RECONCILING", assigned_worker_id="gone", assigned_worker_host="oNe")]
    assert not plan([second], [first, alias], active, NOW)
    assert "整机" in reason(second, [alias], active, NOW)
    assert plan([second], [first, alias], [], NOW) == {2: "alias"}


def test_reorder_fairly_without_wasting_idle_nodes(job):
    queue = [dict(job, job_id=i) for i in (1, 2, 3)]
    newcomer = dict(job, job_id=4, submit_user="b", created_at=NOW)
    nodes = [worker("x"), worker("y")]
    assert set(plan(queue + [newcomer], nodes, [], NOW)) == {1, 4}
    assert set(plan(queue, nodes, [], NOW)) == {1, 2}
    active = [dict(job, assigned_worker_id="x", assigned_worker_host="x")]
    assert plan([queue[1], newcomer], nodes, active, NOW) == {4: "y"}
    assert plan([dict(queue[1], queue="high"), newcomer], nodes, active, NOW) == {2: "y"}
    assert plan([dict(queue[1], queue="high", req_ram_gb=200), newcomer], nodes, active, NOW) == {4: "y"}


def test_smallest_sufficient_host_and_no_poller_order_bias(job):
    little = worker("small", cpu_usage_percent=20)
    large = worker("large", total_ram_gb=128, free_ram_gb=124, cpu_usage_percent=2)
    assert plan([job], [large, little], [], NOW) == {1: "small"}
    assert plan([job], [little, large], [], NOW) == {1: "small"}
    assert plan([job], [dict(little, cpu_usage_percent=70), large], [], NOW) == {1: "large"}
    # Do not strand a bound job if a tentative auto placement can be moved.
    strict = dict(job, target_host="SMALL", job_id=2)
    assert plan([job, strict], [little, large], [], NOW) == {1: "large", 2: "small"}
    assert plan([strict], [large], [], NOW) == {}
    assert plan([dict(job, preferred_host="large")], [little, large], [], NOW) == {1: "large"}
    rejected = dict(job, preferred_host="large", blocked_worker_id="large", blocked_until=NOW + 1)
    assert plan([rejected], [little, large], [], NOW) == {1: "small"}
    assert plan([rejected], [little, large], [], NOW + 2) == {1: "large"}


@pytest.mark.parametrize("field,label", [
    ("last_heartbeat", "心跳"), ("ram_sample_at", "内存"), ("cpu_sample_at", "CPU"), ("poll_at", "轮询"),
    ("disk_sample_at", "临时盘采样过期"),
])
def test_missing_or_stale_samples_are_not_inferred_from_other_timestamps(job, field, label):
    for value in (None, NOW - HEARTBEAT_TIMEOUT_SEC - 1):
        nodes = [worker(**{field: value})]
        assert not plan([job], nodes, [], NOW)
        assert label in reason(job, nodes, [], NOW)


def test_quota_and_reserved_capacity_are_not_instantaneous_idle_cores(job):
    assert not plan([dict(job, req_cores=9)], [worker()], [], NOW)
    assert not plan([job], [worker(cpu_cores=4)], [], NOW)
    spike = worker(cpu_usage_percent=96, available_cores=0, busy_since=NOW - 1)
    assert plan([job], [spike], [], NOW)
    assert not plan([job], [dict(spike, busy_since=NOW - 31)], [], NOW)
    assert plan([job], [dict(spike, cpu_usage_percent=12, busy_since=None)], [], NOW)


def test_memory_reserve_and_aedt_rounding(job, monkeypatch):
    assert ram_reserve_gb(worker(total_ram_gb=8)) == 2
    assert ram_reserve_gb(worker(total_ram_gb=95.56)) == 9.56
    assert plan([job], [worker(free_ram_gb=38.4)], [], NOW)
    assert not plan([job], [worker(free_ram_gb=38.39)], [], NOW)
    assert "31.99" in reason(job, [worker(free_ram_gb=38.39)], [], NOW)
    monkeypatch.setenv("JOBQUEUE_RAM_RESERVE_GB", "0")
    assert plan([job], [worker(free_ram_gb=32)], [], NOW)
    assert not plan([dict(job, req_ram_gb=64)], [worker(free_ram_gb=64)], [], NOW)
    assert not plan([dict(job, req_ram_gb=0.5)], [worker()], [], NOW)
    assert plan([dict(job, req_ram_gb=0.64)], [worker()], [], NOW)


def test_input_packaging_and_scratch_budget(job):
    assert scratch_required_gb(job) == 2 + 5 / 1024 ** 3
    assert not plan([job], [worker(scratch_free_gb=2)], [], NOW)
    assert "临时盘" in reason(job, [worker(scratch_free_gb=2)], [], NOW)
    missing = dict(job, input_zip_path="")
    assert not plan([missing], [worker()], [], NOW)
    assert "输入" in reason(missing, [worker()], [], NOW)


def test_production_hfss_never_falls_back_to_mock_or_wrong_solver(job):
    old = worker(protocol=1)
    demo_only = worker(solvers={"ansys": {"installed": False, "mock_supported": True}})
    assert not plan([job], [old, demo_only], [], NOW)
    assert plan([dict(job, solver_mode="mock")], [demo_only], [], NOW)
    assert plan([dict(job, solver_version="2026 R1")], [worker()], [], NOW)
    assert not plan([dict(job, solver_version="2025.2")], [worker()], [], NOW)


@pytest.mark.parametrize("solver,exe,required", [
    ("ansys", r"C:\Ansys Inc\v261\AnsysEM\ansysedt.exe", "2026.1"),
    ("ansys", r"D:\AnsysEM\v232\Win64\ansysedt.exe", "2023.2"),
    ("ads", r"C:\Program Files\Keysight\ADS2027\bin\hpeesofsim.exe", "2027"),
    ("sigrity", r"C:\Cadence\Sigrity2024.0\tools\bin\PowerSI.exe", "2024.0"),
])
def test_missing_reported_version_is_inferred_from_exe_path(job, solver, exe, required):
    node = worker(solvers={solver: {"installed": True, "exe": exe}})
    task = dict(job, solver=solver, solver_version=required)
    assert plan([task], [node], [], NOW) == {1: "one"}


@pytest.mark.parametrize("solver,exe,required,found", [
    ("ansys", r"C:\Ansys Inc\v232\AnsysEM\ansysedt.exe", "2026.1", "2023.2"),
    ("ads", r"C:\Program Files\Keysight\ADS2027\bin\hpeesofsim.exe", "2026", "2027"),
    ("sigrity", r"C:\Cadence\Sigrity2024.0\tools\bin\PowerSI.exe", "2023.1", "2024.0"),
])
def test_inferred_version_mismatch_is_still_rejected(job, solver, exe, required, found):
    node = worker(solvers={solver: {"installed": True, "exe": exe}})
    task = dict(job, solver=solver, solver_version=required)
    assert not plan([task], [node], [], NOW)
    message = reason(task, [node], [], NOW)
    assert f"当前版本 {found}" in message


def test_reported_version_takes_precedence_over_exe_path(job):
    node = worker(solvers={"ansys": {
        "installed": True, "version": "2025.2", "exe": r"C:\Ansys Inc\v261\AnsysEM\ansysedt.exe",
    }})
    task = dict(job, solver_version="2026.1")
    assert not plan([task], [node], [], NOW)
    assert "当前版本 2025.2" in reason(task, [node], [], NOW)


def test_missing_installed_field_with_exe_is_treated_as_installed(job):
    inferred = worker(solvers={"ansys": {"exe": r"C:\Ansys Inc\v261\AnsysEM\ansysedt.exe"}})
    assert plan([job], [inferred], [], NOW) == {1: "one"}
    assert plan([dict(job, solver="ads", solver_version="2027")], [worker(solvers={
        "ads": {"exe": r"C:\Program Files\Keysight\ADS2027\bin\hpeesofsim.exe"},
    })], [], NOW) == {1: "one"}
    # An explicit installed=False is still respected even if a path was reported.
    explicit = worker(solvers={"ansys": {"installed": False, "exe": r"C:\Ansys Inc\v261\AnsysEM\ansysedt.exe"}})
    assert not plan([job], [explicit], [], NOW)


def test_reissued_job_requires_fenced_worker_even_for_custom_solver(job):
    task = dict(job, solver="custom")
    assert plan([task], [worker(protocol=1)], [], NOW)
    for old in (dict(task, retry_count=1), dict(task, blocked_worker_id="other")):
        assert not plan([old], [worker(protocol=1)], [], NOW)
        assert plan([old], [worker(protocol=2)], [], NOW)


def test_optional_concurrency_caps_include_pending_reservations_but_not_mock(job, monkeypatch):
    monkeypatch.setenv("JOBQUEUE_LICENSE_LIMITS", '{"ansys":1}')
    queue = [job, dict(job, job_id=2), dict(job, job_id=3, solver_mode="mock")]
    nodes = [worker("x"), worker("y"), worker("z")]
    assert set(plan(queue, nodes, [], NOW)) == {1, 3}
    active = [dict(job, assigned_worker_host="x", assigned_worker_id="x")]
    assert plan(queue[1:], nodes, active, NOW) == {3: "y"}
    assert "1/1" in reason(queue[1], nodes, active, NOW)
