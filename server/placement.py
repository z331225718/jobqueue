"""Read-only cluster placement. The caller commits only its own lease."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
from typing import Any

from .config import HEARTBEAT_TIMEOUT_SEC, QUEUE_PRIORITY

Row = dict[str, Any]


def _key(value: str | None) -> str:
    return (value or "").strip().casefold()


def _reserve_override() -> float | None:
    configured = os.getenv("JOBQUEUE_RAM_RESERVE_GB", "").strip()
    if configured:
        reserve = float(configured)
        if not math.isfinite(reserve) or reserve < 0:
            raise ValueError("JOBQUEUE_RAM_RESERVE_GB 必须为非负有限数")
        return reserve
    return None


def ram_reserve_gb(worker: Row) -> float:
    """An explicit administrator override takes precedence over the default."""
    reserve = _reserve_override()
    if reserve is not None:
        return reserve
    total = worker["total_ram_gb"]
    return round(min(total * 0.25, max(4.0, total * 0.10)), 2)


def scratch_required_gb(job: Row) -> float:
    """Peak input staging footprint, plus space for working files."""
    path = Path(job["input_zip_path"])
    if not path.is_file():
        raise FileNotFoundError(path)
    compressed = path.stat().st_size
    if compressed <= 0:
        raise ValueError("空输入包")
    expanded = job.get("input_total_bytes")
    if expanded is None:
        expanded = sum(int(item["size"]) for item in job["input_manifest"].values())
    return 1.0 + (expanded + compressed) / (1024 ** 3)


def _license_limits() -> dict[str, int]:
    # Optional job concurrency caps, not an estimate of license tokens or HPC packs.
    limits = json.loads(os.getenv("JOBQUEUE_LICENSE_LIMITS", "").strip() or "{}")
    if not isinstance(limits, dict) or any(type(n) is not int or n < 0 for n in limits.values()):
        raise ValueError("JOBQUEUE_LICENSE_LIMITS 必须为求解器与非负整数的 JSON 映射")
    return {_key(k): n for k, n in limits.items()}


def validate_settings() -> None:
    """Fail startup rather than silently disabling dispatch on a bad override."""
    _reserve_override()
    _license_limits()


def _version(value: str, solver: str) -> str:
    value = _key(value)
    if solver == "ansys":
        # Match common AEDT release spellings (v261, 2026.1, 2026 R1).
        match = re.fullmatch(r"v?(?:20)?(\d{2})(?:\.|\s*r\s*)?([12])(?:\.0)*", value)
        if match:
            return "".join(match.groups())
    return value


def _exe_version(solver: str, exe: Any) -> str:
    """Best-effort release version from an installation path (older Workers omit `version`)."""
    if not isinstance(exe, str) or not exe:
        return ""
    if solver == "ansys":
        # ...\v261\...\ansysedt.exe -> 2026.1, ...\v232\... -> 2023.2
        match = re.search(r"[/\\]v(\d{2})(\d)[/\\]", exe, re.I)
        if match:
            return f"20{match.group(1)}.{match.group(2)}"
    elif solver == "ads":
        # ...\ADS2027\... -> 2027
        match = re.search(r"[/\\]ADS[-_ ]?(\d{4})(?=[/\\]|$)", exe, re.I)
        if match:
            return match.group(1)
    elif solver == "sigrity":
        # ...\Sigrity2024.0\... -> 2024.0
        match = re.search(r"[/\\]Sigrity[-_ ]?(\d{4}(?:\.\d+)?)(?=[/\\]|$)", exe, re.I)
        if match:
            return match.group(1)
    elif solver == "hspice":
        # ...\Hspice2019.03\... -> 2019.03
        match = re.search(r"[/\\]Hspice[-_ ]?(\d{4}(?:\.\d+)?)(?=[/\\]|$)", exe, re.I)
        if match:
            return match.group(1)
    return ""


def _solver_issue(job: Row, worker: Row) -> str:
    solver = job["solver"]
    if solver == "custom":
        return ""
    mode = job.get("solver_mode", "auto")
    info = worker["solvers"].get(solver)
    required = job.get("solver_version")
    real = mode == "real" or (mode != "mock" and (solver == "ansys" or bool(required)))
    if not isinstance(info, dict) or not info:
        return f"不支持 {solver.upper()}"
    exe = info.get("exe") or ""
    installed = info.get("installed")
    if installed is None:
        # Older Workers may report only the discovered executable path.
        installed = bool(exe)
    if real and not installed:
        return f"缺少 {solver.upper()} 真实求解器"
    if mode == "mock" or not installed:
        return "" if info.get("mock_supported", True) else "未启用模拟求解器"
    if required:
        found = info.get("version") or ""
        if not found:
            found = _exe_version(solver, exe)
        if _version(str(found or ""), solver) != _version(required, solver):
            return f"需要 {solver.upper()} {required}，当前版本 {found or '未知'}"
    if solver == "ansys" and worker.get("protocol", 0) < 2:
        return "真实 AEDT 作业需要 Worker v2.5 或更高版本"
    return ""


def _matches(worker: Row, name: str) -> bool:
    return name in (_key(worker["worker_id"]), _key(worker["hostname"]))


def data_roots(worker: Row, *, aedt: bool = False) -> set[str]:
    """Only accept a Worker-confirmed data volume containing a registered work root."""
    roots = worker.get("scratch_roots") or {}
    return {root for disk in worker.get("disk_volumes", []) if disk.get("is_system") is False
            for root in disk.get("roots", []) if root in roots and (not aedt or "'" not in root)}


class _Cluster:
    def __init__(self, workers: list[Row], active: list[Row], now: float):
        self.workers = workers
        self.now = now
        self.busy = {_key(j["assigned_worker_host"]) for j in active if j.get("assigned_worker_host")}
        busy_ids = {j["assigned_worker_id"] for j in active if j.get("assigned_worker_id")}
        for w in workers:
            if w["worker_id"] in busy_ids or w.get("allocated_cores") or w.get("allocated_ram_gb"):
                self.busy.add(_key(w["hostname"]))
        self.licenses = Counter(j["solver"] for j in active if j.get("solver_mode") != "mock")
        self.limits = _license_limits()

    def _issue(self, job: Row, w: Row, scratch: float) -> str:
        host = _key(w["hostname"])
        if not host:
            return "未登记主机名"
        if w["status"] != "ONLINE":
            return "暂停分发" if w["status"] == "DRAINED" else "未在线"
        if host in self.busy:
            return "整机已被其他作业预留"
        if w["worker_id"] == job.get("blocked_worker_id") and (job.get("blocked_until") or 0) > self.now:
            return "启动前复检未通过，等待重新评估"
        if (job.get("retry_count") or job.get("blocked_worker_id")) and w.get("protocol", 0) < 2:
            return "重新派发需要支持执行编号的 Worker v2.5 或更高版本"
        issue = _solver_issue(job, w)
        if issue:
            return issue
        for field, title in (("last_heartbeat", "心跳"), ("poll_at", "领取轮询"),
                             ("cpu_sample_at", "CPU 采样"), ("ram_sample_at", "内存采样")):
            if w.get(field) is None or not 0 <= self.now - w[field] <= HEARTBEAT_TIMEOUT_SEC:
                return f"{title}缺失或过期"
        if "disk_sample_at" in w and (
            w["disk_sample_at"] is None or not 0 <= self.now - w["disk_sample_at"] <= HEARTBEAT_TIMEOUT_SEC
        ):
            return "临时盘采样过期"
        cpu = w.get("cpu_usage_percent")
        if cpu is None or not 0 <= cpu <= 100:
            return "CPU 采样无效"
        if cpu >= 90 and w.get("busy_since") is not None and self.now - w["busy_since"] >= 30:
            return f"CPU 持续高负载（当前 {cpu:g}%）"
        capacity = min(w["cpu_cores"], w.get("physical_cores") or w.get("logical_cores") or w["cpu_cores"])
        if capacity < job["req_cores"]:
            return f"需要 {job['req_cores']} 核，上限 {capacity} 核"
        free, total = w.get("free_ram_gb"), w["total_ram_gb"]
        if free is None or not 0 <= free <= total or not math.isfinite(total) or total <= 0:
            return "内存采样无效"
        reserve = ram_reserve_gb(w)
        usable = max(0.0, free - reserve)
        ram = job["req_ram_gb"]
        if free < ram + reserve:
            return f"需要内存 {ram:g} GB，可派 {usable:.2f} GB（预留 {reserve:g} GB）"
        if job["solver"] == "ansys" and job.get("solver_mode") != "mock":
            pct = int(Decimal(str(ram)) * 100 / Decimal(str(total)))
            if not 1 <= pct <= 99:
                return f"申请 {ram:g} GB 在本机无法表示为 AEDT 的 1–99% RAM Limit"
        roots = w.get("scratch_roots") or {}
        selected = job.get("worker_root")
        if (selected or job.get("work_dir")) and not roots:
            return "节点未上报工作目录，请升级 Worker 或选择支持的节点"
        if selected and selected not in roots:
            return "未提供指定的计算工作目录"
        real_aedt = job["solver"] == "ansys" and job.get("solver_mode") != "mock"
        data = data_roots(w, aedt=real_aedt)
        if real_aedt and (not data or (selected and selected not in data)):
            return "ANSYS 的 TMP 必须位于非系统盘，请检查工作目录或升级 Worker"
        if selected:
            disk = roots[selected]
        elif data:
            disk = max(roots[path] for path in data)
        else:
            disk = w.get("scratch_free_gb")
        if disk is None or not math.isfinite(disk) or disk < scratch:
            return f"临时盘需 {scratch:.2f} GB，可用 {disk or 0:g} GB"
        return ""

    def candidates(self, job: Row) -> tuple[list[Row], str]:
        try:
            scratch = scratch_required_gb(job)
        except (OSError, ValueError, KeyError, TypeError):
            return [], "等待完整输入包与文件清单"
        solver = job["solver"]
        if job.get("solver_mode") != "mock" and solver in self.limits:
            limit = self.limits[solver]
            if self.licenses[solver] >= limit:
                return [], f"{solver.upper()} 并发许可配额已用完（{self.licenses[solver]}/{limit}）"
        strict = _key(job.get("target_host"))
        preferred = _key(job.get("preferred_host"))
        eligible = []
        issues: dict[str, list[str]] = {}
        for w in self.workers:
            if strict and not _matches(w, strict):
                continue
            problem = self._issue(job, w, scratch)
            if problem:
                issues.setdefault(problem, []).append(w["hostname"])
            else:
                eligible.append(w)
        if not eligible:
            if not issues:
                return [], f"指定节点 {strict} 未注册" if strict else "暂无计算节点"
            details = []
            for issue, names in list(issues.items())[:3]:
                label = names[0] if len(names) == 1 else f"{names[0]} 等 {len(names)} 台"
                details.append(f"{label} {issue}")
            return [], "，".join(details) + (" 等" if len(issues) > 3 else "")
        # Group similar loads before choosing the smallest sufficient machine.
        low = min(w["cpu_usage_percent"] for w in eligible)
        eligible.sort(key=lambda w: (
            bool(preferred) and not _matches(w, preferred),
            int((w["cpu_usage_percent"] - low) // 25),
            w["total_ram_gb"], w["cpu_usage_percent"], w["worker_id"],
        ))
        return eligible, "等待按优先级和用户占用分配空闲节点"


def reason(job: Row, workers: list[Row], active: list[Row], now: float) -> str:
    if job.get("status", "QUEUED") != "QUEUED":
        return ""
    return _Cluster(workers, active, now).candidates(job)[1]


def plan(jobs: list[Row], workers: list[Row], active: list[Row], now: float) -> dict[int, str]:
    """Match a queue snapshot, never displacing a reservation already in progress."""
    cluster = _Cluster(workers, active, now)
    usage = Counter(j["submit_user"] for j in active)
    waiting = [j for j in jobs if j.get("status", "QUEUED") == "QUEUED" and not j.get("cancel_requested")]
    choices: dict[int, list[Row]] = {}
    assigned: dict[str, tuple[int, str]] = {}

    def place(jid: int, visited: set[str]) -> bool:
        # Prefer a free node. If a constrained job has no free option, try to
        # move a tentative assignment without losing any higher-ranked job.
        for move in (False, True):
            for worker in choices[jid]:
                host = _key(worker["hostname"])
                if host in visited or (host in assigned) != move:
                    continue
                visited.add(host)
                if not move or place(assigned[host][0], visited):
                    assigned[host] = (jid, worker["worker_id"])
                    return True
        return False

    hosts = {_key(w["hostname"]) for w in workers if w["status"] == "ONLINE"} - cluster.busy
    while waiting and len(assigned) < len(hosts):
        # Re-rank after every successful match so a batch of submissions from
        # one user cannot consume the next node before another user gets one.
        waiting.sort(key=lambda j: (
            -j.get("priority", QUEUE_PRIORITY.get(j.get("queue", "normal"), 50)),
            usage[j["submit_user"]], j["created_at"], j["job_id"],
        ), reverse=True)
        while waiting:
            job = waiting.pop()
            jid = job["job_id"]
            choices[jid], _ = cluster.candidates(job)
            if place(jid, set()):
                usage[job["submit_user"]] += 1
                if job.get("solver_mode") != "mock":
                    cluster.licenses[job["solver"]] += 1
                break
    return dict(assigned.values())
