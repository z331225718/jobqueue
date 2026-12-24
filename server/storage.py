"""Bounded archive handling and filesystem checks for Master projects."""

from __future__ import annotations

import codecs
import hashlib
import io
import os
import re
import stat
import tempfile
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

SKIP_DIR_NAMES = {".git", "__pycache__", ".venv", "node_modules"}
SKIP_FILE_PREFIXES = ("_jobqueue_",)
SKIP_FILE_NAMES = {"_aedt_batch.log", "cli_config.json"}
SKIP_FILE_SUFFIXES = (".lock", ".lck", ".aedt.q")

MAX_ARCHIVE_BYTES = 16 * 1024**3
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 64 * 1024**3
MAX_ARCHIVE_ENTRIES = 100_000
MAX_PREVIEW_BYTES = 256 * 1024
_MAX_ZIP_METADATA_BYTES = 32 * 1024**2
_CHUNK_SIZE = 64 * 1024
_ZIP_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)

_WINDOWS_INVALID_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_WINDOWS_RESERVED = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", re.I)

BLOCKED_ROOTS_WIN = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
)


def _should_skip_input_file(fname: str) -> bool:
    low = fname.lower()
    return low.startswith(SKIP_FILE_PREFIXES) or low in SKIP_FILE_NAMES or low.endswith(SKIP_FILE_SUFFIXES)


def stat_without_links(path: Path) -> os.stat_result:
    """Inspect an entry in a checked directory without following links."""
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)):
        raise ValueError(f"Links and reparse points are not allowed: {path}")
    return info


def _invalid_windows_part(part: str) -> bool:
    return (
        part.endswith((" ", "."))
        or _WINDOWS_INVALID_CHARS.search(part) is not None
        or _WINDOWS_RESERVED.fullmatch(part.split(".", 1)[0].rstrip()) is not None
        or len(part.encode("utf-16-le", errors="surrogatepass")) > 510
    )


def _absolute_path(path: str | Path) -> Path:
    raw = path.strip() if isinstance(path, str) else str(path)
    if not raw:
        raise ValueError("Operator project directory cannot be empty.")
    target = Path(raw).expanduser()
    if ".." in target.parts:
        raise ValueError(f"Parent path components are not allowed: {raw}")
    if os.name == "nt":
        if (target.drive.startswith(("\\\\?\\", "\\\\.\\"))
                or ((target.drive or target.root) and not target.is_absolute())
                or any(_invalid_windows_part(part) for part in target.parts if part != target.anchor)):
            raise ValueError(f"Unsafe Windows path: {raw}")
    return target.absolute()


def _reject_system_directory(path: Path) -> None:
    norm = str(path).lower().rstrip("\\/")
    if any(norm == root or norm.startswith(root + "\\") for root in BLOCKED_ROOTS_WIN):
        raise ValueError(f"Refusing protected system directory: {path}")


def _check_directory(
    path: Path, *, allow_create: bool = False, created: list[Path] | None = None,
) -> None:
    for part in (*reversed(path.parents), path):
        try:
            info = stat_without_links(part)
        except FileNotFoundError:
            if not allow_create:
                raise
            try:
                part.mkdir()
            except FileExistsError:
                pass
            else:
                if created is not None:
                    created.append(part)
            info = stat_without_links(part)
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(f"Path is not a directory: {part}")


def validate_operator_path(path_str: str | Path, *, allow_create: bool = False) -> Path:
    """Resolve an operator directory after inspecting every path component."""
    target = _absolute_path(path_str)
    _reject_system_directory(target)
    # Resolve existing components only after inspecting them, including before
    # creating a new directory through an existing Windows short-name alias.
    try:
        _check_directory(target)
    except FileNotFoundError:
        if not allow_create:
            raise
        _reject_system_directory(target.resolve())
        _check_directory(target, allow_create=True)
    target = target.resolve(strict=True)
    _reject_system_directory(target)
    return target


def validate_path_under_root(
    path: str | Path, root: str | Path, *, allow_create: bool = False,
) -> Path:
    """Resolve a directory under an existing, link-free authorization root."""
    candidate = _absolute_path(path)
    configured_root = _absolute_path(root)
    authorized_root = validate_operator_path(configured_root)
    for prefix in (configured_root, authorized_root):
        if candidate.is_relative_to(prefix):
            break
    else:
        raise ValueError(f"Directory is outside its authorized root: {candidate}")
    relative = candidate.relative_to(prefix)
    target = validate_operator_path(authorized_root / relative, allow_create=allow_create)
    if not target.is_relative_to(authorized_root):
        raise ValueError(f"Directory is outside its authorized root: {target}")
    return target


def normalize_relative_path(raw_rel: str) -> str:
    """Normalize a portable relative file path safe to use on Windows."""
    cleaned = raw_rel.replace("\\", "/")
    parts = [part for part in cleaned.split("/") if part not in ("", ".")]
    if (not parts or cleaned.startswith("/") or cleaned.endswith(("/", "/."))
            or any(_invalid_windows_part(part) for part in parts)):
        raise ValueError(f"Unsafe relative path: {raw_rel!r}")
    return "/".join(parts)


@dataclass(slots=True)
class _ArchiveName:
    name: str
    index: int
    directory: bool
    explicit: bool


class _ArchiveNames:
    """Detect duplicates and file/directory conflicts, including implicit directories."""

    def __init__(self) -> None:
        self.names: dict[tuple[int, str], _ArchiveName] = {}

    def add(self, path: str, *, directory: bool = False) -> None:
        parts = path.split("/")
        parent = 0
        for index, part in enumerate(parts):
            explicit = index == len(parts) - 1
            is_directory = directory or not explicit
            key = (parent, part.upper())
            name = self.names.get(key)
            if name is None:
                if len(self.names) >= MAX_ARCHIVE_ENTRIES:
                    raise ValueError(f"Project exceeds the {MAX_ARCHIVE_ENTRIES} archive entry limit.")
                name = _ArchiveName(part, len(self.names) + 1, is_directory, explicit)
                self.names[key] = name
            elif name.name != part or name.directory != is_directory or (explicit and name.explicit):
                raise ValueError(f"Conflicting archive path: {path!r}")
            if explicit:
                name.explicit = True
            parent = name.index


class _BoundedZipReader(io.BufferedReader):
    def read(self, size: int = -1, /) -> bytes:
        # ZipFile reads the whole central directory during construction.
        if size < 0:
            data = super().read(_MAX_ZIP_METADATA_BYTES + 1)
            if len(data) <= _MAX_ZIP_METADATA_BYTES:
                return data
        elif size <= _MAX_ZIP_METADATA_BYTES:
            return super().read(size)
        raise ValueError("ZIP central directory exceeds the metadata size limit.")


@contextmanager
def _open_zip(path: Path) -> Iterator[zipfile.ZipFile]:
    path = _absolute_path(path)
    _check_directory(path.parent)
    expected = stat_without_links(path)
    with _open_regular_file(path, expected) as source, _open_zip_stream(source) as archive:
        yield archive


@contextmanager
def _open_zip_stream(source: BinaryIO) -> Iterator[zipfile.ZipFile]:
    """Validate an already-open upload without copying it into another temporary ZIP."""
    if source.seek(0, os.SEEK_END) > MAX_ARCHIVE_BYTES:
        raise ValueError(f"ZIP file exceeds the {MAX_ARCHIVE_BYTES}-byte archive limit.")
    source.seek(0)
    stream = _BoundedZipReader(source)
    try:
        with zipfile.ZipFile(stream) as archive:
            yield archive
    finally:
        stream.detach()  # The caller owns the underlying file.


def _zip_member_path(info: zipfile.ZipInfo) -> tuple[str, bool]:
    original = info.orig_filename.replace("\\", "/")
    filename = info.filename.replace("\\", "/")
    directory = filename.endswith("/")
    if original.endswith("/") != directory:
        raise ValueError(f"Conflicting ZIP entry names: {original!r}")
    rel = normalize_relative_path(filename.removesuffix("/"))
    if original != filename:
        normalize_relative_path(original.removesuffix("/"))
    return rel, directory


def _check_zip_member(info: zipfile.ZipInfo, *, directory: bool) -> None:
    kind = stat.S_IFMT(info.external_attr >> 16)
    if (kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
            or info.external_attr & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DEVICE)
            or (not directory and info.external_attr & stat.FILE_ATTRIBUTE_DIRECTORY)):
        raise ValueError(f"ZIP entry is not a regular file or directory: {info.orig_filename!r}")
    if info.flag_bits & (1 | 0x20 | 0x40 | 0x2000) or info.compress_type not in _ZIP_COMPRESSION:
        raise ValueError(f"Unsupported ZIP compression or encryption: {info.orig_filename!r}")
    if ((directory and info.file_size)
            or (info.compress_type == zipfile.ZIP_STORED and info.file_size != info.compress_size)):
        raise zipfile.BadZipFile(f"Inconsistent ZIP entry size: {info.orig_filename!r}")


def _inspect_zip(archive: zipfile.ZipFile) -> list[tuple[str, zipfile.ZipInfo]]:
    infos = archive.infolist()
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise ValueError(f"ZIP exceeds the {MAX_ARCHIVE_ENTRIES} archive entry limit.")
    names = _ArchiveNames()
    offsets: set[int] = set()
    files = []
    total = 0
    for info in infos:
        rel, directory = _zip_member_path(info)
        _check_zip_member(info, directory=directory)
        names.add(rel, directory=directory)
        if info.header_offset < 0 or info.header_offset in offsets:
            raise zipfile.BadZipFile(f"Overlapping ZIP entry: {info.orig_filename!r}")
        offsets.add(info.header_offset)
        total += info.file_size
        if total > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
            raise ValueError("ZIP exceeds the uncompressed size limit.")
        if not directory:
            files.append((rel, info))
    return files


def _copy_stream(
    source: BinaryIO, target: BinaryIO, limit: int, *, sha256: bool = False,
) -> tuple[int, str]:
    digest = hashlib.sha256() if sha256 else None
    size = 0
    while chunk := source.read(min(_CHUNK_SIZE, limit - size + 1)):
        size += len(chunk)
        if size > limit:
            raise ValueError("File data exceeds the uncompressed size limit.")
        target.write(chunk)
        if digest is not None:
            digest.update(chunk)
    return size, digest.hexdigest() if digest is not None else ""


@contextmanager
def _open_regular_file(path: Path, expected: os.stat_result) -> Iterator[BinaryIO]:
    if not stat.S_ISREG(expected.st_mode):
        raise ValueError(f"Path is not a regular file: {path}")
    _check_directory(path.parent)
    if not os.path.samestat(stat_without_links(path), expected):
        raise ValueError(f"Project file changed during processing: {path}")
    flags = (
        os.O_RDONLY | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(os.open(path, flags), "rb", buffering=0) as source:
        _check_directory(path.parent)
        actual = os.fstat(source.fileno())
        if (not stat.S_ISREG(actual.st_mode)
                or not os.path.samestat(actual, expected)
                or not os.path.samestat(actual, stat_without_links(path))):
            raise ValueError(f"Project file changed during processing: {path}")
        yield source


def _reserve_temporary_file(directory: Path, paths: dict[Path, os.stat_result]) -> BinaryIO:
    stream = tempfile.NamedTemporaryFile(dir=directory, prefix="_jobqueue_", suffix=".part", delete=False)
    try:
        path = Path(stream.name)
        expected = os.fstat(stream.fileno())
        paths[path] = expected
        _check_directory(directory)
        if not os.path.samestat(stat_without_links(path), expected):
            raise ValueError(f"Temporary file changed during processing: {path}")
    except BaseException:
        stream.close()
        raise
    return stream


def _remove_temporaries(paths: dict[Path, os.stat_result]) -> None:
    for path, expected in paths.items():
        try:
            _check_directory(path.parent)
            if os.path.samestat(stat_without_links(path), expected):
                path.unlink(missing_ok=True)
        except (FileNotFoundError, NotADirectoryError, ValueError):
            continue


def _pack_streams_to_zip(
    sources: Iterable[tuple[str, AbstractContextManager[BinaryIO]]], dst_zip: Path,
) -> dict[str, dict[str, object]]:
    dst_root = validate_operator_path(dst_zip.parent, allow_create=True)
    destination = dst_root / dst_zip.name
    try:
        existing = stat_without_links(destination)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(existing.st_mode):
            raise ValueError(f"ZIP output is not a regular file: {destination}")
    remaining = MAX_ARCHIVE_UNCOMPRESSED_BYTES
    manifest: dict[str, dict[str, object]] = {}
    temporaries: dict[Path, os.stat_result] = {}
    try:
        with _reserve_temporary_file(dst_root, temporaries) as output:
            temporary = Path(output.name)
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for rel, source in sources:
                    with source as src, archive.open(rel, "w", force_zip64=True) as member:
                        size, digest = _copy_stream(src, member, remaining, sha256=True)
                    remaining -= size
                    manifest[rel] = {"size": size, "sha256": digest}
        temporary.replace(destination)
    finally:
        _remove_temporaries(temporaries)
    return manifest


def _project_files(root: Path, exclude_dir: Path | None = None) -> Iterator[tuple[str, AbstractContextManager[BinaryIO]]]:
    directories = [root]
    names = _ArchiveNames()
    count = 0
    while directories:
        directory = directories.pop()
        _check_directory(directory)
        with os.scandir(directory) as entries:
            for entry in entries:
                count += 1
                if count > MAX_ARCHIVE_ENTRIES:
                    raise ValueError(f"Project exceeds the {MAX_ARCHIVE_ENTRIES} archive entry limit.")
                path = Path(entry.path)
                info = stat_without_links(path)
                if stat.S_ISDIR(info.st_mode):
                    if path != exclude_dir and entry.name.lower() not in SKIP_DIR_NAMES:
                        directories.append(path)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError(f"Project entry is not a regular file: {path}")
                if _should_skip_input_file(entry.name):
                    continue
                rel = path.relative_to(root).as_posix()
                if normalize_relative_path(rel) != rel:
                    raise ValueError(f"Unsafe project file name: {rel!r}")
                names.add(rel)
                yield rel, _open_regular_file(path, info)


def pack_directory_to_zip(src_dir: Path, dst_zip: Path, *, exclude_dir: Path | None = None) -> dict[str, dict[str, object]]:
    """Pack regular files and hash the same byte streams written to the ZIP."""
    src_root = validate_operator_path(src_dir)
    destination = _absolute_path(dst_zip)
    if destination.is_relative_to(src_root) or destination.resolve().is_relative_to(src_root):
        raise ValueError("ZIP output cannot be inside the source directory.")
    return _pack_streams_to_zip(_project_files(src_root, exclude_dir), destination)


def pack_aedt_to_zip(
    src_dir: Path, entry: str, dst_zip: Path, *, aedb: str | None = None, exclude_dir: Path | None = None,
) -> dict[str, dict[str, object]]:
    """Pack a single AEDT project and, for 3D Layout, its selected sibling database."""
    root = validate_operator_path(src_dir)
    if normalize_relative_path(entry) != entry or "/" in entry or Path(entry).suffix.lower() != ".aedt":
        raise ValueError("Select a single .aedt file in the project directory.")
    project = root / entry
    destination = _absolute_path(dst_zip)
    if destination.is_relative_to(root) or destination.resolve().is_relative_to(root):
        raise ValueError("ZIP output cannot be inside the source directory.")

    def sources() -> Iterator[tuple[str, AbstractContextManager[BinaryIO]]]:
        yield entry, _open_regular_file(project, stat_without_links(project))
        if aedb is None:
            return
        if normalize_relative_path(aedb) != aedb or "/" in aedb or Path(aedb).suffix.lower() != ".aedb":
            raise ValueError("Select a .aedb folder in the project directory.")
        database = validate_operator_path(root / aedb)
        if exclude_dir and database.is_relative_to(exclude_dir):
            raise ValueError("Database points to a CLI credential directory.")
        has_definition = False
        for index, (rel, stream) in enumerate(_project_files(database, exclude_dir), start=1):
            if index >= MAX_ARCHIVE_ENTRIES:
                raise ValueError(f"Project exceeds the {MAX_ARCHIVE_ENTRIES} archive entry limit.")
            if rel.lower() == "edb.def":
                has_definition = True
            yield f"{aedb}/{rel}", stream
        if not has_definition:
            raise ValueError("The selected .aedb folder must contain edb.def.")

    return _pack_streams_to_zip(sources(), destination)


def _uploaded_paths(paths: Iterable[str]) -> Iterator[str]:
    """Strip a common directory wrapper added by a browser folder upload."""
    names = list(paths)
    first, separator, _ = names[0].partition("/")
    strip_wrapper = bool(separator) and all(name.startswith(first + "/") for name in names)
    for name in names:
        yield name.split("/", 1)[1] if strip_wrapper else name


def _pack_upload_items(
    items: list[tuple[str, AbstractContextManager[BinaryIO]]], dst_zip: Path,
) -> dict[str, dict[str, object]]:
    if not items:
        raise ValueError("No files provided in upload.")
    relpaths = _uploaded_paths(rel for rel, _ in items)
    sources = (
        (rel, context)
        for rel, (_, context) in zip(relpaths, items)
        if not _should_skip_input_file(rel.rsplit("/", 1)[-1])
    )
    return _pack_streams_to_zip(sources, dst_zip)


def pack_uploaded_files_to_zip(
    files_with_relpaths: Iterable[tuple[str, bytes | BinaryIO]], dst_zip: Path,
) -> dict[str, dict[str, object]]:
    """Pack byte strings or read uploaded streams from their current positions."""
    names = _ArchiveNames()
    items = []
    for rel, data in files_with_relpaths:
        norm = normalize_relative_path(rel)
        names.add(norm)
        context = io.BytesIO(data) if isinstance(data, bytes) else nullcontext(data)
        items.append((norm, context))
    return _pack_upload_items(items, dst_zip)


def sanitize_uploaded_zip_and_manifest(raw_zip_path: Path | BinaryIO, dst_zip: Path) -> dict[str, dict[str, object]]:
    """Validate ZIP entries before streaming file contents into an input package."""
    reader = _open_zip(raw_zip_path) if isinstance(raw_zip_path, (str, os.PathLike)) else _open_zip_stream(raw_zip_path)
    with reader as archive:
        items = [(rel, _read_zip_member(archive, info)) for rel, info in _inspect_zip(archive)]
        return _pack_upload_items(items, dst_zip)


@contextmanager
def _read_zip_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> Iterator[BinaryIO]:
    with archive.open(info) as source:
        yield source
        if source.tell() != info.file_size:
            raise zipfile.BadZipFile(f"Inconsistent ZIP entry size: {info.orig_filename!r}")


def list_zip_files(zip_path: Path) -> list[dict[str, object]]:
    """List readable file names and sizes without validating or extracting payloads."""
    if not zip_path.exists():
        return []
    result: list[dict[str, object]] = []
    with _open_zip(zip_path) as archive:
        for info in sorted(archive.infolist(), key=lambda entry: entry.filename):
            try:
                rel, directory = _zip_member_path(info)
            except ValueError:
                continue
            if not directory:
                result.append({"path": rel, "size": info.file_size})
    return result


def read_zip_text_preview(zip_path: Path, rel_path: str, max_bytes: int = MAX_PREVIEW_BYTES) -> dict[str, object]:
    """Read at most the requested preview size, bounded by the server limit."""
    if max_bytes < 0:
        raise ValueError("Preview size cannot be negative.")
    limit = min(max_bytes, MAX_PREVIEW_BYTES)
    norm = normalize_relative_path(rel_path)
    with _open_zip(zip_path) as archive:
        matched = None
        for info in archive.infolist():
            try:
                rel, directory = _zip_member_path(info)
            except ValueError:
                continue
            if not directory and rel == norm:
                if matched is not None:
                    raise ValueError(f"Conflicting archive path: {norm!r}")
                matched = info
        if matched is None:
            raise FileNotFoundError(f"File not found in archive: {norm}")
        _check_zip_member(matched, directory=False)
        with archive.open(matched) as source:
            sample = source.read(limit)
    truncated = matched.file_size > limit
    text = ""
    is_binary = True
    for encoding in ("utf-8", "gb18030"):
        try:
            text = codecs.getincrementaldecoder(encoding)().decode(sample, final=not truncated)
        except UnicodeDecodeError:
            continue
        is_binary = "\x00" in text
        break
    return {
        "path": norm,
        "size": matched.file_size,
        "truncated": truncated,
        "is_binary": is_binary,
        "content": "[Binary file — download result.zip to inspect]" if is_binary else text,
    }


@dataclass(slots=True)
class _WritebackFile:
    destination: Path
    staged: Path
    original: os.stat_result | None
    backup: Path | None = None


def _destination_snapshot(path: Path) -> os.stat_result | None:
    try:
        result = stat_without_links(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(result.st_mode):
        raise ValueError(f"Result destination is not a regular file: {path}")
    return result


def _check_snapshot(path: Path, expected: os.stat_result | None) -> None:
    _check_directory(path.parent)
    current = _destination_snapshot(path)
    if current is None or expected is None:
        unchanged = current is expected
    else:
        unchanged = (os.path.samestat(current, expected)
                     and current.st_size == expected.st_size and current.st_mtime_ns == expected.st_mtime_ns)
    if not unchanged:
        raise ValueError(f"Result destination changed during write-back: {path}")


def _stage_writeback(
    entries: list[tuple[str, zipfile.ZipInfo]],
    archive: zipfile.ZipFile,
    dest_root: Path,
    archive_source: os.stat_result,
    temporaries: dict[Path, os.stat_result],
    created: list[Path],
) -> list[_WritebackFile]:
    prepared = []
    for rel, info in entries:
        destination = dest_root / rel
        _check_directory(destination.parent, allow_create=True, created=created)
        existing = _destination_snapshot(destination)
        if existing is not None and os.path.samestat(existing, archive_source):
            raise ValueError(f"Result destination would replace the archive: {destination}")
        with _reserve_temporary_file(destination.parent, temporaries) as out, archive.open(info) as src:
            size, _ = _copy_stream(src, out, info.file_size)
            if size != info.file_size:
                raise zipfile.BadZipFile(f"Inconsistent ZIP entry size: {info.orig_filename!r}")
            prepared.append(_WritebackFile(destination, Path(out.name), existing))
    return prepared


def _back_up_existing(prepared: list[_WritebackFile], temporaries: dict[Path, os.stat_result]) -> None:
    remaining = MAX_ARCHIVE_UNCOMPRESSED_BYTES
    for item in prepared:
        _check_snapshot(item.destination, item.original)
        if item.original is not None:
            with _reserve_temporary_file(item.destination.parent, temporaries) as out:
                with _open_regular_file(item.destination, item.original) as original:
                    size, _ = _copy_stream(original, out, remaining)
                item.backup = Path(out.name)
                remaining -= size


def _publish_writeback(prepared: list[_WritebackFile], temporaries: dict[Path, os.stat_result]) -> None:
    published: list[tuple[_WritebackFile, os.stat_result]] = []
    try:
        for item in prepared:
            _check_snapshot(item.destination, item.original)
            staged = stat_without_links(item.staged)
            item.staged.replace(item.destination)
            published.append((item, staged))
    except BaseException:
        rollback_failed = []
        for item, staged in reversed(published):
            try:
                _check_snapshot(item.destination, staged)
                if item.backup is None:
                    item.destination.unlink()
                else:
                    item.backup.replace(item.destination)
            except (OSError, ValueError):
                rollback_failed.append(str(item.backup or item.destination))
                if item.backup is not None:
                    temporaries.pop(item.backup, None)
        if rollback_failed:
            raise OSError(f"Write-back recovery paths: {', '.join(rollback_failed)}")
        raise


def inspect_and_extract_zip_safely(zip_path: Path, target_dir: Path) -> list[dict[str, object]]:
    """Stage all output files before updating the project, rolling back on failure."""
    target = _absolute_path(target_dir)
    _reject_system_directory(target)
    archive_source = stat_without_links(zip_path)
    temporaries: dict[Path, os.stat_result] = {}
    created: list[Path] = []
    succeeded = False
    try:
        with _open_zip(zip_path) as archive:
            entries = _inspect_zip(archive)
            _reject_system_directory(target.resolve())
            _check_directory(target, allow_create=True, created=created)
            prepared = _stage_writeback(entries, archive, target, archive_source, temporaries, created)
        _back_up_existing(prepared, temporaries)
        _publish_writeback(prepared, temporaries)
        succeeded = True
    finally:
        _remove_temporaries(temporaries)
        if not succeeded:
            for directory in reversed(created):
                try:
                    directory.rmdir()
                except OSError:
                    pass
    return [{"path": rel, "size": info.file_size} for rel, info in entries]
