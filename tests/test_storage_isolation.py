"""Regression coverage for the Master archive and demo directory boundaries."""

import hashlib
import io
import os
import stat
import subprocess
import zipfile
from pathlib import Path

import pytest

from server import demo_templates, storage


def _zip(path: Path, entries: dict[str | zipfile.ZipInfo, bytes], *, compression=zipfile.ZIP_STORED) -> Path:
    with zipfile.ZipFile(path, "w", compression=compression) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


@pytest.mark.parametrize("name", [
    "../project.sp", "folder/../project.sp", "/project.sp", r"C:\project.sp",
    r"\\server\share\project.sp", r"folder\project.sp:stream", "aux.txt",
    "data/COM¹.log", "data./project.sp", "data /project.sp", "bad\x00name",
])
def test_rejects_nonportable_paths(name):
    with pytest.raises(ValueError, match="Unsafe relative path"):
        storage.normalize_relative_path(name)


@pytest.mark.parametrize("names", [
    ("bundle/top.sp", "bundle/TOP.SP"),
    ("bundle/sub/a.sp", "bundle/Sub/b.sp"),
    ("bundle/models", "bundle/models/main.inc"),
    ("bundle/top.sp", "bundle/./top.sp"),
])
def test_duplicate_files_and_directories_rejected_by_both_uploads(tmp_path, names):
    dst = tmp_path / "input.zip"
    src = _zip(tmp_path / "upload.zip", {name: b"input" for name in names})
    for pack in (
        lambda: storage.sanitize_uploaded_zip_and_manifest(src, dst),
        lambda: storage.pack_uploaded_files_to_zip([(name, b"input") for name in names], dst),
    ):
        with pytest.raises(ValueError, match="Conflicting archive path"):
            pack()
        assert not dst.exists()


@pytest.mark.parametrize("file_attr", [
    (stat.S_IFLNK | 0o777) << 16,
    stat.FILE_ATTRIBUTE_REPARSE_POINT,
])
def test_zip_links_are_rejected_but_list_still_returns_receipt_metadata(tmp_path, file_attr):
    info = zipfile.ZipInfo("link")
    info.external_attr = file_attr
    src = _zip(tmp_path / "upload.zip", {info: b"elsewhere"})
    assert storage.list_zip_files(src) == [{"path": "link", "size": 9}]
    with pytest.raises(ValueError, match="not a regular file"):
        storage.sanitize_uploaded_zip_and_manifest(src, tmp_path / "input.zip")
    with pytest.raises(ValueError, match="not a regular file"):
        storage.inspect_and_extract_zip_safely(src, tmp_path / "project")
    assert not (tmp_path / "project").exists()


def test_upload_streams_are_read_in_chunks_and_remain_open(tmp_path, monkeypatch):
    class ChunkedUpload(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 64 * 1024
            return super().read(size)

    def unexpected_read(*_args, **_kwargs):
        pytest.fail("ZIP contents must be streamed instead of read into memory")

    data = b"line\n" * 50_000
    upload = ChunkedUpload(b"skip" + data)
    upload.seek(4)
    raw = _zip(
        tmp_path / "upload.zip",
        {"bundle/top.sp": data, "bundle/models/model.inc": b"model"},
        compression=zipfile.ZIP_DEFLATED,
    )
    monkeypatch.setattr(zipfile.ZipFile, "read", unexpected_read)
    from_files = storage.pack_uploaded_files_to_zip(
        [(r"bundle\top.sp", upload), ("bundle/models/model.inc", b"model")],
        tmp_path / "from_files.zip",
    )
    from_archive = storage.sanitize_uploaded_zip_and_manifest(raw, tmp_path / "from_archive.zip")
    assert from_files == from_archive == {
        "top.sp": {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()},
        "models/model.inc": {"size": 5, "sha256": hashlib.sha256(b"model").hexdigest()},
    }
    assert not upload.closed


def test_upload_limits_and_atomic_destination(tmp_path, monkeypatch):
    dst = tmp_path / "input.zip"
    dst.write_bytes(b"previous publication")
    src = _zip(tmp_path / "upload.zip", {"top.sp": b"x" * 64}, compression=zipfile.ZIP_DEFLATED)
    monkeypatch.setattr(storage, "MAX_ARCHIVE_UNCOMPRESSED_BYTES", 32)
    with pytest.raises(ValueError, match="uncompressed size limit"):
        storage.sanitize_uploaded_zip_and_manifest(src, dst)
    with pytest.raises(ValueError, match="uncompressed size limit"):
        storage.pack_uploaded_files_to_zip([("top.sp", io.BytesIO(b"x" * 64))], dst)
    assert dst.read_bytes() == b"previous publication"
    assert not list(tmp_path.glob("_jobqueue_*.part"))

    monkeypatch.setattr(storage, "MAX_ARCHIVE_ENTRIES", 1)
    src = _zip(src, {"a.sp": b"a", "b.sp": b"b"})
    with pytest.raises(ValueError, match="archive entry limit"):
        storage.sanitize_uploaded_zip_and_manifest(src, dst)
    with pytest.raises(ValueError, match="archive entry limit"):
        storage.pack_uploaded_files_to_zip([("a.sp", b"a"), ("b.sp", b"b")], dst)
    assert len(storage.list_zip_files(src)) == 2


def test_preview_reads_only_limit_and_handles_partial_utf8(tmp_path, monkeypatch):
    data = ("A界" + "x" * 300_000).encode("utf-8")
    src = _zip(tmp_path / "result.zip", {"report.txt": data}, compression=zipfile.ZIP_DEFLATED)
    read = zipfile.ZipExtFile.read
    sizes = []

    def record(source, size=-1):
        sizes.append(size)
        return read(source, size)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", record)
    preview = storage.read_zip_text_preview(src, "report.txt", max_bytes=2)
    assert preview == {
        "path": "report.txt", "size": len(data), "truncated": True, "is_binary": False, "content": "A",
    }
    assert storage.read_zip_text_preview(src, "report.txt", max_bytes=20_000_000)["truncated"]
    assert sizes == [2, storage.MAX_PREVIEW_BYTES]


def test_path_authorization_refuses_overlap_and_links(tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    project = root / "one"
    project.mkdir()
    (project / "top.sp").write_bytes(b"file")
    assert storage.validate_path_under_root(project, root) == project
    assert storage.validate_path_under_root(project / "new", root, allow_create=True).is_dir()
    outside = tmp_path / "projects-other"
    outside.mkdir()
    with pytest.raises(ValueError, match="outside its authorized root"):
        storage.validate_path_under_root(outside, root)
    with pytest.raises(ValueError, match="ZIP output cannot be inside"):
        storage.pack_directory_to_zip(project, project / "staging" / "input.zip")
    assert not (project / "staging").exists()

    alias = project / "copy.sp"
    alias.hardlink_to(project / "top.sp")
    with pytest.raises(ValueError, match="Links and reparse points"):
        storage.pack_directory_to_zip(project, tmp_path / "input.zip")
    assert not (tmp_path / "input.zip").exists()


def test_symlink_or_windows_junction_is_never_followed(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    report = outside / "report.txt"
    report.write_bytes(b"outside original")
    link = project / "linked"
    if os.name == "nt":
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True, check=False,
        )
        if created.returncode:
            pytest.skip("The temporary filesystem does not support creating Junctions")
    else:
        link.symlink_to(outside, target_is_directory=True)

    assert link.is_dir()
    with pytest.raises(ValueError, match="Links and reparse points"):
        storage.validate_path_under_root(link, project)
    with pytest.raises(ValueError, match="Links and reparse points"):
        storage.pack_directory_to_zip(project, tmp_path / "input.zip")
    src = _zip(tmp_path / "result.zip", {"linked/report.txt": b"new"})
    with pytest.raises(ValueError, match="Links and reparse points"):
        storage.inspect_and_extract_zip_safely(src, project)
    assert report.read_bytes() == b"outside original"


def test_invalid_later_zip_member_leaves_project_intact(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    first = project / "first.txt"
    first.write_bytes(b"original")
    src = _zip(
        tmp_path / "result.zip",
        {"first.txt": b"new", "new/second.txt": b"late-corrupt-content"},
    )
    src.write_bytes(src.read_bytes().replace(b"late-corrupt-content", b"late-changed-content"))
    with pytest.raises(zipfile.BadZipFile, match="CRC"):
        storage.inspect_and_extract_zip_safely(src, project)
    assert first.read_bytes() == b"original"
    assert set(project.iterdir()) == {first}


def test_writeback_replaces_normally_and_restores_earlier_files_on_error(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    first = project / "first.txt"
    first.write_bytes(b"original")
    src = _zip(tmp_path / "result.zip", {"first.txt": b"new", "new/second.txt": b"more"})
    replace = Path.replace

    def fail_second(source, target):
        if target.name == "second.txt":
            raise PermissionError("simulated write-back failure")
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_second)
        with pytest.raises(PermissionError, match="simulated"):
            storage.inspect_and_extract_zip_safely(src, project)
    assert first.read_bytes() == b"original"
    assert set(project.iterdir()) == {first}

    extracted = storage.inspect_and_extract_zip_safely(src, project)
    assert extracted == [{"path": "first.txt", "size": 3}, {"path": "new/second.txt", "size": 4}]
    assert first.read_bytes() == b"new"
    assert (project / "new" / "second.txt").read_bytes() == b"more"
    assert not list(project.rglob("_jobqueue_*.part"))


def test_demo_projects_use_unique_directories_within_user_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(demo_templates.time, "strftime", lambda _format: "123456")
    root = tmp_path / "authorized"
    first, entry, _, _ = demo_templates.create_demo_project("hspice", "u100", root=root)
    second, _, _, _ = demo_templates.create_demo_project("hspice", "u100", root=root)
    third, _, _, _ = demo_templates.create_demo_project("hspice", "u200", root=root)
    unsafe, _, _, _ = demo_templates.create_demo_project("hspice", "..", root=root)
    assert len({first, second, third, unsafe}) == 4
    assert first.parent == second.parent == root / "u100"
    assert third.parent == root / "u200"
    assert unsafe.parent.parent == root
    assert all((folder / entry).is_file() for folder in (first, second, third, unsafe))
