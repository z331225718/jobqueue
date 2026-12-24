"""Authorize operator paths before browsing, packaging, and publishing results."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import config, db, storage, workspaces


def project_root() -> Path:
    setting = os.environ.get("JOBQUEUE_PROJECT_ROOT", "").strip()
    root = Path(setting).expanduser() if setting else config.DEMO_ROOT / "users"
    if not root.is_absolute():
        raise ValueError("JOBQUEUE_PROJECT_ROOT 必须是绝对路径")
    return root


def personal_directory(user: dict[str, Any], *, create: bool = False) -> Path:
    root = project_root()
    target = root / f"u{int(user['user_id'])}"
    if create:
        _reject_internal(target.resolve())
        storage.validate_operator_path(root, allow_create=True)
        return storage.validate_path_under_root(target, root, allow_create=True)
    return target


def _reject_internal(path: Path) -> None:
    # A project must never contain the database, staged ZIPs, or the application
    # itself. The built-in demo library lives inside the installation tree.
    for protected in (config.DATA_DIR, config.STAGING_DIR, config.DB_PATH, *workspaces.roots()):
        if path.is_relative_to(protected) or protected.is_relative_to(path):
            raise PermissionError("不能将主控数据或暂存区用作工程目录")
    if config.BASE_DIR.is_relative_to(path) or (
        path.is_relative_to(config.BASE_DIR) and not path.is_relative_to(config.BASE_DIR / "demo_projects")
    ):
        raise PermissionError("不能将主控程序目录用作工程目录")


def authorize(user: dict[str, Any], raw: str, *, browse: bool = False) -> Path:
    if user["role"] == "admin":
        path = storage.validate_operator_path(raw)
        if browse:
            return path
    else:
        root = personal_directory(user)
        try:
            path = storage.validate_path_under_root(raw, root)
        except (OSError, ValueError) as exc:
            raise PermissionError("请在本账号的主控工程目录内选择项目") from exc
    _reject_internal(path)
    return path


def writeback_directory(job: dict[str, Any]) -> Path:
    # Older releases accepted an arbitrary submission mode from file uploads.
    # Only new, server-authorized submissions carry a writeback owner.
    user = db.get_user_auth_row(job["submit_user"])
    if not user or not user["is_active"] or user["user_id"] != job.get("writeback_user_id"):
        raise PermissionError("该作业未获目录写回授权，结果仅可下载")
    path = authorize(user, job["operator_dir"])
    if path != Path(job["operator_dir"]):
        raise PermissionError("工程目录已改变，请下载结果包")
    return path
