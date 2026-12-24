# JobQueue 多用户生产部署与升级

适用于一台 Windows 主控和受信计算节点。主控使用本地 SQLite，按单进程运行。不要启动多个共享同一数据库的调度器。示例中的主机名、节点名、证书和目录都要换成现场值。

## 升级现有系统

1. 暂停新提交，等队列和正在执行、写回、待核对的任务全部结束。不要在仍有旧节点执行任务时切换协议。关闭 Worker 和主控，备份主控数据目录（包含 SQLite 及其 WAL、暂存区）、工程和节点配置。需要回退时，停机后成套恢复旧程序和对应备份。
2. 用独立的 Windows 服务账号运行主控。只给该账号和授权运维人员访问数据库、备份、密钥、暂存区和证书私钥的权限。工程根目录建议与程序和数据库平级分开。使用 NTFS 权限控制每个工程目录，避免其他人在打包或写回时改动文件。
3. 配置主控访问地址、节点登记表和工程根目录后启动主控。启动时自动补列和索引。新库默认管理员名为 `admin`，可以用 `JOBQUEUE_ADMIN_USER` 指定。新密码长度为 12 至 512 位。无人值守首次安装，或旧库首个管理员仍使用原内置密码时，需通过服务环境提供新的 `JOBQUEUE_ADMIN_PASS`。旧默认密码会被替换，该管理员的会话和 CLI 令牌一并撤销。正常已有密码不会被这个变量覆盖。成功初始化后从服务配置移除该变量。
4. 升级所有 Worker 和 CLI，刷新浏览器。让用户轮换可能留在旧安装包或共用 `cli_config.json` 中的令牌，并移除旧副本。旧库中未改密的其他用户和既有令牌不会统一作废。管理员应核查历史账号和作业归属，处理不再需要的账号及弱密码。
5. 确认已登记节点上线，分别用两个普通账号提交同名模拟任务，复核日志、结果、改密和退出。再使用脱敏的实际规模工程验证求解器、许可证、下载速度及磁盘余量。旧版直连作业缺少新的写回授权，若仍有任务遗留，不会自动覆盖原目录，需下载结果核对。

## 配置主控

可在服务管理器中注入环境变量。以下 PowerShell 在当前终端临时配置一个节点。为每个节点用密钥管理器生成独立的高熵随机值，例如 32 个随机字节的 Base64 编码。密钥至少 32 个可打印 ASCII 字符，两端值一致，不得有首尾空白。不要把密钥写入仓库、命令行参数、截图或聊天记录。

```powershell
$env:JOBQUEUE_HOST = '0.0.0.0'
$env:JOBQUEUE_PORT = '8000'
$env:JOBQUEUE_PUBLIC_URL = 'http://192.168.1.20:8000'
$env:JOBQUEUE_STAGING_ROOTS = 'D:\JobQueue\staging;F:\JobQueue\staging'
$env:JOBQUEUE_PROJECT_ROOT = 'D:\JobQueueProjects'
$nodeKey = [System.Net.NetworkCredential]::new('', (Read-Host 'win-eda01 的独立密钥' -AsSecureString)).Password
$env:JOBQUEUE_WORKER_KEYS = @{ 'win-eda01' = $nodeKey } | ConvertTo-Json -Compress
Remove-Variable -Name nodeKey
uv run python -m server.launch
```

- 在旧库迁移或无人值守初始化前，由安全的服务配置注入 `JOBQUEUE_ADMIN_PASS`。手工迁移可在上述启动命令前执行以下一行。

```powershell
$env:JOBQUEUE_ADMIN_PASS = [System.Net.NetworkCredential]::new('', (Read-Host '设置新的管理员密码' -AsSecureString)).Password
```

- `JOBQUEUE_WORKER_KEYS` 是从节点 ID 到密钥的 JSON 对象，增加节点时在同一对象内增加键值对。节点 ID 不重复，密钥也不能复用。没有登记时所有节点认证均被拒绝。删除面板里的节点记录不撤销密钥，撤销需从登记表移除对应项并重启主控。密钥轮换前先暂停派发并排空节点。
- 主控默认监听 `0.0.0.0:8000`，请用防火墙只对可信组内网段放行端口。HTTP 会明文传输账号密码、令牌、节点密钥和文件，详见 [MDN 对传输保护的说明](https://developer.mozilla.org/en-US/docs/Web/Security/Defenses/Transport_Layer_Security)。只需本机访问时设置 `JOBQUEUE_HOST=127.0.0.1`。
- `JOBQUEUE_PUBLIC_URL` 是页面和套件使用的地址，示例 IP 请换成主控实际内网地址。省略时按浏览器访问地址生成，因此要用主控内网 IP 或主机名打开页面再下载套件。切到 HTTP 时清除 `JOBQUEUE_TLS_CERTFILE`、`JOBQUEUE_TLS_KEYFILE` 和 `JOBQUEUE_SECURE_COOKIE=1`，更新公开地址、客户端配置后重新登录。
- 如需 HTTPS，同时设置 `JOBQUEUE_TLS_CERTFILE`、`JOBQUEUE_TLS_KEYFILE` 为有效证书及私钥路径，将公开地址改为 HTTPS。证书须匹配访问地址且受客户端和节点信任。只传入一项或路径不存在会停止启动。
- 使用同机 HTTPS 反向代理时，主控监听 `127.0.0.1`，不配置主控 TLS 文件，设置 `JOBQUEUE_PUBLIC_URL` 为外部 HTTPS 地址并设置 `JOBQUEUE_SECURE_COOKIE=1`。代理须校验并保留外部 Host，覆盖客户端传入的转发头，正确传递协议和客户端地址。仅信任实际代理的源地址。不要公开后端端口。限制请求体和上传并发，配置足够的上传与下载超时。
- Windows 上主控直接提供 HTTPS 时使用 `SelectorEventLoop`，以避免部分浏览器断开 TLS 时阻塞停机。[Python 文档](https://docs.python.org/3.12/library/asyncio-platforms.html#windows)给出的上限是 512 个套接字。一个浏览器可以同时建立多个连接，不能按登录人数估算容量。较多并发连接时优先在同机反向代理上终止 TLS，并按现场负载验证连接上限。
- 新装可通过 `JOBQUEUE_DATA_DIR` 指向独立的主控数据目录。已有部署必须确认原库位置和暂存区不变，或停机整体迁移后再启动。误指向空目录会初始化另一套账号和作业数据。

## 配置每台计算节点

使用单独的低权限 Windows 账号，通过可信组内主控页面下载新版 `worker_kit.zip`。解压后在包含 `worker.py` 的目录运行。仅配置该节点的密钥，不要把主控的完整登记表、管理员密码或 TLS 私钥下发给节点。

```powershell
$env:JOBQUEUE_SERVER = 'http://192.168.1.20:8000'
$env:JOBQUEUE_SCRATCH_ROOTS = 'D:\JobQueue\scratch;F:\JobQueue\scratch'
$env:JOBQUEUE_WORKER_ID = 'win-eda01'
$env:JOBQUEUE_WORKER_KEY = [System.Net.NetworkCredential]::new('', (Read-Host '本节点独立密钥' -AsSecureString)).Password
python .\worker.py
```

- 默认 ID 为 `win-` 加小写主机名。也可指定 `--worker-id`。本机测试可改用 `http://127.0.0.1:8000`。Worker 和 CLI 支持组内 HTTP 和 HTTPS，两种方式都需要登录或节点认证。
- 默认启用协议 2。节点请求使用 `X-JobQueue-Worker-ID` 和 `X-JobQueue-Worker-Key`，作业操作还绑定 `X-JobQueue-Execution-ID`。排查问题时不要记录这些头的值。`JOBQUEUE_ALLOW_LEGACY_WORKERS=1` 仅允许已支持新认证的协议 1 客户端，生产保持关闭。
- 主控与 Worker 默认禁用 `custom`。只有两端显式设置 `JOBQUEUE_ALLOW_CUSTOM=1` 才允许管理员运行真实自定义命令。模拟模式不允许自定义命令。不要在接受不可信输入的集群启用。商业求解器本身可以处理脚本和外部引用，应限制节点账号、网络和共享目录权限。不同信任域应分开运行，不能依赖临时工作目录实现操作系统级隔离。

## 长时间仿真与升级

- Worker v2.9 不按运行时长或日志静默时间结束任务。主控忽略旧客户端传入的 `timeout_sec`，新任务和排队任务的该字段均为 0。旧版 Worker 会把 0 解释为立即停止，因此主控仅在给这些旧节点返回领单结果时使用兼容值。新 Worker 也能忽略旧主控发来的时长限制。
- 暂停旧节点接收新作业，等正在执行的作业结束后再更换 Worker 并重启。旧进程已经设置的倒计时不会被代码更新取消。更新并重启主控后，可从「计算节点集群」下载新套件，保留各节点原有密钥和配置，核对节点标签 `v2.9`。
- 求解完成后，如果主控还在写入结果，Worker 将保留结果包并继续查询确认。单次网络请求仍有等待上限，心跳失联进入待核实，不能仅凭失联判定求解失败。已被旧版本以退出码 124 终止的任务可下载已回传文件，确认工程输入后另行提交。

## 工作目录与剩余空间

- **主控** 在读取上传正文前选盘，上传时的临时文件、输入包、结果回传临时文件和结果包均在该盘。显式配置 `JOBQUEUE_STAGING_ROOTS` 可以单独迁移新任务的大文件。已有 `JOBQUEUE_DATA_DIR` 且未设工作根目录时继续使用该数据目录下的 `staging`。两项均未设时在 Windows 非系统固定盘中选择 `盘符:\JobQueue\staging`，没有数据盘才沿用原默认暂存区。数据库、日志和原有任务文件不会随选盘迁移，备份时要包含旧目录和所有新目录。
- **计算节点** 更新到 Worker v2.9。单目录参数 `--scratch` 优先于 `JOBQUEUE_SCRATCH_ROOTS`，后者优先于 `worker_config.json` 的 `scratch_roots` 数组。都未指定时在非系统固定盘中选择 `盘符:\JobQueue\scratch`。没有数据盘才使用原系统临时目录。自动发现的数据盘均不可写时请指定可写目录。节点提供的目录名和剩余容量对登录成员可见，请使用专用目录。
- **提交** 在「执行节点」下方选择主控、节点目录，可选填 `板卡A/扫频` 这样的相对工作子目录，不接受盘符、链接和上级目录跳转。主控按账号和作业号分隔，节点每次在独立的 `job_作业号_随机值` 目录里解包，求解进程的 `TEMP`、`TMP` 和 `TMPDIR` 均指向该任务的 `tmp`。其他软件独立配置的固定缓存路径仍需单独核对。节点任务结束后清理，主控结果按原规则保留。直连模式仍写回源工程，CLI 的 `-d` 仍指定操作机工程目录。
- **ANSYS / HFSS** 使用 `auto` 或 `real` 时只接受已核验的本机非系统盘。Worker 根据 Windows 所在卷判断系统盘，下载前检查工作根目录，建好实际 TMP 后验证可写性，启动前再次校验。通过 [HFSS Windows 批处理参数](https://ansyshelp.ansys.com/public/Views/Secured/Electronics/v261/en/Subsystems/HFSS/Content/Variables/ExampleBatchsolveforLocalWindows.htm) 将 `TempDirectory` 指向同一个 TMP，避免使用 AEDT 安装时保存的默认值。节点工作根目录不要含单引号，附加参数不得覆盖 `-BatchOptions`。系统盘、未核验路径及未上报磁盘的旧节点均不能承接真实 ANSYS。若只有系统盘，需配置数据盘或改派到合适的节点。模拟任务与其他求解器会在提交页面提示系统盘风险。
- **查看磁盘** 调度总览显示活动 TMP 盘，空闲时显示优先工作盘。「计算节点集群」列出本机固定盘、剩余空间、总量、使用率和可用于 ANSYS TMP 的盘。余量低于 1 GiB 或使用率达到 95% 时标红。离线或采样过期时不再显示旧容量。节点只报告工作根目录和当前使用的盘，各作业的完整 TMP 路径仅出现在有权限查看的日志中。
- **空间不足** 自动模式优先在数据盘中按可用空间选择，手动选择不会自动改盘。主控按两倍请求体大小再加 256 MiB 预检上传和回传，空间不足返回 507。节点按指定盘的压缩包、展开后大小和 1 GiB 余量检查，空间不足时排队。预检不等于预留空间，请为并发上传、求解器中间文件和结果增长留足容量。
- **命令行与接口** 先运行 `bhosts` 查看目录。使用 `--master-root`、`--worker-root`、`--work-dir` 指定本次选择。上传 API 用 `POST /api/jobs/submit_upload?master_root=...` 传入 URL 编码后的主控根目录，`worker_root` 和 `work_dir` 作为表单字段。直连和演示 API 在 JSON 中接收这三个字段。未指定时自动选盘。

## 账号、工程和令牌

- 自助注册默认关闭。确有需要时可设置 `JOBQUEUE_ALLOW_REGISTRATION=1`。登录失败与在途尝试按账号和来源分别限速，5 分钟窗口内上限为 8 和 60，成功核验释放相应计数。大量用户共用出口时应在预生产验证限速行为。账号操作审计保存在 `account_audit` 表。
- 登录取消空闲时限和固定有效期。新登录使用不带 `Max-Age` 或 `Expires` 的会话 Cookie，浏览器结束会话或清除 Cookie 后可能需要重新登录。升级会保留仍有效的旧会话，旧浏览器 Cookie 中原有的截止时间会在下次登录后移除。共用设备请主动退出。同一浏览器配置的标签页共享 Cookie，换号会锁定旧页。需要同时使用不同账号时，请用独立浏览器配置。单端退出不影响同账号其他独立会话。改密、管理员重置密码、角色变更和停用会撤销该账号已有会话及 CLI 令牌。停用后排队任务暂停派发，已开始的求解由管理员决定是否终止。
- 浏览器请求根据登录和 `GET /api/auth/me` 返回的 `session_context` 绑定页面，状态变更请求使用 `X-JQ-Session-Context`。上下文过期返回 409。查看或轮换令牌需再次输入当前密码。不要给第三方分发会话 Cookie。
- 每人使用独立 Windows 账号。下载套件后完整解压，保留与 `bsub.py` 同级的 `server` 目录，CLI 使用其中的安全打包和解压模块。CLI 在 `%LOCALAPPDATA%\JobQueue\cli` 下按主控地址保存个人令牌，`JOBQUEUE_CLI_CONFIG_DIR` 可以改成该用户的专有目录。旧共享配置不再加载。命令行登录使用 `python cli\bsub.py login -u 用户名 --server http://192.168.1.20:8000`，按提示输入密码。同一 Windows 用户对同一主控默认使用最近保存的账号。`JOBQUEUE_SERVER` 可显式指定主控，命令行 `--server` 优先。
- 目前每个账号共享一个长期 CLI 令牌，主控 SQLite 和用户的 CLI 配置均保存令牌原值。单端退出浏览器不会使 CLI 失效。丢失设备或泄露时立即轮换该账号令牌，并在受信客户端重新登录。该版本不提供设备级单独吊销和多因素认证。
- 工程根目录默认是 `demo_projects\users`，也可用绝对路径 `JOBQUEUE_PROJECT_ROOT` 指定。子目录为 `u<用户ID>`，每次创建演示工程都有独立目录。普通用户只能直连个人工程，管理员可直连其他非受保护工程。程序、数据库和暂存区不能作为工程。上传任务不能指定主控目录自动写回。
- 直连作业排队或执行期间不允许其他作业使用相同或相互包含的工程目录。结果同名普通文件会被替换。主控拒绝符号链接、Windows 重解析点、硬链接文件及不安全的压缩条目。ZIP 支持 Store 和 Deflate，单包最大 16 GiB，解压总量最大 64 GiB，最多 10 万个条目，中央目录上限 32 MiB，文本预览最大 256 KiB。实际上传还受代理和磁盘限制。安排磁盘监控、每用户配额和结果保留策略，预留解压暂存与写回备份空间。

自动化检查命令见 [README](../README.md#运行自动化测试)。[首次审查与复测记录](multiuser-production-review.md)列出了历史问题、复现范围和仍需现场验证的项目。
