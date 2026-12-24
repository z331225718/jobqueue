import io
import json
import zipfile

import pytest

from cli import bsub


@pytest.fixture(autouse=True)
def isolated_cli(monkeypatch, tmp_path):
    directory = tmp_path / "personal-cli"
    monkeypatch.setenv("JOBQUEUE_CLI_CONFIG_DIR", str(directory))
    monkeypatch.delenv("JOBQUEUE_SERVER", raising=False)
    monkeypatch.delenv("JOBQUEUE_TOKEN", raising=False)
    return directory


def test_cli_streams_upload_with_declared_length(monkeypatch, tmp_path):
    archive = tmp_path / "upload.zip"
    archive.write_bytes(b"x" * (2 * 1024**2 + 1))

    def accept(request, timeout):
        assert not isinstance(request.data, bytes)
        parts = list(request.data)
        assert max(map(len, parts)) <= 1024**2
        assert sum(map(len, parts)) == int(request.get_header("Content-length"))
        assert archive.read_bytes() in b"".join(parts)
        return io.BytesIO(b'{"accepted":true}')

    monkeypatch.setattr(bsub._DIRECT_OPENER, "open", accept)
    result = bsub.upload_multipart("https://example.test/upload", {"name": "测试"}, "archive", archive)
    assert result["accepted"]


def test_invalid_cli_result_never_replaces_local_files_or_acknowledges(monkeypatch, tmp_path, isolated_cli):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("output.txt", b"changed")
        archive.writestr("../other.txt", b"rejected")
    project = tmp_path / "local-project"
    project.mkdir()
    original = project / "output.txt"
    original.write_bytes(b"original")
    monkeypatch.setattr(bsub._DIRECT_OPENER, "open", lambda req, timeout: io.BytesIO(buffer.getvalue()))
    monkeypatch.setattr(bsub, "http_json", lambda *a, **kw: pytest.fail("Acknowledged invalid results"))
    with pytest.raises(ValueError):
        bsub.download_and_extract_result("https://example.test", 1001, project)
    with pytest.raises(ValueError, match="separate project"):
        bsub.download_and_extract_result("https://example.test", 1001, isolated_cli)
    assert original.read_bytes() == b"original"
    assert not (tmp_path / "other.txt").exists()


def test_login_is_scoped_to_profile_and_master_and_remembers_the_last_master(monkeypatch, tmp_path):
    requests = []

    def open_request(request, timeout):
        requests.append(request)
        if request.get_method() == "POST":
            username = json.loads(request.data)["username"]
            return io.BytesIO(json.dumps({
                "user": {"username": username, "role": "user", "api_token": f"jq_example_{username}"},
            }).encode("utf-8"))
        return io.BytesIO(b'{"jobs": []}')

    monkeypatch.setattr(bsub._DIRECT_OPENER, "open", open_request)
    parser = bsub.build_parser()

    first = "https://first.example.test"
    second = "https://second.example.test:8443/queue"
    bsub.cmd_login(parser.parse_args(["login", "-u", "alice", "-p", "sample", "--server", "HTTPS://FIRST.EXAMPLE.TEST:443/"]))
    bsub.cmd_login(parser.parse_args(["login", "-u", "bob", "-p", "sample", "--server", second]))
    assert bsub.resolve_api_token(first) == "jq_example_alice"
    assert bsub.resolve_api_token(second) == "jq_example_bob"
    assert requests[0].get_header("X-jq-client") == "cli"
    assert bsub.resolve_server_url() == second
    bsub.cmd_jobs(parser.parse_args(["jobs"]))
    assert requests[-1].full_url == second + "/api/jobs?summary=1"
    assert requests[-1].get_header("Authorization") == "Bearer jq_example_bob"
    monkeypatch.setenv("JOBQUEUE_SERVER", first)
    assert bsub.resolve_server_url() == first
    assert bsub.resolve_server_url(second) == second
    monkeypatch.setenv("JOBQUEUE_CLI_CONFIG_DIR", str(tmp_path / "different-OS-user"))
    with pytest.raises(RuntimeError, match="No saved API token"):
        bsub.resolve_api_token(first)


def test_shared_install_config_is_ignored_and_explicit_tokens_are_supported(monkeypatch, tmp_path):
    install = tmp_path / "shared-install"
    install.mkdir()
    monkeypatch.setattr(bsub, "__file__", str(install / "bsub.py"))
    (install / "cli_config.json").write_text(
        '{"server_url": "https://shared.example.test", "api_token": "jq_shared"}', encoding="utf-8",
    )
    assert bsub.resolve_server_url() == bsub.DEFAULT_SERVER
    with pytest.raises(RuntimeError, match="No saved API token"):
        bsub.resolve_api_token("https://shared.example.test")
    monkeypatch.setenv("JOBQUEUE_TOKEN", "jq_from_env")
    assert bsub.resolve_api_token("https://shared.example.test") == "jq_from_env"
    assert bsub.resolve_api_token("https://shared.example.test", "jq_from_arg") == "jq_from_arg"


@pytest.mark.parametrize("server", ["ftp://master.example.test", "http://alice@master", "http://master:0"])
def test_invalid_master_is_rejected_before_login_or_token_requests(monkeypatch, server):
    def no_request(*args, **kwargs):
        pytest.fail("An invalid Master URL reached the network opener")

    monkeypatch.setattr(bsub._DIRECT_OPENER, "open", no_request)
    parser = bsub.build_parser()
    with pytest.raises(ValueError):
        bsub.cmd_login(parser.parse_args(["login", "-u", "alice", "-p", "sample", "--server", server]))
    with pytest.raises(ValueError):
        bsub.cmd_jobs(parser.parse_args(["jobs", "--token", "jq_example", "--server", server]))


@pytest.mark.parametrize("server", ["http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000",
                                    "http://master.example.test", "http://192.0.2.10:8000", "http://[2001:db8::1]:8000"])
def test_cli_accepts_http_on_lan_and_loopback(server):
    assert bsub.resolve_server_url(server) == server


@pytest.mark.parametrize("layout", [False, True])
def test_ansys_preview_uploads_only_the_selected_inputs(monkeypatch, tmp_path, layout):
    project = tmp_path / "board"
    entry = "板卡 1.AEDT"
    files = {entry: b"entry"}
    database = {"板卡 1.aedb/edb.def": b"db", "板卡 1.aedb/sub/cells": b"cells"}
    for rel, data in {**files, **database, "other.aedt": b"unused", "other.aedb/edb.def": b"unused",
                      "板卡 1.aedtresults/large": b"unused", "板卡 1.aedb/project.lock": b"lock"}.items():
        path = project / rel
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)

    def inspect_upload(url, fields, file_field, archive, token):
        assert fields["entry_file"] == entry
        with zipfile.ZipFile(archive) as zf:
            assert {name: zf.read(name) for name in zf.namelist()} == (files | database if layout else files)
        return {"job": {"job_id": 1, "queue": "normal"}}

    monkeypatch.setattr(bsub, "upload_multipart", inspect_upload)
    args = bsub.build_parser().parse_args([
        "submit", "--server", "https://example.test", "--token", "jq_example",
        "-s", "ansys", "-d", str(project), "-e", entry,
        *(["--aedb", "板卡 1.aedb"] if layout else ["--aedt-only"]),
    ])
    assert bsub.cmd_submit(args) == 0


@pytest.mark.parametrize("folder", ["board", "board.aedb", "../board.aedb", "sub/board.aedb"])
def test_3d_layout_refuses_missing_definition_or_wrong_folder(tmp_path, folder):
    project = tmp_path / "project"
    (project / "board.aedb").mkdir(parents=True)
    (project / "board.aedt").write_text("entry")
    (project / "board.aedb" / "partial").write_bytes(b"data")
    archive = tmp_path / "input.zip"
    with pytest.raises(ValueError):
        bsub.storage.pack_aedt_to_zip(project, "board.aedt", archive, aedb=folder)
    assert not archive.exists()


def test_submit_skips_credential_files_and_directories(monkeypatch, tmp_path, isolated_cli):
    (tmp_path / "top.sp").write_text("* test project", encoding="utf-8")
    (tmp_path / "cli_CONFIG.json").write_text('{"api_token": "jq_shared"}', encoding="utf-8")
    isolated_cli.mkdir()
    (isolated_cli / "personal.json").write_text('{"api_token": "jq_personal"}', encoding="utf-8")

    def inspect_upload(url, fields, file_field, archive, token):
        assert token == "jq_example"
        assert url == "https://example.test/api/jobs/submit_upload"
        with zipfile.ZipFile(archive) as zf:
            assert zf.namelist() == ["top.sp"]
        return {"job": {"job_id": 1, "queue": "normal"}}

    monkeypatch.setattr(bsub, "upload_multipart", inspect_upload)
    args = bsub.build_parser().parse_args([
        "submit", "--server", "https://example.test", "--token", "jq_example",
        "-s", "hspice", "-d", str(tmp_path), "-e", "top.sp",
    ])
    assert bsub.cmd_submit(args) == 0
