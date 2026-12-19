"""HFSS Via Workbench result contract. Never extract a simulation archive on the Master."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
import stat
import struct
import zipfile
import zlib

SUMMARY = "_jobqueue_run_summary.json"
INVALID = "VIA_RECEIPT_INVALID["
_MIB = 1024**2
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", re.I)


def applies(job: sqlite3.Row | dict) -> bool:
    return (job["solver"] == "ansys" and job["submit_mode"] == "upload"
            and re.fullmatch(r"via-[0-9a-f]{32}", job["job_name"]) is not None)


def invalid(field: str, message: str) -> str:
    # A stable code lets the workbench present its own explanation, without
    # forwarding arbitrary worker messages or local file paths to an agent.
    return f"{INVALID}{field}] {message}"


def archive_stamp(filename: str) -> tuple[int, ...] | None:
    """Detect deletion/replacement while checking the archive outside the transaction."""
    try:
        info = Path(filename).lstat()
    except OSError:
        return None
    if stat.S_ISREG(info.st_mode):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    return None


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _check_summary(raw: bytes, job: sqlite3.Row) -> str:
    try:
        report = json.loads(raw, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        report = None
    if not isinstance(report, dict):
        return invalid("summary", f"{SUMMARY} 须为有效的 JSON 对象，不能重复字段")
    engine = "PROTOTYPE_MOCK" if job["solver_mode"] == "mock" else "REAL"
    expected = dict(job_id=job["job_id"], solver=job["solver"], execution_engine=engine,
                    status="SUCCEEDED", exit_code=0)
    for key, value in expected.items():
        if type(report.get(key)) is not type(value) or report[key] != value:
            code = "summary_exit_code" if key == "exit_code" else key
            return invalid(code, f"运行摘要的 {key} 须为 {value}，请核对本次执行")
    return ""


def _check_files(archive: zipfile.ZipFile, job: sqlite3.Row) -> str:
    # Match the workbench's Windows path, size and compression checks. Read
    # only the central directory and one bounded JSON entry, never GB of fields.
    if len(archive.infolist()) > 100_000:
        return invalid("returned_files", "结果包超过 100000 个条目")
    files: dict[str, int] = {}
    seen: set[str] = set()
    total = 0
    for info in archive.infolist():
        name = info.orig_filename.removesuffix("/")
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (info.orig_filename != info.filename or re.search(r'[\\:*?"<>|\x00-\x1f]', name)
                or any(not part or part.endswith((" ", ".")) or _DEVICE.fullmatch(part.split(".")[0].rstrip())
                       for part in name.split("/"))
                or kind not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG)
                or info.external_attr & 0x400 or info.flag_bits & 1
                or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or name.casefold() in seen):
            return invalid("returned_files", "请核对结果包中的路径、重名条目和压缩格式")
        seen.add(name.casefold())
        total += info.file_size
        if total > 64 * 1024 * _MIB:
            return invalid("archive", "结果包解压后超过工作台的 64 GiB 上限")
        if not info.is_dir():
            files[name] = info.file_size

    try:
        listed = json.loads(job["returned_files_json"])
    except (ValueError, RecursionError):
        listed = None
    if (not isinstance(listed, list) or len(listed) != len(files)
            or not all(isinstance(item, dict) and isinstance(item.get("path"), str)
                       and type(item.get("size")) is int for item in listed)
            or {item["path"]: item["size"] for item in listed} != files):
        return invalid("returned_files", "结果包与 returned_files 的文件路径、数量或大小不一致")
    if not 0 < files.get(SUMMARY, 0) <= _MIB:
        return invalid("summary", f"结果包根目录须有一份非空且不超过 1 MiB 的 {SUMMARY}")
    problem = _check_summary(archive.read(SUMMARY), job)
    if problem:
        return problem
    if not any(size > 0 and not path.startswith("_jobqueue_") for path, size in files.items()):
        return invalid("outputs", "缺少非空的求解输出，请核对 Worker 结果目录及回传设置")
    return ""


def check_success(job: sqlite3.Row, phase: str, exit_code: int | None) -> str:
    """Run before taking the write lock. The caller rechecks ownership and publication."""
    if type(exit_code) is not int or exit_code != 0:
        return invalid("exit_code", "工作台作业成功回执需要整数 exit_code=0")
    if phase != "STAGE_OUT" or job["return_status"] != "READY_FOR_DOWNLOAD":
        return invalid("stage_out", "成功前须先完成 STAGE_OUT，确认结果可下载")
    path = Path(job["result_zip_path"])
    try:
        if (path != Path(job["input_zip_path"]).with_name("result.zip") or not path.is_file()
                or path.is_symlink() or path.stat().st_size > 16 * 1024 * _MIB):
            return invalid("archive", "请核对暂存的 result.zip 路径、文件和 16 GiB 大小上限")
        with zipfile.ZipFile(path) as archive:
            return _check_files(archive, job)
    except (OSError, EOFError, ValueError, RuntimeError, OverflowError, struct.error, zipfile.BadZipFile, zlib.error):
        return invalid("archive", "无法读取 result.zip 或运行摘要，请核对结果包完整性")
