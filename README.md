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
  - **本机上传**　新建任务默认使用此模式。点击「浏览目录」打开系统文件夹选择框，选中整个工程后核对入口主文件。多个同名工程按相对路径区分。点击提交才上传，完成后在任务详情下载结果 ZIP。文件超过 1000 个时请先压缩，再点「选择 ZIP」。需要自动写回时可切到「主控目录直连」。
  - **远程 CLI**　使用 `bsub --wait` 或 `pull` 在操作机拉回结果。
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

主控启动时自动补齐旧数据库字段。已有集群请先等所有作业结束，备份数据库，再重启主控并刷新浏览器。逐台暂停分发，待节点空闲后停止旧 Worker，从「计算节点集群」下载新版套件并启动 v2.5，确认注册后恢复分发。若已自定义求解器路径，可仅替换 `worker.py`，保留 `worker_config.json`。将其中的 `heartbeat_interval_sec` 调整为 `2.0` 可启用 2 秒上报。旧 Worker 仍可在线，真实 Ansys 作业仅派给支持执行编号的新版节点。

**HFSS 进度**　在任务详情查看网格、自适应迭代和扫频的最近记录。Worker v2.4 每隔约 1.5 秒检查当前工程的 `.aedtresults` 目录，读取变化的 `profile.txt` 和 `convergence.txt`。浏览器约每 2 秒刷新一次。进度取决于 AEDT 写出记录的时机，空白表示还没有相应数据。查看多设计作业时可按设计与求解目录切换。

- **收敛**　显示最近的 Pass、四面体数量、最大 ΔS 与目标值。收敛状态以求解器的明确记录为准。当前轮还没有 ΔS 时会标明上一条误差所属的轮次。
- **扫频**　插值扫频显示基点编号、频率和 S 矩阵误差，单独列出输出点数。离散扫频只显示日志明确给出的当前点或完成点数。曲线中断表示对应基点未记录误差。
- **历史作业**　有结果权限的用户打开旧任务时，浏览器可从结果包读取小于等于 256 KiB 的上述文本记录，最多读取 16 个文件。已清理的结果包或超出大小限制的记录无法完整回放。文件预览位于日志下方，默认折叠。

**终止作业**　在任务列表或详情点击 `bkill`。排队任务立即取消，已分发的任务显示「等待 Worker 停止」。v2.3 即使没有控制台输出也会约每 0.75 秒查询一次取消请求，停止本次任务的进程树并清理临时目录。主控收到完成报告后显示 `CANCELLED` 并释放资源。主控先接受取消时会拒绝该任务的结果写回，已进入 `STAGE_OUT` 的任务则完成写回。只刷新网页无法更新已经运行的旧 Worker。

- **刷新频率**　新版 Worker 默认每 2 秒上报一次，页面每 2 秒刷新。CPU 使用率需要两次采样，首次注册后需等待一次心跳。旧版 Worker 仍能上报内存。
- **CPU**　总览按在线节点的物理核数加权计算整机使用率。默认按物理核数注册调度容量，探测失败时回退到逻辑处理器数。预估空闲核数按每台机器的空闲比例向下取整，再与未预留的核数取较小值，最后求和。`--cores` 可指定调度额度。整机独占期间，剩余空闲核也不能接新作业。
- **内存池**　总容量为在线节点物理内存之和。已用量先对每台计算「物理内存总量 − 系统可用内存」，再求和。使用率等于已用量除以总容量。节点详情单独列出作业预留的核数和内存。
- **统计范围**　仅汇总 `ONLINE` 节点。暂停分发的节点可继续查看整机负载，离线节点隐藏实时读数。任一在线节点缺测或采样超时（默认 18 秒）时，相应集群指标显示「—」，其他节点的读数照常更新。

---

### 4. 自动调度与资源核对

- **自动选机**　主控按优先级、用户正在占用的节点数和等待顺序匹配空闲节点。每台主机同时只接一单。资源不足时保留在 `QUEUED`，详情中列出阻塞原因。选「偏好主机」可自动改派，严格指定主机则只等该机。
- **启动前复检**　主控检查最近心跳、轮询、CPU、可用物理内存、临时盘和求解器版本。Worker 在下载输入前、启动求解前复检。可派内存为当前系统可用内存扣除安全余量，复检不足时退回重新选机。
- **Ansys 参数**　`auto` 和 `real` 都要求真实 AEDT，测试请显式选择 `mock`。单核和多核都按申请下发核数，按申请内存占物理内存的比例向下取整为 RAM Limit。无法表示为 1% 至 99% 时跳过该节点。任务详情分开显示申请、调度预留、Worker 下发、AEDT 日志回显和进程树采样。RAM Limit 是求解器配置，进程仍可能超过该值。
- **失联**　作业默认超过 30 秒无联系即进入 `RECONCILING`，保留整机资源。原执行回连可继续。管理员核实原进程树已经退出后，才可在详情中结束任务或重新排队。已进入结果回写的任务不能重排。独立任务请使用不同工程目录，避免写回同名结果文件。

详见[调度策略、环境变量与验证范围](docs/hfss-scheduling.md)。

## LSF 兼容命令行 (`cli/bsub.py`)

可直接在页面 **「命令行与令牌」** 下载已预配置好个人 API Token 的 `cli_kit.zip`，或先登录一次：

```bat
:: 1. 登录并保存个人 API Token 至 cli_config.json
python cli\bsub.py login -u admin -p admin123 --server http://127.0.0.1:8000

:: 2. 自动选择合格节点并等待结果写回原目录
cli\bsub.bat -s ansys -q high -n 8 -M 32 --solver-version 2026.1 -d F:\ansys_test -e top.aedt --wait
:: 如需偏好特定主机可增加 --preferred-host zzm，严格绑定则增加 -m zzm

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
node --test tests/hfss-progress.test.js tests/job-resources.test.js tests/project-upload.test.js
```
测试覆盖：未登录拦截、注册/登录/密码修改、跨用户越权隔离、API Token 轮换与停用吊销、Ansys/Sigrity/ADS/HSPICE 四求解器调度回写、`bsub` CLI 闭环、`bkill` 取消与算力机零残留验证。
