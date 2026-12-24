"""Select a disk before multipart parsing. Never change process-wide TEMP per request."""

from __future__ import annotations

import asyncio
import errno
import os
from pathlib import Path
import shutil
import tempfile

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from starlette.formparsers import MultiPartException, MultiPartParser

from worker.worker import fixed_data_roots, system_volume, workspace_name
from . import auth, config, db, storage, worker_auth

GB = 1024**3
RESERVE = 256 * 1024**2


def roots() -> list[Path]:
    raw = os.getenv("JOBQUEUE_STAGING_ROOTS", "").strip()
    if raw:
        paths = [Path(s.strip()).expanduser() for s in raw.split(os.pathsep) if s.strip()]
        if not paths or any(not p.is_absolute() or p == p.parent or ".." in p.parts for p in paths):
            raise ValueError("JOBQUEUE_STAGING_ROOTS 必须是专用目录的绝对路径")
        projects = Path(os.environ.get("JOBQUEUE_PROJECT_ROOT") or config.DEMO_ROOT / "users").expanduser()
        for root in paths:
            if (config.BASE_DIR.is_relative_to(root) or config.DB_PATH.is_relative_to(root)
                    or root.is_relative_to(projects) or projects.is_relative_to(root)):
                raise ValueError("主控工作根目录不能包含程序、数据库或与个人工程目录重叠")
        return list(dict.fromkeys(paths))
    if not os.getenv("JOBQUEUE_DATA_DIR") and config.STAGING_DIR == config.BASE_DIR / "data" / "staging":
        disks = fixed_data_roots("staging")
        if disks:
            return disks
    return [config.STAGING_DIR]


def _existing_parent(root: Path) -> Path:
    # Merely viewing the form must not create folders on every drive.
    while not root.exists() and root != root.parent:
        root = root.parent
    return root


def _free(root: Path) -> int:
    return shutil.disk_usage(_existing_parent(root)).free


def options() -> list[dict]:
    result = []
    for root in roots():
        try:
            free = _free(root)
            system = system_volume(_existing_parent(root))
        except OSError:
            free, system = 0, None
        result.append({"root": str(root), "free_gb": round(free / GB, 2), "is_system": system})
    return sorted(result, key=lambda item: (item["is_system"] is not False, -item["free_gb"]))


def ensure_space(folder: Path, size: int = 0) -> None:
    try:
        free = _free(folder)
    except OSError as exc:
        raise disk_error(exc) from exc
    if free < size + RESERVE:
        raise HTTPException(507, f"主控工作目录 {folder} 空间不足，可用 {free/GB:.2f} GB，"
                                f"预计至少需要 {(size+RESERVE)/GB:.2f} GB（含临时文件），请选择其他目录")


def disk_error(exc: OSError) -> HTTPException:
    if exc.errno == errno.ENOSPC or getattr(exc, "winerror", 0) in (39, 112):
        return HTTPException(507, "主控工作盘空间不足，请更换工作目录或释放磁盘空间")
    return HTTPException(400, f"主控工作目录无法使用，请检查路径和写入权限。{exc}")


def select_root(choice: str = "", size: int = 0) -> Path:
    choices = [Path(item["root"]) for item in options()]
    if choice:
        choices = [root for root in choices if root == Path(choice)]
        if not choices:
            raise HTTPException(400, "主控工作目录未登记或已下线，请重新选择")
    last_error = HTTPException(507, "没有可用的主控工作目录")
    for root in choices:
        try:
            ensure_space(root, size)
            checked = storage.validate_operator_path(root, allow_create=True)
            with tempfile.TemporaryFile(dir=checked):
                pass
            return checked
        except OSError as exc:
            last_error = disk_error(exc)
        except ValueError as exc:
            last_error = HTTPException(400, str(exc))
        except HTTPException as exc:
            last_error = exc
    raise last_error


def prepare(root: Path, user_id: int, work_dir: str) -> tuple[str, str]:
    try:
        name = workspace_name(work_dir)
        if not name and root == config.STAGING_DIR:
            return str(root), name
        base = root / f"u{user_id}" / name
        return str(storage.validate_path_under_root(base, root, allow_create=True)), name
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise disk_error(exc) from exc


def job_folder(job: dict, *, new: bool = False) -> Path:
    # Pin all reads, publication, retries and cleanup to the original job disk.
    # Only the Master populates master_dir. Old rows retain their old layout.
    folder = Path(job.get("master_dir") or config.STAGING_DIR) / str(job["job_id"])
    try:
        if new:
            # Do not overwrite a directory from a different database or a restored backup.
            storage.validate_operator_path(folder.parent)
            folder.mkdir(exist_ok=False)
        return storage.validate_operator_path(folder)
    except FileExistsError as exc:
        raise HTTPException(409, "该作业目录已存在，请检查主控暂存区是否被其他数据库占用") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise disk_error(exc) from exc


def result_job(job_id: int, worker_id: str, execution_id: str) -> dict:
    job = db.result_for_execution(job_id, execution_id, worker_id=worker_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if job["cancel_requested"]:
        raise HTTPException(409, "Job cancelled before result upload")
    return job


def _authorize_upload(request: Request) -> Path:
    # FastAPI normally parses files before resolving dependencies. Reject unknown
    # senders first, using the matched route even behind a proxy with a URL prefix.
    raw_id = request.path_params.get("job_id")
    if raw_id is None:
        auth.require_user(request)
        limit = storage.MAX_ARCHIVE_UNCOMPRESSED_BYTES
    else:
        worker_id = worker_auth.require_worker(request)
        execution_id = worker_auth.require_execution(request)
        limit = storage.MAX_ARCHIVE_BYTES
    size = request.headers.get("content-length", "0")
    if not size.isascii() or not size.isdecimal() or len(size) > 20:
        raise HTTPException(400, "无效的上传长度")
    length = int(size)
    if length > limit + 8 * 1024**2:
        raise HTTPException(413, "上传请求超过大小限制")
    if raw_id is None:
        return select_root(request.query_params.get("master_root", ""), 2 * length)
    if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 19 or int(raw_id) >= 2**63:
        raise HTTPException(422, "无效的作业号")
    job = result_job(int(raw_id), worker_id, execution_id)
    folder = job_folder(job)
    ensure_space(folder, 2 * length)
    return folder


class _DiskParser(MultiPartParser):
    """Replace the still-empty Starlette spool before the first byte is written."""

    def __init__(self, request: Request, directory: Path):
        super().__init__(request.headers, request.stream())
        self.directory = directory

    def on_headers_finished(self) -> None:
        super().on_headers_finished()
        part = self._current_part.file
        if part is not None:
            part.file.close()
            part.file = tempfile.SpooledTemporaryFile(max_size=1024**2, dir=self.directory)
            self._files_to_close_on_error[-1] = part.file


class WorkspaceUploadRoute(APIRoute):
    """Parse a form once into the per-request upload disk, then let FastAPI validate it."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def receive(request: Request):
            request.state.upload_root = await asyncio.to_thread(_authorize_upload, request)
            if request.headers.get("content-type", "").split(";")[0].strip().lower() != "multipart/form-data":
                return await handle(request)
            parser = _DiskParser(request, request.state.upload_root)
            try:
                try:
                    request._form = await parser.parse()
                except MultiPartException as exc:
                    raise HTTPException(400, exc.message) from exc
                return await handle(request)
            except OSError as exc:
                raise disk_error(exc) from exc
            finally:
                for stream in parser._files_to_close_on_error:
                    if not stream.closed:
                        stream.close()

        return receive
