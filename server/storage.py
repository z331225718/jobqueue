"""Safe archive packing, ZipSlip-safe extraction, and operator path helpers."""

from __future__ import annotations

import hashlib
import os
import zipfile
from pathlib import Path
from typing import Iterable

SKIP_DIR_NAMES = {".git", "__pycache__", ".venv", "node_modules"}
SKIP_FILE_PREFIXES = ("_jobqueue_",)
SKIP_FILE_NAMES = {"_aedt_batch.log"}
SKIP_FILE_SUFFIXES = (".lock", ".lck", ".aedt.q")


def _should_skip_input_file(fname: str) -> bool:
    low = fname.lower()
    return (
        fname.startswith(SKIP_FILE_PREFIXES)
        or low in SKIP_FILE_NAMES
        or low.endswith(SKIP_FILE_SUFFIXES)
    )

# System directories that must never be exposed or overwritten as operator simulation workspaces.
BLOCKED_ROOTS_WIN = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def validate_operator_path(path_str: str, *, allow_create: bool = False) -> Path:
    """Resolve and validate an operator simulation directory path."""
    raw = (path_str or "").strip()
    if not raw:
        raise ValueError("Operator project directory cannot be empty.")

    target = Path(raw).expanduser().resolve()
    norm_lower = str(target).lower().rstrip("\\/")
    for blocked in BLOCKED_ROOTS_WIN:
        if norm_lower == blocked or norm_lower.startswith(blocked + "\\"):
            raise ValueError(f"Refusing protected system directory: {target}")

    if not target.exists():
        if allow_create:
            target.mkdir(parents=True, exist_ok=True)
        else:
            raise FileNotFoundError(f"Directory does not exist: {target}")
    if not target.is_dir():
        raise NotADirectoryError(f"Path is not a directory: {target}")
    return target


def pack_directory_to_zip(src_dir: Path, dst_zip: Path) -> dict[str, dict[str, object]]:
    """Zip all project files under src_dir and return an input manifest keyed by POSIX relpath."""
    src_root = src_dir.resolve()
    dst_zip.parent.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, dict[str, object]] = {}

    with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(src_root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIR_NAMES)
            for fname in sorted(filenames):
                if _should_skip_input_file(fname):
                    continue
                full_path = Path(dirpath) / fname
                rel_posix = full_path.relative_to(src_root).as_posix()
                zf.write(full_path, arcname=rel_posix)
                manifest[rel_posix] = {
                    "size": full_path.stat().st_size,
                    "sha256": _sha256_file(full_path),
                }
    return manifest


def normalize_relative_path(raw_rel: str) -> str:
    """Validate and normalize an uploaded relative file path to safe POSIX form."""
    cleaned = raw_rel.replace("\\", "/").lstrip("/")
    if not cleaned:
        raise ValueError("Empty relative path in upload.")
    if ":" in cleaned.split("/")[0]:
        raise ValueError(f"Drive prefix not allowed in relative path: {raw_rel}")
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Unsafe relative path: {raw_rel}")
    return "/".join(parts)


def pack_uploaded_files_to_zip(
    files_with_relpaths: Iterable[tuple[str, bytes]],
    dst_zip: Path,
) -> dict[str, dict[str, object]]:
    """Pack in-memory uploaded files into dst_zip and return input manifest."""
    items: list[tuple[str, bytes]] = []
    for rel, data in files_with_relpaths:
        norm = normalize_relative_path(rel)
        items.append((norm, data))

    if not items:
        raise ValueError("No files provided in upload.")

    # If all webkitdirectory paths share a single top-level directory, strip that wrapper
    # so the entry file sits cleanly at workspace root (just like zipping the folder contents).
    first_segments = {p.split("/")[0] for p, _ in items if "/" in p}
    all_have_slash = all("/" in p for p, _ in items)
    if all_have_slash and len(first_segments) == 1:
        items = [(p.split("/", 1)[1], data) for p, data in items]

    dst_zip.parent.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, dict[str, object]] = {}
    with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_posix, data in items:
            if _should_skip_input_file(Path(rel_posix).name):
                continue
            zf.writestr(rel_posix, data)
            manifest[rel_posix] = {
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
    return manifest


def sanitize_uploaded_zip_and_manifest(
    raw_zip_path: Path,
    dst_zip: Path,
) -> dict[str, dict[str, object]]:
    """Validate an uploaded .zip for ZipSlip, strip wrapper if needed, and compute input manifest."""
    entries: list[tuple[str, bytes]] = []
    with zipfile.ZipFile(raw_zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            norm = normalize_relative_path(info.filename)
            entries.append((norm, zf.read(info.filename)))
    return pack_uploaded_files_to_zip(entries, dst_zip)


def list_zip_files(zip_path: Path) -> list[dict[str, object]]:
    """Return metadata for every file inside a zip archive without extracting."""
    if not zip_path.exists():
        return []
    result: list[dict[str, object]] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in sorted(zf.infolist(), key=lambda i: i.filename):
            if info.is_dir():
                continue
            try:
                rel = normalize_relative_path(info.filename)
            except ValueError:
                continue
            result.append({"path": rel, "size": info.file_size})
    return result


def read_zip_text_preview(zip_path: Path, rel_path: str, max_bytes: int = 262144) -> dict[str, object]:
    """Read a text preview of a file inside a zip archive."""
    norm = normalize_relative_path(rel_path)
    with zipfile.ZipFile(zip_path, "r") as zf:
        matched = None
        for info in zf.infolist():
            if info.is_dir():
                continue
            try:
                if normalize_relative_path(info.filename) == norm:
                    matched = info
                    break
            except ValueError:
                continue
        if matched is None:
            raise FileNotFoundError(f"File not found in archive: {norm}")
        raw = zf.read(matched.filename)
        truncated = len(raw) > max_bytes
        sample = raw[:max_bytes]
        try:
            text = sample.decode("utf-8")
            is_binary = "\x00" in text
        except UnicodeDecodeError:
            try:
                text = sample.decode("gb18030")
                is_binary = "\x00" in text
            except UnicodeDecodeError:
                text = ""
                is_binary = True
        return {
            "path": norm,
            "size": matched.file_size,
            "truncated": truncated,
            "is_binary": is_binary,
            "content": "[Binary file — download result.zip to inspect]" if is_binary else text,
        }


def inspect_and_extract_zip_safely(zip_path: Path, target_dir: Path) -> list[dict[str, object]]:
    """Extract zip_path into target_dir with strict ZipSlip path containment checks."""
    dest_root = validate_operator_path(str(target_dir), allow_create=True)
    extracted: list[dict[str, object]] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = normalize_relative_path(info.filename)
            out_path = (dest_root / rel).resolve()
            if not out_path.is_relative_to(dest_root):
                raise ValueError(f"ZipSlip path traversal blocked: {info.filename}")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, out_path.open("wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    dst.write(chunk)
            extracted.append({"path": rel, "size": info.file_size})
    return extracted
