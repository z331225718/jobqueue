"""FastAPI Master Controller & Web Control Plane for Windows LAN JobQueue."""

from __future__ import annotations

import asyncio
import json
import math
import os
import socket
import sqlite3
import string
import tempfile
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator
from worker.worker import validate_aedt_args

from . import auth, bootstrap, db, demo_templates, placement, scheduler, storage, via_receipt
from .config import (
    DEMO_ROOT,
    PORT,
    QUEUES,
    STAGING_DIR,
    STATIC_DIR,
    SUPPORTED_SOLVERS,
    WORKER_SCRIPT_PATH,
    ensure_directories,
    get_lan_ips,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    placement.validate_settings()
    ensure_directories()
    db.init_db()
    stop_event = asyncio.Event()
    watchdog_task = asyncio.create_task(scheduler.watchdog_loop(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        try:
            await asyncio.wait_for(watchdog_task, timeout=3.0)
        except asyncio.TimeoutError:
            watchdog_task.cancel()


app = FastAPI(title="JobQueue LAN Control Plane", version="0.1.0", lifespan=lifespan)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.exception_handler(db.DispatchConflict)
async def dispatch_conflict(_request: Request, exc: db.DispatchConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------


class WorkerMetrics(BaseModel):
    cpu_usage_percent: float | None = Field(None, ge=0, le=100)
    free_ram_gb: float | None = Field(None, ge=0, allow_inf_nan=False)


class WorkerRegisterReq(WorkerMetrics):
    protocol: int = Field(1, ge=1, le=2)
    worker_id: str
    hostname: str
    ip_address: str = ""
    os_info: str = "Windows"
    cpu_cores: int = Field(4, ge=1)
    physical_cores: int | None = Field(None, ge=1)
    logical_cores: int | None = Field(None, ge=1)
    total_ram_gb: float = Field(16.0, gt=0, allow_inf_nan=False)
    scratch_root: str = ""
    scratch_free_gb: float = Field(0.0, ge=0, allow_inf_nan=False)
    solvers: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)


class WorkerHeartbeatReq(WorkerMetrics):
    job_id: int | None = Field(None, gt=0)
    execution_id: str = ""
    total_ram_gb: float | None = Field(None, gt=0, allow_inf_nan=False)
    scratch_free_gb: float | None = Field(None, ge=0, allow_inf_nan=False)
    ip_address: str | None = None
    solvers: dict[str, Any] | None = None


class WorkerDrainReq(BaseModel):
    drained: bool


class LeaseReq(BaseModel):
    protocol: int = Field(1, ge=1, le=2)


class ReleaseReq(BaseModel):
    worker_id: str
    reason: str = Field(min_length=1, max_length=1024)
    free_ram_gb: float | None = Field(None, ge=0, allow_inf_nan=False)
    scratch_free_gb: float | None = Field(None, ge=0, allow_inf_nan=False)


class ResolveReq(BaseModel):
    action: str
    confirmed_stopped: bool = False
    reconcile_at: float


class SubmitPathReq(BaseModel):
    job_name: str = ""
    submit_user: str = "engineer"
    operator_host: str = ""
    operator_dir: str
    queue: str = "normal"
    solver: str = "hspice"
    solver_mode: str = "auto"
    entry_file: str
    extra_args: str = ""
    req_cores: int = 2
    req_ram_gb: float = 4.0
    target_host: str = ""
    preferred_host: str = ""
    solver_version: str = ""
    return_mode: str = "outputs_only"
    timeout_sec: int = 3600


class DemoSubmitReq(BaseModel):
    solver: str = "hspice"
    submit_user: str = "engineer"
    operator_host: str = ""
    queue: str = "normal"
    req_cores: int = 2
    req_ram_gb: float = 2.0
    target_host: str = ""
    preferred_host: str = ""
    solver_version: str = ""
    solver_mode: str = "mock"


class JobStartedReq(BaseModel):
    worker_id: str


class JobLogBatchReq(BaseModel):
    lines: list[dict[str, Any]] = Field(default_factory=list)


class JobCompleteReq(BaseModel):
    worker_id: str
    status: str  # SUCCEEDED | FAILED | CANCELLED
    exit_code: int | None = None
    error_message: str = ""
    cleanup_verified: bool = False
    cleanup_detail: str = ""
    scratch_path_cleaned: str = ""

    _integer_exit_code: bool = True

    @model_validator(mode="wrap")
    @classmethod
    def preserve_exit_code_type(cls, data: Any, handler):
        # Keep the legacy parser for ordinary jobs but remember whether a
        # Workbench success actually came with a JSON integer, not false/"0".
        result = handler(data)
        if isinstance(data, dict):
            code = data.get("exit_code")
            result._integer_exit_code = type(code) is int and -(2**63) <= code < 2**63
        return result


class JobAckReturnReq(BaseModel):
    return_status: str = "PULLED_BY_CLI"
    purge_staging: bool = False


class LoginReq(BaseModel):
    username: str
    password: str


class RegisterReq(BaseModel):
    username: str
    password: str
    display_name: str = ""
    default_operator_host: str = ""


class ProfileUpdateReq(BaseModel):
    display_name: str = ""
    default_operator_host: str = ""


class PasswordChangeReq(BaseModel):
    current_password: str
    new_password: str


class AdminCreateUserReq(BaseModel):
    username: str
    password: str
    display_name: str = ""
    role: str = "user"
    default_operator_host: str = ""


class AdminUpdateUserReq(BaseModel):
    role: str | None = None
    is_active: bool | None = None
    display_name: str | None = None
    new_password: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _infer_master_url(request: Request) -> str:
    host_header = (request.headers.get("host") or "").strip()
    if host_header and not host_header.startswith("127.0.0.1") and not host_header.startswith("localhost"):
        scheme = request.url.scheme or "http"
        return f"{scheme}://{host_header}"
    lan_ips = get_lan_ips()
    ip = lan_ips[0] if lan_ips else "127.0.0.1"
    return f"http://{ip}:{PORT}"


def _validate_job_params(solver: str, queue: str, solver_mode: str, return_mode: str) -> None:
    if solver not in SUPPORTED_SOLVERS:
        raise HTTPException(status_code=400, detail=f"Unsupported solver '{solver}'. Allowed: {SUPPORTED_SOLVERS}")
    if queue not in QUEUES:
        raise HTTPException(status_code=400, detail=f"Unsupported queue '{queue}'. Allowed: {QUEUES}")
    if solver_mode not in ("auto", "real", "mock"):
        raise HTTPException(status_code=400, detail="solver_mode must be auto, real, or mock")
    if return_mode not in ("outputs_only", "full_workspace"):
        raise HTTPException(status_code=400, detail="return_mode must be outputs_only or full_workspace")


def _validate_resources(solver: str, mode: str, cores: int, ram: float, host: str,
                        preferred: str, version: str, args: str) -> None:
    if cores < 1 or cores > 2**31 - 1 or not math.isfinite(ram) or ram < 0.5:
        raise HTTPException(400, "申请资源至少为 1 核、0.5 GB")
    if host.strip() and preferred.strip():
        raise HTTPException(400, "指定主机和偏好主机不能同时设置")
    if version.strip() and (solver != "ansys" or mode == "mock"):
        raise HTTPException(400, "版本筛选仅适用于真实 AEDT 作业")
    if solver == "ansys" and mode != "mock":
        try:
            validate_aedt_args(args)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc


def _job_staging_dir(job_id: int) -> Path:
    d = STAGING_DIR / str(job_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _assert_job_owner_or_admin(job: dict[str, Any], current_user: dict[str, Any]) -> None:
    if current_user.get("role") == "admin":
        return
    if job.get("submit_user") == current_user.get("username"):
        return
    raise HTTPException(status_code=403, detail="无权操作他人仿真任务")


def _issue_session_response(request: Request, user: dict[str, Any]) -> JSONResponse:
    raw_tok, tok_hash = auth.generate_session_token()
    expires_at = time.time() + auth.SESSION_TTL_SEC
    ua = request.headers.get("user-agent", "")
    logged_user = db.record_user_login_and_session(
        user_id=int(user["user_id"]),
        token_hash=tok_hash,
        expires_at=expires_at,
        user_agent=ua,
    )
    resp = JSONResponse({"user": logged_user or user, "session_token": raw_tok})
    resp.set_cookie(
        key=auth.SESSION_COOKIE_NAME,
        value=raw_tok,
        max_age=auth.SESSION_TTL_SEC,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


# ---------------------------------------------------------------------------
# Authentication & User Management
# ---------------------------------------------------------------------------


@app.post("/api/auth/login")
def api_auth_login(req: LoginReq, request: Request) -> JSONResponse:
    username = req.username.strip()
    row = db.get_user_auth_row(username)
    if row is None or not auth.verify_password(req.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not row["is_active"]:
        raise HTTPException(status_code=403, detail="该账号已被管理员禁用")
    return _issue_session_response(request, row)


@app.post("/api/auth/register")
def api_auth_register(req: RegisterReq, request: Request) -> JSONResponse:
    username = req.username.strip()
    if not auth.USERNAME_RE.match(username):
        raise HTTPException(status_code=400, detail="用户名需为 2-32 位字母、数字、下划线或点/短横线")
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="密码长度至少 6 位")
    display_name = req.display_name.strip() or username
    try:
        user = db.create_user(
            username=username,
            display_name=display_name,
            password_hash=auth.hash_password(req.password),
            role="user",
            api_token=auth.generate_api_token(),
            default_operator_host=req.default_operator_host.strip(),
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"用户名 '{username}' 已存在") from exc
    return _issue_session_response(request, user)


@app.post("/api/auth/logout")
def api_auth_logout(request: Request) -> JSONResponse:
    cookie_tok = (request.cookies.get(auth.SESSION_COOKIE_NAME) or "").strip()
    if cookie_tok:
        db.delete_session(auth.hash_session_token(cookie_tok))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=auth.SESSION_COOKIE_NAME, path="/")
    return resp


@app.get("/api/auth/me")
def api_auth_me(current_user: dict[str, Any] = Depends(auth.require_user)) -> dict[str, Any]:
    return {"user": current_user}


@app.post("/api/auth/profile")
def api_auth_profile(
    req: ProfileUpdateReq,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    updated = db.update_user_profile(
        int(current_user["user_id"]),
        display_name=req.display_name.strip() or current_user["username"],
        default_operator_host=req.default_operator_host.strip(),
    )
    return {"user": updated}


@app.post("/api/auth/password")
def api_auth_password(
    req: PasswordChangeReq,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    row = db.get_user_auth_row(current_user["username"])
    if row is None or not auth.verify_password(req.current_password, row["password_hash"]):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    if len(req.new_password) < 6:
        raise HTTPException(status_code=400, detail="新密码长度至少 6 位")
    db.update_user_password(int(current_user["user_id"]), auth.hash_password(req.new_password))
    return {"ok": True}


@app.post("/api/auth/token/rotate")
def api_auth_rotate_token(current_user: dict[str, Any] = Depends(auth.require_user)) -> dict[str, Any]:
    new_tok = auth.generate_api_token()
    updated = db.rotate_user_api_token(int(current_user["user_id"]), new_tok)
    return {"api_token": new_tok, "user": updated}


@app.get("/api/users")
def api_list_users(_admin: dict[str, Any] = Depends(auth.require_admin)) -> dict[str, Any]:
    return {"users": db.list_users()}


@app.post("/api/users")
def api_admin_create_user(
    req: AdminCreateUserReq,
    _admin: dict[str, Any] = Depends(auth.require_admin),
) -> dict[str, Any]:
    username = req.username.strip()
    if not auth.USERNAME_RE.match(username):
        raise HTTPException(status_code=400, detail="用户名需为 2-32 位字母、数字、下划线或点/短横线")
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="密码长度至少 6 位")
    role = req.role.strip().lower()
    if role not in ("admin", "user"):
        raise HTTPException(status_code=400, detail="role must be 'admin' or 'user'")
    try:
        created = db.create_user(
            username=username,
            display_name=req.display_name.strip() or username,
            password_hash=auth.hash_password(req.password),
            role=role,
            api_token=auth.generate_api_token(),
            default_operator_host=req.default_operator_host.strip(),
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"用户名 '{username}' 已存在") from exc
    created.pop("api_token", None)
    return {"user": created}


@app.patch("/api/users/{user_id}")
def api_admin_update_user(
    user_id: int,
    req: AdminUpdateUserReq,
    admin_user: dict[str, Any] = Depends(auth.require_admin),
) -> dict[str, Any]:
    if int(admin_user["user_id"]) == user_id:
        if req.is_active is False:
            raise HTTPException(status_code=400, detail="不能停用当前登录的管理员账号")
        if req.role is not None and req.role.strip().lower() != "admin":
            raise HTTPException(status_code=400, detail="不能降级当前登录的管理员账号")

    role_val: str | None = None
    if req.role is not None:
        role_val = req.role.strip().lower()
        if role_val not in ("admin", "user"):
            raise HTTPException(status_code=400, detail="role must be 'admin' or 'user'")

    new_pw_hash: str | None = None
    if req.new_password is not None and req.new_password != "":
        if len(req.new_password) < 6:
            raise HTTPException(status_code=400, detail="新密码长度至少 6 位")
        new_pw_hash = auth.hash_password(req.new_password)

    updated = db.admin_update_user(
        user_id,
        role=role_val,
        is_active=req.is_active,
        display_name=req.display_name.strip() if req.display_name is not None else None,
        new_password_hash=new_pw_hash,
        rotated_token_on_disable=auth.generate_api_token() if req.is_active is False else None,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="User not found")
    return {"user": updated}


# ---------------------------------------------------------------------------
# Root & Overview
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Web UI not found")
    return FileResponse(str(index_file))


@app.get("/api/overview")
def api_overview(
    request: Request,
    _user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    lan_ips = get_lan_ips()
    primary_ip = lan_ips[0] if lan_ips else "127.0.0.1"
    workers = db.list_workers()
    return {
        "master_hostname": socket.gethostname(),
        "scheduler_protocol": 2,
        "lan_ips": lan_ips,
        "recommended_url": f"http://{primary_ip}:{PORT}",
        "request_base_url": _infer_master_url(request),
        "demo_root": str(DEMO_ROOT),
        "workers": workers,
        "overview": db.get_cluster_overview(workers),
    }


@app.get("/api/fs/browse")
def api_fs_browse(
    path: str = Query(default=""),
    _user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    """Browse directories on the operator server to pick simulation project paths."""
    raw = path.strip()
    if not raw:
        # Return quick shortcuts + Windows drive roots
        shortcuts = [
            {"name": "Demo 仿真测试库 (demo_projects)", "path": str(DEMO_ROOT)},
            {"name": "工作区根目录 (jobqueue)", "path": str(DEMO_ROOT.parent)},
            {"name": "用户主目录 (Home)", "path": str(Path.home())},
        ]
        drives: list[dict[str, str]] = []
        if os.name == "nt":
            for letter in string.ascii_uppercase:
                drive = f"{letter}:\\"
                if os.path.exists(drive):
                    drives.append({"name": f"本地磁盘 ({letter}:)", "path": drive})
        else:
            drives.append({"name": "/", "path": "/"})
        return {
            "current_path": "",
            "parent_path": "",
            "shortcuts": shortcuts,
            "directories": drives,
            "files": [],
        }

    try:
        resolved = storage.validate_operator_path(raw, allow_create=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    dirs: list[dict[str, str]] = []
    files: list[dict[str, Any]] = []
    try:
        for entry in sorted(resolved.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                dirs.append({"name": entry.name, "path": str(entry)})
            elif entry.is_file():
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                files.append({"name": entry.name, "size": size})
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=f"Permission denied: {resolved}") from exc

    parent = str(resolved.parent) if resolved.parent != resolved else ""
    return {
        "current_path": str(resolved),
        "parent_path": parent,
        "shortcuts": [],
        "directories": dirs[:200],
        "files": files[:200],
    }


# ---------------------------------------------------------------------------
# Worker Endpoints
# ---------------------------------------------------------------------------


@app.post("/api/workers/register")
def api_worker_register(req: WorkerRegisterReq, request: Request) -> dict[str, Any]:
    payload = req.model_dump()
    if not payload.get("ip_address") and request.client:
        payload["ip_address"] = request.client.host
    worker = db.upsert_worker_register(payload)
    return {"worker": worker}


@app.post("/api/workers/{worker_id}/heartbeat")
def api_worker_heartbeat(worker_id: str, req: WorkerHeartbeatReq, request: Request) -> dict[str, Any]:
    payload = req.model_dump(exclude_unset=True)
    if not payload.get("ip_address") and request.client:
        payload["ip_address"] = request.client.host
    result = db.update_worker_heartbeat(worker_id, payload)
    if result is None:
        raise HTTPException(status_code=404, detail="Worker not registered; please re-register")
    worker, cancel_requested = result
    return {"worker": worker, "cancel_requested": cancel_requested}


@app.post("/api/workers/{worker_id}/lease")
def api_worker_lease(worker_id: str, req: LeaseReq | None = None) -> dict[str, Any]:
    try:
        job = db.lease_job_for_worker(worker_id, req.protocol if req else 1)
    except db.RegistrationRequired as exc:
        raise HTTPException(404, "Worker must re-register with this Master") from exc
    return {"job": job}


@app.get("/api/workers")
def api_list_workers(_user: dict[str, Any] = Depends(auth.require_user)) -> dict[str, Any]:
    return {"workers": db.list_workers()}


@app.post("/api/workers/{worker_id}/drain")
def api_worker_drain(
    worker_id: str,
    req: WorkerDrainReq,
    _admin: dict[str, Any] = Depends(auth.require_admin),
) -> dict[str, Any]:
    worker = db.set_worker_drain(worker_id, req.drained)
    if worker is None:
        raise HTTPException(status_code=404, detail="Worker not found")
    return {"worker": worker}


@app.delete("/api/workers/{worker_id}")
def api_worker_delete(
    worker_id: str,
    _admin: dict[str, Any] = Depends(auth.require_admin),
) -> dict[str, Any]:
    try:
        removed = db.delete_worker(worker_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail="Worker not found")
    return {"deleted": True}


# ---------------------------------------------------------------------------
# Job Submission Endpoints
# ---------------------------------------------------------------------------


@app.post("/api/jobs/submit_path")
def api_submit_path(
    req: SubmitPathReq,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    solver = req.solver.lower().strip()
    queue = req.queue.lower().strip()
    solver_mode = req.solver_mode.lower().strip()
    return_mode = req.return_mode.lower().strip()
    _validate_job_params(solver, queue, solver_mode, return_mode)
    _validate_resources(solver, solver_mode, req.req_cores, req.req_ram_gb, req.target_host,
                        req.preferred_host, req.solver_version, req.extra_args)

    try:
        proj_dir = storage.validate_operator_path(req.operator_dir, allow_create=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    entry_rel = req.entry_file.strip()
    if not entry_rel:
        raise HTTPException(status_code=400, detail="entry_file is required")
    entry_path = (proj_dir / entry_rel).resolve()
    if not entry_path.is_relative_to(proj_dir):
        raise HTTPException(status_code=400, detail="entry_file escapes project directory")
    if solver != "custom" and not entry_path.is_file():
        raise HTTPException(status_code=400, detail=f"Entry file not found in {proj_dir}: {entry_rel}")

    job_name = req.job_name.strip() or f"{solver}_{Path(entry_rel).stem}"
    op_host = req.operator_host.strip() or current_user.get("default_operator_host") or socket.gethostname()

    job = db.create_job(
        job_name=job_name,
        submit_user=current_user["username"],
        operator_host=op_host,
        operator_dir=str(proj_dir),
        submit_mode="server_path",
        queue=queue,
        solver=solver,
        solver_mode=solver_mode,
        entry_file=entry_rel if solver == "custom" else entry_path.relative_to(proj_dir).as_posix(),
        extra_args=req.extra_args.strip(),
        req_cores=req.req_cores,
        req_ram_gb=req.req_ram_gb,
        target_host=req.target_host,
        preferred_host=req.preferred_host,
        solver_version=req.solver_version,
        return_mode=return_mode,
        timeout_sec=req.timeout_sec,
    )
    jid = int(job["job_id"])
    input_zip = _job_staging_dir(jid) / "input.zip"
    try:
        manifest = storage.pack_directory_to_zip(proj_dir, input_zip)
        db.set_job_input_package(jid, str(input_zip), manifest)
    except Exception as exc:
        db.fail_input_package(jid, str(exc))
        raise HTTPException(status_code=400, detail=f"工程打包失败，{exc}") from exc
    return {"job": db.get_job(jid), "input_file_count": len(manifest)}


@app.post("/api/demo/create_and_submit")
def api_demo_create_and_submit(
    req: DemoSubmitReq,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    solver = req.solver.lower().strip()
    if solver not in ("ansys", "sigrity", "ads", "hspice"):
        raise HTTPException(status_code=400, detail="Demo solver must be one of: ansys, sigrity, ads, hspice")

    proj_dir, entry_file, extra_args, job_name = demo_templates.create_demo_project(solver, current_user["username"])
    sub_req = SubmitPathReq(
        job_name=job_name,
        submit_user=current_user["username"],
        operator_host=req.operator_host or current_user.get("default_operator_host") or socket.gethostname(),
        operator_dir=str(proj_dir),
        queue=req.queue,
        solver=solver,
        solver_mode=req.solver_mode,
        entry_file=entry_file,
        extra_args=extra_args,
        req_cores=req.req_cores,
        req_ram_gb=req.req_ram_gb,
        target_host=req.target_host,
        preferred_host=req.preferred_host,
        solver_version=req.solver_version,
        return_mode="outputs_only",
    )
    return api_submit_path(sub_req, current_user)


@app.post("/api/jobs/submit_upload")
async def api_submit_upload(
    current_user: dict[str, Any] = Depends(auth.require_user),
    job_name: str = Form(default=""),
    submit_user: str = Form(default="engineer"),
    operator_host: str = Form(default=""),
    operator_dir: str = Form(default=""),
    submit_mode: str = Form(default="upload"),
    queue: str = Form(default="normal"),
    solver: str = Form(default="hspice"),
    solver_mode: str = Form(default="auto"),
    entry_file: str = Form(...),
    extra_args: str = Form(default=""),
    req_cores: int = Form(default=2),
    req_ram_gb: float = Form(default=4.0),
    target_host: str = Form(default=""),
    preferred_host: str = Form(default=""),
    solver_version: str = Form(default=""),
    return_mode: str = Form(default="outputs_only"),
    timeout_sec: int = Form(default=3600),
    relative_paths: str = Form(default="[]"),
    archive: UploadFile | None = File(default=None),
    files: list[UploadFile] = File(default=[]),
) -> dict[str, Any]:
    solver_l = solver.lower().strip()
    queue_l = queue.lower().strip()
    mode_l = solver_mode.lower().strip()
    ret_l = return_mode.lower().strip()
    _validate_job_params(solver_l, queue_l, mode_l, ret_l)
    _validate_resources(solver_l, mode_l, req_cores, req_ram_gb, target_host,
                        preferred_host, solver_version, extra_args)

    if archive is None and not files:
        raise HTTPException(status_code=400, detail="Provide either archive (.zip) or uploaded project files.")

    entry_norm = entry_file.strip().replace("\\", "/")
    if not entry_norm:
        raise HTTPException(status_code=400, detail="entry_file is required")

    effective_name = job_name.strip() or f"{solver_l}_{Path(entry_norm).stem}"
    job = db.create_job(
        job_name=effective_name,
        submit_user=current_user["username"],
        operator_host=operator_host.strip() or current_user.get("default_operator_host") or "remote-operator",
        operator_dir=operator_dir.strip(),
        submit_mode=submit_mode.strip() or "upload",
        queue=queue_l,
        solver=solver_l,
        solver_mode=mode_l,
        entry_file=entry_norm,
        extra_args=extra_args.strip(),
        req_cores=req_cores,
        req_ram_gb=req_ram_gb,
        target_host=target_host,
        preferred_host=preferred_host,
        solver_version=solver_version,
        return_mode=ret_l,
        timeout_sec=timeout_sec,
    )
    jid = int(job["job_id"])
    staging = _job_staging_dir(jid)
    input_zip = staging / "input.zip"

    try:
        if archive is not None:
            raw_zip = staging / "_raw_upload.zip"
            with raw_zip.open("wb") as f:
                while True:
                    chunk = await archive.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
            # Keep the event loop available for other jobs' heartbeats during compression.
            manifest = await asyncio.to_thread(storage.sanitize_uploaded_zip_and_manifest, raw_zip, input_zip)
            raw_zip.unlink(missing_ok=True)
        else:
            try:
                rel_list = json.loads(relative_paths)
            except json.JSONDecodeError:
                rel_list = []
            items: list[tuple[str, bytes]] = []
            for idx, up in enumerate(files):
                rel = rel_list[idx] if idx < len(rel_list) and rel_list[idx] else (up.filename or f"file_{idx}")
                data = await up.read()
                items.append((str(rel), data))
            manifest = await asyncio.to_thread(storage.pack_uploaded_files_to_zip, items, input_zip)
        db.set_job_input_package(jid, str(input_zip), manifest)
    except Exception as exc:
        db.fail_input_package(jid, str(exc))
        raise HTTPException(status_code=400, detail=f"Upload packaging failed: {exc}") from exc

    return {"job": db.get_job(jid), "input_file_count": len(manifest)}


# ---------------------------------------------------------------------------
# Job Query & Control Endpoints
# ---------------------------------------------------------------------------


@app.get("/api/jobs")
def api_list_jobs(
    submit_user: str | None = None,
    status: str | None = None,
    solver: str | None = None,
    limit: int = 100,
    job_name: str | None = None,
    _user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    return {"jobs": db.list_jobs(submit_user=submit_user, status=status, solver=solver, limit=limit,
                                 job_name=job_name)}


@app.get("/api/jobs/{job_id}")
def api_job_detail(
    job_id: int,
    _user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    events = db.get_job_events(job_id)
    return {"job": job, "events": events}


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel_job(
    job_id: int,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    existing = db.get_job(job_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_job_owner_or_admin(existing, current_user)
    job = db.cancel_job(job_id)
    if job and "STAGE_OUT" in (job["status"], job["reconcile_from"]):
        raise HTTPException(status_code=409, detail="求解已结束，正在写回结果，无法再终止")
    return {"job": job}


@app.get("/api/jobs/{job_id}/input.zip")
def api_download_input_zip(job_id: int, execution_id: str = "") -> FileResponse:
    path = db.input_for_execution(job_id, execution_id)
    if path is None:
        raise HTTPException(status_code=404, detail="Job not found")
    p = Path(path)
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Input archive missing")
    return FileResponse(str(p), media_type="application/zip", filename=f"job_{job_id}_input.zip")


@app.post("/api/jobs/{job_id}/started")
def api_job_started(job_id: int, req: JobStartedReq, execution_id: str = "") -> dict[str, Any]:
    job = db.mark_job_started(job_id, req.worker_id, execution_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job": job}


@app.post("/api/jobs/{job_id}/release")
def api_job_release(job_id: int, req: ReleaseReq, execution_id: str) -> dict[str, Any]:
    job = db.release_before_start(job_id, execution_id, req.worker_id, req.reason,
                                  req.free_ram_gb, req.scratch_free_gb)
    if job is None:
        raise HTTPException(404, "Job not found")
    return {"job": job}


@app.post("/api/jobs/{job_id}/resolve")
def api_job_resolve(job_id: int, req: ResolveReq,
                    admin: dict[str, Any] = Depends(auth.require_admin)) -> dict[str, Any]:
    if not req.confirmed_stopped or req.action not in ("requeue", "fail"):
        raise HTTPException(400, "请确认原执行已停止并指定处理方式")
    job = db.resolve_execution(job_id, req.action, req.reconcile_at, admin["username"])
    if job is None:
        raise HTTPException(404, "Job not found")
    return {"job": job}


@app.post("/api/jobs/{job_id}/logs")
def api_append_logs(job_id: int, req: JobLogBatchReq, execution_id: str = "") -> dict[str, Any]:
    res = db.append_job_logs(job_id, req.lines, execution_id)
    if res is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return res


@app.get("/api/jobs/{job_id}/logs")
def api_get_logs(
    job_id: int,
    after_id: int = 0,
    limit: int = 1000,
    _user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    logs = db.get_job_logs(job_id, after_id=after_id, limit=limit)
    return {
        "job_id": job_id,
        "status": job["status"],
        "cancel_requested": job["cancel_requested"],
        "logs": logs,
        "last_id": logs[-1]["id"] if logs else after_id,
    }


@app.post("/api/jobs/{job_id}/result")
async def api_upload_result(job_id: int, archive: UploadFile = File(...), execution_id: str = "") -> dict[str, Any]:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    if job["cancel_requested"]:
        raise HTTPException(status_code=409, detail="Job cancelled before result upload")
    db.input_for_execution(job_id, execution_id)
    staging = _job_staging_dir(job_id)
    result_zip = staging / "result.zip"
    # Keep concurrent/stale uploads separate until the winning attempt has
    # atomically entered STAGE_OUT. Never use a client identifier as a path.
    with tempfile.NamedTemporaryFile(dir=staging, suffix=".part", delete=False) as out:
        tmp_zip = Path(out.name)
    try:
        with tmp_zip.open("wb") as f:
            while chunk := await archive.read(1024 * 1024):
                f.write(chunk)
        try:
            files_meta = await asyncio.to_thread(storage.list_zip_files, tmp_zip)
        except (zipfile.BadZipFile, ValueError, NotImplementedError) as exc:
            if via_receipt.applies(job):
                raise HTTPException(400, via_receipt.invalid("archive", "无法读取 result.zip 文件清单")) from exc
            raise
        if not db.begin_result_writeback(job_id, execution_id):
            raise HTTPException(status_code=409, detail="Job no longer accepts results")
        tmp_zip.replace(result_zip)
    finally:
        tmp_zip.unlink(missing_ok=True)

    return_status = "READY_FOR_DOWNLOAD"
    writeback_detail = ""

    # If submitted from a local operator server directory on the master host, write outputs back automatically!
    if job["submit_mode"] == "server_path" and job["operator_dir"]:
        try:
            op_dir = Path(job["operator_dir"])
            extracted = await asyncio.to_thread(storage.inspect_and_extract_zip_safely, result_zip, op_dir)
            return_status = "WRITTEN_BACK"
            writeback_detail = f"Extracted {len(extracted)} files into {op_dir}"
        except Exception as exc:
            return_status = "WRITEBACK_FAILED"
            writeback_detail = f"Auto write-back error: {exc}"

    updated = db.set_job_result_archive(job_id, str(result_zip), files_meta, return_status, writeback_detail, execution_id)
    return {"job": updated, "returned_files": files_meta}


@app.post("/api/jobs/{job_id}/complete")
def api_complete_job(job_id: int, req: JobCompleteReq, execution_id: str = "") -> dict[str, Any]:
    status_upper = req.status.upper().strip()
    if status_upper not in ("SUCCEEDED", "FAILED", "CANCELLED"):
        raise HTTPException(status_code=400, detail="status must be SUCCEEDED, FAILED, or CANCELLED")

    job = db.complete_job(
        job_id,
        worker_id=req.worker_id,
        final_status=status_upper,
        exit_code=req.exit_code,
        integer_exit_code=req._integer_exit_code,
        error_message=req.error_message,
        cleanup_verified=req.cleanup_verified,
        cleanup_detail=req.cleanup_detail,
        scratch_path_cleaned=req.scratch_path_cleaned,
        execution_id=execution_id,
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    # Purge staged input.zip once job is terminal to conserve master disk too
    if job["input_zip_path"]:
        Path(job["input_zip_path"]).unlink(missing_ok=True)
    return {"job": job}


@app.get("/api/jobs/{job_id}/result.zip")
def api_download_result_zip(
    job_id: int,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> FileResponse:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_job_owner_or_admin(job, current_user)
    p = Path(job["result_zip_path"])
    if not p.exists():
        raise HTTPException(status_code=404, detail="Result archive not available")
    return FileResponse(str(p), media_type="application/zip", filename=f"job_{job_id}_result.zip")


@app.get("/api/jobs/{job_id}/files/{file_path:path}")
def api_preview_result_file(
    job_id: int,
    file_path: str,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_job_owner_or_admin(job, current_user)
    p = Path(job["result_zip_path"])
    if not p.exists():
        raise HTTPException(status_code=404, detail="Result archive not available")
    try:
        return storage.read_zip_text_preview(p, file_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/ack_return")
def api_ack_return(
    job_id: int,
    req: JobAckReturnReq,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    _assert_job_owner_or_admin(job, current_user)
    if req.purge_staging and job["result_zip_path"]:
        Path(job["result_zip_path"]).unlink(missing_ok=True)
    updated = db.acknowledge_job_return(job_id, return_status=req.return_status, purged_staging=req.purge_staging)
    return {"job": updated}


# ---------------------------------------------------------------------------
# Bootstrap Kits for 2nd LAN Windows Machine
# ---------------------------------------------------------------------------


@app.get("/api/bootstrap/worker_kit.zip")
def api_worker_kit(request: Request) -> Response:
    master_url = _infer_master_url(request)
    data = bootstrap.build_worker_kit_zip(master_url)
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=jobqueue_worker_kit.zip"},
    )


@app.get("/api/bootstrap/cli_kit.zip")
def api_cli_kit(request: Request) -> Response:
    master_url = _infer_master_url(request)
    user = auth.get_optional_user(request)
    data = bootstrap.build_cli_kit_zip(
        master_url,
        api_token=(user.get("api_token", "") if user else ""),
        username=(user.get("username", "") if user else ""),
    )
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=jobqueue_cli_kit.zip"},
    )


@app.get("/api/bootstrap/install_worker.ps1")
def api_install_worker_ps1(request: Request) -> PlainTextResponse:
    master_url = _infer_master_url(request)
    script = bootstrap.build_install_worker_ps1(master_url)
    return PlainTextResponse(content=script, media_type="text/plain; charset=utf-8")


@app.get("/api/bootstrap/worker.py")
def api_bootstrap_worker_py() -> PlainTextResponse:
    return PlainTextResponse(content=WORKER_SCRIPT_PATH.read_text(encoding="utf-8"), media_type="text/plain; charset=utf-8")
