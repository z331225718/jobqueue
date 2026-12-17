# JobQueue Studio — Windows LAN EDA/CAE 分布式仿真调度平台 (`bsub` + Web Studio)

一套面向 **Windows 局域网** 的分布式 EDA/CAE 仿真作业调度系统（复刻 Linux LSF `bsub` / `bjobs` / `bhosts` / `bkill` / `bpeek` 工程体验），面向 **Ansys AEDT / Cadence Sigrity / Keysight ADS / Synopsys HSPICE** 多用户协同场景。

---

## 核心特性

- **多用户认证与 RBAC 权限隔离**：
  - 支持多工程师注册/登录（PBKDF2-HMAC-SHA256 密码哈希 + `HttpOnly` 会话 Cookie + 个人 `jq_...` CLI Bearer Token）。
  - 区分管理员（`admin`，可管理用户账号、暂停/移除算力节点、管理全局任务）与普通工程师（`user`，任务归属严格隔离，仅可操作本人任务）。
- **Architectural Studio Web 工作台**：
  - 默认极简浅色工程工作台 + 一键切换深色模式，提供「调度总览」「计算节点集群」「命令行与令牌」「用户与权限」四大视图与滑出式 `bpeek` 实时终端/结果预览抽屉。
- **操作机集中提交 & 结果自动写回**：
  - **操作机目录直连 (`server_path`)**：多用户只需登录操作机或 Web，仿真结束后结果文件（如 `.aedtresults`、`.s4p`、`.lis` 等）自动写回操作机原目录（`WRITTEN_BACK`）。
  - **浏览器上传 & 远程 CLI (`bsub --wait` / `pull`)**：支持在另一台操作机打包提交、实时追踪日志并自动拉回结果。
- **局域网零依赖算力节点 & 严格零残留**：
  - 计算节点 [worker/worker.py](worker/worker.py) **100% 基于 Python 标准库**（自动绕过系统 HTTP 代理直连局域网）。
  - 自动探测本机商业软件（Ansys AEDT `ansysedt.exe`、Sigrity `PowerSI.exe`、ADS `hpeesofsim.exe`、HSPICE `hspice.exe`），并对无软件测试环境提供 Prototype Mock 引擎。
  - 每个任务在独立临时目录运行，无论成功、失败或 `bkill` 取消，均通过 Win32 Job Object 终止子进程树并执行带重试的 `robust_rmtree` 彻底擦除，上报 `cleanup_verified=True` 零残留审计证明。

---

## 快速启动

### 1. 启动主控机（Master + 操作机）
双击 [start_master.bat](start_master.bat)，或运行：
```powershell
uv sync --all-extras
uv run uvicorn server.main:app --host 0.0.0.0 --port 8000
```
打开浏览器访问 `http://127.0.0.1:8000`（或局域网 IP `http://<Master-IP>:8000`）：
- **初始管理员账号**：`admin` / **密码**：`admin123`（可在页面内直接修改密码或创建工程师账号）。

### 2. 局域网第二台 Windows 接入算力集群（零依赖）
1. 在计算节点打开浏览器登录主控台，进入左侧 **「计算节点集群」**，下载 **`worker_kit.zip`** 并双击 `start_worker.bat`，或直接在计算节点 PowerShell 执行页面提示的一键命令：
   ```powershell
   powershell -ExecutionPolicy Bypass -Command "irm http://<Master-IP>:8000/api/bootstrap/install_worker.ps1 | iex"
   ```
2. 若局域网连接超时，在主控机管理员 PowerShell 放行 TCP 8000 端口：
   ```powershell
   New-NetFirewallRule -DisplayName "JobQueue Master 8000" -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow
   ```

### 3. 查看实时负载与升级节点

主控启动时会自动补齐旧数据库中的监控字段。已有集群请先重启主控，刷新浏览器。待节点上的作业结束后，停止旧 Worker，从「计算节点集群」下载新版套件并启动 v2.2。若已自定义求解器路径，可仅替换 `worker.py`，并把 `worker_config.json` 中的 `heartbeat_interval_sec` 调整为 `2.0`。保留旧配置时仍沿用原上报间隔。

- **刷新频率**　新版 Worker 默认每 2 秒上报一次，页面每 2 秒刷新。CPU 使用率需要两次采样，首次注册后需等待一次心跳。旧版 Worker 仍能上报内存。
- **CPU**　总览按在线节点的物理核数加权计算整机使用率。默认按物理核数注册调度容量，探测失败时回退到逻辑处理器数。可用核数为估算值，每台机器按空闲比例折算的核数向下取整，再与未预留的核数取较小值，最后求和。`--cores` 仍可指定调度额度，页面估算不会超过机器核数。瞬时负载不直接影响任务分发。
- **内存池**　总容量为在线节点物理内存之和。已用量先对每台计算「物理内存总量 − 系统可用内存」，再求和。使用率等于已用量除以总容量。节点详情单独列出作业预留的核数和内存。
- **统计范围**　仅汇总 `ONLINE` 节点。暂停分发的节点可继续查看整机负载，离线节点隐藏实时读数。任一在线节点缺测或采样超时（默认 18 秒）时，相应集群指标显示「—」，其他节点的读数照常更新。

---

## LSF 兼容命令行 (`cli/bsub.py`)

可直接在页面 **「命令行与令牌」** 下载已预配置好个人 API Token 的 `cli_kit.zip`，或先登录一次：

```bat
:: 1. 登录并保存个人 API Token 至 cli_config.json
python cli\bsub.py login -u admin -p admin123 --server http://127.0.0.1:8000

:: 2. 提交 Ansys AEDT 工程到指定节点并等待结果写回原目录
cli\bsub.bat -s ansys -q high -n 8 -M 32 -m zzm -d F:\ansys_test -e top.aedt --wait

:: 3. 查看节点 / 任务 / 实时日志 / 终止任务
cli\bhosts.bat
cli\bjobs.bat
cli\bpeek.bat -f 1005
cli\bkill.bat 1005
```

---

## 运行自动化测试

```powershell
uv run pytest -v
```
测试覆盖：未登录拦截、注册/登录/密码修改、跨用户越权隔离、API Token 轮换与停用吊销、Ansys/Sigrity/ADS/HSPICE 四求解器调度回写、`bsub` CLI 闭环、`bkill` 取消与算力机零残留验证。
