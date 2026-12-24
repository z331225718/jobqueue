#!/usr/bin/env python3
"""Zero-dependency Windows LAN Compute Worker for JobQueue.

Uses ONLY Python 3 standard library modules so any Windows machine on the LAN
can run it immediately without pip/uv/internet access.
Guarantees Zero-Residue on compute nodes: isolated scratch directories are
wiped and verified empty after every job (succeeded, failed, or cancelled).
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import glob
import hashlib
import http.client
import json
import math
import mimetypes
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import stat
import string
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

# ---------------------------------------------------------------------------
# Default Config & Solver Templates
# ---------------------------------------------------------------------------

WORKER_VERSION = "2.8"
_INSTANCE_NAME = "JobQueue.ComputeWorker.v1"
_PUBLICATION_WAIT_SEC = 600.0

DEFAULT_CONFIG: dict[str, Any] = {
    "server_url": "http://127.0.0.1:8000",
    "poll_interval_sec": 1.5,
    "heartbeat_interval_sec": 2.0,
    "tags": ["windows", "lan", "eda"],
    "solvers": {
        "ansys": {
            "exe": "",
            "env_prefixes": ["ANSYSEM_ROOT", "AWP_ROOT", "ANSYS"],
            "env_vars": ["ANSYSEM_ROOT261", "ANSYSEM_ROOT252", "ANSYSEM_ROOT251", "ANSYSEM_ROOT242", "ANSYSEM_ROOT241", "AWP_ROOT261"],
            "rel_candidates": [
                "ansysedt.exe",
                "Win64/ansysedt.exe",
                "AnsysEM/ansysedt.exe",
                "AnsysEM/Win64/ansysedt.exe",
                "ansysedtng.exe",
                "Win64/ansysedtng.exe",
                "AnsysEM/ansysedtng.exe",
                "AnsysEM/Win64/ansysedtng.exe",
            ],
            "glob_patterns": [
                "Program Files/ANSYS Inc/v*/AnsysEM/ansysedt.exe",
                "Program Files/AnsysEM/v*/Win64/ansysedt.exe",
                "*/ANSYS Inc/v*/AnsysEM/ansysedt.exe",
                "ANSYS Inc/v*/AnsysEM/ansysedt.exe",
                "Program Files/ANSYS Inc/v*/AnsysEM/ansysedtng.exe",
                "Program Files/AnsysEM/v*/Win64/ansysedtng.exe",
            ],
            "cmd_template": "\"{exe}\" -Ng -WaitForLicense -AutoExtract -LogFile \"_aedt_batch.log\" -Auto -BatchSolve \"{entry_file}\"",
        },
        "sigrity": {
            "exe": "",
            "env_prefixes": ["SIGRITY_EDA_DIR", "SIGRITY", "CDSROOT"],
            "env_vars": ["SIGRITY_EDA_DIR", "CDSROOT"],
            "rel_candidates": ["tools/bin/PowerSI.exe", "tools/bin/Speed2000.exe", "bin/PowerSI.exe"],
            "glob_patterns": ["Cadence/Sigrity*/tools/bin/PowerSI.exe"],
            "cmd_template": "\"{exe}\" -b \"{entry_file}\"",
        },
        "ads": {
            "exe": "",
            "env_prefixes": ["HPEESOF_DIR", "ADS_"],
            "env_vars": ["HPEESOF_DIR"],
            "rel_candidates": ["bin/hpeesofsim.exe", "bin/ads.exe"],
            "glob_patterns": ["Program Files/Keysight/ADS*/bin/hpeesofsim.exe"],
            "cmd_template": "\"{exe}\" \"{entry_file}\"",
        },
        "hspice": {
            "exe": "",
            "env_prefixes": ["HSPICE", "SYNOPSYS"],
            "env_vars": ["HSPICE_HOME", "SYNOPSYS_HSPICE"],
            "rel_candidates": ["WIN64/hspice.exe", "bin/hspice.exe", "hspice.exe"],
            "glob_patterns": ["synopsys/Hspice*/WIN64/hspice.exe"],
            "cmd_template": "\"{exe}\" -i \"{entry_file}\" -o \"{entry_stem}\" -mt {cores}",
        },
    },
}


# ---------------------------------------------------------------------------
# Hardware Telemetry & Win32 Process Tree Isolation
# ---------------------------------------------------------------------------


def _windows_physical_cores() -> int | None:
    # RelationProcessorCore returns one variable-sized record per physical core.
    query = ctypes.windll.kernel32.GetLogicalProcessorInformationEx
    size = ctypes.c_uint32()
    query(0, None, ctypes.byref(size))
    if not size.value:
        return None
    records = ctypes.create_string_buffer(size.value)
    if not query(0, records, ctypes.byref(size)):
        return None
    offset = count = 0
    while offset < size.value:
        relation, length = struct.unpack_from("<II", records, offset)
        if relation != 0 or length < 8 or offset + length > size.value:
            return None
        count += 1
        offset += length
    return count or None


def _linux_physical_cores() -> int | None:
    cores = set()
    for block in Path("/proc/cpuinfo").read_text().strip().split("\n\n"):
        fields = dict(line.split(":", 1) for line in block.splitlines() if ":" in line)
        fields = {key.strip(): value.strip() for key, value in fields.items()}
        if not fields.get("physical id") or not fields.get("core id"):
            return None
        cores.add((fields["physical id"], fields["core id"]))
    return len(cores) or None


def get_cpu_counts() -> tuple[int | None, int]:
    """Keep physical cores distinct from logical processors and the job quota."""
    logical = os.cpu_count() or 1
    physical = None
    try:
        if os.name == "nt":
            # ALL_PROCESSOR_GROUPS includes machines with more than 64 threads.
            logical = ctypes.windll.kernel32.GetActiveProcessorCount(0xFFFF) or logical
            physical = _windows_physical_cores()
        elif sys.platform.startswith("linux"):
            physical = _linux_physical_cores()
    except (AttributeError, OSError, ValueError, struct.error):
        pass
    return physical, logical


def _cpu_times() -> tuple[int, int] | None:
    """Cumulative (idle, total) ticks. Windows kernel time already includes idle."""
    if os.name == "nt":
        idle, kernel, user = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
        if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return idle.value, kernel.value + user.value
    elif sys.platform.startswith("linux"):
        with open("/proc/stat", encoding="ascii") as stat_file:
            fields = stat_file.readline().split()
        # The guest counters are already included in user and nice.
        if len(fields) >= 6 and fields[0] == "cpu":
            ticks = [int(v) for v in fields[1:9]]
            return ticks[3] + ticks[4], sum(ticks)
    return None


def _windows_group_cpu_samples() -> Iterator[float | None]:
    # GetSystemTimes only covers the caller's group on hosts with >64 threads.
    class CounterValue(ctypes.Structure):
        _fields_ = [("status", ctypes.c_uint32), ("value", ctypes.c_double)]

    pdh = ctypes.windll.pdh
    query, counter = ctypes.c_void_p(), ctypes.c_void_p()
    if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)):
        return
    try:
        path = r"\Processor Information(_Total)\% Processor Time"
        if pdh.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(counter)):
            return
        if pdh.PdhCollectQueryData(query):
            return
        yield None  # Rate counters require two samples.
        while not pdh.PdhCollectQueryData(query):
            value = CounterValue()
            code = pdh.PdhGetFormattedCounterValue(counter, 0x200, None, ctypes.byref(value))  # PDH_FMT_DOUBLE
            if code or value.status not in (0, 1) or not 0 <= value.value <= 100:
                yield None
            else:
                yield round(value.value, 1)
    finally:
        pdh.PdhCloseQuery(query)


def cpu_usage_samples(logical_cores: int) -> Iterator[float | None]:
    """Sample once per heartbeat without blocking for an extra measurement interval."""
    previous = None
    while True:
        try:
            if os.name == "nt" and logical_cores > 64:
                yield from _windows_group_cpu_samples()
                yield None  # Retry a failed query on the next heartbeat.
                continue
            current = _cpu_times()
        except (AttributeError, OSError, ValueError):
            current = None
        usage = None
        if previous is not None and current is not None:
            idle = current[0] - previous[0]
            total = current[1] - previous[1]
            if total > 0 and 0 <= idle <= total:
                usage = round(100 * (total - idle) / total, 1)
        previous = current
        yield usage


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def get_ram_gb() -> tuple[float | None, float | None]:
    """Report physical capacity and available memory, never synthetic load."""
    try:
        if os.name == "nt":
            mem = _MEMORYSTATUSEX()
            mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
                return None, None
            total, avail = mem.ullTotalPhys, mem.ullAvailPhys
        elif sys.platform.startswith("linux"):
            info = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith(("MemTotal:", "MemAvailable:")):
                    key, value, _ = line.split()
                    info[key] = int(value) * 1024
            total, avail = info["MemTotal:"], info["MemAvailable:"]
        else:
            return None, None
        if total > 0 and 0 <= avail <= total:
            return round(total / 1024**3, 2), round(avail / 1024**3, 2)
    except (AttributeError, OSError, ValueError, KeyError):
        pass
    return None, None


def get_primary_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.2)
            s.connect(("192.0.2.1", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


def get_disk_free_gb(path: Path) -> float:
    try:
        _check_scratch_path(path)
        usage = shutil.disk_usage(path)
        return round(usage.free / (1024 ** 3), 2)
    except (ValueError, OSError):
        return 0.0


class WinJobObject:
    """Assigns child processes to a Win32 Job Object with KILL_ON_JOB_CLOSE."""

    def __init__(self) -> None:
        self.handle: Any = None

    def attach(self, pid: int) -> bool:
        if os.name != "nt":
            return False
        hjob = None
        try:
            # ctypes otherwise assumes 32-bit integer return values for HANDLEs.
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateJobObjectW.restype = ctypes.c_void_p
            kernel32.OpenProcess.restype = ctypes.c_void_p
            hjob = ctypes.c_void_p(kernel32.CreateJobObjectW(None, None))
            if not hjob:
                return False

            class _BASIC(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", ctypes.c_ulong),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_ulong),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_ulong),
                    ("SchedulingClass", ctypes.c_ulong),
                ]

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [("values", ctypes.c_ulonglong * 6)]

            class _EXTENDED(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BASIC),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _EXTENDED()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(hjob, 9, ctypes.byref(info), ctypes.sizeof(info)):
                return False
            # PROCESS_SET_QUOTA | PROCESS_TERMINATE
            hproc = ctypes.c_void_p(kernel32.OpenProcess(0x0101, False, pid))
            if not hproc:
                return False
            try:
                if not kernel32.AssignProcessToJobObject(hjob, hproc):
                    return False
            finally:
                kernel32.CloseHandle(hproc)
            self.handle = hjob
            return True
        finally:
            if hjob and not self.handle:
                kernel32.CloseHandle(hjob)

    def terminate_and_close(self) -> bool:
        if os.name != "nt" or not self.handle:
            return False
        kernel32 = ctypes.windll.kernel32
        try:
            return bool(kernel32.TerminateJobObject(self.handle, 1))
        finally:
            kernel32.CloseHandle(self.handle)
            self.handle = None


def _stop_solver(proc: subprocess.Popen[bytes], job_obj: WinJobObject, emit_log: Any) -> None:
    """Stop only this execution's process tree and wait for the launcher to exit."""
    terminated = job_obj.terminate_and_close()
    if proc.poll() is not None:
        return
    if os.name == "nt" and not terminated:
        # A nested Job Object can be refused by the parent process's policy.
        # Target the still-live launcher, never all processes with a solver name.
        try:
            subprocess.run(
                [str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"),
                 "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            emit_log(f"[Worker] PID tree termination failed: {exc}", "stderr")
    elif os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    # Keep the lease while the launcher is alive, even if Windows delays the
    # termination or denies access. The heartbeat and log threads stay active.
    while proc.poll() is None:
        try:
            proc.kill()
        except OSError as exc:
            emit_log(f"[Worker] Cannot stop PID {proc.pid} yet: {exc}", "stderr")
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            emit_log(f"[Worker] Still waiting for PID {proc.pid} to exit.", "stderr")


class _JobCancelled(Exception):
    """Stop the current job before publishing results."""


# ---------------------------------------------------------------------------
# Robust Zero-Residue Cleanup Utilities
# ---------------------------------------------------------------------------


def _on_rm_error(func: Any, path: str, _exc_info: Any) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        pass


def robust_rmtree(target: Path, retries: int = 20, delay: float = 0.3) -> tuple[bool, str]:
    """Delete target directory recursively, retrying Windows Defender / file locks."""
    if not target.exists():
        return True, f"Verified empty: {target} (already absent)"

    last_err = ""
    for attempt in range(retries):
        try:
            shutil.rmtree(target, onerror=_on_rm_error)
        except Exception as exc:
            last_err = str(exc)
        if not target.exists():
            return True, f"Verified deleted ({attempt + 1} pass): {target}"
        time.sleep(delay)

    still_exists = target.exists()
    return (not still_exists), (
        f"Verified deleted: {target}"
        if not still_exists
        else f"Residual path remained after {retries} retries ({last_err}): {target}"
    )


def _fixed_drives() -> list[Path]:
    """Enumerate local fixed drives without polling network shares."""
    if os.name != "nt":
        return []
    roots = []
    present = ctypes.windll.kernel32.GetLogicalDrives()
    for i, letter in enumerate(string.ascii_uppercase):
        if not present & (1 << i):
            continue
        drive = f"{letter}:\\"
        if ctypes.windll.kernel32.GetDriveTypeW(drive) == 3:
            roots.append(Path(drive))
    return roots


def system_volume(path: Path) -> bool | None:
    """Compare actual volumes, including drive aliases. Unknown is not safe for AEDT."""
    try:
        path = path.resolve(strict=True)
        if os.name == "nt":
            if not re.fullmatch(r"[A-Za-z]:", path.drive) or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3:
                return None
            system = Path(os.environ.get("SystemRoot") or os.environ.get("SystemDrive", "C:") + "\\")
            if path.drive.casefold() == system.drive.casefold():
                return True
        else:
            system = Path("/")
        return path.stat().st_dev == system.stat().st_dev
    except (OSError, ValueError, RuntimeError):
        return None


def fixed_data_roots(purpose: str) -> list[Path]:
    return [drive / "JobQueue" / purpose for drive in _fixed_drives() if system_volume(drive) is False]


def disk_volumes(roots: list[Path], active_root: Path | None = None) -> list[dict]:
    """Report each disk once. Never publish the user's OS temp path or job name."""
    volumes = {drive: [] for drive in _fixed_drives()}
    for root in roots:
        try:
            _check_scratch_path(root)
            if not root.is_dir():
                continue
            drive = Path(root.anchor) if os.name == "nt" else root
            while os.name != "nt" and drive.parent != drive and not drive.is_mount():
                drive = drive.parent
            volumes.setdefault(drive, []).append(str(root))
        except (OSError, ValueError):
            continue
    result = []
    for drive, paths in volumes.items():
        try:
            usage = shutil.disk_usage(drive)
        except OSError:
            continue
        result.append({
            "drive": drive.drive or str(drive),
            "total_gb": round(usage.total / 1024**3, 2), "free_gb": round(usage.free / 1024**3, 2),
            "is_system": system_volume(drive), "roots": paths,
            "active": active_root is not None and str(active_root) in paths,
        })
    return result


def _choose_scratch(roots: list[Path], job: dict[str, Any]) -> Path:
    requested = job.get("worker_root")
    if requested:
        # execute_job checks the exact path before creating anything, even for an obsolete lease.
        return next((p for p in roots if str(p) == requested), roots[0])
    real_aedt = job.get("solver") == "ansys" and job.get("solver_mode") != "mock"
    candidates = [p for p in roots if system_volume(p) is False and (not real_aedt or "'" not in str(p))]
    return max(candidates or roots, key=get_disk_free_gb)


def workspace_name(raw: str) -> str:
    """Portable subdirectory, never a path supplied to the OS unchecked."""
    name = raw.strip().replace("\\", "/")
    if not name:
        return ""
    parts = name.split("/")
    if (len(name) > 100 or any(
        p in ("", ".", "..") or p.endswith((" ", ".")) or p.startswith(" ")
        or re.search(r'[<>:"|?*\x00-\x1f]', p)
        or re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", p.split(".")[0].rstrip(), re.I)
        for p in parts
    )):
        raise ValueError("工作子目录请填写不超过 100 个字符的相对路径，例如 产品A/第一轮")
    return name


def _check_scratch_path(root: Path) -> None:
    if not root.is_absolute() or root == root.parent or ".." in root.parts:
        raise ValueError("Worker 工作根目录须为独立的绝对路径")
    for folder in (*reversed(root.parents), root):
        try:
            info = folder.lstat()
        except FileNotFoundError:
            break
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"Worker 工作路径不允许链接或重解析点 {folder}")


def _scratch_roots(scratch: str, cfg: dict[str, Any], hostname: str) -> list[Path]:
    if scratch:
        candidates = [Path(scratch).expanduser().absolute()]
    else:
        configured = os.environ.get("JOBQUEUE_SCRATCH_ROOTS", "").strip()
        names = configured.split(os.pathsep) if configured else cfg.get("scratch_roots", [])
        if not isinstance(names, list) or not all(isinstance(s, str) and s.strip() for s in names):
            raise ValueError("scratch_roots 应为工作根目录列表")
        candidates = [Path(s.strip()).expanduser() for s in names] or fixed_data_roots("scratch")
    if not candidates:
        candidates = [Path(tempfile.gettempdir()) / f"jobqueue_scratch_{hostname.lower()}"]
    ready = []
    for root in dict.fromkeys(candidates):
        try:
            _check_scratch_path(root)
            root.mkdir(parents=True, exist_ok=True)
            _check_scratch_path(root)
            with tempfile.TemporaryFile(dir=root):
                pass
        except (OSError, ValueError) as exc:
            print(f"[Worker] 工作目录 {root} 不可用，{exc}")
            continue
        ready.append(root)
    if not ready:
        raise ValueError("无可写工作目录，请使用 --scratch 指定有可用空间的本地路径")
    return ready


def sweep_stale_scratch(scratch_root: Path) -> None:
    """Only remove isolated job directories generated by this Worker."""
    _check_scratch_path(scratch_root)
    scratch_root.mkdir(parents=True, exist_ok=True)
    for child in list(scratch_root.iterdir()):
        if re.fullmatch(r"job_\d+_[0-9a-f]{8}", child.name) and child.is_dir():
            try:
                _check_scratch_path(child)
            except (OSError, ValueError):
                continue
            if not (child / ".jobqueue-scratch").is_file():
                continue
            ok, msg = robust_rmtree(child)
            print(f"[Worker Startup Sweep] {msg} (ok={ok})")


@contextmanager
def _worker_instance_lock() -> Iterator[None]:
    """Guard the machine, not the user, Worker ID, scratch directory or Master URL."""
    duplicate = "A JobQueue Worker already owns this machine. No scratch directories were touched."
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.restype = ctypes.c_void_p
        ctypes.set_last_error(0)
        handle = ctypes.c_void_p(kernel.CreateMutexW(None, False, "Global\\" + _INSTANCE_NAME))
        error = ctypes.get_last_error()
        if not handle:
            raise SystemExit(f"Cannot lock the machine (Win32 error {error}); refusing to start.")
        try:
            if error == 183:  # ERROR_ALREADY_EXISTS, even when opened by the same user
                raise SystemExit(duplicate)
            yield
        finally:
            kernel.CloseHandle(handle)
    else:
        # The Linux abstract namespace has no stale lock file after process exit.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as lock:
            try:
                lock.bind("\0" + _INSTANCE_NAME)
            except OSError as exc:
                raise SystemExit(f"Cannot lock the machine: {exc}. {duplicate}") from exc
            yield


# ---------------------------------------------------------------------------
# HTTP Client Helpers (Stdlib urllib)
# ---------------------------------------------------------------------------


def valid_worker_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) is not None


def valid_worker_key(value: object) -> bool:
    return (isinstance(value, str) and len(value) >= 32 and value.isascii()
            and value.isprintable() and value == value.strip())


def worker_master_url(value: str) -> str:
    """Validate the configured Master without changing the chosen scheme."""
    invalid_url = "Set the Master URL to HTTP or HTTPS without credentials, query, or fragment"
    value = value.strip()
    try:
        url = urlsplit(value)
        hostname, port = url.hostname, url.port
    except ValueError as exc:
        raise ValueError(invalid_url) from exc
    if (url.scheme not in ("http", "https") or not hostname or port == 0 or url.username is not None
            or url.query or url.fragment or "\\" in value or any(ord(char) <= 32 for char in value)):
        raise ValueError(invalid_url)
    if url.scheme == "http" and hostname == "localhost":
        url = url._replace(netloc="127.0.0.1" + (f":{port}" if port else ""))
    return url.geturl().rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class MasterClient:
    def __init__(self, base_url: str, timeout: float = 30.0, *, worker_id: str, worker_key: str) -> None:
        self.base_url = worker_master_url(base_url)
        if not valid_worker_id(worker_id):
            raise ValueError("Worker ID must be 1–128 letters, digits, dots, hyphens or underscores, starting with a letter or digit")
        if not valid_worker_key(worker_key):
            raise ValueError("Set JOBQUEUE_WORKER_KEY to your assigned key of at least 32 printable ASCII characters")
        self.timeout = timeout
        self._credentials = {"X-JobQueue-Worker-ID": worker_id, "X-JobQueue-Worker-Key": worker_key}
        # Bypass any corporate/system HTTP proxy for direct LAN communication
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def _request(self, method: str, path: str, *, headers: dict[str, str], execution_id: str | None,
                 data: bytes | Iterator[bytes] | None = None) -> urllib.request.Request:
        if not path.startswith("/"):
            raise ValueError("Master request paths must start with /")
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method.upper())
        for name, value in self._credentials.items():
            req.add_unredirected_header(name, value)
        if execution_id:
            req.add_unredirected_header("X-JobQueue-Execution-ID", execution_id)
        return req

    def json_request(self, method: str, path: str, payload: dict[str, Any] | None = None,
                     *, execution_id: str | None = None) -> dict[str, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = self._request(method, path, data=data, headers=headers, execution_id=execution_id)
        with self.opener.open(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}

    def download_file(self, path: str, dest: Path, cancelled: threading.Event | None = None,
                      *, execution_id: str | None = None) -> None:
        req = self._request("GET", path, headers={}, execution_id=execution_id)
        with self.opener.open(req, timeout=120.0) as resp, dest.open("wb") as f:
            while True:
                if cancelled is not None and cancelled.is_set():
                    raise _JobCancelled
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)

    def upload_file(self, path: str, field_name: str, file_path: Path,
                    *, execution_id: str | None = None) -> dict[str, Any]:
        boundary = f"----JobQueueBoundary{uuid.uuid4().hex}"
        mime = mimetypes.guess_type(str(file_path))[0] or "application/zip"
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{file_path.name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
        def chunks() -> Iterator[bytes]:
            yield head
            with file_path.open("rb") as source:
                while block := source.read(1024 * 1024):
                    yield block
            yield tail

        body = chunks()
        req = self._request(
            "POST", path,
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(head) + file_path.stat().st_size + len(tail)),
            },
            execution_id=execution_id,
        )
        try:
            with self.opener.open(req, timeout=180.0) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        finally:
            # A connection may have failed while urllib was still sending a chunk.
            body.close()


def _retryable_transfer(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return 500 <= exc.code < 600
    if isinstance(exc, OSError):
        return exc.filename is None  # Do not repeatedly retry local file errors.
    return isinstance(exc, (http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError))


# ---------------------------------------------------------------------------
# Solver Discovery & Execution (Real + Prototype Mock Engines)
# ---------------------------------------------------------------------------


def infer_solver_version(name: str, exe_path: str) -> str:
    """Infer a release version from the installation folder, when recognizable."""
    if not exe_path:
        return ""
    if name == "ansys":
        # ...\v261\...\ansysedt.exe -> 2026.1, ...\v232\... -> 2023.2
        match = re.search(r"(?:^|[\\/])v(\d{2})(\d)(?:[\\/]|$)", exe_path, re.I)
        if match:
            return f"20{match[1]}.{match[2]}"
    elif name == "ads":
        # ...\ADS2027\... -> 2027
        match = re.search(r"(?:^|[\\/])ADS[-_ ]?(\d{4})(?=[\\/]|$)", exe_path, re.I)
        if match:
            return match.group(1)
    elif name == "sigrity":
        # ...\Sigrity2024.0\... -> 2024.0
        match = re.search(r"(?:^|[\\/])Sigrity[-_ ]?(\d{4}(?:\.\d+)?)(?=[\\/]|$)", exe_path, re.I)
        if match:
            return match.group(1)
    elif name == "hspice":
        # ...\Hspice2019.03\... -> 2019.03
        match = re.search(r"(?:^|[\\/])Hspice[-_ ]?(\d{4}(?:\.\d+)?)(?=[\\/]|$)", exe_path, re.I)
        if match:
            return match.group(1)
    return ""


def discover_solvers(cfg: dict[str, Any]) -> dict[str, Any]:
    solvers_cfg = cfg.get("solvers", {})
    discovered: dict[str, Any] = {}
    drives = [f"{letter}:\\" for letter in ("C", "D", "E", "F", "G") if os.path.exists(f"{letter}:\\")] if os.name == "nt" else ["/"]

    for name, scfg in solvers_cfg.items():
        exe_path = ""
        configured_exe = (scfg.get("exe") or "").strip()
        if configured_exe and Path(configured_exe).is_file():
            exe_path = str(Path(configured_exe).resolve())
        else:
            rel_candidates = scfg.get("rel_candidates", [])

            # 1. Scan dynamic env_prefixes & explicit env_vars (sorted descending so newest version e.g. 261 wins)
            prefixes = tuple(p.upper() for p in scfg.get("env_prefixes", []))
            matched_env_keys = [
                k for k in os.environ.keys() if prefixes and any(k.upper().startswith(p) for p in prefixes)
            ]
            ordered_env_keys = sorted(set(matched_env_keys), reverse=True)
            for k in scfg.get("env_vars", []):
                if k not in ordered_env_keys:
                    ordered_env_keys.append(k)

            for env_name in ordered_env_keys:
                root_val = os.environ.get(env_name, "").strip()
                if not root_val:
                    continue
                for rel in rel_candidates:
                    cand = Path(root_val) / rel
                    if cand.is_file():
                        exe_path = str(cand.resolve())
                        break
                if exe_path:
                    break

            # 2. Check PATH
            if not exe_path:
                for candidate in rel_candidates:
                    base_bin = Path(candidate).name
                    found_which = shutil.which(base_bin)
                    if found_which:
                        exe_path = found_which
                        break

            # 3. Filesystem glob fallback across drives
            if not exe_path:
                for pat in scfg.get("glob_patterns", []):
                    hits: list[str] = []
                    for drv in drives:
                        hits.extend(glob.glob(str(Path(drv) / pat)))
                    hits = [h for h in hits if Path(h).is_file()]
                    if hits:
                        exe_path = str(Path(sorted(hits, reverse=True)[0]).resolve())
                        break

        discovered[name] = {
            "installed": bool(exe_path),
            "exe": exe_path,
            "version": infer_solver_version(name, exe_path),
            "mock_supported": True,
            "cmd_template": scfg.get("cmd_template", ""),
        }
        if not discovered[name]["version"] and exe_path and scfg.get("version") and configured_exe and Path(configured_exe).is_file():
            # Explicit config remains a fallback for installs whose folder has no version.
            discovered[name]["version"] = str(scfg["version"])
    return discovered


def validate_aedt_args(extra_args: str) -> None:
    """Keep design/setup selectors, reject switches overriding the scheduled solve."""
    tokens = shlex.split(extra_args, posix=False)
    reserved = re.compile(
        r"^(?:[-/]+(?:machinelist|distributed|auto|local|remote|batchoptions|batchsolve|"
        r"batchsave|batchextract|runscript(?:andexit)?|grpcsrv|logfile|waitforlicense)"
        r"|[-/]*(?:numcores|numgpus|numdistributedvariations|tempdirectory))(?=[\s:=]|$)", re.I
    )
    for token in tokens:
        option = token.replace('"', "").replace("'", "").strip()
        if reserved.match(option):
            raise ValueError(f"AEDT 参数 {option} 与调度器管理的求解参数冲突")


def _aedt_ram_percent(request_gb: float, total_gb: float | None) -> int:
    # AEDT -Auto -MachineList accepts an integer from 1 to 99. Never round up
    # a small request, or silently cap an impossible one at a different limit.
    if not total_gb or total_gb <= 0 or not math.isfinite(total_gb):
        raise ValueError("Cannot determine physical RAM for the AEDT RAM Limit")
    if not math.isfinite(request_gb) or request_gb <= 0:
        raise ValueError("Invalid AEDT RAM request")
    percent = int(Decimal(str(request_gb)) * 100 / Decimal(str(total_gb)))
    if not 1 <= percent <= 99:
        raise ValueError(f"AEDT RAM Limit requires 1-99% ({request_gb:g} GB on {total_gb:g} GB)")
    return percent


def _decode_console_line(raw: bytes) -> str:
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc).rstrip("\r\n")
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace").rstrip("\r\n")


_HFSS_PROFILE = re.compile(
    r"""^Name\s*=\s*['"](?:Initial Meshing|Adaptive Meshing|Adaptive Pass\s+\d+|Frequency Sweep|"""
    r"""Solution\s*-\s*[^'"]+|Frequency\s*-\s*[\d.eE+-]+\s*[kMGT]?Hz)['"]$"""
    r"|^ProfileFootnote\(.*(?:Max Mag\. Delta S|Adaptive Passes converged).*\)$"
    r"|^ProfileItem\(.*(?:Basis Element\s*#\s*\d+|(?:frequency|point|solved|completed)\s*#?\s*\d+\s*(?:of|/)\s*\d+).*\)$"
    r"|^I\(.*(?:Interpolating|Discrete|Fast)\s+(?:HFSS\s+)?Frequency Sweep.*\)$",
    re.IGNORECASE,
)
_HFSS_CONVERGENCE = re.compile(
    r"""^(?:(?:MaxPasses|MinPasses|ConvTarget|IsConverged)\s*=\s*['"]?(?:true|false|[\d.eE+-]+)['"]?"""
    r"|c\([^()]*\bpn\s*=\s*\d+[^()]*\))$",
    re.IGNORECASE,
)
_HFSS_REPORT = re.compile(r"(DV\d+_S\d+_V\d+)(?:\.(profile|EMConvData))?", re.IGNORECASE)
_HFSS_PASS_RESULT = re.compile(r"(DV\d+_S\d+)_SD(\d+)_(V\d+)\.su", re.IGNORECASE)
_HFSS_FREQ_RESULT = re.compile(r"(DV\d+_S\d+_V\d+)_F\d+_SU\.txt", re.IGNORECASE)


def _em_convergence(lines: Iterator[str]) -> Iterator[str]:
    """Translate HFSS 3D's completed, aggregate pass records into convergence.txt events."""
    row: dict[str, str] | None = None
    for line in lines:
        if line == "$begin 'QuantityValues'":
            row = {}
        elif line == "$end 'QuantityValues'":
            # Per-frequency rows repeat a pass number and can have different deltas.
            if row and "pn" in row and "t" in row and row.get("intrinsics", "''") == "''":
                delta = ", dn=" + row["dn"] if "dn" in row else ""
                yield f"c(pn={row['pn']}, t={row['t']}{delta})"
            row = None
        elif row is None:
            if _HFSS_CONVERGENCE.fullmatch(line):
                yield line
        elif match := re.fullmatch(r"PassNo\s*=\s*(\d+)", line):
            row["pn"] = match[1]
        elif line.startswith("Intrinsics="):
            row["intrinsics"] = line.partition("=")[2].strip()
        elif match := re.fullmatch(r"(SolvedElements|MaxMagDeltaS)\(\s*([\d.eE+-]+)\s*,[^)]*\)", line):
            try:
                value = float(match[2])
            except ValueError:
                continue
            if not math.isfinite(value) or value < 0:
                continue
            if match[1] == "SolvedElements":
                if value.is_integer():
                    row["t"] = str(int(value))
            else:
                row["dn"] = match[2]


class _HfssProgress:
    """Read a project's changing HFSS reports without opening an AEDT session."""

    def __init__(self, work_dir: Path, entry: str, emit_log: Any, cancelled: threading.Event):
        self.work = work_dir.resolve()
        self.root = self.work / Path(entry).with_suffix(".aedtresults")
        self.emit_log = emit_log
        self.cancelled = cancelled
        self.stamps: dict[Path, tuple[int, int, int]] = {}
        self.unread_inputs: dict[Path, tuple[int, int, int]] = {}
        self.seen: dict[tuple[str, str, str], int] = {}
        self.scan(baseline=True)

    def _safe(self, path: Path) -> bool:
        try:
            return path.resolve(strict=True).is_relative_to(self.work) and not path.is_symlink()
        except (OSError, RuntimeError, ValueError):
            return False

    def _entries(self, parent: Path) -> Iterator[Path]:
        if not self._safe(parent):
            return
        try:
            for path in parent.iterdir():
                if self.cancelled.is_set():
                    break
                yield path
        except OSError:
            return  # Temporary directories can be moved between enumeration and open.

    def scan(self, *, baseline: bool = False, final: bool = False) -> None:
        for design in self._entries(self.root):
            if not self._safe(design) or not design.is_dir():
                continue
            for parent in (design / "temp", design):
                for item in self._entries(parent):
                    if item.name.lower().endswith((".su", "_su.txt")):
                        try:
                            self._summary(item, design.name, baseline)
                        except OSError:
                            pass  # A writer may still hold the file.
                        continue
                    match = _HFSS_REPORT.fullmatch(item.name)
                    if not match or not self._safe(item):
                        continue
                    stream = f"hfss:{design.name}/{match[1]}"
                    # HFSS 3D stores sibling files. 3D Layout uses a directory
                    # with the same solution ID and two .txt files inside.
                    paths = [item] if match[2] else [item / "profile.txt", item / "convergence.txt"]
                    for path in paths:
                        kind = "profile" if path.suffix.lower() == ".profile" or path.name == "profile.txt" else "convergence"
                        try:
                            if self._safe(path) and path.is_file():
                                self._read(path, stream, kind, baseline, final)
                        except OSError:
                            continue  # A sharing violation is retried at the next sample.

    def _summary(self, path: Path, design: str, baseline: bool) -> None:
        """Individual solutions can appear minutes before the full profile is flushed."""
        adaptive = _HFSS_PASS_RESULT.fullmatch(path.name)
        frequency = _HFSS_FREQ_RESULT.fullmatch(path.name)
        if not adaptive and not frequency:
            return
        info = path.stat(follow_symlinks=False)
        stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
        if self.stamps.get(path) == stamp or not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            return
        if not self._safe(path):
            return
        if baseline:
            self.stamps[path] = stamp
            return
        with path.open("rb") as f:
            text = f.read(16385).decode("ascii", errors="replace")
        self.stamps[path] = stamp
        if len(text) > 16384 or not text.lstrip().startswith("VersionID HFSS"):
            return
        fields = dict(re.findall(r"(?m)^[ \t]*(Success|NumTets|Frequency|NumberFrequencies)[ \t]+(\S+)[ \t]*\r?$", text))
        if fields.get("Success") != "1" or fields.get("NumberFrequencies") != "1":
            return
        if adaptive:
            tets = fields.get("NumTets", "")
            if not re.fullmatch(r"[1-9]\d{0,14}", tets):
                return
            solution = f"{adaptive[1]}_{adaptive[3]}"
            kind = "convergence"
            line = f"c(pn={adaptive[2]}, t={tets})"
        else:
            try:
                hz = float(fields.get("Frequency", ""))
            except ValueError:
                return
            if not math.isfinite(hz) or hz < 0:
                return
            solution = frequency[1]
            kind = "frequency"
            line = f"{hz / 1e9:.12g}GHz"
        stream = f"hfss:{design}/{solution}"
        key = (stream, kind, line)
        if key not in self.seen:
            self.seen[key] = 1
            self.emit_log(f"[HFSS {kind}] {line}", stream)

    def _read(self, path: Path, stream: str, kind: str, baseline: bool, final: bool) -> None:
        info = path.stat()
        stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
        if self.stamps.get(path) == stamp and not final:
            return
        if baseline:
            self.unread_inputs[path] = stamp
        elif self.unread_inputs.get(path) == stamp:
            # A file locked during the initial snapshot is still old input.
            return
        pattern = _HFSS_PROFILE if kind == "profile" else _HFSS_CONVERGENCE
        lines = self._lines(path, baseline or final)
        if path.suffix.lower() == ".emconvdata":
            lines = _em_convergence(lines)
        # A reused profile can append a second sweep with identical headers.
        # Count occurrences to suppress old input and rewrites without losing those headers.
        counts: dict[str, int] = {}
        for line in lines:
            if not pattern.search(line):
                continue
            key = (stream, kind, line)
            counts[line] = counts.get(line, 0) + 1
            if counts[line] > self.seen.get(key, 0):
                self.seen[key] = counts[line]
                if not baseline:
                    self.emit_log(f"[HFSS {kind}] {line}", stream)
        self.unread_inputs.pop(path, None)
        self.stamps[path] = stamp

    def _lines(self, path: Path, allow_partial: bool) -> Iterator[str]:
        with path.open("rb") as f:
            while raw := f.readline(4097):
                if self.cancelled.is_set():
                    return
                if len(raw) > 4096:
                    while raw and not raw.endswith(b"\n"):
                        if self.cancelled.is_set():
                            return
                        raw = f.readline(4097)
                    continue
                if not (allow_partial or raw.endswith(b"\n")):
                    break
                yield _decode_console_line(raw).strip().lstrip("\ufeff")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class JobResourceMonitor:
    """Observe this launch only. A failed measurement must never stop a solver."""

    # QueryInformationJobObject: JobObjectBasicAccountingInformation (1)
    # and JobObjectMemoryUsageInformation (28, current and peak job commit).
    class _Accounting(ctypes.Structure):
        _fields_ = [
            ("user", ctypes.c_int64), ("kernel", ctypes.c_int64),
            ("period_times", ctypes.c_int64 * 2), ("counts", ctypes.c_uint32 * 4),
        ]

    class _Memory(ctypes.Structure):
        _fields_ = [("current", ctypes.c_uint64), ("peak", ctypes.c_uint64)]

    def __init__(self, job: dict[str, Any], emit_log: Any):
        self.job = job
        self.emit_log = emit_log
        self.settings: dict[str, Any] = {}
        self.previous_cpu: tuple[float, float] | None = None
        self.peak: int | None = None
        self.last_report: dict[str, Any] | None = None
        self.last_emit = self.next_sample = 0.0
        self.closed = False

    def on_launch(self, proc: subprocess.Popen[bytes], job_obj: WinJobObject,
                  ram_percent: int | None, total_ram_gb: float | None) -> None:
        self.pid = proc.pid
        self.job_obj = job_obj
        self.settings = {
            "cores": self.job.get("req_cores") if ram_percent is not None else None,
            "ram_percent": ram_percent,
            "total_ram_gb": total_ram_gb,
        }
        self.sample()

    def _windows(self) -> tuple[float | None, int | None, int | None]:
        handle = self.job_obj.handle
        if not handle:
            # A null handle would measure the Worker's containing job instead.
            return None, None, None
        query = ctypes.windll.kernel32.QueryInformationJobObject
        cpu, mem = self._Accounting(), self._Memory()
        has_cpu = query(handle, 1, ctypes.byref(cpu), ctypes.sizeof(cpu), None)
        has_mem = query(handle, 28, ctypes.byref(mem), ctypes.sizeof(mem), None)
        return (
            (cpu.user + cpu.kernel) / 10_000_000 if has_cpu else None,
            mem.current if has_mem else None,
            mem.peak if has_mem else None,
        )

    def _linux(self) -> tuple[float | None, int | None, int | None]:
        # Popen starts a private session. Include CPU of already reaped children.
        ticks = pages = 0
        found = False
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                # The command in parentheses can contain spaces and parentheses.
                fields = (entry / "stat").read_bytes().rsplit(b")", 1)[-1].split()
                if int(fields[2]) != self.pid or int(fields[3]) != self.pid:
                    continue
                ticks += sum(int(v) for v in fields[11:15])
                pages += int(fields[21])
                found = True
            except (OSError, IndexError, ValueError):
                continue  # Process disappeared between discovery and read.
        if not found:
            return None, None, None
        return ticks / os.sysconf("SC_CLK_TCK"), pages * os.sysconf("SC_PAGE_SIZE"), None

    def sample(self, *, final: bool = False) -> None:
        if not self.settings or self.closed:
            return
        now = time.monotonic()
        if not final and now < self.next_sample:
            return
        self.next_sample = now + 2.0
        seconds = current = peak = None
        kind = None
        try:
            if os.name == "nt":
                kind = "job_commit"
                seconds, current, peak = self._windows()
            elif sys.platform.startswith("linux"):
                kind = "rss"
                seconds, current, peak = self._linux()
        except Exception:
            pass  # Missing OS counters are not equivalent to zero usage.

        cores = None
        if seconds is not None:
            if self.previous_cpu is not None:
                last, used = self.previous_cpu
                if now - last >= 0.1 and seconds >= used:
                    cores = round((seconds - used) / (now - last), 2)
            self.previous_cpu = now, seconds
        if current is not None:
            self.peak = max(current, peak or 0, self.peak or 0)
        report = {
            **self.settings,
            "cpu_cores": cores,
            "memory_gb": round(current / 2**30, 4) if current is not None else None,
            "peak_memory_gb": round(self.peak / 2**30, 4) if self.peak is not None else None,
            "memory_kind": kind if self.peak is not None else None,
        }
        if not final and report == self.last_report and now - self.last_emit < 30:
            return
        try:
            self.emit_log(json.dumps(report, allow_nan=False), "resources")
            self.last_report, self.last_emit = report, now
        except Exception:
            pass  # Telemetry must not interfere with kill, cleanup or result upload.

    def close(self) -> None:
        self.sample(final=True)
        self.closed = True


def _run_prototype_mock_solver(
    job: dict[str, Any],
    work_dir: Path,
    emit_log: Any,
    check_cancelled: Any,
) -> int:
    """Realistic multi-stage EDA solver simulation producing domain outputs for LAN verification."""
    solver = job["solver"]
    entry_file = job["entry_file"]
    entry_stem = Path(entry_file).stem
    cores = int(job.get("req_cores", 2))
    hostname = socket.gethostname()
    sim_steps = 5

    emit_log(f"[JobQueue:{solver.upper()}] Launching PROTOTYPE SIM ENGINE on {hostname} ({cores} threads)")
    emit_log(f"[JobQueue:{solver.upper()}] Scratch workspace (isolated): {work_dir}")
    emit_log(f"[JobQueue:{solver.upper()}] Entry design: {entry_file}")

    stage_messages = {
        "hspice": [
            "Reading netlist and .include libraries, checking DC operating point...",
            "Matrix factorization (KLU sparse solver, MT={cores})...",
            "Transient sweep t = 0.0ns -> 5.0ns (dt=2.0ps), Newton iterations converged...",
            "Transient sweep t = 5.0ns -> 10.0ns, measuring eye_height_mv & jitter...",
            "Writing waveform .tr0, .mt0 measurement table, and .lis listing...",
        ],
        "ansys": [
            "Opening AEDT design in non-graphical batch mode (-ng -BatchSolve)...",
            "Generating initial 3D tetrahedral mesh (max_tets=48,210)...",
            "Adaptive Pass 1 -> Pass 4: DeltaS = 0.042 -> 0.011 (target < 0.015 CONVERGED)...",
            "Running interpolating frequency sweep 100 MHz -> 40.0 GHz...",
            "Exporting Touchstone S-parameters (.s4p) and convergence report...",
        ],
        "sigrity": [
            "Initializing Cadence Sigrity PowerSI solver engine...",
            "Extracting 12-layer PCB stackup & via-pad anti-pad geometry...",
            "Solving PDN impedance Z(f) for net VDD_CORE across 201 frequency points...",
            "Checking target impedance mask (< 0.85 mOhm from 1 MHz to 5 GHz)...",
            "Exporting Touchstone .snp and PDN impedance CSV profile...",
        ],
        "ads": [
            "Starting Keysight ADS hpeesofsim RF/Microwave circuit simulator...",
            "Validating substrate RO4350B dielectric & port terminations...",
            "Running Harmonic Balance / S-Parameter sweep 20.0 GHz -> 36.0 GHz...",
            "Computing NF, S21 Gain, S11/S22 return loss and K-factor stability...",
            "Exporting .s2p Touchstone & dataset summary...",
        ],
    }

    msgs = stage_messages.get(
        solver,
        [
            "Initializing batch simulation environment...",
            "Parsing input project files...",
            "Running numerical compute kernel...",
            "Post-processing field/waveform solution...",
            "Writing output result artifacts...",
        ],
    )

    for idx in range(sim_steps):
        if check_cancelled():
            emit_log(f"[JobQueue:{solver.upper()}] ABORTED by user cancel request (bkill) at stage {idx + 1}/{sim_steps}", "stderr")
            return 130
        msg = msgs[idx].format(cores=cores)
        emit_log(f"[Stage {idx + 1}/{sim_steps}] {msg}")
        # Sleep ~0.9s per stage in 0.15s increments for snappy bkill responsiveness
        for _ in range(6):
            if check_cancelled():
                emit_log(f"[JobQueue:{solver.upper()}] ABORTED during stage {idx + 1}", "stderr")
                return 130
            time.sleep(0.15)

    # Generate realistic domain output files in work_dir
    if solver == "hspice":
        (work_dir / f"{entry_stem}.lis").write_text(
            f"****** Synopsys HSPICE Prototype Listing ({hostname}, {cores} threads) ******\n"
            f"Input Deck : {entry_file}\n"
            f"Job ID     : {job['job_id']}\n"
            f"Status     : ***** job concluded cleanly *****\n"
            f"DC Operating Point: v(vdd) = 1.1000 V, v(dq_rx) = 0.5482 V\n"
            f"eye_height_mv = 612.4 mV  |  eye_width_ps = 118.6 ps\n"
            f"Total CPU time: 4.52 sec\n",
            encoding="utf-8",
        )
        (work_dir / f"{entry_stem}.mt0").write_text(
            "$DATA='Prototype HSPICE Measure'\n"
            ".TITLE 'DDR5 DQ Eye Margin'\n"
            "eye_height_mv  eye_width_ps  rise_time_ps  temper  alter#\n"
            "6.1240e+02     1.1860e+02    3.4200e+01    25.0    1\n",
            encoding="utf-8",
        )
        # Generate lightweight CSV waveform + synthetic .tr0 marker
        rows = ["time_ns,v_in,v_dq_tx,v_dq_rx"]
        for i in range(41):
            t = i * 0.25
            vin = 0.55 + 0.55 * math.sin(t * 1.4)
            vtx = 0.55 + 0.50 * math.sin(t * 1.4 - 0.12)
            vrx = 0.55 + 0.44 * math.sin(t * 1.4 - 0.35)
            rows.append(f"{t:.3f},{vin:.4f},{vtx:.4f},{vrx:.4f}")
        (work_dir / f"{entry_stem}_waveform.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        (work_dir / f"{entry_stem}.tr0").write_bytes(b"HSPICE_TR0_PROTO_V1\n" + "\n".join(rows[:10]).encode("ascii"))

    elif solver == "ansys":
        (work_dir / f"{entry_stem}.s4p").write_text(
            "! Touchstone 4-Port S-Parameters exported by Ansys HFSS Prototype\n"
            "# GHz S dB R 50\n"
            "1.000  -28.4  165.2  -0.08  -18.1  -36.2  82.0  -37.5  79.1  -0.08  -18.1  -27.9  164.0  -37.1  78.4  -36.0  81.2  -36.2  82.0  -37.1  78.4  -28.1  164.8  -0.09  -18.3  -37.5  79.1  -36.0  81.2  -0.09  -18.3  -27.7  163.5\n"
            "16.000 -21.2  112.4  -0.54  -94.6  -31.0  45.1  -32.4  41.0  -0.54  -94.6  -20.9  111.8  -32.1  40.6  -30.8  44.8  -31.0  45.1  -32.1  40.6  -21.0  112.0  -0.55  -94.9  -32.4  41.0  -30.8  44.8  -0.55  -94.9  -20.8  111.4\n"
            "32.000 -15.8  48.2   -1.32  -171.2 -26.4  12.0  -27.8  9.4   -1.32  -171.2 -15.6  47.9   -27.5  9.1   -26.2  11.8  -26.4  12.0  -27.5  9.1   -15.7  48.0   -1.34  -171.6 -27.8  9.4   -26.2  11.8  -1.34  -171.6 -15.5  47.6\n",
            encoding="utf-8",
        )
        (work_dir / f"{entry_stem}_convergence.txt").write_text(
            f"Ansys HFSS Adaptive Convergence Report ({hostname})\n"
            "Pass 1: Tetrahedra = 14,320 | Max Delta S = 0.0842\n"
            "Pass 2: Tetrahedra = 23,810 | Max Delta S = 0.0419\n"
            "Pass 3: Tetrahedra = 35,440 | Max Delta S = 0.0194\n"
            "Pass 4: Tetrahedra = 48,210 | Max Delta S = 0.0112 (< 0.015 CONVERGED)\n",
            encoding="utf-8",
        )

    elif solver == "sigrity":
        (work_dir / f"{entry_stem}.snp").write_text(
            "! Cadence Sigrity PowerSI PDN S-Parameter Export\n"
            "# MHz S MA R 50\n"
            "1.0     0.992 179.8  0.004  2.1  0.004  2.1  0.992 179.8\n"
            "100.0   0.985 178.1  0.007  8.4  0.007  8.4  0.985 178.1\n"
            "1000.0  0.961 174.2  0.018 19.2  0.018 19.2  0.961 174.2\n",
            encoding="utf-8",
        )
        (work_dir / "pdn_impedance_profile.csv").write_text(
            "freq_mhz,z_mag_mohm,target_mohm,margin_status\n"
            "1.0,0.31,0.85,PASS\n"
            "10.0,0.42,0.85,PASS\n"
            "100.0,0.68,0.85,PASS\n"
            "500.0,0.79,0.85,PASS\n"
            "1000.0,0.74,0.85,PASS\n"
            "3000.0,0.81,0.85,PASS\n",
            encoding="utf-8",
        )

    elif solver == "ads":
        (work_dir / f"{entry_stem}.s2p").write_text(
            "! Keysight ADS 28GHz LNA S-Parameters\n"
            "# GHz S dB R 50\n"
            "24.0  -14.2  -120.4   18.6   42.1  -38.4  110.2  -15.8  -98.1\n"
            "28.0  -18.9  -145.2   20.4   12.8  -40.1   88.4  -19.3  -132.0\n"
            "32.0  -15.1  -168.0   17.9  -18.4  -37.2   65.0  -16.0  -155.4\n",
            encoding="utf-8",
        )
        (work_dir / f"{entry_stem}_metrics.txt").write_text(
            f"Keysight ADS Simulation Summary ({hostname})\n"
            "Center Frequency: 28.0 GHz\n"
            "Peak Gain (S21) : 20.4 dB\n"
            "Noise Figure    : 1.82 dB\n"
            "Rollett K-Factor: 1.48 (Unconditionally Stable)\n",
            encoding="utf-8",
        )

    emit_log(f"[JobQueue:{solver.upper()}] Simulation completed with exit code 0.")
    return 0


# ---------------------------------------------------------------------------
# Main Job Execution Lifecycle (Strict Zero-Residue Guarantee)
# ---------------------------------------------------------------------------


class _JobControl:
    """One lease's identity and stop signals, shared by the two reporting threads."""

    def __init__(self, job: dict[str, Any]) -> None:
        self.job_id = int(job["job_id"])
        self.execution_id = job.get("execution_id")
        self.scratch_root: Path | None = None
        self.cancelled = threading.Event()
        self.superseded = threading.Event()

    def supersede(self) -> None:
        self.superseded.set()
        self.cancelled.set()


class _JobDeferred(Exception):
    """Only a pre-start check may return an execution to the queue."""

    def __init__(self, reason: str, free_ram_gb: float | None, scratch_free_gb: float):
        super().__init__(reason)
        self.free_ram_gb = free_ram_gb
        self.scratch_free_gb = scratch_free_gb


def _preflight(job: dict[str, Any], scratch: Path, *, staged: bool) -> float:
    total, free = get_ram_gb()
    disk = get_disk_free_gb(scratch)
    physical, logical = get_cpu_counts()
    cores = min(physical or logical, job.get("worker_core_limit") or logical)
    required = float(job["req_ram_gb"])
    reserve = float(job["ram_reserve_gb"])
    # After extraction, the staged input is already accounted for by disk_free.
    scratch_required = 1.0 if staged else float(job["scratch_required_gb"])
    if not total or free is None or not 0 <= free <= total:
        raise _JobDeferred("无法获取有效的物理内存采样", None, disk)
    if free + 1e-9 < required + reserve:
        raise _JobDeferred(f"可用内存 {free:g} GB，申请 {required:g} GB，系统保留 {reserve:g} GB", free, disk)
    if cores < int(job["req_cores"]):
        raise _JobDeferred(f"可分配 {cores} 核，申请 {job['req_cores']} 核", free, disk)
    if disk < scratch_required:
        raise _JobDeferred(f"临时盘可用 {disk:g} GB，需要 {scratch_required:g} GB", free, disk)
    if job["solver"] == "ansys" and job.get("solver_mode") != "mock":
        try:
            _aedt_ram_percent(required, total)
        except ValueError as exc:
            raise _JobDeferred(str(exc), free, disk) from exc
    return total


def execute_job(
    client: MasterClient,
    worker_id: str,
    scratch_root: Path,
    solvers: dict[str, Any],
    job: dict[str, Any],
    control: _JobControl | None = None,
) -> None:
    control = control or _JobControl(job)
    jid = control.job_id
    execution_id = control.execution_id
    attempt = {"execution_id": execution_id} if execution_id else {}

    def api(action: str) -> str:
        return f"/api/jobs/{jid}/{action}"

    def error_detail(exc: Exception) -> str:
        message = str(exc)
        if execution_id:
            message = message.replace(str(execution_id), "[redacted]")
        return message

    nonce = uuid.uuid4().hex[:8]
    job_root = scratch_root / f"job_{jid}_{nonce}"
    created_scratch = False
    work_dir = job_root / "work"
    input_zip = job_root / "input.zip"
    result_zip = job_root / "result.zip"

    log_lines_all: list[str] = []
    pending_logs: list[dict[str, Any]] = []
    log_lock = threading.Lock()
    cancelled_flag = control.cancelled
    superseded = control.superseded
    deferred: _JobDeferred | None = None
    staging = True

    final_status = "FAILED"
    exit_code: int | None = None
    error_message = ""

    def emit_log(line: str, stream: str = "stdout") -> None:
        ts = time.time()
        with log_lock:
            log_lines_all.append(line)
            pending_logs.append({"ts": ts, "stream": stream, "line": line})

    def flush_logs() -> None:
        if superseded.is_set():
            return
        # Even an empty batch polls the cancellation flag on existing Masters.
        # AEDT can be silent for hours while solving a single matrix.
        with log_lock:
            batch = list(pending_logs)
            pending_logs.clear()
        try:
            res = client.json_request("POST", api("logs"), {"lines": batch}, **attempt)
            if res.get("cancel_requested"):
                cancelled_flag.set()
        except Exception as exc:
            if execution_id and isinstance(exc, urllib.error.HTTPError) and exc.code == 409:
                control.supersede()
                return
            # A report line may only occur once. Retry recent telemetry on
            # reconnect, keeping memory bounded during a prolonged outage.
            with log_lock:
                pending_logs[:0] = batch
                del pending_logs[:-5000]

    def check_cancelled() -> None:
        if cancelled_flag.is_set():
            raise _JobCancelled

    def acknowledge_start() -> None:
        check_cancelled()
        started = client.json_request("POST", api("started"), {"worker_id": worker_id}, **attempt)
        if started["job"].get("cancel_requested"):
            cancelled_flag.set()
        check_cancelled()

    def publish_result() -> None:
        # An interrupted POST may already have published the archive. Check
        # this exact execution before retrying, keeping both ZIP and lease.
        delay = 1.0
        while True:
            check_cancelled()
            try:
                client.upload_file(api("result"), "archive", result_zip, **attempt)
                return
            except Exception as exc:
                conflict = isinstance(exc, urllib.error.HTTPError) and exc.code == 409
                if not execution_id:
                    if conflict:
                        flush_logs()
                        check_cancelled()
                    raise
                if not conflict and not _retryable_transfer(exc):
                    raise
                emit_log("[Worker] Result delivery unconfirmed. Checking the current execution.", "stderr")
                publication_deadline = None
                while True:
                    check_cancelled()
                    try:
                        state = client.json_request("POST", api("logs"), {"lines": []}, **attempt)
                    except Exception as poll_error:
                        if not _retryable_transfer(poll_error):
                            raise
                    else:
                        if state.get("cancel_requested"):
                            cancelled_flag.set()
                            raise _JobCancelled
                        if state.get("result_published"):
                            emit_log("[Worker] Master confirmed the result archive. No second upload needed.")
                            return
                        if state.get("status") == "RUNNING":
                            if conflict:
                                raise
                            emit_log(f"[Worker] Retrying result upload in {delay:g}s.")
                            cancelled_flag.wait(delay)
                            delay = min(30.0, delay * 2)
                            break
                        if state.get("status") != "STAGE_OUT":
                            raise RuntimeError("Unexpected state while confirming result delivery")
                        if publication_deadline is None:
                            publication_deadline = time.monotonic() + _PUBLICATION_WAIT_SEC
                            emit_log("[Worker] Master is writing the result archive. Waiting up to 10 minutes.")
                        if time.monotonic() >= publication_deadline:
                            raise TimeoutError("Master did not confirm result publication within 10 minutes")
                    cancelled_flag.wait(delay)
                    delay = min(30.0, delay * 2)

    stop_flusher = threading.Event()

    def flusher_worker() -> None:
        while not stop_flusher.is_set():
            flush_logs()
            stop_flusher.wait(0.75)

    flusher_thread = threading.Thread(target=flusher_worker, daemon=True)
    flusher_thread.start()

    try:
        if job.get("worker_root") and job["worker_root"] != str(scratch_root):
            raise ValueError("指定的计算工作目录不在该节点的可用列表中")
        _check_scratch_path(scratch_root)
        work_dir = work_dir / workspace_name(job.get("work_dir", ""))
        solver = job["solver"]
        solver_mode = job.get("solver_mode", "auto")
        if solver == "custom" and (os.environ.get("JOBQUEUE_ALLOW_CUSTOM") != "1"
                                   or solver_mode not in ("auto", "real")):
            raise RuntimeError("Custom commands require JOBQUEUE_ALLOW_CUSTOM=1 and auto or real mode")
        real_aedt = solver == "ansys" and solver_mode != "mock"
        if real_aedt and system_volume(scratch_root) is not False:
            raise RuntimeError("ANSYS 需要已确认的非系统盘 TMP，已在下载前停止，请检查节点工作目录")
        control.scratch_root = scratch_root
        emit_log(f"[Worker {socket.gethostname()}] Preparing isolated scratch: {work_dir}")
        if execution_id:
            _preflight(job, scratch_root, staged=False)
        else:
            acknowledge_start()  # Original protocol has no pre-start release.

        # 1. Stage-in input.zip
        check_cancelled()
        job_root.mkdir(parents=True, exist_ok=False)
        created_scratch = True
        (job_root / ".jobqueue-scratch").touch()
        work_dir.mkdir(parents=True)
        solver_temp = job_root / "tmp"
        solver_temp.mkdir()
        _check_scratch_path(solver_temp)
        temp_system = system_volume(solver_temp)
        temp_kind = {True: "系统盘", False: "非系统盘", None: "磁盘未知"}[temp_system]
        emit_log(f"[Worker] TMP ({temp_kind}) {solver_temp}")
        if real_aedt and (temp_system is not False or "'" in str(solver_temp)):
            raise RuntimeError("无法为 ANSYS 设置非系统盘 TMP，请检查路径和单引号")
        with tempfile.TemporaryFile(dir=solver_temp):
            pass
        client.download_file(api("input.zip"), input_zip, cancelled_flag, **attempt)
        with zipfile.ZipFile(input_zip, "r") as zf:
            for info in zf.infolist():
                check_cancelled()
                if info.is_dir():
                    continue
                rel = info.filename.replace("\\", "/").lstrip("/")
                if ".." in rel.split("/"):
                    continue
                out_file = (work_dir / rel).resolve()
                if not out_file.is_relative_to(work_dir.resolve()):
                    continue
                out_file.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, out_file.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
        input_zip.unlink(missing_ok=True)
        staging = False

        # 2. Decide REAL vs PROTOTYPE MOCK
        solver_info = solvers.get(solver, {})
        has_real_exe = bool(solver_info.get("installed") and solver_info.get("exe"))

        use_real = False
        if solver == "custom":
            use_real = True
        elif solver_mode == "real" or (solver_mode != "mock" and (solver == "ansys" or job.get("solver_version"))):
            if not has_real_exe:
                raise RuntimeError(
                    f"Solver '{solver}' requested in strict REAL mode, but executable was not found on {socket.gethostname()}."
                )
            use_real = True
        elif solver_mode == "auto" and has_real_exe:
            use_real = True

        # 3. Snapshot existing reports before the final resource check.
        progress = None
        if use_real and solver == "ansys":
            validate_aedt_args(job.get("extra_args") or "")
            progress = _HfssProgress(work_dir, job["entry_file"], emit_log, cancelled_flag)
        flush_logs()
        check_cancelled()
        total_gb = _preflight(job, scratch_root, staged=True) if execution_id else None
        ram_percent = None
        timeout_sec = int(job.get("timeout_sec", 3600))

        if use_real:
            entry_file = job["entry_file"]
            entry_stem = Path(entry_file).stem
            extra_args = (job.get("extra_args") or "").strip()
            cores = int(job.get("req_cores", 2))
            batch_log = work_dir / "_aedt_batch.log"
            if batch_log.exists():
                # Do not attribute accepted settings in an input project's
                # previous run to the execution being launched now.
                batch_log = work_dir / f"_aedt_batch_{nonce}.log"

            if solver == "custom":
                cmd_str = f"{entry_file} {extra_args}".strip()
                args_or_cmd: Any = cmd_str
            elif solver == "ansys":
                is_ng_console = "ansysedtng" in Path(solver_info["exe"]).name.lower()
                cmd_list = [
                    solver_info["exe"],
                    "-Ng",
                ]
                if is_ng_console:
                    cmd_list.append("-Monitor")
                cmd_list.extend([
                    "-WaitForLicense",
                    "-AutoExtract",
                    "-LogFile",
                    batch_log.name,
                ])
                if not execution_id:
                    total_gb, _ = get_ram_gb()
                ram_percent = _aedt_ram_percent(float(job.get("req_ram_gb", 4)), total_gb)
                # AEDT can have a saved Temp override independent of Windows TEMP/TMP.
                _check_scratch_path(solver_temp)
                if system_volume(solver_temp) is not False:
                    raise RuntimeError("ANSYS 临时目录已更改或不在非系统盘，已停止启动")
                cmd_list.extend(["-BatchOptions", f"TempDirectory='{solver_temp.as_posix()}'"])
                cmd_list.extend(["-Auto", "-Machinelist", f"list=localhost:-1:{cores}:{ram_percent}%:0"])
                if extra_args:
                    extra_tokens = shlex.split(extra_args, posix=False)
                    if extra_tokens[0].startswith("-"):
                        cmd_list.extend(extra_tokens)
                        cmd_list.append("-BatchSolve")
                    else:
                        cmd_list.append("-BatchSolve")
                        cmd_list.extend(extra_tokens)
                else:
                    cmd_list.append("-BatchSolve")
                # AEDT mandates project file as the final CLI argument
                cmd_list.append(entry_file)
                cmd_str = subprocess.list2cmdline(cmd_list)
                args_or_cmd = cmd_list
            else:
                tpl = solver_info.get("cmd_template") or '"{exe}" "{entry_file}"'
                cmd_str = tpl.format(
                    exe=solver_info["exe"],
                    entry_file=entry_file,
                    entry_stem=entry_stem,
                    cores=cores,
                    extra_args=extra_args,
                )
                if extra_args and "{extra_args}" not in tpl:
                    cmd_str = f"{cmd_str} {extra_args}"
                raw_tokens = shlex.split(cmd_str, posix=False)
                args_or_cmd = [
                    t[1:-1] if len(t) >= 2 and t[0] == '"' and t[-1] == '"' else t
                    for t in raw_tokens
                ]

            popen_kwargs: dict[str, Any] = {
                "cwd": str(work_dir),
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "shell": (solver == "custom"),
                "env": {
                    **{name: value for name, value in os.environ.items() if not name.upper().startswith("JOBQUEUE_")},
                    "TEMP": str(solver_temp), "TMP": str(solver_temp), "TMPDIR": str(solver_temp),
                },
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True
            stop_tailer = threading.Event()
            tail_state = {"offset": 0, "buf": b""}

            def drain_batch_log() -> None:
                if not batch_log.is_file():
                    return
                try:
                    with batch_log.open("rb") as bf:
                        bf.seek(tail_state["offset"])
                        chunk = bf.read()
                        tail_state["offset"] += len(chunk)
                except OSError:
                    return
                if not chunk:
                    return
                data = tail_state["buf"] + chunk
                lines = data.splitlines(keepends=True)
                if lines and not lines[-1].endswith((b"\n", b"\r")):
                    tail_state["buf"] = lines.pop()
                else:
                    tail_state["buf"] = b""
                for raw_l in lines:
                    txt = _decode_console_line(raw_l).strip()
                    if txt:
                        emit_log(f"[AEDT] {txt}")

            def tailer_worker() -> None:
                next_report = 0.0
                while not stop_tailer.is_set():
                    drain_batch_log()
                    if progress and time.monotonic() >= next_report:
                        progress.scan()
                        next_report = time.monotonic() + 1.5
                    stop_tailer.wait(0.5)
                if progress:
                    progress.scan(final=True)

            if execution_id:
                acknowledge_start()
            check_cancelled()
            emit_log(f"[Worker {socket.gethostname()}] Executing REAL solver command: {cmd_str}")
            deadline = time.monotonic() + timeout_sec
            monitor = JobResourceMonitor(job, emit_log)
            proc = subprocess.Popen(args_or_cmd, **popen_kwargs)
            job_obj = WinJobObject()
            tailer_thread: threading.Thread | None = None

            def read_console() -> None:
                # The reader alone owns the pipe. No blocking read or close in
                # the thread responsible for cancellation and timeouts.
                assert proc.stdout is not None
                with proc.stdout as stdout:
                    for line in stdout:
                        emit_log(_decode_console_line(line))

            reader = threading.Thread(target=read_console, daemon=True)
            try:
                if os.name == "nt" and not job_obj.attach(proc.pid):
                    emit_log("[Worker] Job Object unavailable; using PID tree fallback on stop.", "stderr")
                monitor.on_launch(proc, job_obj, ram_percent, total_gb)
                reader.start()
                if solver == "ansys":
                    tailer_thread = threading.Thread(target=tailer_worker, daemon=True)
                    tailer_thread.start()
                while proc.poll() is None:
                    check_cancelled()
                    monitor.sample()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        emit_log(f"[Worker] Timeout, stopping solver tree (PID {proc.pid})", "stderr")
                        error_message = f"Timed out after {timeout_sec}s"
                        exit_code = 124
                        break
                    cancelled_flag.wait(min(0.2, remaining))
                if exit_code is None:
                    exit_code = proc.returncode
            finally:
                if cancelled_flag.is_set():
                    emit_log(f"[Worker] Cancel received, stopping solver tree (PID {proc.pid})", "stderr")
                try:
                    monitor.close()
                finally:
                    _stop_solver(proc, job_obj, emit_log)
                if reader.ident is not None:
                    reader.join(timeout=2.0)
                if tailer_thread is not None:
                    stop_tailer.set()
                    tailer_thread.join(timeout=2.0)
                    drain_batch_log()
                    if tail_state["buf"]:
                        rem = _decode_console_line(tail_state["buf"]).strip()
                        if rem:
                            emit_log(f"[AEDT] {rem}")
        else:
            if execution_id:
                acknowledge_start()
            deadline = time.monotonic() + timeout_sec
            exit_code = _run_prototype_mock_solver(
                job=job,
                work_dir=work_dir,
                emit_log=emit_log,
                check_cancelled=lambda: cancelled_flag.is_set() or (time.monotonic() > deadline),
            )

        flush_logs()
        check_cancelled()
        if exit_code == 0:
            final_status = "SUCCEEDED"
        else:
            final_status = "FAILED"
            if not error_message:
                error_message = f"Solver exited with code {exit_code}"

        # 4. Stage-out results back to Master (even on failure, return logs/partial outputs unless cancelled)
        # Save run summary & solver console log inside returned archive
        (work_dir / "_jobqueue_solver.log").write_text("\n".join(log_lines_all) + "\n", encoding="utf-8")
        summary = {
            "job_id": jid,
            "solver": solver,
            "execution_engine": "REAL" if use_real else "PROTOTYPE_MOCK",
            "compute_host": socket.gethostname(),
            "exit_code": exit_code,
            "status": final_status,
            "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        (work_dir / "_jobqueue_run_summary.json").write_text(
            json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        input_manifest: dict[str, Any] = job.get("input_manifest", {})
        return_mode = job.get("return_mode", "outputs_only")
        packed_count = 0
        with zipfile.ZipFile(result_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for dirpath, dirnames, filenames in os.walk(work_dir):
                dirnames.sort()
                for fname in sorted(filenames):
                    check_cancelled()
                    fpath = Path(dirpath) / fname
                    rel_posix = fpath.relative_to(work_dir).as_posix()
                    if return_mode == "outputs_only" and rel_posix in input_manifest:
                        orig = input_manifest[rel_posix]
                        if fpath.stat().st_size == orig.get("size") and _sha256_file(fpath) == orig.get("sha256"):
                            continue
                    zf.write(fpath, arcname=rel_posix)
                    packed_count += 1

        emit_log(f"[Worker {socket.gethostname()}] Streaming {packed_count} output file(s) back to Master...")
        flush_logs()
        check_cancelled()
        publish_result()

    except _JobCancelled:
        final_status = "CANCELLED"
        exit_code = 130
        error_message = "Cancelled by operator"
        emit_log("[Worker] Cancelled; skipping result upload.", "stderr")
    except Exception as exc:
        if execution_id and isinstance(exc, urllib.error.HTTPError) and exc.code == 409:
            superseded.set()
        if isinstance(exc, _JobDeferred):
            deferred = exc
        elif execution_id and staging and isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            deferred = _JobDeferred("临时盘在下载或解压过程中耗尽", get_ram_gb()[1], get_disk_free_gb(scratch_root))
        if deferred is not None:
            final_status = "DEFERRED"
            emit_log(f"[Worker] Preflight deferred: {deferred}")
        else:
            final_status = "CANCELLED" if cancelled_flag.is_set() else "FAILED"
            error_message = error_detail(exc)
            emit_log(f"[Worker ERROR] {error_message}", "stderr")
    finally:
        stop_flusher.set()
        flusher_thread.join(timeout=2.0)
        flush_logs()

        # STRICT ZERO-RESIDUE CLEANUP ON COMPUTE NODE
        cleanup_verified, cleanup_detail = robust_rmtree(job_root) if created_scratch else (True, "No scratch created")
        print(f"[Job {jid}] {final_status} | Zero-Residue Cleanup: {cleanup_detail}")

        if deferred is not None:
            action = "release"
            payload = {
                "worker_id": worker_id,
                "reason": str(deferred),
                "free_ram_gb": deferred.free_ram_gb,
                "scratch_root": str(scratch_root),
                "scratch_free_gb": deferred.scratch_free_gb,
            }
        else:
            action = "complete"
            payload = {
                "worker_id": worker_id,
                "status": final_status,
                "exit_code": exit_code,
                "error_message": error_message,
                "cleanup_verified": cleanup_verified,
                "cleanup_detail": cleanup_detail,
                "scratch_path_cleaned": str(job_root),
            }
        while not superseded.is_set():
            try:
                client.json_request("POST", api(action), payload, **attempt)
                break
            except Exception as exc:
                print(f"[Job {jid}] Failed to report {action} to Master: {error_detail(exc)}")
                if not execution_id or (isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500):
                    break
                # The execution ID fences late acknowledgements. Never lease
                # another job while the current one is still awaiting its ack.
                time.sleep(2.0)


# ---------------------------------------------------------------------------
# Worker Daemon Main Loop
# ---------------------------------------------------------------------------


def load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        config_path.write_text(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False), encoding="utf-8")
        return json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        return json.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        return json.loads(json.dumps(DEFAULT_CONFIG))


def main() -> None:
    parser = argparse.ArgumentParser(description="JobQueue Zero-Residue Windows Compute Worker")
    parser.add_argument("--server", default="", help="Master URL (HTTP on a trusted LAN, or HTTPS)")
    parser.add_argument("--config", default=str(Path(__file__).resolve().parent / "worker_config.json"))
    parser.add_argument("--scratch", default="", help="Scratch directory for ephemeral job runs")
    parser.add_argument("--cores", type=int, default=0, help="Override advertised CPU core count")
    parser.add_argument("--tags", default="", help="Comma-separated worker tags")
    parser.add_argument("--worker-id", default="", help="Stable worker ID override")
    parser.add_argument("--poll-interval", type=float, default=0.0)
    parser.add_argument("--once", action="store_true", help="Exit after completing at most one leased job")
    args = parser.parse_args()

    with _worker_instance_lock():
        _run_worker(args)


def _run_worker(args: argparse.Namespace) -> None:
    cfg = load_config(Path(args.config))
    server_url = (args.server or os.environ.get("JOBQUEUE_SERVER") or cfg.get("server_url") or "http://127.0.0.1:8000").strip()
    poll_interval = args.poll_interval or float(cfg.get("poll_interval_sec", 1.5))
    hb_interval = float(cfg.get("heartbeat_interval_sec", DEFAULT_CONFIG["heartbeat_interval_sec"]))

    hostname = socket.gethostname()
    worker_id = (args.worker_id or os.environ.get("JOBQUEUE_WORKER_ID") or f"win-{hostname.lower()}").strip()
    try:
        client = MasterClient(server_url, worker_id=worker_id, worker_key=os.environ.get("JOBQUEUE_WORKER_KEY", ""))
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    scratch_roots = _scratch_roots(args.scratch, cfg, hostname)
    for root in scratch_roots:
        sweep_stale_scratch(root)

    physical_cores, logical_cores = get_cpu_counts()
    cpu_cores = args.cores if args.cores > 0 else (physical_cores or logical_cores)
    samples = cpu_usage_samples(logical_cores)
    sample_lock = threading.Lock()
    tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else list(cfg.get("tags", ["windows", "lan"]))
    ver_tag = f"v{WORKER_VERSION}"
    if ver_tag not in tags:
        tags.append(ver_tag)
    solvers = discover_solvers(cfg)

    print(f"[JobQueue Worker] Host={hostname} | ID={worker_id} | Cores={cpu_cores} "
          f"(physical={physical_cores}, logical={logical_cores})")
    print(f"[JobQueue Worker] Master={server_url}")
    print(f"[JobQueue Worker] Scratch roots: {', '.join(map(str, scratch_roots))}")
    for sname, sinfo in solvers.items():
        mode_str = f"REAL ({sinfo['exe']})" if sinfo["installed"] else "PROTOTYPE MOCK (ready)"
        print(f"  - {sname.upper():8s}: {mode_str}")

    def collect_metrics(current: _JobControl | None = None) -> dict[str, Any]:
        # Both the lease loop and the heartbeat thread may need to re-register.
        with sample_lock:
            cpu_usage = next(samples)
        tot_ram, fre_ram = get_ram_gb()
        disks = {str(root): get_disk_free_gb(root) for root in scratch_roots}
        return {
            "cpu_usage_percent": cpu_usage,
            "total_ram_gb": tot_ram,
            "free_ram_gb": fre_ram,
            "scratch_free_gb": max(disks.values()),
            "scratch_roots": disks,
            "disk_volumes": disk_volumes(scratch_roots, current.scratch_root if current else None),
            "ip_address": get_primary_ip(),
        }

    def register_now() -> None:
        metrics = collect_metrics()
        if metrics["total_ram_gb"] is None:
            raise RuntimeError("Physical memory unavailable, retrying registration")
        client.json_request(
            "POST",
            "/api/workers/register",
            {
                "worker_id": worker_id,
                "protocol": 2,
                "hostname": hostname,
                "os_info": f"{platform.system()} {platform.release()}",
                "cpu_cores": cpu_cores,
                "physical_cores": physical_cores,
                "logical_cores": logical_cores,
                "scratch_root": max(metrics["scratch_roots"], key=metrics["scratch_roots"].get),
                "solvers": solvers,
                "tags": tags,
                **metrics,
            },
        )

    registered = False
    while not registered:
        try:
            register_now()
            registered = True
            print("[JobQueue Worker] Registered with Master! Waiting for simulation jobs...")
        except Exception as exc:
            print(f"[JobQueue Worker] Waiting for Master ({server_url}): {exc}")
            time.sleep(2.0)

    stop_hb = threading.Event()
    active_job: _JobControl | None = None

    def heartbeat_daemon() -> None:
        """Continuously emit heartbeats even while a long multi-hour simulation is running."""
        while not stop_hb.wait(hb_interval):
            # Keep the same snapshot through the response. A late reply for a
            # completed job must never stop the next job on this machine.
            current = active_job
            try:
                metrics = collect_metrics(current)
                attempt = {}
                if current and current.execution_id:
                    metrics["job_id"] = current.job_id
                    attempt["execution_id"] = current.execution_id
                reply = client.json_request(
                    "POST",
                    f"/api/workers/{worker_id}/heartbeat",
                    metrics,
                    **attempt,
                )
                if current and current.execution_id and reply.get("cancel_requested"):
                    current.cancelled.set()
            except urllib.error.HTTPError as he:
                if he.code == 409 and current and current.execution_id:
                    current.supersede()
                elif he.code == 404:
                    try:
                        register_now()
                    except Exception:
                        pass
            except Exception:
                pass

    hb_thread = threading.Thread(target=heartbeat_daemon, daemon=True)
    hb_thread.start()

    try:
        if args.once:
            # A rate needs a second CPU sample before the single lease attempt.
            time.sleep(0.15)
            client.json_request("POST", f"/api/workers/{worker_id}/heartbeat", collect_metrics())
        while True:
            try:
                lease_res = client.json_request("POST", f"/api/workers/{worker_id}/lease", {"protocol": 2})
                job = lease_res.get("job")
            except urllib.error.HTTPError as he:
                if he.code == 404:
                    try:
                        register_now()
                    except Exception:
                        pass
                job = None
            except Exception:
                job = None

            if job:
                print(f"[JobQueue Worker] Leased Job #{job['job_id']} ({job['solver']} / {job['entry_file']})")
                job["worker_core_limit"] = min(cpu_cores, job.get("worker_core_limit") or cpu_cores)
                active_job = _JobControl(job)
                try:
                    scratch_root = _choose_scratch(scratch_roots, job)
                    execute_job(client, worker_id, scratch_root, solvers, job, active_job)
                finally:
                    active_job = None
                if args.once:
                    break
            else:
                if args.once:
                    time.sleep(0.5)
                    break
                time.sleep(poll_interval)
    except KeyboardInterrupt:
        print("\n[JobQueue Worker] Shutting down cleanly...")
    finally:
        stop_hb.set()


if __name__ == "__main__":
    main()
