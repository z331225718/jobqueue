#!/usr/bin/env python3
"""Zero-dependency LSF-compatible CLI (bsub, bjobs, bhosts, bkill, bpeek, pull) for Windows Server operator PCs."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

# The downloaded kit ships the same standard-library archive code next to
# this script. A source checkout stores it in the repository's server package.
if __name__ == "__main__" and not (Path(__file__).parent / "server" / "storage.py").is_file():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import storage

DEFAULT_SERVER = "http://127.0.0.1:8000"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not forward a Master's bearer token to a different endpoint.
        return None


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def cli_config_dir() -> Path:
    override = os.environ.get("JOBQUEUE_CLI_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        profile = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        return profile / "JobQueue" / "cli"
    return Path.home() / ".config" / "jobqueue"


def normalize_server_url(value: str) -> str:
    value = value.strip()
    url = urllib.parse.urlsplit(value)
    if (
        url.scheme not in ("http", "https") or not url.hostname or url.username is not None
        or url.query or url.fragment or "\\" in value or any(ord(char) <= 32 for char in value)
    ):
        raise ValueError("--server must be an HTTP or HTTPS URL without credentials, query, or fragment")
    host = url.hostname
    host = f"[{host}]" if ":" in host else host.encode("idna").decode("ascii")
    port = url.port
    if port == 0:
        raise ValueError("Invalid Master port")
    default_port = 443 if url.scheme == "https" else 80
    authority = f"{host}:{port}" if port is not None and port != default_port else host
    return urllib.parse.urlunsplit((url.scheme, authority, url.path.rstrip("/"), "", ""))


def resolve_server_url(cli_arg: str = "") -> str:
    chosen = cli_arg.strip() or os.environ.get("JOBQUEUE_SERVER", "").strip()
    if not chosen:
        try:
            chosen = (cli_config_dir() / "default-server").read_text(encoding="utf-8")
        except FileNotFoundError:
            chosen = DEFAULT_SERVER
        except (OSError, UnicodeError) as exc:
            raise RuntimeError(f"Could not read the saved Master URL: {exc}") from exc
    return normalize_server_url(chosen)


def credential_path(directory: Path, server: str) -> Path:
    server_key = hashlib.sha256(server.encode("utf-8")).hexdigest()
    return directory / f"server-{server_key}.json"


def resolve_api_token(server: str, cli_arg: str = "") -> str:
    explicit_token = cli_arg.strip() or os.environ.get("JOBQUEUE_TOKEN", "").strip()
    if explicit_token:
        return explicit_token
    try:
        data = json.loads(credential_path(cli_config_dir(), server).read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Could not read the saved API token for {server}: {exc}") from exc
    if isinstance(data, dict) and data.get("server_url") == server:
        token = data.get("api_token")
        if isinstance(token, str) and token.strip():
            return token.strip()
    raise RuntimeError(f"No saved API token for {server}. Run python bsub.py login --server {server}.")


def write_cli_file(path: Path, contents: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
            temporary_path = Path(tmp.name)
            tmp.write(contents)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    token: str = "",
) -> dict[str, Any]:
    data = None
    headers = {"Accept": "application/json", "X-JQ-Client": "cli"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with _DIRECT_OPENER.open(req, timeout=60.0) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as he:
        err_body = he.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {he.code}: {err_body}") from he


def upload_multipart(
    url: str,
    fields: dict[str, str],
    file_field: str,
    file_path: Path,
    token: str = "",
) -> dict[str, Any]:
    boundary = f"----JobQueueCLIBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        )
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'
            f"Content-Type: application/zip\r\n\r\n"
        ).encode("utf-8")
    )
    closing = f"\r\n--{boundary}--\r\n".encode("utf-8")
    file_size = file_path.stat().st_size
    if file_size > storage.MAX_ARCHIVE_BYTES:
        raise ValueError("Project ZIP exceeds the upload limit")

    def body():
        yield from parts
        with file_path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                yield chunk
        yield closing

    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(sum(map(len, parts)) + file_size + len(closing)),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(
        url,
        data=body(),
        headers=headers,
        method="POST",
    )
    try:
        with _DIRECT_OPENER.open(req, timeout=180.0) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as he:
        err_body = he.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {he.code}: {err_body}") from he


def download_and_extract_result(
    server: str,
    job_id: int,
    target_dir: Path,
    purge_staging: bool = True,
    token: str = "",
) -> list[str]:
    target_dir = storage.validate_operator_path(target_dir, allow_create=True)
    credentials = cli_config_dir().resolve()
    if target_dir.is_relative_to(credentials) or credentials.is_relative_to(target_dir):
        raise ValueError("Use a separate project directory for results and CLI credentials")
    with tempfile.TemporaryDirectory(prefix="jobqueue_cli_res_") as directory:
        tmp_zip = Path(directory) / "result.zip"
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        req = urllib.request.Request(f"{server}/api/jobs/{job_id}/result.zip", headers=headers, method="GET")
        with _DIRECT_OPENER.open(req, timeout=180.0) as resp, tmp_zip.open("xb") as dst:
            while chunk := resp.read(65536):
                if dst.tell() + len(chunk) > storage.MAX_ARCHIVE_BYTES:
                    raise ValueError("Result ZIP exceeds the download limit")
                dst.write(chunk)
        extracted = storage.inspect_and_extract_zip_safely(tmp_zip, target_dir)
        http_json(
            "POST",
            f"{server}/api/jobs/{job_id}/ack_return",
            {"return_status": "PULLED_BY_CLI", "purge_staging": purge_staging},
            token=token,
        )
    return [str(item["path"]) for item in extracted]


def cmd_login(args: argparse.Namespace) -> int:
    server = resolve_server_url(args.server)
    username = (args.user or input("Username: ")).strip()
    password = args.password if args.password is not None else getpass.getpass("Password: ")
    res = http_json("POST", f"{server}/api/auth/login", {"username": username, "password": password})
    user = res["user"]
    api_token = user.get("api_token")
    if not isinstance(api_token, str) or not api_token.strip():
        raise RuntimeError("The Master did not return a CLI token")
    directory = cli_config_dir()
    cfg_file = credential_path(directory, server)
    try:
        write_cli_file(
            cfg_file,
            json.dumps({"server_url": server, "api_token": api_token, "username": user["username"]}, indent=2),
        )
        write_cli_file(directory / "default-server", server + "\n")
    except OSError as exc:
        raise RuntimeError(f"Could not save CLI credentials for {server}: {exc}") from exc
    print(f"Logged in as {user['username']} ({user['role']}). API token saved to {cfg_file}")
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    server = resolve_server_url(args.server)
    token = resolve_api_token(server, args.token)
    proj_dir = Path(os.path.abspath(Path(args.dir).expanduser()))
    credential_dir = cli_config_dir().resolve()
    if not proj_dir.is_dir():
        print(f"[ERROR] Project directory not found: {proj_dir}", file=sys.stderr)
        return 2

    entry_path = (proj_dir / args.entry).resolve()
    if not entry_path.is_relative_to(proj_dir):
        print("[ERROR] Entry file must reside inside project directory", file=sys.stderr)
        return 2
    if args.solver != "custom" and not entry_path.exists():
        print(f"[ERROR] Entry file not found: {entry_path}", file=sys.stderr)
        return 2
    if proj_dir.is_relative_to(credential_dir) or entry_path.is_relative_to(credential_dir) or entry_path.name.lower() == "cli_config.json":
        print("[ERROR] The project or entry points to a CLI credential location", file=sys.stderr)
        return 2

    submit_user = args.user or getpass.getuser()
    operator_host = socket.gethostname()
    job_name = args.name or f"{args.solver}_{Path(args.entry).stem}"

    with tempfile.TemporaryDirectory(prefix="jobqueue_cli_in_") as directory:
        tmp_zip = Path(directory) / "input.zip"
        if args.aedt_only or args.aedb is not None:
            if args.solver != "ansys":
                raise ValueError("--aedt-only and --aedb require --solver ansys.")
            file_count = len(storage.pack_aedt_to_zip(
                proj_dir, args.entry, tmp_zip, aedb=args.aedb, exclude_dir=credential_dir,
            ))
        else:
            file_count = len(storage.pack_directory_to_zip(proj_dir, tmp_zip, exclude_dir=credential_dir))
        fields = {
            "job_name": job_name,
            "submit_user": submit_user,
            "operator_host": operator_host,
            "operator_dir": str(proj_dir),
            "submit_mode": "cli_upload",
            "queue": args.queue,
            "solver": args.solver,
            "solver_mode": args.mode,
            "entry_file": args.entry.replace("\\", "/"),
            "extra_args": args.args,
            "req_cores": str(args.cores),
            "req_ram_gb": str(args.mem),
            "target_host": args.host,
            "worker_root": args.worker_root,
            "work_dir": args.work_dir,
            "preferred_host": args.preferred_host,
            "solver_version": args.solver_version,
            "return_mode": args.return_mode,
        }
        url = f"{server}/api/jobs/submit_upload"
        if args.master_root:
            url += "?" + urllib.parse.urlencode({"master_root": args.master_root})
        res = upload_multipart(url, fields, "archive", tmp_zip, token=token)

    job = res["job"]
    jid = int(job["job_id"])
    print(f"Job <{jid}> is submitted to queue <{job['queue']}> ({file_count} files packed from {proj_dir}).")

    if not args.wait:
        print(f"Track progress: bjobs -j {jid} | bpeek -f {jid}")
        print(f"Pull results later: bsub.py pull {jid} -d \"{proj_dir}\"")
        return 0

    # Wait mode: stream logs and auto-pull outputs back into proj_dir
    last_log_id = 0
    last_status = ""
    while True:
        time.sleep(0.8)
        log_res = http_json("GET", f"{server}/api/jobs/{jid}/logs?after_id={last_log_id}", token=token)
        for entry in log_res.get("logs", []):
            print(f"[{jid}] {entry['line']}")
            last_log_id = max(last_log_id, int(entry["id"]))

        detail = http_json("GET", f"{server}/api/jobs/{jid}", token=token)["job"]
        st = detail["status"]
        if st != last_status:
            print(f"[{jid}] Status -> {st}" + (f" (host={detail['assigned_worker_host']})" if detail.get("assigned_worker_host") else ""))
            if detail.get("queue_reason"):
                print(f"[{jid}] {detail['queue_reason']}")
            if st == "RECONCILING":
                print(f"[{jid}] 作业心跳超时，远端可能仍在运行。保留资源，等待原执行回连或管理员核实。")
            last_status = st

        if st in ("SUCCEEDED", "FAILED", "CANCELLED"):
            # Drain any trailing logs
            tail_logs = http_json("GET", f"{server}/api/jobs/{jid}/logs?after_id={last_log_id}", token=token).get("logs", [])
            for entry in tail_logs:
                print(f"[{jid}] {entry['line']}")
            print(f"[{jid}] Compute Node Cleanup Verified: {detail['cleanup_verified']} ({detail['cleanup_detail']})")
            if detail.get("returned_files"):
                extracted = download_and_extract_result(server, jid, proj_dir, purge_staging=args.purge_staging, token=token)
                print(f"[{jid}] Returned {len(extracted)} result file(s) to operator directory: {proj_dir}")
            return 0 if st == "SUCCEEDED" else 1


def cmd_jobs(args: argparse.Namespace) -> int:
    server = resolve_server_url(args.server)
    token = resolve_api_token(server, args.token)
    params = {"summary": "1"}
    if args.user:
        params["submit_user"] = args.user
    if args.status:
        params["status"] = args.status
    qs = ("?" + urllib.parse.urlencode(params)) if params else ""
    jobs = http_json("GET", f"{server}/api/jobs{qs}", token=token).get("jobs", [])
    if not jobs:
        print("No jobs found.")
        return 0

    print(f"{'JOBID':<7} {'USER@HOST':<22} {'STAT':<11} {'QUEUE':<7} {'SOLVER':<8} {'CORES':<5} {'EXEC_HOST':<18} {'CLEANUP':<8} {'JOB_NAME'}")
    for j in jobs:
        uhost = f"{j['submit_user']}@{j['operator_host'] or 'web'}"[:21]
        ehost = (j.get("assigned_worker_host") or "-")[:17]
        cleanup = "CLEAN" if j.get("cleanup_verified") else "-"
        print(
            f"{j['job_id']:<7} {uhost:<22} {j['status']:<11} {j['queue']:<7} "
            f"{j['solver'].upper():<8} {j['req_cores']:<5} {ehost:<18} {cleanup:<8} {j['job_name']}"
        )
        if j.get("queue_reason"):
            print(f"        {j['queue_reason']}")
    return 0


def cmd_hosts(args: argparse.Namespace) -> int:
    server = resolve_server_url(args.server)
    token = resolve_api_token(server, args.token)
    overview = http_json("GET", f"{server}/api/overview", token=token)
    for item in overview.get("master_roots", []):
        kind = " [system disk]" if item.get("is_system") else ""
        print(f"Master: {item['root']} ({item['free_gb']:.1f} GB free){kind}")
    workers = overview.get("workers", [])
    if not workers:
        print("No compute workers registered.")
        return 0

    print(f"{'HOST_NAME':<20} {'IP_ADDR':<16} {'STATUS':<9} {'CORES':<10} {'RAM_FREE/TOT':<14} {'CLEANED':<8} {'SOLVERS'}")
    for w in workers:
        cores_str = f"{w['allocated_cores']}/{w['cpu_cores']}"
        ram_str = f"{w['free_ram_gb']:.1f}/{w['total_ram_gb']:.1f}G"
        solvers_str = ",".join(
            f"{k}{'*' if v.get('installed') else '(sim)'}" for k, v in sorted(w.get("solvers", {}).items())
        )
        print(
            f"{w['hostname']:<20} {w['ip_address']:<16} {w['status']:<9} {cores_str:<10} "
            f"{ram_str:<14} {w.get('cleaned_jobs_count', 0):<8} {solvers_str}"
        )
        for root, free in w.get("scratch_roots", {}).items():
            verified = root in w.get("ansys_tmp_roots", [])
            print(f"    Worker: {root} ({free:.1f} GB free)  ANSYS TMP: {'verified' if verified else 'unavailable'}")
    return 0


def cmd_kill(args: argparse.Namespace) -> int:
    server = resolve_server_url(args.server)
    token = resolve_api_token(server, args.token)
    res = http_json("POST", f"{server}/api/jobs/{args.job_id}/cancel", {}, token=token)
    j = res["job"]
    print(f"Job <{j['job_id']}> kill signal processed (status={j['status']}, cancel_requested={j['cancel_requested']}).")
    return 0


def cmd_peek(args: argparse.Namespace) -> int:
    server = resolve_server_url(args.server)
    token = resolve_api_token(server, args.token)
    last_id = 0
    while True:
        res = http_json("GET", f"{server}/api/jobs/{args.job_id}/logs?after_id={last_id}", token=token)
        for entry in res.get("logs", []):
            print(entry["line"])
            last_id = max(last_id, int(entry["id"]))
        if not args.follow or res["status"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
            break
        time.sleep(1.0)
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    server = resolve_server_url(args.server)
    token = resolve_api_token(server, args.token)
    target = Path(os.path.abspath(Path(args.dir).expanduser()))
    extracted = download_and_extract_result(server, args.job_id, target, purge_staging=args.purge_staging, token=token)
    print(f"Job <{args.job_id}>: unpacked {len(extracted)} file(s) into {target}")
    for rel in extracted:
        print(f"  + {rel}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bsub.py", description="JobQueue LSF-compatible CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    # login
    p_login = sub.add_parser("login", help="Authenticate and save a token for this OS user and Master URL")
    p_login.add_argument("-u", "--user", default="", help="Username")
    p_login.add_argument("-p", "--password", default=None, help="Password (prompts if omitted)")
    p_login.add_argument("--server", default="", help="Master URL")
    p_login.set_defaults(func=cmd_login)

    # submit
    p_sub = sub.add_parser("submit", help="Submit simulation job (LSF bsub)")
    p_sub.add_argument("-s", "--solver", required=True, choices=["ansys", "sigrity", "ads", "hspice", "custom"])
    p_sub.add_argument("-d", "--dir", default=".", help="Operator simulation project directory")
    p_sub.add_argument("--master-root", default="", help="Master storage root listed by bhosts")
    p_sub.add_argument("--worker-root", default="", help="Worker scratch root listed by bhosts")
    p_sub.add_argument("--work-dir", default="", help="Relative work subdirectory, e.g. project/run1")
    p_sub.add_argument("-e", "--entry", required=True, help="Entry netlist/project file relative to -d")
    inputs = p_sub.add_mutually_exclusive_group()
    inputs.add_argument("--aedt-only", action="store_true", help="Upload only the ANSYS .aedt entry in -d")
    inputs.add_argument("--aedb", metavar="FOLDER", help="Upload only the .aedt entry and this sibling .aedb folder for 3D Layout")
    p_sub.add_argument("-q", "--queue", default="normal", choices=["high", "normal", "batch"])
    p_sub.add_argument("-n", "--cores", type=int, default=2, help="Requested CPU cores")
    p_sub.add_argument("-M", "--mem", type=float, default=4.0, help="Requested RAM in GB")
    hosts = p_sub.add_mutually_exclusive_group()
    hosts.add_argument("-m", "--host", default="", help="Pin execution to specific LAN compute host")
    hosts.add_argument("--preferred-host", default="", help="Prefer this host but allow fallback")
    p_sub.add_argument("--solver-version", default="", help="Required AEDT version, e.g. 2026.1")
    p_sub.add_argument("-J", "--name", default="", help="Job name")
    p_sub.add_argument("-a", "--args", default="", help="Extra solver arguments")
    p_sub.add_argument("--mode", default="auto", choices=["auto", "real", "mock"], help="Solver engine mode")
    p_sub.add_argument("--return-mode", default="outputs_only", choices=["outputs_only", "full_workspace"])
    p_sub.add_argument("--wait", action="store_true", help="Stream logs and unpack results back into -d")
    p_sub.add_argument("--purge-staging", action="store_true", help="Remove Master staging zip after pull")
    p_sub.add_argument("-u", "--user", default="", help="Override submit user")
    p_sub.add_argument("--server", default="", help="Master URL")
    p_sub.add_argument("--token", default="", help="Bearer API token")
    p_sub.set_defaults(func=cmd_submit)

    # jobs
    p_jobs = sub.add_parser("jobs", help="List jobs (LSF bjobs)")
    p_jobs.add_argument("-u", "--user", default="")
    p_jobs.add_argument("-s", "--status", default="")
    p_jobs.add_argument("--server", default="")
    p_jobs.add_argument("--token", default="")
    p_jobs.set_defaults(func=cmd_jobs)

    # hosts
    p_hosts = sub.add_parser("hosts", help="List compute nodes (LSF bhosts)")
    p_hosts.add_argument("--server", default="")
    p_hosts.add_argument("--token", default="")
    p_hosts.set_defaults(func=cmd_hosts)

    # kill
    p_kill = sub.add_parser("kill", help="Terminate a job (LSF bkill)")
    p_kill.add_argument("job_id", type=int)
    p_kill.add_argument("--server", default="")
    p_kill.add_argument("--token", default="")
    p_kill.set_defaults(func=cmd_kill)

    # peek
    p_peek = sub.add_parser("peek", help="Inspect job stdout logs (LSF bpeek)")
    p_peek.add_argument("job_id", type=int)
    p_peek.add_argument("-f", "--follow", action="store_true")
    p_peek.add_argument("--server", default="")
    p_peek.add_argument("--token", default="")
    p_peek.set_defaults(func=cmd_peek)

    # pull
    p_pull = sub.add_parser("pull", help="Download and unpack job results into operator directory")
    p_pull.add_argument("job_id", type=int)
    p_pull.add_argument("-d", "--dir", required=True)
    p_pull.add_argument("--purge-staging", action="store_true")
    p_pull.add_argument("--server", default="")
    p_pull.add_argument("--token", default="")
    p_pull.set_defaults(func=cmd_pull)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
