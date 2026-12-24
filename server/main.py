"""FastAPI Master Controller & Web Control Plane for Windows LAN JobQueue."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import socket
import stat
import string
import tempfile
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from worker.worker import validate_aedt_args

from . import auth, bootstrap, db, demo_templates, placement, projects, scheduler, storage, via_receipt, worker_auth, workspaces
from .config import (
    DEMO_ROOT,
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
    workspaces.roots()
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
uploads = APIRouter(route_class=workspaces.WorkspaceUploadRoute)


@app.middleware("http")
async def private_responses(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/") or request.url.path == "/":
        response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    return response


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.exception_handler(db.DispatchConflict)
async def dispatch_conflict(_request: Request, exc: db.DispatchConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------


class DiskVolume(BaseModel):
    drive: str = Field(min_length=1, max_length=512)
    total_gb: float = Field(ge=0, allow_inf_nan=False)
    free_gb: float = Field(ge=0, allow_inf_nan=False)
    is_system: bool | None = None
    roots: list[str] = Field(default_factory=list, max_length=32)
    active: bool = False

    @model_validator(mode="after")
    def check_volume(self):
        if self.free_gb > self.total_gb or any(not root.strip() or len(root) > 512 for root in self.roots):
            raise ValueError("无效的磁盘容量或工作路径")
        return self


class WorkerMetrics(BaseModel):
    disk_volumes: list[DiskVolume] = Field(default_factory=list, max_length=64)
    cpu_usage_percent: float | None = Field(None, ge=0, le=100)
    free_ram_gb: float | None = Field(None, ge=0, allow_inf_nan=False)
    scratch_roots: dict[str, float] = Field(default_factory=dict, max_length=32)

    @field_validator("scratch_roots")
    @classmethod
    def check_disks(cls, roots: dict[str, float]) -> dict[str, float]:
        if any(not name.strip() or len(name) > 512 or gb < 0 or not math.isfinite(gb) for name, gb in roots.items()):
            raise ValueError("无效的节点工作目录或可用容量")
        return roots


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
    total_ram_gb: float | None = Field(None, gt=0, allow_inf_nan=False)
    scratch_free_gb: float | None = Field(None, ge=0, allow_inf_nan=False)
    ip_address: str | None = None
    solvers: dict[str, Any] | None = None


class WorkerDrainReq(BaseModel):
    drained: bool


class LeaseReq(BaseModel):
    protocol: int = Field(1, ge=1, le=2)
    unlimited_runtime: bool = False


class ReleaseReq(BaseModel):
    worker_id: str
    reason: str = Field(min_length=1, max_length=1024)
    scratch_root: str = Field("", max_length=512)
    free_ram_gb: float | None = Field(None, ge=0, allow_inf_nan=False)
    scratch_free_gb: float | None = Field(None, ge=0, allow_inf_nan=False)


class ResolveReq(BaseModel):
    action: str
    confirmed_stopped: bool = False
    reconcile_at: float


class WorkspaceReq(BaseModel):
    master_root: str = ""
    worker_root: str = ""
    work_dir: str = ""


class SubmitPathReq(WorkspaceReq):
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


class DemoSubmitReq(WorkspaceReq):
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
    password: SecretStr


class RegisterReq(BaseModel):
    username: str
    password: SecretStr
    display_name: str = ""
    default_operator_host: str = ""


class ProfileUpdateReq(BaseModel):
    display_name: str = ""
    default_operator_host: str = ""


class PasswordChangeReq(BaseModel):
    current_password: SecretStr
    new_password: SecretStr


class TokenPasswordReq(BaseModel):
    password: SecretStr


class AdminCreateUserReq(BaseModel):
    username: str
    password: SecretStr
    display_name: str = ""
    role: str = "user"
    default_operator_host: str = ""


class AdminUpdateUserReq(BaseModel):
    role: str | None = None
    is_active: bool | None = None
    display_name: str | None = None
    new_password: SecretStr | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _infer_master_url(request: Request) -> str:
    # This URL is embedded in generated .bat and PowerShell scripts. Never
    # interpolate a free-form Host header or silently downgrade TLS to HTTP.
    url = os.getenv("JOBQUEUE_PUBLIC_URL", "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    if not re.fullmatch(r"https?://(?:[\w.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?", url, flags=re.ASCII):
        raise HTTPException(400, "主控地址格式错误")
    try:
        if urlsplit(url).port == 0:
            raise ValueError
    except ValueError as exc:
        raise HTTPException(400, "主控端口无效") from exc
    return url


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


def _workspace_fields(root: Path, user: dict[str, Any], work_dir: str,
                      worker_root: str, target_host: str, solver: str, mode: str) -> dict[str, str]:
    worker_root = worker_root.strip()
    real_aedt = solver == "ansys" and mode != "mock"
    if worker_root or real_aedt:
        allowed = worker_auth.configured_worker_ids()
        target = target_host.strip().casefold()
        nodes = [w for w in db.list_workers() if w["worker_id"] in allowed
                 and (not target or target in (w["hostname"].casefold(), w["worker_id"].casefold()))
                 and (not worker_root or worker_root in w["scratch_roots"])]
        if worker_root and not nodes:
            raise HTTPException(400, "计算节点没有提供此工作目录，请检查节点及目录选择")
        # No registered node yet: keep automatic jobs queued until a verified Worker arrives.
        if real_aedt and nodes and (worker_root or target or all(w["disk_volumes"] for w in nodes)):
            if not any(worker_root in w["ansys_tmp_roots"] if worker_root else w["ansys_tmp_roots"]
                       for w in nodes):
                raise HTTPException(400, "ANSYS 的 TMP 需要非系统盘，请选择其他节点目录或更新 Worker")
    master_dir, name = workspaces.prepare(root, user["user_id"], work_dir)
    return {"master_dir": master_dir, "work_dir": name, "worker_root": worker_root}


def _check_solver_access(user: dict[str, Any], solver: str, mode: str) -> None:
    if solver == "custom":
        if user["role"] != "admin" or os.getenv("JOBQUEUE_ALLOW_CUSTOM") != "1":
            raise HTTPException(403, "未获自定义命令执行权限")
        if mode == "mock":
            raise HTTPException(400, "自定义命令不支持模拟模式")


def _accept_input(jid: int, path: Path, manifest: dict[str, Any]) -> None:
    if not db.set_job_input_package(jid, str(path), manifest):
        # Cancellation can win while a large project is still being packaged.
        path.unlink(missing_ok=True)


def _purge_terminal_input(job: dict[str, Any]) -> None:
    if job["status"] not in db.TERMINAL_STATUSES or not job["input_zip_path"]:
        return
    # Never unlink an arbitrary path recorded by an old installation. A
    # concurrent Windows download can still have the staged file open.
    try:
        path = workspaces.job_folder(job) / "input.zip"
        if path == Path(job["input_zip_path"]):
            path.unlink(missing_ok=True)
    except (HTTPException, OSError):
        logging.getLogger(__name__).warning("暂存输入包清理失败，作业号 %s", job["job_id"], exc_info=True)


def _readable_job(job_id: int, user: dict[str, Any]) -> dict[str, Any]:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    _assert_job_owner_or_admin(job, user)
    return job


def _assert_job_owner_or_admin(job: dict[str, Any], current_user: dict[str, Any]) -> None:
    if current_user.get("role") == "admin":
        return
    if job.get("submit_user") == current_user.get("username"):
        return
    raise HTTPException(status_code=403, detail="无权操作他人仿真任务")


def _auth_response(content: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(content, status_code=status_code, headers={"Cache-Control": "no-store"})


def _auth_user(user: dict[str, Any]) -> dict[str, Any]:
    return {**user, "allow_custom": user["role"] == "admin" and os.getenv("JOBQUEUE_ALLOW_CUSTOM") == "1"}


def _clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        key=auth.SESSION_COOKIE_NAME, path="/", secure=auth.secure_cookie(request), httponly=True, samesite="lax",
    )


def _issue_session_response(
    request: Request,
    user_id: int,
    credentials_version: int,
    *,
    include_api_token: bool = False,
    reservation: db.PasswordAttemptReservation | None = None,
) -> JSONResponse:
    raw_token, token_hash = auth.generate_session_token()
    logged_user = db.record_user_login_and_session(
        user_id=user_id,
        credentials_version=credentials_version,
        token_hash=token_hash,
        user_agent=request.headers.get("user-agent", ""),
        include_api_token=include_api_token,
        reservation=reservation,
    )
    if logged_user is None:
        raise HTTPException(status_code=401, detail="账号凭据已更新，请重新登录")
    resp = _auth_response({"user": _auth_user(logged_user), "session_context": auth.session_context(token_hash)})
    resp.set_cookie(
        key=auth.SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        secure=auth.secure_cookie(request),
        samesite="lax",
        path="/",
    )
    return resp


# ---------------------------------------------------------------------------
# Authentication & User Management
# ---------------------------------------------------------------------------


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> Response:
    route_path = getattr(request.scope.get("route"), "path", request.url.path)
    if not route_path.startswith(("/api/auth/", "/api/users")):
        return await request_validation_exception_handler(request, exc)
    errors = [{key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()]
    return _auth_response({"detail": errors}, 422)


@app.exception_handler(db.AuthenticationChanged)
async def authentication_changed(_request: Request, _exc: db.AuthenticationChanged) -> JSONResponse:
    return _auth_response({"detail": "账号凭据已更新，请重新登录"}, 401)


@app.exception_handler(db.AdministratorRequired)
async def administrator_required(_request: Request, _exc: db.AdministratorRequired) -> JSONResponse:
    return _auth_response({"detail": "需要管理员权限"}, 403)


def _checked_new_password(password: SecretStr) -> str:
    raw_password = password.get_secret_value()
    error = auth.new_password_error(raw_password)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return raw_password


def _require_password_attempt(request: Request, scope: str, account: str) -> db.PasswordAttemptReservation:
    source = request.client.host if request.client else ""
    retry_after, reservation = db.reserve_password_attempt(scope, account.lower(), source)
    if retry_after:
        raise HTTPException(
            status_code=429,
            detail="尝试次数过多，请稍后再试",
            headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )
    return reservation


def _recheck_password(
    request: Request, current_user: dict[str, Any], password: SecretStr,
) -> tuple[int, db.PasswordAttemptReservation]:
    reservation = _require_password_attempt(request, "recheck", current_user["username"])
    row = db.get_user_auth_row(current_user["username"])
    if row is None or not auth.verify_password(password.get_secret_value(), row["password_hash"]):
        db.audit_password_failure("password_recheck_failed", current_user["user_id"])
        raise HTTPException(status_code=400, detail="当前密码不正确")
    return row["credentials_version"], reservation


@app.get("/api/auth/settings")
def api_auth_settings() -> JSONResponse:
    return _auth_response({
        "registration_enabled": auth.registration_enabled(),
        "min_password_length": auth.PASSWORD_MIN_LENGTH,
    })


@app.post("/api/auth/login")
def api_auth_login(req: LoginReq, request: Request) -> JSONResponse:
    auth.validate_browser_origin(request)
    username = req.username.strip()
    valid_username = auth.USERNAME_RE.fullmatch(username) is not None
    reservation = _require_password_attempt(request, "login", username if valid_username else "")
    row = db.get_user_auth_row(username) if valid_username else None
    stored_hash = row["password_hash"] if row is not None else auth.DUMMY_PASSWORD_HASH
    verified = auth.verify_password(req.password.get_secret_value(), stored_hash)
    if row is None or not verified:
        db.audit_password_failure("login_failed", row["user_id"] if row is not None else None)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not row["is_active"]:
        db.audit_password_failure("login_disabled", row["user_id"])
        raise HTTPException(status_code=403, detail="该账号已被管理员禁用")
    cli_login = (
        request.headers.get("x-jq-client") == "cli"
        and "origin" not in request.headers
        and "sec-fetch-site" not in request.headers
    )
    return _issue_session_response(
        request, row["user_id"], row["credentials_version"], include_api_token=cli_login, reservation=reservation,
    )


@app.post("/api/auth/register")
def api_auth_register(req: RegisterReq, request: Request) -> JSONResponse:
    auth.validate_browser_origin(request)
    if not auth.registration_enabled():
        raise HTTPException(status_code=403, detail="当前站点未开放注册，请联系管理员开通账号")
    username = req.username.strip()
    if not auth.USERNAME_RE.fullmatch(username):
        raise HTTPException(status_code=400, detail="用户名需为 2-32 位字母、数字、下划线或点/短横线")
    try:
        user = db.create_user(
            username=username,
            display_name=req.display_name.strip() or username,
            password_hash=auth.hash_password(_checked_new_password(req.password)),
            role="user",
            default_operator_host=req.default_operator_host.strip(),
        )
    except db.UsernameTaken as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _issue_session_response(request, user["user_id"], credentials_version=0)


@app.post("/api/auth/logout")
def api_auth_logout(request: Request) -> JSONResponse:
    credential = auth.request_credential(request)
    if credential is not None:
        if credential.kind == "cookie":
            auth.check_cookie_context(request, credential)
        if credential.kind != "api":
            db.delete_session(credential.value)
    resp = _auth_response({"ok": True})
    if credential is None or credential.kind == "cookie":
        _clear_session_cookie(resp, request)
    return resp


@app.get("/api/auth/me")
def api_auth_me(request: Request, current_user: dict[str, Any] = Depends(auth.require_user)) -> JSONResponse:
    credential = auth.require_credential(request)
    context = auth.session_context(credential.value) if credential.kind == "cookie" else None
    return _auth_response({"user": _auth_user(current_user), "session_context": context})


@app.post("/api/auth/profile")
def api_auth_profile(
    req: ProfileUpdateReq,
    request: Request,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> JSONResponse:
    updated = db.update_user_profile(
        auth.require_credential(request),
        display_name=req.display_name.strip() or current_user["username"],
        default_operator_host=req.default_operator_host.strip(),
    )
    assert updated is not None
    return _auth_response({"user": _auth_user(updated)})


@app.post("/api/auth/password")
def api_auth_password(
    req: PasswordChangeReq,
    request: Request,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> JSONResponse:
    credential = auth.require_credential(request)
    new_password = _checked_new_password(req.new_password)
    credentials_version, reservation = _recheck_password(request, current_user, req.current_password)
    db.update_user_password(credential, credentials_version, auth.hash_password(new_password), reservation)
    response = _auth_response({"ok": True})
    if credential.kind == "cookie":
        _clear_session_cookie(response, request)
    return response


@app.post("/api/auth/token/reveal")
def api_auth_reveal_token(
    req: TokenPasswordReq,
    request: Request,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> JSONResponse:
    credential = auth.require_credential(request)
    if credential.kind != "cookie":
        raise HTTPException(status_code=403, detail="请通过网页会话验证密码")
    credentials_version, reservation = _recheck_password(request, current_user, req.password)
    return _auth_response({"api_token": db.reveal_user_api_token(credential, credentials_version, reservation)})


@app.post("/api/auth/token/rotate")
def api_auth_rotate_token(
    request: Request,
    req: TokenPasswordReq | None = None,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> JSONResponse:
    credential = auth.require_credential(request)
    credentials_version = None
    reservation = None
    if credential.kind != "api":
        if req is None:
            raise HTTPException(status_code=400, detail="轮换令牌需要验证当前密码")
        credentials_version, reservation = _recheck_password(request, current_user, req.password)
    token = auth.generate_api_token()
    updated = db.rotate_user_api_token(
        credential, token, credentials_version=credentials_version, reservation=reservation,
    )
    assert updated is not None
    return _auth_response({"api_token": token, "user": _auth_user(updated)})


@app.get("/api/users")
def api_list_users(_admin: dict[str, Any] = Depends(auth.require_admin)) -> JSONResponse:
    return _auth_response({"users": db.list_users()})


@app.post("/api/users")
def api_admin_create_user(
    req: AdminCreateUserReq,
    request: Request,
    _admin: dict[str, Any] = Depends(auth.require_admin),
) -> JSONResponse:
    username = req.username.strip()
    if not auth.USERNAME_RE.fullmatch(username):
        raise HTTPException(status_code=400, detail="用户名需为 2-32 位字母、数字、下划线或点/短横线")
    role = req.role.strip().lower()
    if role not in ("admin", "user"):
        raise HTTPException(status_code=400, detail="角色必须是 admin 或 user")
    try:
        created = db.create_user(
            username=username,
            display_name=req.display_name.strip() or username,
            password_hash=auth.hash_password(_checked_new_password(req.password)),
            role=role,
            default_operator_host=req.default_operator_host.strip(),
            actor=auth.require_credential(request),
        )
    except db.UsernameTaken as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _auth_response({"user": created})


@app.patch("/api/users/{user_id}")
def api_admin_update_user(
    user_id: int,
    req: AdminUpdateUserReq,
    request: Request,
    admin_user: dict[str, Any] = Depends(auth.require_admin),
) -> JSONResponse:
    role_val: str | None = None
    if req.role is not None:
        role_val = req.role.strip().lower()
        if role_val not in ("admin", "user"):
            raise HTTPException(status_code=400, detail="角色必须是 admin 或 user")

    new_pw_hash: str | None = None
    if req.new_password is not None and req.new_password.get_secret_value():
        new_pw_hash = auth.hash_password(_checked_new_password(req.new_password))

    credential = auth.require_credential(request)
    try:
        updated = db.admin_update_user(
            user_id,
            actor=credential,
            role=role_val,
            is_active=req.is_active,
            display_name=req.display_name.strip() if req.display_name is not None else None,
            new_password_hash=new_pw_hash,
        )
    except db.AdministratorConflict as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="User not found")
    response = _auth_response({"user": updated})
    if new_pw_hash is not None and user_id == admin_user["user_id"] and credential.kind == "cookie":
        _clear_session_cookie(response, request)
    return response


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
    workers = _visible_workers(_user)
    url = _infer_master_url(request)
    return {
        "master_hostname": socket.gethostname(),
        "scheduler_protocol": 2,
        "lan_ips": lan_ips,
        "recommended_url": url,
        "request_base_url": url,
        "demo_root": str(projects.personal_directory(_user)),
        "master_roots": workspaces.options(),
        "workers": workers,
        "overview": db.get_cluster_overview(workers),
    }


def _visible_workers(user: dict[str, Any]) -> list[dict[str, Any]]:
    workers = db.list_workers()
    allowed = worker_auth.configured_worker_ids()
    minimum_protocol = 1 if worker_auth.allow_legacy_protocol() else 2
    for worker in workers:
        if worker["worker_id"] not in allowed or worker["protocol"] < minimum_protocol:
            worker["status"] = "OFFLINE"
            worker.update(disk_volumes=[], scratch_roots={}, ansys_tmp_roots=[], scratch_free_gb=0.0)
    if user["role"] != "admin":
        for worker in workers:
            worker.pop("scratch_root", None)
            worker.pop("last_cleanup_path", None)
            worker["solvers"] = {
                name: {key: info[key] for key in ("installed", "version", "mock_supported") if key in info}
                for name, info in worker["solvers"].items() if isinstance(info, dict)
            }
    return workers


@app.get("/api/fs/browse")
def api_fs_browse(
    path: str = Query(default=""),
    _user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    """Browse directories on the operator server to pick simulation project paths."""
    raw = path.strip()
    root = None
    if _user["role"] != "admin":
        try:
            root = projects.personal_directory(_user, create=True)
        except (ValueError, OSError) as exc:
            raise HTTPException(403, "个人工程目录不可用，请联系管理员") from exc
        raw = raw or str(root)
    if not raw:
        # Return quick shortcuts + Windows drive roots
        shortcuts = [
            {"name": "Demo 仿真测试库 (demo_projects)", "path": str(DEMO_ROOT)},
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
        resolved = projects.authorize(_user, raw, browse=True)
    except PermissionError as exc:
        raise HTTPException(403, "无权访问该目录") from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    dirs: list[dict[str, str]] = []
    files: list[dict[str, Any]] = []
    try:
        for entry in sorted(resolved.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith("."):
                continue
            try:
                info = storage.stat_without_links(entry)
            except (ValueError, OSError):
                continue
            if stat.S_ISDIR(info.st_mode):
                dirs.append({"name": entry.name, "path": str(entry)})
            elif stat.S_ISREG(info.st_mode):
                files.append({"name": entry.name, "size": info.st_size})
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=f"Permission denied: {resolved}") from exc

    parent = str(resolved.parent) if resolved.parent != resolved and resolved != root else ""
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
def api_worker_register(req: WorkerRegisterReq, request: Request,
                        authenticated_id: worker_auth.WorkerId) -> dict[str, Any]:
    worker_auth.require_matching_worker(authenticated_id, req.worker_id)
    worker_auth.require_protocol(req.protocol)
    payload = req.model_dump()
    if req.scratch_roots:
        payload["scratch_free_gb"] = max(req.scratch_roots.values())
    if not payload.get("ip_address") and request.client:
        payload["ip_address"] = request.client.host
    worker = db.upsert_worker_register(payload)
    return {"worker": worker}


@app.post("/api/workers/{worker_id}/heartbeat")
def api_worker_heartbeat(worker_id: str, req: WorkerHeartbeatReq, request: Request,
                         authenticated_id: worker_auth.WorkerId) -> dict[str, Any]:
    worker_auth.require_matching_worker(authenticated_id, worker_id)
    execution_id = worker_auth.execution_header(request)
    allow_legacy = worker_auth.allow_legacy_protocol()
    if (execution_id and req.job_id is None) or (req.job_id is not None and not execution_id and not allow_legacy):
        raise db.DispatchConflict("An execution heartbeat requires job_id and X-JobQueue-Execution-ID")
    payload = req.model_dump(exclude_unset=True)
    payload["execution_id"] = execution_id
    if req.scratch_free_gb is not None or "scratch_roots" in payload or "disk_volumes" in payload:
        # Include nested defaults, e.g. a disk with no work roots.
        payload["disk_volumes"] = [disk.model_dump() for disk in req.disk_volumes]
    if "scratch_roots" in payload:
        payload["scratch_free_gb"] = max(req.scratch_roots.values(), default=0.0)
    elif req.scratch_free_gb is not None:
        payload["scratch_roots"] = {}  # A legacy sample does not refresh per-directory values.
    if not payload.get("ip_address") and request.client:
        payload["ip_address"] = request.client.host
    result = db.update_worker_heartbeat(authenticated_id, payload, minimum_protocol=1 if allow_legacy else 2)
    if result is None:
        raise HTTPException(status_code=404, detail="Worker not registered; please re-register")
    worker, cancel_requested = result
    return {"worker": worker, "cancel_requested": cancel_requested}


@app.post("/api/workers/{worker_id}/lease")
def api_worker_lease(worker_id: str, authenticated_id: worker_auth.WorkerId,
                     req: LeaseReq | None = None) -> dict[str, Any]:
    worker_auth.require_matching_worker(authenticated_id, worker_id)
    protocol = req.protocol if req else 1
    worker_auth.require_protocol(protocol)
    try:
        job = db.lease_job_for_worker(
            authenticated_id, protocol,
            allowed_ids=worker_auth.configured_worker_ids(),
            minimum_protocol=1 if worker_auth.allow_legacy_protocol() else 2,
            allow_custom=os.environ.get("JOBQUEUE_ALLOW_CUSTOM") == "1",
        )
    except db.RegistrationRequired as exc:
        raise HTTPException(404, "Worker must re-register with this Master") from exc
    if job is not None and not (req and req.unlimited_runtime):
        # Pre-2.9 Workers kill the solver immediately on zero and use one hour
        # if the field is missing. Only their wire format needs a positive value.
        job["timeout_sec"] = (1 << 53) - 1
    return {"job": job}


@app.get("/api/workers")
def api_list_workers(_user: dict[str, Any] = Depends(auth.require_user)) -> dict[str, Any]:
    return {"workers": _visible_workers(_user)}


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
    _check_solver_access(current_user, solver, solver_mode)
    _validate_resources(solver, solver_mode, req.req_cores, req.req_ram_gb, req.target_host,
                        req.preferred_host, req.solver_version, req.extra_args)

    try:
        proj_dir = projects.authorize(current_user, req.operator_dir)
    except PermissionError as exc:
        raise HTTPException(403, "未获该工程目录的访问权限") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    entry_rel = req.entry_file.strip()
    if not entry_rel:
        raise HTTPException(status_code=400, detail="entry_file is required")
    if solver != "custom":
        try:
            entry_rel = storage.normalize_relative_path(entry_rel)
        except ValueError as exc:
            raise HTTPException(400, "无效的工程入口路径") from exc
    entry_path = (proj_dir / entry_rel).resolve()
    if not entry_path.is_relative_to(proj_dir):
        raise HTTPException(status_code=400, detail="entry_file escapes project directory")
    if solver != "custom" and not entry_path.is_file():
        raise HTTPException(status_code=400, detail=f"Entry file not found in {proj_dir}: {entry_rel}")

    job_name = req.job_name.strip() or f"{solver}_{Path(entry_rel).stem}"
    op_host = req.operator_host.strip() or current_user.get("default_operator_host") or socket.gethostname()
    workspace = _workspace_fields(workspaces.select_root(req.master_root), current_user,
                                  req.work_dir, req.worker_root, req.target_host, solver, solver_mode)

    job = db.create_job(
        **workspace,
        job_name=job_name,
        submit_user=current_user["username"],
        operator_host=op_host,
        operator_dir=str(proj_dir),
        submit_mode="server_path",
        writeback_user_id=current_user["user_id"],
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
    )
    jid = int(job["job_id"])
    input_zip = None
    try:
        input_zip = workspaces.job_folder(job, new=True) / "input.zip"
        manifest = storage.pack_directory_to_zip(proj_dir, input_zip)
        _accept_input(jid, input_zip, manifest)
    except Exception as exc:
        db.fail_input_package(jid, str(exc))
        if input_zip is not None:
            input_zip.unlink(missing_ok=True)
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, OSError):
            raise workspaces.disk_error(exc) from exc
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

    try:
        workspace = projects.personal_directory(current_user, create=True)
        proj_dir, entry_file, extra_args, job_name = demo_templates.create_demo_project(
            solver, workspace.name, root=workspace.parent,
        )
    except (ValueError, OSError) as exc:
        raise HTTPException(400, "无法创建演示工程，请检查个人工程目录") from exc
    sub_req = SubmitPathReq(
        master_root=req.master_root, worker_root=req.worker_root, work_dir=req.work_dir,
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


def _save_upload(archive: UploadFile, target: Path) -> None:
    if archive.size is not None and archive.size > storage.MAX_ARCHIVE_BYTES:
        raise ValueError("ZIP 超过大小限制")
    with target.open("wb") as stream:
        while chunk := archive.file.read(1024 * 1024):
            if stream.tell() + len(chunk) > storage.MAX_ARCHIVE_BYTES:
                raise ValueError("ZIP 超过大小限制")
            stream.write(chunk)


@uploads.post("/api/jobs/submit_upload")
async def api_submit_upload(
    request: Request,
    current_user: dict[str, Any] = Depends(auth.require_user),
    master_root: str = Query(default="", description="主控工作根目录，上传文件之前选盘"),
    worker_root: str = Form(default=""),
    work_dir: str = Form(default=""),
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
    relative_paths: str = Form(default="[]"),
    archive: UploadFile | None = File(default=None),
    files: list[UploadFile] = File(default=[]),
) -> dict[str, Any]:
    solver_l = solver.lower().strip()
    queue_l = queue.lower().strip()
    mode_l = solver_mode.lower().strip()
    ret_l = return_mode.lower().strip()
    _validate_job_params(solver_l, queue_l, mode_l, ret_l)
    _check_solver_access(current_user, solver_l, mode_l)
    upload_mode = submit_mode.strip() or "upload"
    if upload_mode not in {"upload", "web_upload", "cli_upload"}:
        raise HTTPException(400, "上传任务不能指定主控目录写回")
    _validate_resources(solver_l, mode_l, req_cores, req_ram_gb, target_host,
                        preferred_host, solver_version, extra_args)

    if not (archive or files) or (archive and files):
        raise HTTPException(status_code=400, detail="Provide either archive (.zip) or uploaded project files.")
    if sum(f.size or 0 for f in files) > storage.MAX_ARCHIVE_UNCOMPRESSED_BYTES:
        raise HTTPException(413, "上传文件总大小超过限制")

    entry_norm = entry_file.strip().replace("\\", "/")
    if not entry_norm:
        raise HTTPException(status_code=400, detail="entry_file is required")
    if solver_l != "custom":
        try:
            entry_norm = storage.normalize_relative_path(entry_norm)
        except ValueError as exc:
            raise HTTPException(400, "无效的工程入口路径") from exc

    effective_name = job_name.strip() or f"{solver_l}_{Path(entry_norm).stem}"
    if (await request.form()).get("master_root", master_root) != master_root:
        raise HTTPException(400, "请通过 URL 查询参数 master_root 选择主控目录，以便上传前完成选盘")
    workspace = await asyncio.to_thread(_workspace_fields, request.state.upload_root, current_user,
                                        work_dir, worker_root, target_host, solver_l, mode_l)
    job = db.create_job(
        **workspace,
        job_name=effective_name,
        submit_user=current_user["username"],
        operator_host=operator_host.strip() or current_user.get("default_operator_host") or "remote-operator",
        operator_dir=operator_dir.strip(),
        submit_mode=upload_mode,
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
    )
    jid = int(job["job_id"])
    input_zip = None
    try:
        input_zip = workspaces.job_folder(job, new=True) / "input.zip"
        if archive is not None:
            # Read the per-request spool directly. Large ZIPs need only one temporary copy.
            manifest = await asyncio.to_thread(storage.sanitize_uploaded_zip_and_manifest, archive.file, input_zip)
        else:
            rel_list = json.loads(relative_paths)
            if not isinstance(rel_list, list) or (rel_list and len(rel_list) != len(files)):
                raise ValueError("上传文件与路径清单不一致")
            items = []
            for idx, up in enumerate(files):
                rel = rel_list[idx] if idx < len(rel_list) and rel_list[idx] else (up.filename or f"file_{idx}")
                if not isinstance(rel, str):
                    raise ValueError("无效的工程文件路径")
                items.append((rel, up.file))
            manifest = await asyncio.to_thread(storage.pack_uploaded_files_to_zip, items, input_zip)
        _accept_input(jid, input_zip, manifest)
    except Exception as exc:
        db.fail_input_package(jid, str(exc))
        if input_zip is not None:
            input_zip.unlink(missing_ok=True)
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, OSError):
            raise workspaces.disk_error(exc) from exc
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
    summary: bool = False,
    _user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    if _user["role"] != "admin":
        if submit_user and submit_user != _user["username"]:
            return {"jobs": []}
        submit_user = _user["username"]
    jobs = db.list_jobs(submit_user=submit_user, status=status, solver=solver, limit=limit,
                        job_name=job_name, summary=summary)
    return {"jobs": jobs}


@app.get("/api/jobs/{job_id}")
def api_job_detail(
    job_id: int,
    _user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    job = _readable_job(job_id, _user)
    events = db.get_job_events(job_id)
    return {"job": job, "events": events}


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel_job(
    job_id: int,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    _readable_job(job_id, current_user)
    job = db.cancel_job(job_id)
    if job:
        _purge_terminal_input(job)
    if job and "STAGE_OUT" in (job["status"], job["reconcile_from"]):
        raise HTTPException(status_code=409, detail="求解已结束，正在写回结果，无法再终止")
    return {"job": job}


@app.get("/api/jobs/{job_id}/input.zip")
def api_download_input_zip(job_id: int, worker_id: worker_auth.WorkerId,
                           execution_id: worker_auth.ExecutionId) -> FileResponse:
    path = db.input_for_execution(job_id, execution_id, worker_id=worker_id)
    if path is None:
        raise HTTPException(status_code=404, detail="Job not found")
    p = Path(path)
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Input archive missing")
    return FileResponse(str(p), media_type="application/zip", filename=f"job_{job_id}_input.zip")


@app.post("/api/jobs/{job_id}/started")
def api_job_started(job_id: int, req: JobStartedReq, worker_id: worker_auth.WorkerId,
                    execution_id: worker_auth.ExecutionId) -> dict[str, Any]:
    worker_auth.require_matching_worker(worker_id, req.worker_id)
    try:
        job = db.mark_job_started(job_id, worker_id, execution_id,
                                  allow_custom=os.environ.get("JOBQUEUE_ALLOW_CUSTOM") == "1")
    except db.CustomCommandsDisabled as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job": job}


@app.post("/api/jobs/{job_id}/release")
def api_job_release(job_id: int, req: ReleaseReq, worker_id: worker_auth.WorkerId,
                    execution_id: worker_auth.ExecutionId) -> dict[str, Any]:
    worker_auth.require_matching_worker(worker_id, req.worker_id)
    job = db.release_before_start(job_id, execution_id, worker_id, req.reason,
                                  req.free_ram_gb, req.scratch_free_gb, req.scratch_root)
    if job is None:
        raise HTTPException(404, "Job not found")
    _purge_terminal_input(job)
    return {"job": job}


@app.post("/api/jobs/{job_id}/resolve")
def api_job_resolve(job_id: int, req: ResolveReq,
                    admin: dict[str, Any] = Depends(auth.require_admin)) -> dict[str, Any]:
    if not req.confirmed_stopped or req.action not in ("requeue", "fail"):
        raise HTTPException(400, "请确认原执行已停止并指定处理方式")
    job = db.resolve_execution(job_id, req.action, req.reconcile_at, admin["username"])
    if job is None:
        raise HTTPException(404, "Job not found")
    _purge_terminal_input(job)
    return {"job": job}


@app.post("/api/jobs/{job_id}/logs")
def api_append_logs(job_id: int, req: JobLogBatchReq, worker_id: worker_auth.WorkerId,
                    execution_id: worker_auth.ExecutionId) -> dict[str, Any]:
    res = db.append_job_logs(job_id, req.lines, execution_id, worker_id=worker_id)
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
    job = _readable_job(job_id, _user)
    logs = db.get_job_logs(job_id, after_id=after_id, limit=limit)
    return {
        "job_id": job_id,
        "status": job["status"],
        "cancel_requested": job["cancel_requested"],
        "logs": logs,
        "last_id": logs[-1]["id"] if logs else after_id,
    }


@uploads.post("/api/jobs/{job_id}/result")
async def api_upload_result(job_id: int, worker_id: worker_auth.WorkerId, execution_id: worker_auth.ExecutionId,
                            archive: UploadFile = File(...)) -> dict[str, Any]:
    # Recheck ownership after the potentially long upload.
    job = await asyncio.to_thread(workspaces.result_job, job_id, worker_id, execution_id)
    staging = workspaces.job_folder(job)
    result_zip = staging / "result.zip"
    # Keep concurrent/stale uploads separate until the winning attempt has
    # atomically entered STAGE_OUT. Never use a client identifier as a path.
    with tempfile.NamedTemporaryFile(dir=staging, suffix=".part", delete=False) as out:
        tmp_zip = Path(out.name)
    try:
        try:
            await asyncio.to_thread(_save_upload, archive, tmp_zip)
            files_meta = await asyncio.to_thread(storage.list_zip_files, tmp_zip)
        except (zipfile.BadZipFile, ValueError, NotImplementedError) as exc:
            if via_receipt.applies(job):
                raise HTTPException(400, via_receipt.invalid("archive", "无法读取 result.zip 文件清单")) from exc
            raise HTTPException(400, "无效或超限的结果 ZIP") from exc
        if not db.begin_result_writeback(job_id, execution_id, worker_id=worker_id):
            raise HTTPException(status_code=409, detail="Job no longer accepts results")
        tmp_zip.replace(result_zip)
    finally:
        tmp_zip.unlink(missing_ok=True)

    return_status = "READY_FOR_DOWNLOAD"
    writeback_detail = ""

    # If submitted from a local operator server directory on the master host, write outputs back automatically!
    if job["submit_mode"] == "server_path" and job["operator_dir"]:
        try:
            op_dir = projects.writeback_directory(job)
            extracted = await asyncio.to_thread(storage.inspect_and_extract_zip_safely, result_zip, op_dir)
            return_status = "WRITTEN_BACK"
            writeback_detail = f"Extracted {len(extracted)} files into {op_dir}"
        except Exception as exc:
            return_status = "WRITEBACK_FAILED"
            writeback_detail = f"Auto write-back error: {exc}"

    updated = db.set_job_result_archive(
        job_id, str(result_zip), files_meta, return_status, writeback_detail, execution_id, worker_id=worker_id,
    )
    return {"job": updated, "returned_files": files_meta}


@app.post("/api/jobs/{job_id}/complete")
def api_complete_job(job_id: int, req: JobCompleteReq, worker_id: worker_auth.WorkerId,
                     execution_id: worker_auth.ExecutionId) -> dict[str, Any]:
    worker_auth.require_matching_worker(worker_id, req.worker_id)
    status_upper = req.status.upper().strip()
    if status_upper not in ("SUCCEEDED", "FAILED", "CANCELLED"):
        raise HTTPException(status_code=400, detail="status must be SUCCEEDED, FAILED, or CANCELLED")

    job = db.complete_job(
        job_id,
        worker_id=worker_id,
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

    _purge_terminal_input(job)
    return {"job": job}


@app.get("/api/jobs/{job_id}/result.zip")
def api_download_result_zip(
    job_id: int,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> FileResponse:
    job = _readable_job(job_id, current_user)
    p = Path(job["result_zip_path"])
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Result archive not available")
    return FileResponse(str(p), media_type="application/zip", filename=f"job_{job_id}_result.zip")


@app.get("/api/jobs/{job_id}/files/{file_path:path}")
def api_preview_result_file(
    job_id: int,
    file_path: str,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    job = _readable_job(job_id, current_user)
    p = Path(job["result_zip_path"])
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Result archive not available")
    try:
        return storage.read_zip_text_preview(p, file_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, zipfile.BadZipFile, NotImplementedError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/ack_return")
def api_ack_return(
    job_id: int,
    req: JobAckReturnReq,
    current_user: dict[str, Any] = Depends(auth.require_user),
) -> dict[str, Any]:
    job = _readable_job(job_id, current_user)
    if job["status"] not in db.TERMINAL_STATUSES:
        raise HTTPException(409, "作业尚未结束，暂不能确认收件")
    if not job["result_zip_path"]:
        raise HTTPException(404, "结果包不可用")
    if req.purge_staging:
        path = workspaces.job_folder(job) / "result.zip"
        if Path(job["result_zip_path"]) != path:
            raise HTTPException(409, "旧结果路径不在当前暂存区，无法自动清理")
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise HTTPException(409, "结果包正在使用或无法清理，请稍后再试") from exc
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
    data = bootstrap.build_cli_kit_zip(master_url)
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=jobqueue_cli_kit.zip"},
    )


@app.get("/api/bootstrap/install_worker.ps1")
def api_install_worker_ps1(request: Request) -> PlainTextResponse:
    master_url = _infer_master_url(request)
    try:
        script = bootstrap.build_install_worker_ps1(master_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PlainTextResponse(content=script, media_type="text/plain; charset=utf-8")


@app.get("/api/bootstrap/worker.py")
def api_bootstrap_worker_py() -> PlainTextResponse:
    return PlainTextResponse(content=WORKER_SCRIPT_PATH.read_text(encoding="utf-8"), media_type="text/plain; charset=utf-8")


app.include_router(uploads)
