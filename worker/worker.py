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
import glob
import hashlib
import json
import math
import mimetypes
import os
import platform
import shlex
import shutil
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
from pathlib import Path
from typing import Any, Iterator

# ---------------------------------------------------------------------------
# Default Config & Solver Templates
# ---------------------------------------------------------------------------

WORKER_VERSION = "2.2"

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
        path.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(path)
        return round(usage.free / (1024 ** 3), 2)
    except OSError:
        return 0.0


class WinJobObject:
    """Assigns child processes to a Win32 Job Object with KILL_ON_JOB_CLOSE."""

    def __init__(self) -> None:
        self.handle: Any = None

    def attach(self, pid: int) -> None:
        if os.name != "nt":
            return
        try:
            kernel32 = ctypes.windll.kernel32
            hjob = kernel32.CreateJobObjectW(None, None)
            if not hjob:
                return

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
                _fields_ = [("ReadOperationCount", ctypes.c_ulonglong)] * 6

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
            kernel32.SetInformationJobObject(hjob, 9, ctypes.byref(info), ctypes.sizeof(info))
            PROCESS_ALL_ACCESS = 0x1F0FFF
            hproc = kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, pid)
            if hproc:
                kernel32.AssignProcessToJobObject(hjob, hproc)
                kernel32.CloseHandle(hproc)
            self.handle = hjob
        except Exception:
            self.handle = None

    def terminate_and_close(self) -> None:
        if os.name != "nt" or not self.handle:
            return
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.TerminateJobObject(self.handle, 1)
            kernel32.CloseHandle(self.handle)
        except Exception:
            pass
        finally:
            self.handle = None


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


def sweep_stale_scratch(scratch_root: Path) -> None:
    """Purge any leftover job_* folders from prior crashes before accepting new work."""
    scratch_root.mkdir(parents=True, exist_ok=True)
    for child in list(scratch_root.iterdir()):
        if child.is_dir() and child.name.startswith("job_"):
            ok, msg = robust_rmtree(child)
            print(f"[Worker Startup Sweep] {msg} (ok={ok})")


# ---------------------------------------------------------------------------
# HTTP Client Helpers (Stdlib urllib)
# ---------------------------------------------------------------------------


class MasterClient:
    def __init__(self, base_url: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # Bypass any corporate/system HTTP proxy for direct LAN communication
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def json_request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        with self.opener.open(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}

    def download_file(self, path: str, dest: Path) -> None:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(url, method="GET")
        with self.opener.open(req, timeout=120.0) as resp, dest.open("wb") as f:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)

    def upload_file(self, path: str, field_name: str, file_path: Path) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        boundary = f"----JobQueueBoundary{uuid.uuid4().hex}"
        mime = mimetypes.guess_type(str(file_path))[0] or "application/zip"
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{file_path.name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
        file_bytes = file_path.read_bytes()
        body = head + file_bytes + tail
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(len(body)),
            },
            method="POST",
        )
        with self.opener.open(req, timeout=180.0) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}


# ---------------------------------------------------------------------------
# Solver Discovery & Execution (Real + Prototype Mock Engines)
# ---------------------------------------------------------------------------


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
            "mock_supported": True,
            "cmd_template": scfg.get("cmd_template", ""),
        }
    return discovered


def _decode_console_line(raw: bytes) -> str:
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc).rstrip("\r\n")
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace").rstrip("\r\n")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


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


def execute_job(
    client: MasterClient,
    worker_id: str,
    scratch_root: Path,
    solvers: dict[str, Any],
    job: dict[str, Any],
) -> None:
    jid = int(job["job_id"])
    nonce = uuid.uuid4().hex[:8]
    job_root = scratch_root / f"job_{jid}_{nonce}"
    work_dir = job_root / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    input_zip = job_root / "input.zip"
    result_zip = job_root / "result.zip"

    log_lines_all: list[str] = []
    pending_logs: list[dict[str, Any]] = []
    log_lock = threading.Lock()
    cancelled_flag = threading.Event()
    job_obj = WinJobObject()
    proc: subprocess.Popen[bytes] | None = None

    final_status = "FAILED"
    exit_code: int | None = None
    error_message = ""

    def emit_log(line: str, stream: str = "stdout") -> None:
        ts = time.time()
        with log_lock:
            log_lines_all.append(line)
            pending_logs.append({"ts": ts, "stream": stream, "line": line})

    def flush_logs() -> None:
        with log_lock:
            if not pending_logs:
                return
            batch = list(pending_logs)
            pending_logs.clear()
        try:
            res = client.json_request("POST", f"/api/jobs/{jid}/logs", {"lines": batch})
            if res.get("cancel_requested"):
                cancelled_flag.set()
        except Exception:
            pass

    stop_flusher = threading.Event()

    def flusher_worker() -> None:
        while not stop_flusher.is_set():
            flush_logs()
            stop_flusher.wait(0.75)

    flusher_thread = threading.Thread(target=flusher_worker, daemon=True)
    flusher_thread.start()

    try:
        emit_log(f"[Worker {socket.gethostname()}] Preparing isolated scratch: {work_dir}")
        client.json_request("POST", f"/api/jobs/{jid}/started", {"worker_id": worker_id})

        # 1. Stage-in input.zip
        client.download_file(f"/api/jobs/{jid}/input.zip", input_zip)
        with zipfile.ZipFile(input_zip, "r") as zf:
            for info in zf.infolist():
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

        # 2. Decide REAL vs PROTOTYPE MOCK
        solver = job["solver"]
        solver_mode = job.get("solver_mode", "auto")
        solver_info = solvers.get(solver, {})
        has_real_exe = bool(solver_info.get("installed") and solver_info.get("exe"))

        use_real = False
        if solver == "custom":
            use_real = True
        elif solver_mode == "real":
            if not has_real_exe:
                raise RuntimeError(
                    f"Solver '{solver}' requested in strict REAL mode, but executable was not found on {socket.gethostname()}."
                )
            use_real = True
        elif solver_mode == "auto" and has_real_exe:
            use_real = True

        # 3. Execute solver
        timeout_sec = int(job.get("timeout_sec", 3600))
        deadline = time.time() + timeout_sec

        if use_real:
            entry_file = job["entry_file"]
            entry_stem = Path(entry_file).stem
            extra_args = (job.get("extra_args") or "").strip()
            cores = int(job.get("req_cores", 2))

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
                    "_aedt_batch.log",
                ])
                if cores >= 2:
                    cmd_list.extend(["-Auto", "-Machinelist", f"list=localhost:-1:{cores}:90%:0"])
                else:
                    cmd_list.append("-Local")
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

            emit_log(f"[Worker {socket.gethostname()}] Executing REAL solver command: {cmd_str}")
            popen_kwargs: dict[str, Any] = {
                "cwd": str(work_dir),
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "shell": (solver == "custom"),
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            batch_log = work_dir / "_aedt_batch.log"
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
                while not stop_tailer.is_set():
                    drain_batch_log()
                    stop_tailer.wait(0.5)

            tailer_thread: threading.Thread | None = None
            if solver == "ansys":
                tailer_thread = threading.Thread(target=tailer_worker, daemon=True)
                tailer_thread.start()

            proc = subprocess.Popen(args_or_cmd, **popen_kwargs)
            job_obj.attach(proc.pid)

            try:
                assert proc.stdout is not None
                while True:
                    if cancelled_flag.is_set():
                        emit_log("[Worker] Cancel signal received -> terminating solver process tree...", "stderr")
                        job_obj.terminate_and_close()
                        proc.kill()
                        exit_code = 130
                        break
                    if time.time() > deadline:
                        emit_log(f"[Worker] Job exceeded timeout ({timeout_sec}s) -> killing solver...", "stderr")
                        job_obj.terminate_and_close()
                        proc.kill()
                        error_message = f"Timed out after {timeout_sec}s"
                        exit_code = 124
                        break
                    line_bytes = proc.stdout.readline()
                    if line_bytes:
                        emit_log(_decode_console_line(line_bytes))
                    elif proc.poll() is not None:
                        break
                if exit_code is None:
                    exit_code = proc.wait()
            finally:
                if tailer_thread is not None:
                    stop_tailer.set()
                    tailer_thread.join(timeout=2.0)
                    drain_batch_log()
                    if tail_state["buf"]:
                        rem = _decode_console_line(tail_state["buf"]).strip()
                        if rem:
                            emit_log(f"[AEDT] {rem}")
        else:
            exit_code = _run_prototype_mock_solver(
                job=job,
                work_dir=work_dir,
                emit_log=emit_log,
                check_cancelled=lambda: cancelled_flag.is_set() or (time.time() > deadline),
            )

        if cancelled_flag.is_set():
            final_status = "CANCELLED"
            error_message = "Cancelled by operator"
        elif exit_code == 0:
            final_status = "SUCCEEDED"
        else:
            final_status = "FAILED"
            if not error_message:
                error_message = f"Solver exited with code {exit_code}"

        # 4. Stage-out results back to Master (even on failure, return logs/partial outputs unless cancelled)
        flush_logs()
        if final_status != "CANCELLED":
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
            client.upload_file(f"/api/jobs/{jid}/result", "archive", result_zip)

    except Exception as exc:
        final_status = "CANCELLED" if cancelled_flag.is_set() else "FAILED"
        error_message = str(exc)
        emit_log(f"[Worker ERROR] {exc}", "stderr")
    finally:
        stop_flusher.set()
        flusher_thread.join(timeout=2.0)
        flush_logs()

        # Ensure all subprocess handles are closed before scratch deletion
        job_obj.terminate_and_close()
        if proc is not None:
            try:
                if proc.stdout:
                    proc.stdout.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
            except Exception:
                pass

        # STRICT ZERO-RESIDUE CLEANUP ON COMPUTE NODE
        cleanup_verified, cleanup_detail = robust_rmtree(job_root)
        print(f"[Job {jid}] {final_status} | Zero-Residue Cleanup: {cleanup_detail}")

        try:
            client.json_request(
                "POST",
                f"/api/jobs/{jid}/complete",
                {
                    "worker_id": worker_id,
                    "status": final_status,
                    "exit_code": exit_code,
                    "error_message": error_message,
                    "cleanup_verified": cleanup_verified,
                    "cleanup_detail": cleanup_detail,
                    "scratch_path_cleaned": str(job_root),
                },
            )
        except Exception as exc:
            print(f"[Job {jid}] Failed to report completion to Master: {exc}")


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
    parser.add_argument("--server", default="", help="Master URL, e.g. http://192.168.71.113:8000")
    parser.add_argument("--config", default=str(Path(__file__).resolve().parent / "worker_config.json"))
    parser.add_argument("--scratch", default="", help="Scratch directory for ephemeral job runs")
    parser.add_argument("--cores", type=int, default=0, help="Override advertised CPU core count")
    parser.add_argument("--tags", default="", help="Comma-separated worker tags")
    parser.add_argument("--worker-id", default="", help="Stable worker ID override")
    parser.add_argument("--poll-interval", type=float, default=0.0)
    parser.add_argument("--once", action="store_true", help="Exit after completing at most one leased job")
    args = parser.parse_args()

    cfg = load_config(Path(args.config))
    server_url = (args.server or os.environ.get("JOBQUEUE_SERVER") or cfg.get("server_url") or "http://127.0.0.1:8000").strip()
    poll_interval = args.poll_interval or float(cfg.get("poll_interval_sec", 1.5))
    hb_interval = float(cfg.get("heartbeat_interval_sec", DEFAULT_CONFIG["heartbeat_interval_sec"]))

    hostname = socket.gethostname()
    worker_id = (args.worker_id or f"win-{hostname.lower()}").strip()
    scratch_root = (
        Path(args.scratch).resolve()
        if args.scratch
        else Path(tempfile.gettempdir()) / f"jobqueue_scratch_{hostname.lower()}"
    )
    sweep_stale_scratch(scratch_root)

    physical_cores, logical_cores = get_cpu_counts()
    cpu_cores = args.cores if args.cores > 0 else (physical_cores or logical_cores)
    samples = cpu_usage_samples(logical_cores)
    sample_lock = threading.Lock()
    tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else list(cfg.get("tags", ["windows", "lan"]))
    ver_tag = f"v{WORKER_VERSION}"
    if ver_tag not in tags:
        tags.append(ver_tag)
    solvers = discover_solvers(cfg)

    client = MasterClient(server_url)
    print(f"[JobQueue Worker] Host={hostname} | ID={worker_id} | Cores={cpu_cores} "
          f"(physical={physical_cores}, logical={logical_cores})")
    print(f"[JobQueue Worker] Master={server_url}")
    print(f"[JobQueue Worker] Ephemeral Scratch={scratch_root} (Zero-Residue Verified)")
    for sname, sinfo in solvers.items():
        mode_str = f"REAL ({sinfo['exe']})" if sinfo["installed"] else "PROTOTYPE MOCK (ready)"
        print(f"  - {sname.upper():8s}: {mode_str}")

    def collect_metrics() -> dict[str, Any]:
        # Both the lease loop and the heartbeat thread may need to re-register.
        with sample_lock:
            cpu_usage = next(samples)
        tot_ram, fre_ram = get_ram_gb()
        return {
            "cpu_usage_percent": cpu_usage,
            "total_ram_gb": tot_ram,
            "free_ram_gb": fre_ram,
            "scratch_free_gb": get_disk_free_gb(scratch_root),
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
                "hostname": hostname,
                "os_info": f"{platform.system()} {platform.release()}",
                "cpu_cores": cpu_cores,
                "physical_cores": physical_cores,
                "logical_cores": logical_cores,
                "scratch_root": str(scratch_root),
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

    def heartbeat_daemon() -> None:
        """Continuously emit heartbeats even while a long multi-hour simulation is running."""
        while not stop_hb.wait(hb_interval):
            try:
                client.json_request(
                    "POST",
                    f"/api/workers/{worker_id}/heartbeat",
                    collect_metrics(),
                )
            except urllib.error.HTTPError as he:
                if he.code == 404:
                    try:
                        register_now()
                    except Exception:
                        pass
            except Exception:
                pass

    hb_thread = threading.Thread(target=heartbeat_daemon, daemon=True)
    hb_thread.start()

    try:
        while True:
            try:
                lease_res = client.json_request("POST", f"/api/workers/{worker_id}/lease", {})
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
                execute_job(client, worker_id, scratch_root, solvers, job)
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
