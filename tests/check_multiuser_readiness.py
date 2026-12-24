"""在临时库复查多用户访问边界。单独执行，不连接已部署的主控。"""

from __future__ import annotations

import os
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient


def run(root: Path) -> int:
    # 在导入 server 前指定所有运行目录。脚本仅在独立进程中调用。
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    passwords = {name: secrets.token_urlsafe(24) for name in ("check_admin", "alice", "bob")}
    for name in list(os.environ):
        if name.startswith("JOBQUEUE_"):
            os.environ.pop(name)
    os.environ.update(
        JOBQUEUE_DATA_DIR=str(root / "data"),
        JOBQUEUE_DB_PATH=str(root / "data" / "check.db"),
        JOBQUEUE_DEMO_ROOT=str(root / "demo"),
        JOBQUEUE_ADMIN_USER="check_admin",
        JOBQUEUE_ADMIN_PASS=passwords["check_admin"],
    )
    from server import config, db, main

    paths = (config.DATA_DIR, db.DB_PATH, main.STAGING_DIR, main.DEMO_ROOT)
    if not all(p.resolve().is_relative_to(root) for p in paths):
        raise RuntimeError("运行路径不在临时目录，已停止")

    results: list[bool] = []

    def check(title: str, passed: bool) -> None:
        results.append(passed)
        print(f"[{'通过' if passed else '未通过'}] {title}")

    with TestClient(main.app, base_url="https://testserver") as admin, ExitStack() as clients:
        def client() -> TestClient:
            c = TestClient(main.app, base_url="https://testserver")
            clients.callback(c.close)
            return c

        def login(c: TestClient, name: str) -> dict:
            reply = c.post("/api/auth/login", json={"username": name, "password": passwords[name]})
            reply.raise_for_status()
            return reply.json()

        admin_login = login(admin, "check_admin")
        check("浏览器登录不返回明文会话或 CLI 令牌",
              "session_token" not in admin_login and "api_token" not in admin_login["user"])
        check("默认不开放注册", admin.get("/api/auth/settings").json()["registration_enabled"] is False)
        ids = {}
        for name in ("alice", "bob"):
            response = admin.post("/api/users", json={"username": name, "password": passwords[name]})
            response.raise_for_status()
            ids[name] = response.json()["user"]["user_id"]

        guest, first, second, peer = (client() for _ in range(4))
        with ThreadPoolExecutor(3) as pool:
            sign_ins = list(pool.map(login, [first, second, peer], ["alice", "alice", "bob"]))
        names = [c.get("/api/auth/me").json()["user"]["username"] for c in (first, second, peer)]
        check("并发登录后各设备账号正确", names == ["alice", "alice", "bob"])
        check("未登录者无法查任务", guest.get("/api/jobs").status_code == 401)
        check("普通用户无法列出账号", peer.get("/api/users").status_code == 403)
        stale_context = sign_ins[0]["session_context"]
        check("同浏览器换号后拒绝旧页写入", peer.post(
            "/api/auth/profile", headers={"X-JQ-Session-Context": stale_context}, json={"display_name": "stale"},
        ).status_code == 409)

        first.post("/api/auth/logout").raise_for_status()
        codes = [c.get("/api/auth/me").status_code for c in (first, second, peer)]
        check("退出仅结束本次浏览器会话", codes == [401, 200, 200])

        fields = {
            "submit_mode": "web_upload", "entry_file": "test.sp", "solver": "hspice",
            "solver_mode": "mock", "submit_user": "bob",
        }
        files = {"files": ("test.sp", b"* local test\n.end\n")}
        response = second.post("/api/jobs/submit_upload", data=fields, files=files)
        response.raise_for_status()
        job = response.json()["job"]
        jid = job["job_id"]
        path = f"/api/jobs/{jid}"
        check("提交人以服务端登录身份为准", job["submit_user"] == "alice")
        # 直接写入测试日志，避免启动 Worker 或调用求解器。
        with db.get_conn() as conn:
            conn.execute("INSERT INTO job_logs(job_id, ts, line) VALUES (?, 1, 'sample-log')", (jid,))
        check("本人可查看日志", "sample-log" in second.get(path + "/logs").text)
        check("管理员可查看详情", admin.get(path).status_code == 200)
        denied = {403, 404}
        for params in ({}, {"submit_user": "alice"}):
            response = peer.get("/api/jobs", params=params)
            safe = response.status_code in denied or (
                response.status_code == 200 and "test.sp" not in response.text
            )
            check("他人的入口文件名不出现在" + ("指定用户查询" if params else "默认列表"), safe)
        check("他人无法读完整任务详情", peer.get(path).status_code in denied)
        check("他人无法读任务日志", peer.get(path + "/logs").status_code in denied)
        check("他人无法取消任务", peer.post(path + "/cancel").status_code in denied)
        check("他人无法确认收件", peer.post(path + "/ack_return", json={}).status_code in denied)
        response = second.post(
            "/api/jobs/submit_upload",
            data={**fields, "submit_mode": "server_path", "operator_dir": str(root / "demo")},
            files=files,
        )
        check("文件上传不能指定主控自动写回", response.status_code in {400, 403, 422} or (
            response.is_success and response.json()["job"]["submit_mode"] != "server_path"
        ))
        response = guest.post("/api/workers/register", json={"worker_id": "test01", "hostname": "test01"})
        check("未认证节点无法注册", response.status_code in {401, 403})

        active = peer.cookies["jq_session"]
        headers = {"Authorization": "Bearer " + active}
        guest.get("/api/auth/me", headers=headers).raise_for_status()
        guest.post("/api/auth/logout", headers=headers).raise_for_status()
        check("使用会话 Bearer 退出后旧会话失效",
              guest.get("/api/auth/me", headers=headers).status_code == 401)

        login(first, "alice")
        first.post("/api/auth/password", json={
            "current_password": passwords["alice"], "new_password": secrets.token_urlsafe(24),
        }).raise_for_status()
        check("自行改密后其他浏览器须重新登录", second.get("/api/auth/me").status_code == 401)

        # 用独立账号检查重置密码，避免上一项的会话撤销影响判断。
        login(peer, "bob")
        key = peer.post("/api/auth/token/reveal", json={"password": passwords["bob"]}).raise_for_status().json()["api_token"]
        headers = {"Authorization": "Bearer " + key}
        guest.get("/api/auth/me", headers=headers).raise_for_status()
        bob_url = f"/api/users/{ids['bob']}"
        passwords["bob"] = secrets.token_urlsafe(24)
        admin.patch(bob_url, json={"new_password": passwords["bob"]}).raise_for_status()
        check("管理员重置密码后旧会话失效", peer.get("/api/auth/me").status_code == 401)
        check("管理员重置密码后旧 CLI 令牌失效", guest.get("/api/auth/me", headers=headers).status_code == 401)

        login(peer, "bob")
        admin.patch(bob_url, json={"role": "admin"}).raise_for_status()
        check("提权后旧会话不能直接管理用户", peer.get("/api/users").status_code in {401, 403})

    failed = results.count(False)
    print(f"共 {len(results)} 项，{failed} 项未通过。详见 docs/multiuser-production-review.md。")
    return int(bool(failed))


if __name__ == "__main__":
    with TemporaryDirectory(prefix="jq_readiness_") as folder:
        raise SystemExit(run(Path(folder).resolve()))
