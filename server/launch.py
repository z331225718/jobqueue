"""Start a single Master on loopback or a TLS-protected LAN listener."""

import asyncio
import getpass
import ipaddress
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import uvicorn

from . import auth, config


def tls_options(host: str) -> dict[str, str]:
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host.lower() == "localhost"
    cert, key = (os.getenv(name, "").strip() for name in ("JOBQUEUE_TLS_CERTFILE", "JOBQUEUE_TLS_KEYFILE"))
    if not (cert or key) and local:
        return {}
    if not (cert and key and Path(cert).is_file() and Path(key).is_file()):
        raise SystemExit(
            "局域网监听需要有效的 JOBQUEUE_TLS_CERTFILE 和 JOBQUEUE_TLS_KEYFILE。"
            "如使用本机 HTTPS 反向代理，请改为监听 127.0.0.1。"
        )
    return {"ssl_certfile": cert, "ssl_keyfile": key}


def _empty_installation() -> bool:
    # A failed, noninteractive first start may already have created the schema.
    if not config.DB_PATH.exists():
        return True
    with closing(sqlite3.connect(config.DB_PATH.as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone():
            return True
        return conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None


def run_server(server: uvicorn.Server) -> None:
    if sys.platform == "win32" and server.config.is_ssl:
        # On Windows, a browser closing a TLS socket can leave Proactor waiting
        # for a connection_lost callback after WSAECONNRESET during shutdown.
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(server.serve())
    else:
        server.run()


def main() -> None:
    tls = tls_options(config.HOST)
    if not os.getenv("JOBQUEUE_ADMIN_PASS") and sys.stdin and sys.stdin.isatty() and _empty_installation():
        password = getpass.getpass("首次启动，请设置管理员密码（至少 12 位）> ")
        error = auth.new_password_error(password)
        if error:
            raise SystemExit(error)
        if password != getpass.getpass("再次输入管理员密码 > "):
            raise SystemExit("两次密码不一致")
        os.environ["JOBQUEUE_ADMIN_PASS"] = password
    server = uvicorn.Server(uvicorn.Config("server.main:app", host=config.HOST, port=config.PORT, **tls))
    try:
        run_server(server)
    except KeyboardInterrupt:
        return
    if not server.started:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
