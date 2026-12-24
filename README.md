# JobQueue Studio — Windows LAN EDA/CAE 分布式仿真调度平台 (`bsub` + Web Studio)

一套面向 **Windows 局域网** 的分布式 EDA/CAE 仿真作业调度系统（复刻 Linux LSF `bsub` / `bjobs` / `bhosts` / `bkill` / `bpeek` 工程体验），面向 **Ansys AEDT / Cadence Sigrity / Keysight ADS / Synopsys HSPICE** 多用户协同场景。

---

## 核心特性

- **多用户认证与 RBAC 权限隔离**：
  - 默认由管理员开设工程师账号。支持多账号同时登录、同一账号多端在线和单端退出。浏览器使用 `HttpOnly` 会话 Cookie，登录无空闲或固定时限。共用设备时请主动退出。CLI 使用个人 `jq_...` 令牌。
  - 区分管理员（`admin`，可管理用户账号、暂停/移除算力节点、管理全局任务）与普通工程师（`user`，任务归属严格隔离，仅可操作本人任务）。
- **Architectural Studio Web 工作台**：
  - 默认极简浅色工程工作台 + 一键切换深色模式，提供「调度总览」「计算节点集群」「命令行与令牌」「用户与权限」四大视图与滑出式 `bpeek` 实时终端/结果预览抽屉。
- **操作机集中提交 & 结果自动写回**：
  - **主控目录直连 (`server_path`)**　普通用户仅能浏览和提交本人主控工程目录，管理员可管理其他授权工程。写回前重新校验账号和目录。任务结束前，其他任务不能再直连同一目录或其父子目录。
  - **本机上传**　新建任务默认使用此模式。点击提交才上传，完成后在任务详情下载结果 ZIP。需要自动写回时可切到「主控目录直连」。
    - **ANSYS**　点「选择 .aedt 文件」，所选文件自动作为入口。普通工程只上传该文件，不附带同目录的其他工程、结果或外部依赖。
    - **HFSS 3D Layout**　页面会在本机检查文件首尾的设计标记，未自动识别时请手动勾选「HFSS 3D Layout」。再选择配套的 `.aedb` 文件夹本身，根目录需含 `edb.def`。上传后 `板卡.aedt` 和 `板卡.aedb/` 保持同级，数据库保留子目录。含入口超过 1000 个文件时请使用 CLI 或主控目录直连。
    - **其他求解器**　点「浏览目录」选择整个工程后核对入口主文件，或点「选择 ZIP」。多个同名工程按相对路径区分，超过 1000 个文件时请先压缩。
    - 页面生成的 ANSYS 本机上传命令需在工程目录运行。普通工程用 `bsub -s ansys -e "板卡.aedt" --aedt-only`，3D Layout 用 `bsub -s ansys -e "板卡.aedt" --aedb "板卡.aedb"`。不传这两个参数时 CLI 仍打包整个工程目录。
  - **远程 CLI**　使用 `bsub --wait` 或 `pull` 在操作机拉回结果。
- **局域网零依赖算力节点 & 严格零残留**：
  - 计算节点 [worker/worker.py](worker/worker.py) **100% 基于 Python 标准库**（自动绕过系统 HTTP 代理直连局域网）。
  - Worker v2.9 起，真实仿真与模拟任务均无运行时限，旧任务中的 `timeout_sec` 不再终止求解。可在页面或用 `bkill` 手动取消。节点失联时保留作业并等待核实。
  - 自动探测本机商业软件（Ansys AEDT `ansysedt.exe`、Sigrity `PowerSI.exe`、ADS `hpeesofsim.exe`、HSPICE `hspice.exe`），并对无软件测试环境提供 Prototype Mock 引擎。
  - 每个任务在独立临时目录运行，无论成功、失败或 `bkill` 取消，均通过 Win32 Job Object 终止子进程树并执行带重试的 `robust_rmtree` 彻底擦除，上报 `cleanup_verified=True` 零残留审计证明。

---

## 快速启动

### 1. 启动主控机

首次安装先运行 `uv sync --all-extras`，再双击 [start_master.bat](start_master.bat)，或在仓库根目录运行以下命令。

```powershell
uv run python -m server.launch
```

主控默认监听 `0.0.0.0:8000`。同组成员用 `http://主控内网IP:8000` 打开工作台。HTTP 明文传输登录信息、令牌和工程文件，请只向可信组内网段开放端口。仅在本机使用时设置 `JOBQUEUE_HOST=127.0.0.1`。首次启动在终端为 `admin` 设置至少 12 位的密码，随后登录「用户与权限」创建工程师账号。无人值守部署要通过受保护的服务环境提供 `JOBQUEUE_ADMIN_PASS`。注册默认关闭。

**多人使用**　按[部署与升级指南](docs/multiuser-production.md)配置主控工作目录、节点密钥及服务账号权限。旧库若仍使用内置管理员密码，必须显式配置新密码后才能启动。HTTP 无需证书，已有 HTTPS 部署可以继续使用。

### 2. 接入计算节点

在主控的 `JOBQUEUE_WORKER_KEYS` 中为每台 Windows 机器登记独立的节点 ID 和密钥。通过可信渠道将对应密钥单独交给该节点。节点设置 `JOBQUEUE_WORKER_ID` 和 `JOBQUEUE_WORKER_KEY` 后，从主控的「计算节点集群」下载 `worker_kit.zip`，解压并在同一环境运行 `start_worker.bat`。本机 Worker 也需要密钥。分发包里没有密钥。

### 提交时选择工作目录

打开「提交分布式仿真作业」，先选执行节点，再根据剩余空间选择「主控目录」和「节点目录」。主控保存上传包与结果包，节点负责解压、仿真及求解器临时文件。「我的工作子目录」可填 `产品A/第一轮` 这样的相对路径，任务之间独立。完成后节点清理本次计算目录，主控结果仍可下载。直连工程仍按原有规则写回。

- 主控和 Worker v2.8 起在未指定目录的 Windows 机器上优先使用非系统固定盘，自动模式选择可用空间最大的合格目录。旧 Worker 需先升级再使用节点选盘和工作子目录。
- **ANSYS / HFSS** 使用自动或真实模式时，节点 TMP 必须是已核验的非系统盘。提交窗口显示预计位置，Worker 启动前复检，并将 Windows 临时目录变量与 AEDT 的 `TempDirectory` 指向同一任务目录。完整路径见任务日志。其他求解器和模拟测试允许显式选择系统盘，页面会提示。
- **查看磁盘** 在「调度总览」查看工作盘剩余空间。进入「计算节点集群」查看每个固定盘的总量、余量、使用率、系统盘标记和当前任务的 TMP 盘。旧节点请升级至 Worker v2.9 后再运行真实 ANSYS。
- 主控可用 `JOBQUEUE_STAGING_ROOTS` 限定可选目录，节点可用 `JOBQUEUE_SCRATCH_ROOTS`。多个绝对路径以分号分隔。只需移动大文件时可以保留原数据库位置。
- 命令行运行 `bhosts` 查看目录，提交时使用 `--master-root`、`--worker-root`、`--work-dir`。例如

```bat
cli\bsub.bat -s hspice -d D:\projects\board -e top.sp --master-root D:\JobQueue\staging --worker-root F:\JobQueue\scratch --work-dir board/run1 --wait
```

### 3. 查看实时负载与升级节点

先停止新提交，等待作业结束，停止旧服务并备份数据库和暂存区。启动新版主控会自动迁移数据库。更新 Worker 脚本、CLI 和浏览器页面，确认节点认证、心跳及模拟任务成功后恢复派发。旧版未携带节点凭据的 Worker 不能接入。保留自定义求解器配置时，检查 `worker_config.json` 里的主控地址和 `heartbeat_interval_sec`，新版默认每 2 秒上报。

**HFSS 进度**　在任务详情查看网格、自适应迭代和扫频的最近记录。Worker v2.7 起每隔约 1.5 秒检查当前工程的 `.aedtresults` 目录，支持 HFSS 3D 的 `.profile`、`.EMConvData` 以及原有的 `profile.txt` 和 `convergence.txt`。完整报告写出前，还会读取本次求解成功写出的逐轮 `.su` 和逐频点 `*_SU.txt` 文件。浏览器约每 2 秒刷新一次。进度更新取决于 AEDT 写文件的时机。等待求解记录时，页面显示运行时长和可用的 CPU、内存采样曲线。查看多设计作业时可按设计与求解目录切换。

- **收敛**　显示最近的 Pass、四面体数量、最大 ΔS 与目标值。收敛状态以求解器的明确记录为准。当前轮还没有 ΔS 时会标明上一条误差所属的轮次。
- **扫频**　插值扫频显示基点编号、频率和 S 矩阵误差，单独列出输出点数。曲线中断表示对应基点未记录误差。仅有逐频点文件时，按求解编号分别统计已记录的频率。只有日志明确给出当前点或完成点数时才显示分数进度。
- **历史作业**　旧 Worker 没有上报详细记录时，有结果权限的用户可以在任务详情查看回传的求解报告。原始报告过大时，浏览器优先读取同一工程和设计变体的 `.aedtexport` 目录中的 `.prof` 和 `.conv` 文件。每个文本文件最多 256 KiB，每单最多读取 16 个文件。已清理的结果包或超出大小限制的记录无法完整回放。文件预览位于日志下方，默认折叠。

**终止作业**　在任务列表或详情点击 `bkill`。排队任务立即取消，已分发的任务显示「等待 Worker 停止」。v2.3 即使没有控制台输出也会约每 0.75 秒查询一次取消请求，停止本次任务的进程树并清理临时目录。主控收到完成报告后显示 `CANCELLED` 并释放资源。主控先接受取消时会拒绝该任务的结果写回，已进入 `STAGE_OUT` 的任务则完成写回。只刷新网页无法更新已经运行的旧 Worker。

- **刷新频率**　新版 Worker 默认每 2 秒上报一次，页面每 2 秒刷新。CPU 使用率需要两次采样，首次注册后需等待一次心跳。
- **CPU**　总览按在线节点的物理核数加权计算整机使用率。默认按物理核数注册调度容量，探测失败时回退到逻辑处理器数。预估空闲核数按每台机器的空闲比例向下取整，再与未预留的核数取较小值，最后求和。`--cores` 可指定调度额度。整机独占期间，剩余空闲核也不能接新作业。
- **内存池**　总容量为在线节点物理内存之和。已用量先对每台计算「物理内存总量 − 系统可用内存」，再求和。使用率等于已用量除以总容量。节点详情单独列出作业预留的核数和内存。
- **统计范围**　仅汇总 `ONLINE` 节点。暂停分发的节点可继续查看整机负载，离线节点隐藏实时读数。任一在线节点缺测或采样超时（默认 18 秒）时，相应集群指标显示「—」，其他节点的读数照常更新。

---

### 4. 自动调度与资源核对

- **自动选机**　主控按优先级、用户正在占用的节点数和等待顺序匹配空闲节点。每台主机同时只接一单。资源不足时保留在 `QUEUED`，详情中列出阻塞原因。选「偏好主机」可自动改派，严格指定主机则只等该机。
- **启动前复检**　主控检查最近心跳、轮询、CPU、可用物理内存、临时盘和求解器版本。Worker 在下载输入前、启动求解前复检。可派内存为当前系统可用内存扣除安全余量，复检不足时退回重新选机。
- **Ansys 参数**　`auto` 和 `real` 都要求真实 AEDT，测试请显式选择 `mock`。单核和多核都按申请下发核数，按申请内存占物理内存的比例向下取整为 RAM Limit。无法表示为 1% 至 99% 时跳过该节点。任务详情分开显示申请、调度预留、Worker 下发、AEDT 日志回显和进程树采样。RAM Limit 是求解器配置，进程仍可能超过该值。
- **待核实**　主控默认超过 30 秒未收到本次作业的心跳时显示 `RECONCILING`，仍保留整机资源。详情里可对照作业上次联系时间和节点心跳时间。远端仍在计算时请保留原 Worker，避免重排或重复提交。原执行回连后自动恢复之前的阶段。管理员核实原进程树已经退出后，才可在详情中结束任务或重新排队。已进入结果回写的任务不能重排。
- **作业心跳**　主控和 Worker 均升级后，v2.6 在节点心跳中附带当前作业号和执行编号。即使日志上报阻塞，主控也能确认原执行并传回取消请求。旧 Worker 仍通过日志接口上报作业心跳。独立任务请使用不同工程目录，避免写回同名结果文件。

详见[调度策略、环境变量与验证范围](docs/hfss-scheduling.md)。

### 5. HFSS 过孔工作台回执核验与主控升级

与 HFSS 过孔优化工作台（2.1.9 及以上）联用时，请**先升级 JobQueue Master**，再派发新任务：

- **主控升级与精确查询**：升级前请等待在途作业结束并备份数据库。重启主控会自动补齐索引（`idx_jobs_name_id`）及缺失列。新版 `GET /api/jobs` 支持 `job_name` 精确过滤后再 `limit`，供工作台丢回执时按唯一名称精准找单。历史上由旧版 Master 创建且未记录 `solver_version` 的旧作业行在升级后仍保持为空，主控不会按申请参数自动补填。
- **工作台严格成功回执**：对于 `solver=ansys`、`submit_mode=upload` 且作业名匹配 `via-<32位小写十六进制>` 的工作台作业，主控在锁外核验暂存结果包后再原子提交终态。满足以下全部条件方可记为 `SUCCEEDED`：整数 `exit_code=0`、已完成 `STAGE_OUT` 且 `return_status=READY_FOR_DOWNLOAD`、暂存 `result.zip` 完整且路径与大小合规、`returned_files` 与压缩包逐文件一致、根目录含有效 `_jobqueue_run_summary.json`（作业号、求解器、执行引擎、状态、退出码匹配），以及至少一份非空且非 `_jobqueue_` 前缀的求解输出。普通作业与 Web 上传仍沿用既有协议。
- **单案补导曲线与多案托管边界**：工作台单案作业允许在成功后从回传的原生结果补导曲线，因此主控不强制所有成功作业当场包含 `.s4p`；多案托管 `optimizer` 才要求结果中含唯一 `.s4p`。
- **异常自动转失败并释放算力**：若上述核验未通过，主控拒绝将其标为 `SUCCEEDED`，直接转为终态 `FAILED`、立即释放算力节点核数与内存，并在作业错误信息与事件中写入固定错误码 `VIA_RECEIPT_INVALID[<字段>]`。同次执行（相同 `execution_id` 与 `worker_id`）因断线重报 `/complete` 时保持幂等，不重复累加 `cleaned_jobs_count`。

| 错误码分类 | 含义 |
| --- | --- |
| `VIA_RECEIPT_INVALID[exit_code]` | 成功回执缺少整数退出码 `0`（含空值、布尔、字符串、浮点或非零） |
| `VIA_RECEIPT_INVALID[stage_out]` | 未先完成 `STAGE_OUT` / `READY_FOR_DOWNLOAD`，或核验期间发布状态变更 |
| `VIA_RECEIPT_INVALID[archive]` | `result.zip` 缺失、损坏、超限（16 GiB 压缩 / 64 GiB 解压）或核验期间变化 |
| `VIA_RECEIPT_INVALID[returned_files]` | 文件清单与压缩包不一致，或含非法路径、重名、链接、加密及不支持压缩格式 |
| `VIA_RECEIPT_INVALID[summary]` | 根目录缺少有效 `_jobqueue_run_summary.json`、超 1 MiB 或含重复 JSON 键 |
| `VIA_RECEIPT_INVALID[job_id]` / `[solver]` / `[execution_engine]` / `[status]` / `[summary_exit_code]` | 运行摘要中的对应字段与作业记录或执行模式不符 |
| `VIA_RECEIPT_INVALID[outputs]` | 除 `_jobqueue_*` 辅助文件外缺少任何非空求解输出 |

---

## LSF 兼容命令行 (`cli/bsub.py`)

「命令行与令牌」页面提供 `cli_kit.zip`，套件不含账号凭据。解压时请保留与 `bsub.py` 同级的 `server` 子目录，其中包含 ZIP 安全处理模块。在独立的 Windows 用户配置中登录一次，CLI 按主控地址保存令牌。输入密码时使用交互提示，不要把密码写在命令行或批处理文件里。以下示例在仓库根目录运行，使用下载套件时省去 `cli\` 前缀。

```bat
:: 1. 登录并记住本人的主控地址
python cli\bsub.py login -u engineer01 --server http://192.168.1.20:8000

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
uv run python -X utf8 tests/check_multiuser_readiness.py
node --test "tests/*.test.js"
```
测试覆盖：未登录拦截、注册/登录/密码修改、跨用户越权隔离、API Token 轮换与停用吊销、Ansys/Sigrity/ADS/HSPICE 四求解器调度回写、`bsub` CLI 闭环、`bkill` 取消、算力机零残留验证，以及工作台成功回执核验与 `job_name` 精确查单（`tests/test_completion_receipts.py`）。
