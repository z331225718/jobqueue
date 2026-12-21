/* JobQueue Studio Frontend Controller */
(() => {
  const SOLVER_DEFAULTS = {
    hspice: { entry: "top.sp", args: "" },
    ansys: { entry: "design.aedt", args: "" },
    sigrity: { entry: "board.spd", args: "-tcl run_powersi.tcl" },
    ads: { entry: "circuit.net", args: "" },
    custom: { entry: "run_sim.bat", args: "" },
  };

  const VIEW_META = {
    dashboard: { title: "调度总览", sub: "实时监测局域网计算集群负载与仿真作业队列" },
    nodes: { title: "计算节点集群", sub: "管理局域网 Windows 计算节点硬件资源与接入套件" },
    cli: { title: "命令行与令牌", sub: "管理个人 API Token 并配置 Windows 操作机 LSF CLI" },
    users: { title: "用户与权限管理", sub: "管理平台工程师账号、角色权限与启停状态" },
  };

  const state = {
    user: null,
    activeView: "dashboard",
    pollTimer: null,
    loadingOverview: false,
    overviewUrl: "",
    schedulerProtocol: 0,
    demoRoot: "",
    workers: [],
    jobs: [],
    cancelRequests: new Set(),
    users: [],
    statusFilter: "ALL",
    solverFilter: "ALL",
    searchQuery: "",
    selectedSolver: "hspice",
    submitMode: "upload",
    upload: null,
    drawerJobId: null,
    drawerView: null,
    drawerPreviewFile: "",
    browseCurrentPath: "",
    browseParentPath: "",
    tokenRevealed: false,
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtBytes(bytes) {
    const b = Number(bytes || 0);
    if (b < 1024) return `${b} B`;
    if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
    return `${(b / (1024 * 1024)).toFixed(2)} MB`;
  }

  function fmtTime(ts) {
    if (!ts) return "-";
    return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
  }

  const percent = (value) => Number.isFinite(value) ? `${value.toFixed(1)}%` : "—";
  const gb = (value) => Number.isFinite(value) ? value.toFixed(1) : "—";

  function toast(msg, isErr = false) {
    const el = document.createElement("div");
    el.className = `toast ${isErr ? "err" : ""}`;
    el.textContent = msg;
    $("toastStack").appendChild(el);
    setTimeout(() => el.remove(), 3600);
  }

  async function copyText(txt, label = "已复制到剪贴板") {
    try {
      await navigator.clipboard.writeText(txt);
      toast(label);
    } catch {
      toast("复制失败，请手动选中复制", true);
    }
  }

  // -------------------------------------------------------------------------
  // Theme Management (Light Default + Dark Toggle)
  // -------------------------------------------------------------------------
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("jq_theme", theme);
    $("themeToggleText").textContent = theme === "dark" ? "切换浅色模式" : "切换深色模式";
  }

  function initTheme() {
    const saved = localStorage.getItem("jq_theme") || "light";
    applyTheme(saved === "dark" ? "dark" : "light");
    $("themeToggleBtn").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") || "light";
      applyTheme(cur === "dark" ? "light" : "dark");
    });
  }

  // -------------------------------------------------------------------------
  // Auth Screen vs Authenticated Shell
  // -------------------------------------------------------------------------
  function showAuthScreen() {
    if (state.user) {
      closeModal("browseModal");
      closeModal("submitModal");
    }
    state.user = null;
    state.drawerView = null;
    state.drawerJobId = null;
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    $("jobDrawer").classList.add("hidden");
    $("appShell").classList.add("hidden");
    $("authScreen").classList.remove("hidden");
  }

  async function enterApp(user) {
    state.user = user;
    $("authScreen").classList.add("hidden");
    $("appShell").classList.remove("hidden");

    const disp = user.display_name || user.username;
    $("userDisplayName").textContent = disp;
    $("userHandleText").textContent = `@${user.username}`;
    $("userRolePill").textContent = user.role === "admin" ? "ADMIN" : "USER";
    $("userAvatarInitials").textContent = disp.slice(0, 2).toUpperCase();

    const isAdmin = user.role === "admin";
    $("navUsersBtn").classList.toggle("hidden", !isAdmin);
    if (!isAdmin && state.activeView === "users") {
      switchView("dashboard");
    }

    renderTokenBox();
    await refreshAll();

    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = setInterval(async () => {
      if (!state.user) return;
      await Promise.all([refreshOverviewAndWorkers(), refreshJobs(), refreshDrawer()]);
    }, 2000);
  }

  function switchView(viewName) {
    state.activeView = viewName;
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    document.querySelectorAll(".view-pane").forEach((pane) => {
      pane.classList.toggle("hidden", pane.id !== `view-${viewName}`);
    });
    const meta = VIEW_META[viewName] || VIEW_META.dashboard;
    $("viewHeading").textContent = meta.title;
    $("viewSubheading").textContent = meta.sub;
    if (viewName === "users" && state.user?.role === "admin") {
      refreshUsers();
    }
  }

  // -------------------------------------------------------------------------
  // Data Refreshers
  // -------------------------------------------------------------------------
  async function refreshAll() {
    const tasks = [refreshOverviewAndWorkers(), refreshJobs()];
    if (state.user?.role === "admin" && state.activeView === "users") {
      tasks.push(refreshUsers());
    }
    await Promise.all(tasks);
  }

  function showRefreshError(message) {
    $("connPulse").classList.add("offline");
    $("loadRefreshStatus").textContent = $("nodesRefreshStatus").textContent = message;
  }

  async function refreshOverviewAndWorkers() {
    if (state.loadingOverview) return;
    state.loadingOverview = true;
    try {
      const ovRes = await JQApi.getOverview();
      if (!Array.isArray(ovRes.workers)) {
        showRefreshError("主控尚未更新，请重启主控服务并刷新页面");
        return;
      }
      $("connPulse").classList.remove("offline");

      const masterUrl = ovRes.request_base_url || ovRes.recommended_url;
      state.overviewUrl = masterUrl;
      state.demoRoot = ovRes.demo_root || "";
      $("masterLanUrl").textContent = masterUrl;
      $("psBootstrapCmd").textContent = `powershell -ExecutionPolicy Bypass -Command "irm ${masterUrl}/api/bootstrap/install_worker.ps1 | iex"`;
      updateCliCheatsheet(masterUrl);

      const ov = ovRes.overview;
      state.schedulerProtocol = ovRes.scheduler_protocol || 0;
      $("kpiNodesOnline").textContent = ov.nodes_online;
      $("kpiNodesSub").textContent = `/ ${ov.nodes_total} 台 (暂停 ${ov.nodes_drained})`;
      $("kpiNodesMeta").textContent =
        ov.nodes_online > 0 ? `主控 ${ovRes.master_hostname} · 调度就绪` : "等待局域网计算节点接入";
      $("navNodesBadge").textContent = ov.nodes_online;

      state.workers = ovRes.workers;
      const online = state.workers.filter((w) => w.status === "ONLINE");
      const cpuCount = online.filter((w) => w.cpu_usage_percent != null).length;
      $("kpiCpuUsage").textContent = percent(ov.cpu_usage_percent);
      $("kpiCoresBar").style.width = `${ov.cpu_usage_percent ?? 0}%`;
      $("kpiCoreCapacity").textContent = !online.length ? "暂无在线节点"
        : ov.cores_available == null ? `已上报 ${cpuCount} / ${online.length} 台`
        : `预估空闲 ${ov.cores_available} / ${ov.cores_total} 核`;

      $("kpiRamUsage").textContent = percent(ov.ram_usage_percent);
      $("kpiRamBar").style.width = `${ov.ram_usage_percent ?? 0}%`;
      $("kpiRamCapacity").textContent = !online.length ? "暂无在线节点"
        : `已用 ${gb(ov.ram_used_gb)} / ${gb(ov.ram_total_gb)} GB`;

      $("kpiJobsActive").textContent = ov.jobs_running;
      $("kpiJobsQueued").textContent = ov.jobs_queued;
      $("kpiJobsSummary").textContent = `已完成 ${ov.jobs_succeeded} · 失败 ${ov.jobs_failed} · 取消 ${ov.jobs_cancelled}`;
      $("navJobsBadge").textContent = ov.jobs_running + ov.jobs_queued;

      const totAudit = ov.cleanup_audited_total;
      const verAudit = ov.cleanup_verified_total;
      const rate = totAudit > 0 ? Math.round((verAudit / totAudit) * 100) : 100;
      $("kpiCleanupRate").textContent = `${rate}%`;
      $("kpiCleanupCount").textContent = `(${verAudit} / ${totAudit})`;

      renderCompactHosts();
      renderWorkers();
      syncTargetHostSelect();
      $("loadRefreshStatus").textContent = `更新于 ${fmtTime(Date.now() / 1000)}`;
      $("nodesRefreshStatus").textContent = "暂停分发的节点仍显示负载，不计入集群汇总";
    } catch {
      showRefreshError("连接中断，数据已暂停刷新");
    } finally {
      state.loadingOverview = false;
    }
  }

  function needsWorkerUpdate(w) {
    return w.status !== "OFFLINE" && !w.logical_cores && !w.physical_cores && w.cpu_usage_percent == null;
  }

  function workerVersion(w) {
    return (w?.tags || []).filter((tag) => /^v\d+\.\d+$/.test(tag)).pop() || "";
  }

  function needsCancelUpdate(w) {
    return ["v2.1", "v2.2"].includes(workerVersion(w));
  }

  function renderHostLoad(w) {
    const cpuDetail = needsWorkerUpdate(w) ? "请更新 Worker"
      : w.status === "DRAINED" ? "已暂停分发"
      : w.available_cores == null ? `— / ${w.core_capacity} 核`
      : `预估空闲 ${w.available_cores} / ${w.core_capacity} 核`;
    const ramDetail = `已用 ${gb(w.ram_used_gb)} / ${gb(w.total_ram_gb)} GB`;
    function meter(label, value, detail, color) {
      return `<div class="load-meter">
        <div class="bar-lbl"><span>${label}</span><strong>${percent(value)}</strong></div>
        <div class="progress-bar"><div class="progress-fill ${color}" style="width:${value ?? 0}%"></div></div>
        <div class="load-detail">${detail}</div>
      </div>`;
    }
    const exclusive = state.schedulerProtocol >= 2 && w.allocated_cores > 0;
    return `<div class="host-bars">
      ${meter("CPU", w.cpu_usage_percent, cpuDetail, "blue")}
      ${meter("内存", w.ram_usage_percent, ramDetail, "amber")}
    </div>${exclusive ? '<div class="muted-sm">整机独占中，暂不接新作业</div>' : ""}`;
  }

  function renderCompactHosts() {
    const row = $("compactHostsRow");
    if (!state.workers.length) {
      row.innerHTML = `<div class="empty-box" style="padding:10px;">暂无计算节点接入 — 请前往「计算节点集群」获取一键接入脚本</div>`;
      return;
    }
    row.innerHTML = state.workers
      .map((w) => {
        const realSolvers = Object.entries(w.solvers || {})
          .filter(([, v]) => v.installed)
          .map(([k]) => `<span class="solver-badge solver-${esc(k)}">${esc(k.toUpperCase())}</span>`)
          .join("");
        return `
        <div class="host-pill-card">
          <div class="host-top">
            <div>
              <div class="host-name">${esc(w.hostname)}</div>
              <div class="host-ip">${esc(w.ip_address)}</div>
            </div>
            <span class="pill-badge st-${esc(w.status)}">${esc(w.status)}</span>
          </div>
          ${renderHostLoad(w)}
          <div class="host-solvers">${realSolvers || '<span class="muted-sm">Mock Ready</span>'}</div>
        </div>`;
      })
      .join("");
  }

  function renderWorkers() {
    const grid = $("hostsGrid");
    if (!state.workers.length) {
      grid.innerHTML = `<div class="empty-box">暂无计算节点在线 — 请使用下方套件或 PowerShell 一键指令接入</div>`;
      return;
    }

    const isAdmin = state.user?.role === "admin";
    grid.innerHTML = state.workers
      .map((w) => {
        const solverChips = Object.entries(w.solvers || {})
          .map(([sname, sinfo]) => {
            const tag = sinfo.installed ? "REAL" : "SIM";
            return `<span class="solver-badge solver-${esc(sname)}" title="${esc(sinfo.exe || "Prototype Mock Engine")}">${esc(sname.toUpperCase())}·${tag}${sinfo.version ? " " + esc(sinfo.version) : ""}</span>`;
          })
          .join("");

        const isDrained = w.status === "DRAINED";
        const isOffline = w.status === "OFFLINE";
        const hardware = w.physical_cores ? `${w.physical_cores} 物理核` : "物理核数未知";
        const threads = w.logical_cores ? ` · ${w.logical_cores} 逻辑处理器` : "";
        const sampledAt = Math.max(w.cpu_sample_at || 0, w.ram_sample_at || 0);
        const sample = w.cpu_usage_percent == null && w.ram_used_gb == null
          ? (isOffline ? "节点离线" : "暂无有效采样") : `采样于 ${fmtTime(sampledAt)}`;
        const version = workerVersion(w);
        const upgrade = w.worker_id === "win-zzm" && ({ "v2.2": "v2.3", "v2.3": "v2.5", "v2.4": "v2.5" })[version];
        const updateTitle = { "v2.3": "修复 bkill", "v2.4": "实时查看 HFSS 收敛与扫频", "v2.5": "启用资源复检与 AEDT 参数核对" };
        const outdatedNotice = upgrade
          ? `<div class="host-warn">
              <strong>zzm 专用升级包 · ${updateTitle[upgrade]}</strong>
              <div>暂停分发并等作业结束，在 zzm 解压后运行 Upgrade.cmd。保留原配置，确认 ${upgrade} 后恢复调度。</div>
              <a class="btn btn-xs btn-primary" href="/static/updates/JobQueue-zzm-${upgrade}.zip" download>下载 ${upgrade} 升级包</a>
            </div>`
          : needsWorkerUpdate(w)
          ? '<div class="host-warn">此节点未上报 CPU 负载。待作业结束后，请下载下方新版 Worker 套件并重启节点进程。</div>'
          : !isOffline && needsCancelUpdate(w)
          ? '<div class="host-warn">求解器没有输出时，旧版 Worker 可能无法响应 bkill。请在空闲时升级至 v2.3 或更高版本。</div>'
          : "";

        const adminBtns = isAdmin
          ? !isOffline
            ? `<button type="button" class="btn btn-xs btn-secondary" data-action="drain" data-wid="${esc(w.worker_id)}" data-next="${!isDrained}">${isDrained ? "恢复调度" : "暂停分发"}</button>`
            : `<button type="button" class="btn btn-xs btn-danger" data-action="delete-worker" data-wid="${esc(w.worker_id)}">移除</button>`
          : "";

        return `
        <div class="host-card ${isOffline ? "offline" : ""} ${isDrained ? "drained" : ""}">
          <div class="host-top">
            <div>
              <div class="host-name">${esc(w.hostname)}</div>
              <div class="host-ip">${esc(w.ip_address)} · ${esc(w.os_info)}${version ? ` · Worker ${esc(version)}` : ""}</div>
            </div>
            <span class="pill-badge st-${esc(w.status)}">${esc(w.status)}</span>
          </div>

          ${renderHostLoad(w)}
          <div class="host-capacity">
            <div>${hardware}${threads}${!w.physical_cores && w.logical_cores ? "（按逻辑处理器估算）" : ""}</div>
            <div>调度预留 ${w.allocated_cores} / ${w.core_capacity ?? w.cpu_cores} 核 · ${gb(w.allocated_ram_gb)} GB</div>
            ${state.schedulerProtocol >= 2 ? `<div>可派内存 ${gb(w.dispatch_ram_gb)} GB · 系统余量 ${gb(w.ram_reserve_gb)} GB</div>` : ""}
            <div class="sample-time">${sample}</div>
          </div>

          <div class="host-solvers">${solverChips}</div>
          ${state.schedulerProtocol >= 2 && !isOffline && !(w.protocol >= 2) ? '<div class="host-warn">当前 Worker 协议不支持真实 AEDT 作业，请升级至 v2.5 或以上。</div>' : ""}
          ${outdatedNotice}

          <div class="host-foot">
            <span title="${esc(w.last_cleanup_path || w.scratch_root)}">已零残留清理 ${w.cleaned_jobs_count} 次</span>
            <div style="display:flex;gap:6px;">${adminBtns}</div>
          </div>
        </div>`;
      })
      .join("");
  }

  function syncTargetHostSelect() {
    const sel = $("subTargetHost");
    const current = sel.value;
    const opts = ['<option value="">自动调度</option>'];
    const versions = new Set();
    for (const w of state.workers) {
      if (w.solvers?.ansys?.version) versions.add(w.solvers.ansys.version);
      const memory = state.schedulerProtocol >= 2 ? `可派 ${gb(w.dispatch_ram_gb)} GB` : `${gb(w.total_ram_gb)} GB`;
      const status = state.schedulerProtocol >= 2 && w.status === "ONLINE" && w.allocated_cores > 0
        ? "整机独占中" : w.status;
      const label = `${w.hostname} · ${w.core_capacity ?? w.cpu_cores} 核 · ${memory} · ${status}`;
      opts.push(`<option value="${esc(w.hostname)}">${esc(label)}</option>`);
    }
    // Never turn a strict pin into an automatic job when a host disappears.
    if (current && !state.workers.some((w) => w.hostname === current)) {
      opts.push(`<option value="${esc(current)}">${esc(current)} · 未注册</option>`);
    }
    if (document.activeElement !== sel) {
      sel.innerHTML = opts.join("");
      sel.value = current;
    }
    $("solverVersions").innerHTML = Array.from(versions, (v) => `<option value="${esc(v)}"></option>`).join("");
    updateCliPreview();
  }

  async function refreshJobs() {
    const params = { solver: state.solverFilter };
    if (state.statusFilter === "MINE" && state.user) {
      params.submit_user = state.user.username;
    } else if (state.statusFilter !== "ALL") {
      params.status = state.statusFilter;
    }
    try {
      const res = await JQApi.getJobs(params);
      state.jobs = res.jobs || [];
      renderJobs();
    } catch {
      // ignore transient network blip
    }
  }

  function formatReturnCell(job) {
    const rs = job.return_status || "PENDING";
    const fileCnt = (job.returned_files || []).length;
    if (rs === "WRITTEN_BACK") return `<div>已写回操作机 (${fileCnt} 文件)</div>`;
    if (rs === "PULLED_BY_CLI") return `<div>CLI 已拉回 (${fileCnt} 文件)</div>`;
    if (rs === "READY_FOR_DOWNLOAD") return `<div>结果就绪待下载 (${fileCnt} 文件)</div>`;
    if (rs === "WRITEBACK_FAILED") return `<div style="color:var(--rose)">写回目录异常</div>`;
    if (job.status === "CANCELLED") return `<div class="muted-sm">已取消</div>`;
    return `<div class="muted-sm">等待回传</div>`;
  }

  function jobStatus(job) {
    const isTerminal = ["SUCCEEDED", "FAILED", "CANCELLED"].includes(job.status);
    const canControl = state.user?.role === "admin" || job.submit_user === state.user?.username;
    const reconciling = job.status === "RECONCILING";
    const cancellable = ["QUEUED", "DISPATCHED", "RUNNING"].includes(job.status) || (reconciling && job.reconcile_from !== "STAGE_OUT");
    const pending = cancellable && (job.cancel_requested || state.cancelRequests.has(job.job_id));
    const worker = pending && job.cancel_requested && state.workers.find((w) => w.worker_id === job.assigned_worker_id);
    const legacy = needsCancelUpdate(worker);
    return {
      isTerminal,
      canControl,
      canCancel: canControl && cancellable,
      pending,
      warning: reconciling ? "作业心跳超时，仍保留资源" : legacy ? "旧版 Worker 可能延迟响应" : "",
      badge: reconciling ? job.status : pending ? "CANCELLING" : job.status,
      label: reconciling ? (job.cancel_requested ? "待核实 · 已申请取消" : "待核实")
        : pending ? (job.cancel_requested ? "等待 Worker 停止" : "正在提交终止请求") : job.status,
    };
  }

  async function requestCancel(jid) {
    if (!jid || state.cancelRequests.has(jid)) return;
    state.cancelRequests.add(jid);
    renderJobs();
    if (state.drawerJobId === jid) $("drawerKillBtn").disabled = true;
    try {
      const { job } = await JQApi.cancelJob(jid);
      const index = state.jobs.findIndex((j) => j.job_id === jid);
      if (index !== -1) state.jobs[index] = job;
      if (state.drawerJobId === jid) renderDrawerStatus(job);
      toast(`任务 #${jid} · ${jobStatus(job).label}`);
    } catch (err) {
      if (state.drawerJobId === jid) $("drawerKillBtn").disabled = false;
      toast(err.message, true);
    } finally {
      state.cancelRequests.delete(jid);
      renderJobs();
      refreshJobs();
      refreshDrawer();
    }
  }

  function renderJobs() {
    const tbody = $("jobsTableBody");
    const q = state.searchQuery.trim().toLowerCase();
    const filtered = q
      ? state.jobs.filter((j) => {
          const hay = `${j.job_id} ${j.job_name} ${j.submit_user} ${j.operator_host} ${j.assigned_worker_host || ""} ${j.entry_file}`.toLowerCase();
          return hay.includes(q);
        })
      : state.jobs;

    if (!filtered.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">当前筛选条件下暂无仿真任务</td></tr>`;
      return;
    }

    tbody.innerHTML = filtered
      .map((j) => {
        const { isTerminal, canControl, canCancel, pending, warning, badge, label } = jobStatus(j);
        const cleanTag = j.cleanup_verified
          ? `<span class="clean-tag" title="${esc(j.cleanup_detail)}">零残留已验证</span>`
          : isTerminal
          ? `<span class="clean-tag" style="color:var(--amber);background:var(--amber-soft);border-color:var(--amber-border)">清理核查中</span>`
          : "";
        const hasZip = Boolean(j.result_zip_path && (j.returned_files || []).length > 0 && canControl);
        const reason = warning || (j.status === "QUEUED" && j.queue_reason);

        return `
        <tr data-job-id="${j.job_id}">
          <td class="job-id">#${j.job_id}</td>
          <td>
            <div style="display:flex;align-items:center;gap:6px;">
              <span class="solver-badge solver-${esc(j.solver)}">${esc(j.solver.toUpperCase())}</span>
              <span class="job-title">${esc(j.job_name)}</span>
            </div>
            <div class="job-sub">${esc(j.entry_file)} · ${fmtTime(j.created_at)}</div>
          </td>
          <td>
            <div>${esc(j.submit_user)} <span class="muted-sm">@${esc(j.operator_host || "web")}</span></div>
            <div class="job-sub" title="${esc(j.operator_dir || "浏览器上传")}">${esc(j.operator_dir || "浏览器上传工程")}</div>
          </td>
          <td class="mono" style="font-size:12px;">
            <div>${j.req_cores}C / ${j.req_ram_gb}G</div>
            <div class="muted-sm">${esc(j.queue)} · ${esc(placementLabel(j))}</div>
          </td>
          <td class="mono">${esc(j.assigned_worker_host || "-")}</td>
          <td>
            <span class="pill-badge st-${esc(badge)}">${esc(label)}</span>
            ${reason ? `<div class="queue-reason">${esc(reason)}</div>` : ""}
          </td>
          <td>
            ${formatReturnCell(j)}
            ${cleanTag}
          </td>
          <td class="text-right" data-job-actions>
            <div style="display:inline-flex;gap:5px;">
              <button type="button" class="btn btn-xs btn-secondary" data-action="inspect" data-jid="${j.job_id}">详情</button>
              ${hasZip ? `<a class="btn btn-xs btn-secondary" href="/api/jobs/${j.job_id}/result.zip">ZIP</a>` : ""}
              ${canCancel ? `<button type="button" class="btn btn-xs btn-danger" data-action="kill" data-jid="${j.job_id}" ${pending ? "disabled" : ""}>bkill</button>` : ""}
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  // -------------------------------------------------------------------------
  // CLI Token & Admin Users Views
  // -------------------------------------------------------------------------
  function renderTokenBox() {
    const tok = state.user?.api_token || "";
    if (!tok) return;
    $("apiTokenValue").textContent = state.tokenRevealed ? tok : `${tok.slice(0, 6)}••••••••••••••••••••`;
    $("toggleTokenBtn").textContent = state.tokenRevealed ? "隐藏" : "显示";
  }

  function updateCliCheatsheet(masterUrl) {
    const uname = state.user?.username || "engineer";
    $("cliCheatsheet").textContent = `# 1. 若未下载预配置套件，先在操作机登录一次保存令牌:
python bsub.py login -u ${uname} --server ${masterUrl}

# 2. 提交 Ansys AEDT 工程到指定高配节点并等待结果写回原目录:
bsub -s ansys -n 8 -M 32 -m zzm -d "F:\\ansys_test" -e "top.aedt" --wait

# 3. 查看集群节点与队列状态:
bhosts
bjobs

# 4. 实时追踪日志 / 终止任务:
bpeek -f 1005
bkill 1005`;
  }

  async function refreshUsers() {
    try {
      const res = await JQApi.listUsers();
      state.users = res.users || [];
      renderUsers();
    } catch (err) {
      toast(err.message, true);
    }
  }

  function renderUsers() {
    const tbody = $("usersTableBody");
    if (!state.users.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">暂无用户</td></tr>`;
      return;
    }
    const selfId = state.user?.user_id;
    tbody.innerHTML = state.users
      .map((u) => {
        const isSelf = u.user_id === selfId;
        const nextRole = u.role === "admin" ? "user" : "admin";
        return `
        <tr>
          <td class="mono">#${u.user_id}</td>
          <td class="mono" style="font-weight:700;">${esc(u.username)} ${isSelf ? '<span class="muted-sm">(当前)</span>' : ""}</td>
          <td>${esc(u.display_name)}</td>
          <td class="mono">${esc(u.default_operator_host || "-")}</td>
          <td><span class="pill-badge ${u.role === "admin" ? "st-DISPATCHED" : "st-QUEUED"}">${esc(u.role.toUpperCase())}</span></td>
          <td class="mono">${u.job_count ?? 0}</td>
          <td><span class="pill-badge ${u.is_active ? "st-ONLINE" : "st-OFFLINE"}">${u.is_active ? "启用中" : "已停用"}</span></td>
          <td class="text-right">
            <div style="display:inline-flex;gap:6px;">
              ${!isSelf ? `<button type="button" class="btn btn-xs btn-secondary" data-uact="role" data-uid="${u.user_id}" data-val="${nextRole}">设为 ${nextRole}</button>` : ""}
              ${!isSelf ? `<button type="button" class="btn btn-xs ${u.is_active ? "btn-danger" : "btn-secondary"}" data-uact="active" data-uid="${u.user_id}" data-val="${!u.is_active}">${u.is_active ? "停用" : "启用"}</button>` : ""}
              <button type="button" class="btn btn-xs btn-secondary" data-uact="resetpw" data-uid="${u.user_id}" data-uname="${esc(u.username)}">重置密码</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  // -------------------------------------------------------------------------
  // Submit Modal, Folder Browser & Job Drawer
  // -------------------------------------------------------------------------
  function placementLabel(job) {
    return job.target_host ? "仅限 " + job.target_host : job.preferred_host ? "优先 " + job.preferred_host : "自动调度";
  }

  function dispatchOptions() {
    const upgraded = state.schedulerProtocol >= 2;
    const host = $("subTargetHost").value;
    const prefer = upgraded && host && $("subPreferHost").checked;
    const ansys = state.selectedSolver === "ansys";
    const mode = $("subSolverMode").value;
    const version = upgraded && ansys && mode !== "mock" ? $("subSolverVersion").value.trim() : "";
    return {
      target_host: prefer ? "" : host,
      preferred_host: prefer ? host : "",
      solver_version: version,
      // An older Master treats auto as permission to substitute a mock solver.
      solver_mode: !upgraded && ansys && mode === "auto" ? "real" : mode,
    };
  }

  function updateCliPreview() {
    const s = state.selectedSolver;
    const upgraded = state.schedulerProtocol >= 2;
    const ansys = s === "ansys";
    const opts = dispatchOptions();
    const host = $("subTargetHost").value;
    $("hostFallback").classList.toggle("hidden", !host || !upgraded);
    $("solverVersionField").classList.toggle("hidden", !(upgraded && ansys && opts.solver_mode !== "mock"));
    $("subSolverMode").querySelector('[value="auto"]').textContent = ansys ? "自动 · 仅真实 AEDT" : "自动 · 真实优先，可用模拟";
    const policy = !host ? "自动选择可用节点，资源不足时排队。"
      : opts.preferred_host ? "优先在所选节点运行，条件不满足时可改派。" : "仅在所选节点运行，资源不足时等待该节点。";
    const engine = !ansys ? "" : opts.solver_mode === "mock" ? "本次为模拟测试，不会运行 AEDT。"
      : "需要真实 AEDT，软件不可用时排队。";
    $("dispatchHint").textContent = policy + engine;
    const n = $("subCores").value || 2;
    const m = $("subRam").value || 4;
    const q = $("subQueue").value || "normal";
    const d = state.submitMode === "server_path" ? $("subOperatorDir").value.trim() || "D:\\sims\\project"
      : ".\\" + (state.upload?.files ? state.upload.name : "project");
    const e = (state.submitMode === "server_path" ? $("subEntryFilePath").value.trim() : uploadEntry())
      || SOLVER_DEFAULTS[s].entry;
    const a = $("subExtraArgs").value.trim();

    let cmd = `bsub -s ${s} -q ${q} -n ${n} -M ${m} -d "${d}" -e "${e}"`;
    if (opts.target_host) cmd += ` -m "${opts.target_host}"`;
    if (opts.preferred_host) cmd += ` --preferred-host "${opts.preferred_host}"`;
    if (opts.solver_version) cmd += ` --solver-version "${opts.solver_version}"`;
    if (opts.solver_mode !== "auto") cmd += ` --mode ${opts.solver_mode}`;
    if (a) cmd += ` -a "${a}"`;
    cmd += " --wait";
    $("cliPreviewText").textContent = cmd;
  }

  function openModal(id) {
    $(id).classList.remove("hidden");
  }
  function closeModal(id) {
    $(id).classList.add("hidden");
    if (id === "submitModal") setUpload(null);
  }

  function uploadEntry() {
    return $("uploadEntrySelect").hidden ? $("subEntryFileUpload").value.trim() : $("uploadEntrySelect").value;
  }

  function renderUploadEntry() {
    $("uploadProblem").classList.add("hidden");
    const project = state.upload;
    const select = $("uploadEntrySelect");
    const input = $("subEntryFileUpload");
    const manual = Boolean(project && (project.archive || state.selectedSolver === "custom"));
    select.hidden = manual;
    input.classList.toggle("hidden", !manual);
    input.value = "";
    input.placeholder = "请输入相对路径，例如 " + SOLVER_DEFAULTS[state.selectedSolver].entry;
    $("uploadEntryLabel").htmlFor = manual ? input.id : select.id;
    select.replaceChildren(new Option("选择文件夹后自动识别", ""));
    select.disabled = !project || manual;
    if (select.disabled) return;

    const { matches, others, selected } = ProjectUpload.choices(project.entries, state.selectedSolver);
    select.options[0].text = matches.length > 1 ? "找到多个工程，请选择入口主文件" : "请选择入口主文件";
    for (const [label, entries] of [[state.selectedSolver.toUpperCase(), matches], ["其他文件", others]]) {
      if (!entries.length) continue;
      const group = document.createElement("optgroup");
      group.label = label;
      for (const path of entries) group.append(new Option(path, path));
      select.append(group);
    }
    select.value = selected;
  }

  function setUpload(project) {
    state.upload = project;
    $("uploadName").textContent = project?.name || "选择本机工程";
    $("uploadName").title = project?.name || "";
    $("uploadSummary").textContent = !project ? "提交时上传整个文件夹及其子目录，或选择 ZIP 压缩包。"
      : project.archive ? "ZIP 压缩包 · " + fmtBytes(project.size)
      : `${project.files.length} 个文件 · ${fmtBytes(project.size)} · 含子目录`;
    $("clearUploadBtn").classList.toggle("hidden", !project);
    $("submitErrorBanner").classList.add("hidden");
    renderUploadEntry();
    updateCliPreview();
  }

  function chooseUpload(input) {
    // Keep the previous selection on cancel. A fresh input also permits
    // picking the same folder again after editing its contents on disk.
    const files = Array.from(input.files);
    input.value = "";
    if (!files.length) return;
    try {
      if (input.id === "uploadFolderInput") {
        setUpload(ProjectUpload.folder(files));
      } else {
        const archive = files[0];
        if (!/\.zip$/i.test(archive.name)) throw new Error("请选择 ZIP 压缩包。");
        setUpload({ archive, name: archive.name, size: archive.size });
      }
    } catch (err) {
      setUpload(null);
      $("uploadProblem").textContent = err.message;
      $("uploadProblem").classList.remove("hidden");
    }
  }

  function switchSubmitMode(mode) {
    state.submitMode = mode;
    for (const tab of $("submitModeTabs").querySelectorAll(".seg-btn")) {
      tab.classList.toggle("active", tab.dataset.mode === mode);
      tab.setAttribute("aria-pressed", String(tab.dataset.mode === mode));
    }
    $("modeServerPathPane").classList.toggle("hidden", mode !== "server_path");
    $("modeUploadPane").classList.toggle("hidden", mode !== "upload");
    $("submitErrorBanner").classList.add("hidden");
    updateCliPreview();
  }

  async function handleSubmitJob() {
    const errEl = $("submitErrorBanner");
    errEl.classList.add("hidden");
    if (state.submitMode === "upload" && (!state.upload || !uploadEntry())) {
      const manual = $("uploadEntrySelect").hidden;
      const problem = $("uploadProblem");
      if (state.upload || problem.classList.contains("hidden")) {
        problem.textContent = !state.upload ? "请选择工程文件夹或 ZIP 压缩包。"
          : manual ? "请填写入口主文件的相对路径。" : "请在工程文件夹中选择入口主文件。";
      }
      problem.classList.remove("hidden");
      $(!state.upload ? "openBrowseBtn" : manual ? "subEntryFileUpload" : "uploadEntrySelect").focus();
      return;
    }

    try {
      const cores = $("subCores").valueAsNumber;
      const ram = $("subRam").valueAsNumber;
      if (!Number.isInteger(cores) || !$("subCores").checkValidity()) throw new Error("请填写有效的 CPU 核数。");
      if (!Number.isFinite(ram) || !$("subRam").checkValidity()) throw new Error("请以 0.5 GB 为单位填写预计峰值内存。");
      const params = {
        ...dispatchOptions(),
        job_name: $("subJobName").value.trim(),
        operator_host: state.user?.default_operator_host || "",
        queue: $("subQueue").value,
        solver: state.selectedSolver,
        extra_args: $("subExtraArgs").value.trim(),
        req_cores: cores,
        req_ram_gb: ram,
        return_mode: "outputs_only",
      };
      if (params.solver_version && !/^[a-zA-Z0-9. _-]+$/.test(params.solver_version)) throw new Error("请填写有效的 AEDT 版本，例如 2026.1。");
      $("confirmSubmitBtn").disabled = true;
      $("confirmSubmitBtn").textContent = "打包分发中...";

      let res;
      if (state.submitMode === "server_path") {
        const operatorDir = $("subOperatorDir").value.trim();
        const entryFile = $("subEntryFilePath").value.trim();
        if (!operatorDir || !entryFile) throw new Error("请填写操作机仿真工程目录与入口主文件名。");
        res = await JQApi.submitPath({ ...params, operator_dir: operatorDir, entry_file: entryFile });
      } else {
        const fd = new FormData();
        for (const [field, value] of Object.entries(params)) fd.append(field, String(value));
        fd.append("submit_mode", "web_upload");
        fd.append("entry_file", uploadEntry());

        ProjectUpload.appendFiles(fd, state.upload);
        res = await JQApi.submitUpload(fd);
      }

      closeModal("submitModal");
      toast(`任务 #${res.job.job_id} 已提交至队列 <${res.job.queue}>`);
      await refreshAll();
      openJobDrawer(res.job.job_id);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    } finally {
      $("confirmSubmitBtn").disabled = false;
      $("confirmSubmitBtn").textContent = "提交并调度分发";
    }
  }

  async function loadBrowsePath(path = "") {
    try {
      const data = await JQApi.browseFs(path);
      state.browseCurrentPath = data.current_path;
      state.browseParentPath = data.parent_path;
      $("browsePathInput").value = data.current_path;

      const list = $("browseList");
      const rows = [];
      for (const s of data.shortcuts || []) {
        rows.push(`<div class="browse-row" data-bdir="${esc(s.path)}"><span>[快捷] ${esc(s.name)}</span><span class="muted-sm">${esc(s.path)}</span></div>`);
      }
      for (const d of data.directories || []) {
        rows.push(`<div class="browse-row" data-bdir="${esc(d.path)}"><span>[目录] ${esc(d.name)}</span><span class="muted-sm">进入</span></div>`);
      }
      for (const f of data.files || []) {
        rows.push(`<div class="browse-row" data-bfile="${esc(f.name)}"><span>[文件] ${esc(f.name)}</span><span style="color:var(--brand)">${fmtBytes(f.size)} · 选为主文件</span></div>`);
      }
      list.innerHTML = rows.length ? rows.join("") : `<div class="empty-mini">空目录</div>`;
    } catch (err) {
      toast(err.message, true);
    }
  }

  function trend(series, key, color, label, unit, target, idleText) {
    const samples = series.filter((p) => Number.isFinite(p[key]));
    if (!samples.length) return `<div class="solve-empty">${idleText}</div>`;
    // Use a logarithmic axis only for positive values spanning more than a decade.
    const values = samples.map((p) => p[key]);
    if (target != null) values.push(target);
    const lo = Math.min(...values), hi = Math.max(...values);
    const log = lo > 0 && hi > lo * 10;
    const scale = (v) => log ? Math.log10(v) : v;
    const y = (v) => 57 - 50 * (scale(v) - scale(lo)) / (scale(hi) - scale(lo) || 1);
    const first = samples[0].n, last = series.at(-1).n;
    const x = (n) => last === first ? 225 : 5 + 440 * (n - first) / (last - first);
    let path = "", previous = -1;
    const dots = samples.map((p) => {
      path += `${previous === p.n - 1 ? "L" : "M"}${x(p.n)} ${y(p[key])} `;
      previous = p.n;
      return `<circle cx="${x(p.n)}" cy="${y(p[key])}" r="${p.n === last ? 3.8 : 2.5}" fill="${color}"><title>${label} ${p.n} · ${p[key]}${unit}${p.frequency ? " · " + esc(p.frequency) : ""}</title></circle>`;
    }).join("");
    const threshold = target == null ? "" : `<path d="M4 ${y(target)} H446" stroke="var(--emerald)" stroke-dasharray="5 4"><title>目标 ${target}</title></path>`;
    return `<svg viewBox="0 0 450 64" preserveAspectRatio="none" role="img" aria-label="${label} ${first} 到 ${last} 的误差趋势">
      <path d="M4 7 H446 M4 32 H446 M4 57 H446" stroke="var(--border)" fill="none" />
      ${threshold}<path d="${path}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round"/>${dots}
      </svg><div class="solve-caption"><span>${label} ${first}</span><span>${lo}${unit} – ${hi}${unit}${log ? " · 对数轴" : ""}</span><span>${last === first ? "" : label + " " + last}</span></div>`;
  }

  function renderSolve(view) {
    const job = view.job;
    const show = job?.solver === "ansys";
    $("solvePanel").classList.toggle("hidden", !show);
    if (!show) return;
    const s = view.progress.snapshot(view.scope);
    const ended = ["SUCCEEDED", "CANCELLED", "FAILED", "STAGE_OUT"].includes(job.status);
    const mock = s.mock || job.solver_mode === "mock";
    const scope = $("solveScope");
    scope.classList.toggle("hidden", s.keys.length < 2);
    if (s.keys.length > 1 && scope.options.length !== s.keys.length) {
      scope.replaceChildren(new Option("跟随最新记录", ""), ...s.keys.map((k) => new Option(k, k)));
      scope.value = view.scope;
    }
    const label = job.status === "QUEUED" ? "等待分发" : s.title;
    $("solveStage").textContent = (ended ? "最后阶段 · " : "") + label;
    const source = mock ? "模拟数据" : s.archived ? "回传记录" : s.detailed ? "求解记录" : "批处理日志";
    $("solveSource").textContent = source + (s.lastTime && !s.archived ? " · 最近进度 " + fmtTime(s.lastTime) : "");
    const newest = s.passes.at(-1);
    const delta = s.passes.findLast((v) => v.delta != null);
    const basis = s.points.at(-1);
    const error = s.points.findLast((v) => v.error != null);
    const converged = s.converged === true ? "已收敛" : s.converged === false ? (ended ? "未收敛" : "尚未收敛") : "";
    const passText = s.pass ? "Pass " + s.pass : "—";
    const mesh = newest?.tets ? newest.tets.toLocaleString("en-US") + " 个四面体" : "网格数未上报";
    const dotLabel = basis ? "第 " + basis.n + " 个基点"
      : s.discrete?.current ? "第 " + s.discrete.current + " / " + s.discrete.total + " 点"
      : s.discrete ? "完成 " + s.discrete.done + " / " + s.discrete.total + " 点" : "—";
    const deltaCaption = delta && delta.n !== s.pass ? "Pass " + delta.n + " 的 ΔS" : "最大 ΔS";
    const errorCaption = error && error.n !== basis.n ? "基点 " + error.n + " 的 S 矩阵误差" : "S 矩阵误差";
    const noPass = s.stage < 3 && !ended ? "等待自适应求解" : "暂未记录 ΔS";
    const noSweep = s.stage < 4 && !ended ? "等待扫频" : basis ? "等待插值误差" : "暂无扫频误差记录";
    $("solveMetrics").innerHTML = `
      <div class="solve-cell">
        <div class="solve-heading"><span>自适应收敛${s.limit ? " · 上限 " + s.limit + " 轮" : ""}</span>
          <span class="${s.converged ? "solve-ok" : ""}">${converged}</span></div>
        <div class="solve-values">
          <div><b>${passText}</b><small>${mesh}</small></div>
          <div><b>${delta?.delta ?? "—"}</b><small>${deltaCaption}${s.target != null ? " · 目标 " + s.target : ""}</small></div>
        </div>
        <div class="solve-plot">${trend(s.passes, "delta", "var(--brand)", "Pass", "", s.target, noPass)}</div>
      </div>
      <div class="solve-cell">
        <div class="solve-heading"><span>${s.kind}扫频${s.sweep ? " · " + esc(s.sweep) : ""}</span>
          <span>${s.output ? "输出 " + s.output + " 点" : ""}</span></div>
        <div class="solve-values">
          <div><b>${dotLabel}</b><small>${basis?.frequency ? "最近频率 " + esc(basis.frequency) : "频率未上报"}</small></div>
          <div><b>${error ? error.error + "%" : "—"}</b><small>${errorCaption}</small></div>
        </div>
        <div class="solve-plot">${trend(s.points, "error", "var(--violet)", "基点", "%", null, noSweep)}</div>
      </div>`;
    const worker = state.workers.find((w) => w.worker_id === job.assigned_worker_id);
    const notes = [];
    if (view.archiveNote) notes.push(view.archiveNote);
    if (!ended && !mock && !s.detailed && job.assigned_worker_id && /^v2\.[123]$/.test(workerVersion(worker))) {
      notes.push("此节点仅上报批日志。Worker v2.4 可跟踪每轮收敛与扫频误差。");
    }
    if (s.kind === "插值") notes.push("基点是实际求解的采样点，输出点数包含插值结果。");
    if (!ended && !mock && job.status === "RUNNING" && s.stage < 2) notes.push("尚未收到初始网格记录。");
    if (s.keys.length > 1) notes.push("当前记录 " + s.key);
    $("solveNote").textContent = notes.join(" ");
  }

  function renderResources(view) {
    const job = view.job;
    const { reserved, configured, accepted, measured } = view.resources.snapshot(job);
    const ansys = job.solver === "ansys" && job.solver_mode !== "mock" && !view.progress.snapshot().mock;
    const amount = `${job.req_cores} 核 · ${job.req_ram_gb} GB`;
    const cpu = Number.isFinite(measured?.cpu) ? `${measured.cpu.toFixed(2)} 核` : "—";
    const memory = Number.isFinite(measured?.memory) ? `${measured.memory.toFixed(2)} GB` : "—";
    const peak = Number.isFinite(measured?.peak) ? `${measured.peak.toFixed(2)} GB` : "—";
    const usage = `CPU ${cpu} · 内存 ${memory}`;
    const sampleAt = measured?.ts ? " · " + fmtTime(measured.ts) : "";
    const rows = [
      ["提交申请", amount, placementLabel(job) + (job.solver_version ? " · AEDT " + job.solver_version : "")],
      ["当前调度预留", reserved ? amount : (job.status === "QUEUED" ? "等待分配" : "无预留"),
        reserved ? job.assigned_worker_host : (view.ended ? "已结束" : "")],
    ];
    if (ansys) {
      const setting = (cfg, empty) => cfg
        ? `${cfg.cores ?? "—"} 核 · RAM ${cfg.percent == null ? "—" : cfg.percent + "%"}`
        : empty;
      const limit = (cfg) => cfg?.percent != null && measured?.total > 0
        ? `约 ${(cfg.percent * measured.total / 100).toFixed(2)} GB` : "";
      rows.push(["Worker 下发", setting(configured, "未记录"), limit(configured)],
        ["AEDT 日志回显", setting(accepted, "未收到回显"), limit(accepted)]);
    }
    rows.push(["进程树最近采样" + sampleAt, measured ? usage : "未采集", measured ? "内存峰值 " + peak : ""]);
    $("resourceSummary").textContent = `申请 ${amount}` + (measured ? `　最近实测 ${usage} · 峰值 ${peak}` : "");
    $("resourceGrid").innerHTML = rows.map(([label, value, detail]) =>
      `<div><small>${esc(label)}</small><b>${esc(value)}</b><small>${esc(detail)}</small></div>`
    ).join("");
    const notes = [];
    if (ansys) notes.push("RAM Limit 仅影响 AEDT 求解设置。JobQueue 未设置操作系统硬上限，进程树占用可能超过此值。");
    if (ansys && configured && accepted && (configured.cores !== accepted.cores || configured.percent !== accepted.percent)) {
      notes.push("注意，AEDT 回显与 Worker 下发值不一致，请核对批处理日志。");
    }
    if (measured?.cpu != null) notes.push("CPU 表示采样期间平均使用的逻辑核数。");
    if (measured?.kind === "job_commit") notes.push("内存取 Windows 进程树提交量及内核记录的峰值。");
    if (measured?.kind === "rss") notes.push("内存取进程组 RSS 之和及采样峰值。");
    if (!measured && job.assigned_worker_host) notes.push("尚无进程树采样记录。");
    $("resourceNote").textContent = notes.join(" ");
    $("resourceNote").classList.toggle("hidden", notes.length === 0);
    $("resourcePanel").classList.remove("hidden");
  }

  function renderDispatchState(job) {
    const reconciling = job.status === "RECONCILING";
    const stageOut = job.reconcile_from === "STAGE_OUT";
    const canResolve = reconciling && state.user?.role === "admin" && Number.isFinite(job.reconcile_at);
    $("dispatchNotice").classList.toggle("hidden", !reconciling && job.status !== "QUEUED");
    if (reconciling) {
      const worker = state.workers.find((w) => w.worker_id === job.assigned_worker_id);
      const phase = { DISPATCHED: "已分发", RUNNING: "运行中", STAGE_OUT: "结果回写中" }[job.reconcile_from];
      $("dispatchReason").textContent =
        `作业心跳超时，上次联系 ${fmtTime(job.contact_at)}（${phase || "阶段未知"}）。` +
        (worker?.last_heartbeat ? `${worker.hostname} 最近一次节点心跳 ${fmtTime(worker.last_heartbeat)}。` : "") +
        (stageOut ? "已进入结果回写，请核对工程文件。" : "远端可能仍在运行，请勿重复提交。") +
        (job.cancel_requested ? "取消请求待确认。" : "资源仍保留，原执行回连后自动恢复。");
    } else {
      $("dispatchReason").textContent = job.queue_reason || "等待调度";
    }
    $("resolveActions").classList.toggle("hidden", !canResolve);
    $("resolveRetryBtn").classList.toggle("hidden", !canResolve || stageOut || job.cancel_requested);
    $("resolveEndBtn").textContent = job.cancel_requested ? "核实后标记已取消" : "核实后标记失败";
  }

  async function resolveExecution(action) {
    const view = state.drawerView;
    const job = view?.job;
    if (state.user?.role !== "admin" || job?.status !== "RECONCILING" || !Number.isFinite(job.reconcile_at) || view.resolving) return;
    if (action === "requeue" && (job.cancel_requested || job.reconcile_from === "STAGE_OUT")) return;
    const outcome = action === "requeue" ? "重新排队并启动新一轮求解" : job.cancel_requested ? "标记为已取消" : "标记为失败";
    if (!window.confirm(`请确认已在 ${job.assigned_worker_host} 核实 #${job.job_id} 的原进程树完全退出。\n确认后将释放预留资源，并将该任务${outcome}。未核实请点取消。`)) return;
    view.resolving = true;
    $("resolveRetryBtn").disabled = $("resolveEndBtn").disabled = true;
    try {
      await JQApi.resolveJob(job.job_id, action, job.reconcile_at);
      toast(`任务 #${job.job_id} 核实结果已提交`);
    } catch (err) {
      toast(err.message, true);
    } finally {
      view.resolving = false;
      if (state.drawerView === view) {
        $("resolveRetryBtn").disabled = $("resolveEndBtn").disabled = false;
        refreshDrawer();
      }
      refreshAll();
    }
  }

  function renderLogs(view) {
    const term = $("drawerTerminal");
    const lines = view.logs.filter((l) => view.filter === "all" || l[view.filter]);
    const autoScroll = $("autoScrollChk").checked;
    const oldScroll = term.scrollTop;
    $("issueCount").textContent = view.logs.filter((l) => l.issues).length;
    if (lines.length) {
      term.innerHTML = lines.map((l) => `<span class="${l.issues ? "log-issue" : l.progress ? "log-progress" : ""}">${esc(l.prefix + (view.filter === "progress" || l.archive ? HfssProgress.describe(l.text) : l.text))}</span>`).join("\n");
    } else {
      term.textContent = view.filter !== "all" ? "当前筛选下暂无记录" :
        view.job?.error_message || (view.ended ? "无控制台输出" : "等待 Worker 上报日志…");
    }
    term.scrollTop = autoScroll ? term.scrollHeight : oldScroll;
  }

  function appendLogs(view, logs, archive = false) {
    for (const log of logs) {
      if (!archive && /^\[Worker [^\]]+\] Preparing isolated scratch:/.test(log.line)) {
        // Historical attempts stay in the terminal without mixing their HFSS curves.
        view.progress = HfssProgress.create();
        view.scope = "";
        $("solveScope").replaceChildren();
      }
      if (!archive) view.resources.ingest(log);
      if (log.stream === "resources") continue;
      const progress = view.job.solver === "ansys" && view.progress.ingest(log, archive);
      if (archive && !progress) continue;
      const issues = !archive && (log.stream === "stderr" ||
        /\[(?:warning|error|fatal)\]|\b(?:failed|aborted|exceeded timeout)\b|错误|警告/i.test(log.line));
      const prefix = archive ? "[回传记录] " : "[" + fmtTime(log.ts) + "] ";
      view.logs.push({ progress, issues, archive, prefix, text: log.line });
    }
    // Preserve the time series independently of the console display window.
    if (view.logs.length > 5000) view.logs = view.logs.slice(-5000);
  }

  async function loadArchivedProgress(view) {
    // Older Workers only uploaded profile / convergence files after the solve.
    // Reuse the owner-checked text endpoint; never download a full archive here.
    const job = view.job;
    const sources = HfssProgress.archiveSources(job.returned_files || []);
    if (!sources.length) return;
    let partial = sources.length > 16;
    for (const f of sources.slice(0, 16)) {
      if (state.drawerView !== view) return;
      if (f.size > 262144) { partial = true; continue; }
      try {
        const data = await JQApi.previewResultFile(job.job_id, f.path);
        if (state.drawerView !== view) return;
        if (data.truncated || data.is_binary) { partial = true; continue; }
        appendLogs(view, data.content.split(/\r?\n/).map((line) => ({ line, stream: f.stream })), true);
      } catch { partial = true; }
    }
    if (state.drawerView !== view) return;
    view.archiveNote = partial ? "部分历史记录过大或无法读取，可下载结果 ZIP 核对。" : "";
    renderSolve(view);
    renderLogs(view);
  }

  async function openJobDrawer(jobId) {
    state.drawerJobId = jobId;
    $("drawerKillBtn").classList.add("hidden");
    state.drawerView = { progress: HfssProgress.create(), resources: JobResources.create(), lastId: 0, logs: [], filter: "all", scope: "" };
    $("resourcePanel").open = false;
    $("resourcePanel").classList.add("hidden");
    $("dispatchNotice").classList.add("hidden");
    $("resolveRetryBtn").disabled = $("resolveEndBtn").disabled = false;
    $("solvePanel").classList.add("hidden");
    $("solveScope").replaceChildren();
    $("drawerFiles").open = false;
    $("drawerFiles").classList.add("hidden");
    $("drawerDownloadZipBtn").classList.add("hidden");
    $("issueCount").textContent = "0";
    $("logFilters").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.filter === "all")));
    state.drawerPreviewFile = "";
    $("drawerTerminal").textContent = "正在连接任务日志...";
    $("previewFileName").textContent = "文件预览";
    $("previewFileContent").textContent = "选择文件查看内容";
    $("jobDrawer").classList.remove("hidden");
    await refreshDrawer();
  }

  function renderDrawerStatus(job) {
    const status = jobStatus(job);
    $("drawerStatusBadge").textContent = status.label;
    $("drawerStatusBadge").className = `pill-badge st-${status.badge}`;
    $("drawerKillBtn").disabled = status.pending;
    $("drawerKillBtn").classList.toggle("hidden", !status.canCancel);
    return status;
  }

  async function refreshDrawerLogs(view, hasZip) {
    if (view.loadingLogs) return;
    view.loadingLogs = true;
    try {
      const job = view.job;
      const logsRes = await JQApi.getJobLogs(job.job_id, view.lastId);
      if (state.drawerView !== view) return;
      const newLogs = logsRes.logs || [];
      appendLogs(view, newLogs);
      view.lastId = logsRes.last_id;
      renderResources(view);
      if (newLogs.some((l) => l.stream !== "resources") || !view.logs.length) renderLogs(view);
      renderSolve(view);
      if (newLogs.length === 1000) {
        queueMicrotask(() => { if (state.drawerView === view) refreshDrawerLogs(view, hasZip); });
      } else if (hasZip && view.ended && job.solver === "ansys" && !view.archiveRead && !view.progress.snapshot().detailed) {
        view.archiveRead = true;
        loadArchivedProgress(view);
      }
    } catch {
      if (state.drawerView === view && !view.logs.length) $("drawerTerminal").textContent = "日志更新中断，正在重试";
    } finally {
      view.loadingLogs = false;
    }
  }

  async function refreshDrawer() {
    if (!state.drawerJobId || $("jobDrawer").classList.contains("hidden")) return;
    const jid = state.drawerJobId;
    const view = state.drawerView;
    if (!view || view.loading) return;
    view.loading = true;
    try {
      const detailRes = await JQApi.getJobDetail(jid);
      if (state.drawerView !== view) return;
      const job = detailRes.job;
      const previousStatus = view.job?.status;
      view.job = job;
      $("drawerJobIdTag").textContent = `#${job.job_id}`;
      $("drawerJobTitle").textContent = job.job_name;
      const { isTerminal, canControl, warning } = renderDrawerStatus(job);
      renderDispatchState(job);
      $("drawerJobSub").textContent = `${job.submit_user}@${job.operator_host || "web"} · ${job.solver.toUpperCase()} (${job.solver_mode}) · ${job.req_cores}C/${job.req_ram_gb}G · 执行机: ${job.assigned_worker_host || "待分配"}`;

      const hasZip = Boolean(job.result_zip_path && (job.returned_files || []).length > 0 && canControl);
      $("drawerDownloadZipBtn").classList.toggle("hidden", !hasZip);
      if (hasZip) $("drawerDownloadZipBtn").href = `/api/jobs/${job.job_id}/result.zip`;

      const steps = $("drawerStepper").querySelectorAll(".step-pill");
      const st = job.status;
      const flags = {
        submitted: true,
        dispatched: ["DISPATCHED", "RUNNING", "STAGE_OUT", "SUCCEEDED", "FAILED"].includes(st) || Boolean(job.assigned_worker_host),
        running: ["RUNNING", "STAGE_OUT", "SUCCEEDED", "FAILED"].includes(st) || Boolean(job.started_at),
        returned: ["WRITTEN_BACK", "PULLED_BY_CLI", "READY_FOR_DOWNLOAD"].includes(job.return_status),
        cleaned: Boolean(job.cleanup_verified),
      };
      steps.forEach((el) => {
        const key = el.dataset.step;
        el.classList.remove("done", "active");
        if (flags[key]) el.classList.add("done");
      });
      if (st === "QUEUED") steps[0].classList.add("active");
      if (st === "DISPATCHED") steps[1].classList.add("active");
      if (st === "RUNNING") steps[2].classList.add("active");
      if (st === "STAGE_OUT") steps[3].classList.add("active");

      $("drawerOperatorDir").textContent = job.operator_dir || "浏览器远程上传工作区";
      $("drawerReturnStatus").textContent = `回传状态: ${job.return_status}` + (job.returned_at ? ` @ ${fmtTime(job.returned_at)}` : "");
      if (job.cleanup_verified) {
        $("drawerCleanupStatus").innerHTML = `<span style="color:var(--emerald)">已验证零残留（算力节点临时目录彻底删除）</span>`;
      } else if (isTerminal) {
        $("drawerCleanupStatus").innerHTML = `<span style="color:var(--amber)">未确认清理状态</span>`;
      } else {
        $("drawerCleanupStatus").textContent = warning || "仿真结束后自动擦除计算节点本地临时目录...";
      }
      $("drawerCleanupDetail").textContent =
        job.status === "QUEUED" && job.queue_reason
          ? `排队原因: ${job.queue_reason}`
          : job.cleanup_detail || (job.error_message ? `Error: ${job.error_message}` : "-");

      view.ended = isTerminal;
      if (previousStatus !== job.status) {
        renderResources(view);
        renderSolve(view);
      }
      // A delayed log page must not hold up the next status poll.
      refreshDrawerLogs(view, hasZip);

      const files = job.returned_files || [];
      $("drawerFiles").classList.toggle("hidden", !hasZip);
      $("drawerFileCount").textContent = files.length;
      if (files.length) {
        $("drawerFilesList").innerHTML = files
          .map(
            (f) =>
              `<div class="rfile-row ${state.drawerPreviewFile === f.path ? "active" : ""}" data-rfile="${esc(f.path)}">
                <span>${esc(f.path)}</span>
                <span>${fmtBytes(f.size)}</span>
              </div>`
          )
          .join("");
      } else {
        $("drawerFilesList").innerHTML = `<div class="empty-mini">暂无已回传文件</div>`;
      }
    } catch {
      if (state.drawerView === view) $("solveSource").textContent = "更新中断，正在重试";
    } finally {
      view.loading = false;
    }
  }

  async function previewFile(filePath) {
    if (!state.drawerJobId) return;
    const view = state.drawerView;
    state.drawerPreviewFile = filePath;
    $("previewFileName").textContent = `预览: ${filePath}`;
    $("previewFileContent").textContent = "加载中...";
    try {
      const data = await JQApi.previewResultFile(state.drawerJobId, filePath);
      if (view !== state.drawerView || filePath !== state.drawerPreviewFile) return;
      $("previewFileContent").textContent = data.content || "(空文件)";
    } catch (err) {
      if (view !== state.drawerView || filePath !== state.drawerPreviewFile) return;
      $("previewFileContent").textContent = `无法预览: ${err.message}`;
    }
  }

  // -------------------------------------------------------------------------
  // Event Wiring
  // -------------------------------------------------------------------------
  function bindEvents() {
    JQApi.setUnauthorizedHandler(() => {
      if (state.user) {
        toast("会话已过期，请重新登录", true);
        showAuthScreen();
      }
    });

    // Auth Tabs
    $("authModeTabs").querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("authModeTabs").querySelectorAll(".seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        const mode = btn.dataset.authMode;
        $("loginForm").classList.toggle("hidden", mode !== "login");
        $("registerForm").classList.toggle("hidden", mode !== "register");
      });
    });

    $("fillAdminBtn").addEventListener("click", () => {
      $("loginUsername").value = "admin";
      $("loginPassword").value = "admin123";
    });

    $("loginForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("loginError").classList.add("hidden");
      try {
        $("loginSubmitBtn").disabled = true;
        const res = await JQApi.login($("loginUsername").value.trim(), $("loginPassword").value);
        await enterApp(res.user);
      } catch (err) {
        $("loginError").textContent = err.message;
        $("loginError").classList.remove("hidden");
      } finally {
        $("loginSubmitBtn").disabled = false;
      }
    });

    $("registerForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("registerError").classList.add("hidden");
      try {
        $("registerSubmitBtn").disabled = true;
        const res = await JQApi.register({
          username: $("regUsername").value.trim(),
          display_name: $("regDisplayName").value.trim(),
          default_operator_host: $("regOpHost").value.trim(),
          password: $("regPassword").value,
        });
        toast(`欢迎加入 JobQueue，${res.user.display_name}`);
        await enterApp(res.user);
      } catch (err) {
        $("registerError").textContent = err.message;
        $("registerError").classList.remove("hidden");
      } finally {
        $("registerSubmitBtn").disabled = false;
      }
    });

    $("logoutBtn").addEventListener("click", async () => {
      await JQApi.logout();
      showAuthScreen();
    });

    // Sidebar Navigation
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });
    $("jumpToNodesBtn").addEventListener("click", () => switchView("nodes"));

    // Copy helpers
    $("copyLanBtn").addEventListener("click", () => copyText(state.overviewUrl, "已复制主控 LAN 地址"));
    $("copyPsCmdBtn").addEventListener("click", () => copyText($("psBootstrapCmd").textContent, "已复制 PowerShell 指令"));
    $("copyFwCmdBtn").addEventListener("click", () => copyText($("fwCmd").textContent, "已复制防火墙放行指令"));
    $("copyCliPreviewBtn").addEventListener("click", () => copyText($("cliPreviewText").textContent, "已复制 bsub 命令"));
    $("copyLogsBtn").addEventListener("click", () => copyText($("drawerTerminal").textContent, "已复制终端日志"));

    // Token actions
    $("toggleTokenBtn").addEventListener("click", () => {
      state.tokenRevealed = !state.tokenRevealed;
      renderTokenBox();
    });
    $("copyTokenBtn").addEventListener("click", () => copyText(state.user?.api_token || "", "已复制 API Token"));
    $("rotateTokenBtn").addEventListener("click", async () => {
      try {
        const res = await JQApi.rotateToken();
        state.user = res.user;
        state.tokenRevealed = true;
        renderTokenBox();
        toast("API Token 已重置，旧令牌立即失效");
      } catch (err) {
        toast(err.message, true);
      }
    });

    // Quick Demo Dropdown
    $("demoMenuBtn").addEventListener("click", (e) => {
      e.stopPropagation();
      $("demoMenu").classList.toggle("hidden");
    });
    document.addEventListener("click", () => $("demoMenu").classList.add("hidden"));
    $("demoMenu").querySelectorAll(".dropdown-item").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const solver = btn.dataset.solver;
        try {
          const res = await JQApi.createAndSubmitDemo({
            solver,
            operator_host: state.user?.default_operator_host || "",
            queue: "high",
            req_cores: 2,
            req_ram_gb: 2,
            solver_mode: "mock",
          });
          toast(`已生成 ${solver.toUpperCase()} 测试任务 #${res.job.job_id}`);
          await refreshAll();
          openJobDrawer(res.job.job_id);
        } catch (err) {
          toast(err.message, true);
        }
      });
    });

    // Modals open/close
    $("openSubmitBtn").addEventListener("click", () => {
      if (!$("subOperatorDir").value && state.demoRoot) $("subOperatorDir").value = state.demoRoot;
      switchSubmitMode("upload");
      openModal("submitModal");
    });
    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.close));
    });

    // Profile Modal
    $("openProfileBtn").addEventListener("click", () => {
      $("profDisplayName").value = state.user?.display_name || "";
      $("profOpHost").value = state.user?.default_operator_host || "";
      $("profCurPass").value = "";
      $("profNewPass").value = "";
      $("profError").classList.add("hidden");
      openModal("profileModal");
    });
    $("saveProfileBtn").addEventListener("click", async () => {
      try {
        const res = await JQApi.updateProfile({
          display_name: $("profDisplayName").value.trim(),
          default_operator_host: $("profOpHost").value.trim(),
        });
        state.user = res.user;
        $("userDisplayName").textContent = res.user.display_name;
        toast("个人资料已更新");
      } catch (err) {
        toast(err.message, true);
      }
    });
    $("changePassBtn").addEventListener("click", async () => {
      $("profError").classList.add("hidden");
      try {
        await JQApi.changePassword($("profCurPass").value, $("profNewPass").value);
        $("profCurPass").value = "";
        $("profNewPass").value = "";
        toast("登录密码修改成功");
      } catch (err) {
        $("profError").textContent = err.message;
        $("profError").classList.remove("hidden");
      }
    });

    // Admin Users Management
    $("openCreateUserBtn").addEventListener("click", () => {
      $("cuUsername").value = "";
      $("cuDisplayName").value = "";
      $("cuPassword").value = "";
      $("cuRole").value = "user";
      $("cuError").classList.add("hidden");
      openModal("createUserModal");
    });
    $("confirmCreateUserBtn").addEventListener("click", async () => {
      $("cuError").classList.add("hidden");
      try {
        await JQApi.createUser({
          username: $("cuUsername").value.trim(),
          display_name: $("cuDisplayName").value.trim(),
          password: $("cuPassword").value,
          role: $("cuRole").value,
        });
        closeModal("createUserModal");
        toast("用户已创建");
        refreshUsers();
      } catch (err) {
        $("cuError").textContent = err.message;
        $("cuError").classList.remove("hidden");
      }
    });
    $("usersTableBody").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-uact]");
      if (!btn) return;
      const uid = Number(btn.dataset.uid);
      const act = btn.dataset.uact;
      try {
        if (act === "role") {
          await JQApi.updateUser(uid, { role: btn.dataset.val });
          toast("角色权限已更新");
        } else if (act === "active") {
          await JQApi.updateUser(uid, { is_active: btn.dataset.val === "true" });
          toast("账号状态已更新");
        } else if (act === "resetpw") {
          const pw = window.prompt(`为用户 ${btn.dataset.uname} 设置新密码（至少 6 位）：`);
          if (!pw) return;
          await JQApi.updateUser(uid, { new_password: pw });
          toast("密码已重置");
        }
        refreshUsers();
      } catch (err) {
        toast(err.message, true);
      }
    });

    // Solver & Mode selection in Submit Modal
    $("solverSelector").querySelectorAll(".solver-opt").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("solverSelector").querySelectorAll(".solver-opt").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        if (state.selectedSolver !== btn.dataset.solver && $("subSolverMode").value === "mock") $("subSolverMode").value = "auto";
        state.selectedSolver = btn.dataset.solver;
        const def = SOLVER_DEFAULTS[state.selectedSolver] || SOLVER_DEFAULTS.custom;
        $("subEntryFilePath").value = def.entry;
        renderUploadEntry();
        $("subExtraArgs").value = def.args;
        updateCliPreview();
      });
    });

    $("submitModeTabs").querySelectorAll(".seg-btn").forEach((tab) => {
      tab.addEventListener("click", () => switchSubmitMode(tab.dataset.mode));
    });

    $("openBrowseBtn").addEventListener("click", () => {
      const picker = $("uploadFolderInput");
      if (!("webkitdirectory" in picker)) return toast("此浏览器不支持文件夹选择，请改用 ZIP 上传。", true);
      picker.click();
    });
    $("openZipBtn").addEventListener("click", () => $("uploadZipInput").click());
    $("uploadFolderInput").addEventListener("change", (e) => chooseUpload(e.target));
    $("uploadZipInput").addEventListener("change", (e) => chooseUpload(e.target));
    $("clearUploadBtn").addEventListener("click", () => setUpload(null));
    $("modeUploadPane").addEventListener("input", () => {
      if (uploadEntry()) $("uploadProblem").classList.add("hidden");
    });
    $("subTargetHost").addEventListener("change", () => { $("subPreferHost").checked = false; });
    ["subCores", "subRam", "subQueue", "subTargetHost", "subPreferHost", "subSolverMode", "subSolverVersion",
      "subOperatorDir", "subEntryFilePath", "subEntryFileUpload", "uploadEntrySelect", "subExtraArgs"].forEach((id) => {
      $(id).addEventListener("input", updateCliPreview);
      $(id).addEventListener("change", updateCliPreview);
    });
    $("confirmSubmitBtn").addEventListener("click", handleSubmitJob);

    // Only the direct-writeback mode browses paths on the Master.
    $("openMasterBrowseBtn").addEventListener("click", () => {
      openModal("browseModal");
      loadBrowsePath($("subOperatorDir").value.trim() || "");
    });
    $("browseRootBtn").addEventListener("click", () => loadBrowsePath(""));
    $("browseUpBtn").addEventListener("click", () => loadBrowsePath(state.browseParentPath || ""));
    $("browsePathInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") loadBrowsePath(e.target.value.trim());
    });
    $("browseList").addEventListener("click", (e) => {
      const row = e.target.closest(".browse-row");
      if (!row) return;
      if (row.dataset.bdir) loadBrowsePath(row.dataset.bdir);
      else if (row.dataset.bfile && state.browseCurrentPath) {
        $("subOperatorDir").value = state.browseCurrentPath;
        $("subEntryFilePath").value = row.dataset.bfile;
        updateCliPreview();
        closeModal("browseModal");
      }
    });
    $("selectCurrentDirBtn").addEventListener("click", () => {
      if (state.browseCurrentPath) {
        $("subOperatorDir").value = state.browseCurrentPath;
        updateCliPreview();
      }
      closeModal("browseModal");
    });

    // Filters & Search
    $("jobSearchInput").addEventListener("input", (e) => {
      state.searchQuery = e.target.value;
      renderJobs();
    });
    $("statusFilterGroup").querySelectorAll(".seg-btn").forEach((pill) => {
      pill.addEventListener("click", () => {
        $("statusFilterGroup").querySelectorAll(".seg-btn").forEach((p) => p.classList.remove("active"));
        pill.classList.add("active");
        state.statusFilter = pill.dataset.status;
        refreshJobs();
      });
    });
    $("solverFilterSelect").addEventListener("change", (e) => {
      state.solverFilter = e.target.value;
      refreshJobs();
    });

    // Hosts Grid actions
    $("hostsGrid").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-action]");
      if (!btn) return;
      const wid = btn.dataset.wid;
      try {
        if (btn.dataset.action === "drain") {
          const next = btn.dataset.next === "true";
          await JQApi.drainWorker(wid, next);
          toast(next ? `节点 ${wid} 已暂停分发` : `节点 ${wid} 已恢复调度`);
        } else if (btn.dataset.action === "delete-worker") {
          await JQApi.deleteWorker(wid);
          toast(`已移除节点 ${wid}`);
        }
        refreshOverviewAndWorkers();
      } catch (err) {
        toast(err.message, true);
      }
    });

    // Jobs Table clicks
    $("jobsTableBody").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-action]");
      if (btn) {
        const jid = Number(btn.dataset.jid);
        if (btn.dataset.action === "inspect") openJobDrawer(jid);
        else if (btn.dataset.action === "kill" && !btn.disabled) requestCancel(jid);
        return;
      }
      if (e.target.closest("[data-job-actions]")) return;
      const tr = e.target.closest("tr[data-job-id]");
      if (tr) openJobDrawer(Number(tr.dataset.jobId));
    });

    // Job Drawer
    $("closeDrawerBtn").addEventListener("click", () => {
      $("jobDrawer").classList.add("hidden");
      state.drawerJobId = null;
      state.drawerView = null;
    });
    $("solveScope").addEventListener("change", (e) => {
      state.drawerView.scope = e.target.value;
      renderSolve(state.drawerView);
    });
    $("logFilters").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-filter]");
      if (!btn || !state.drawerView) return;
      state.drawerView.filter = btn.dataset.filter;
      $("logFilters").querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
      renderLogs(state.drawerView);
    });
    $("drawerKillBtn").addEventListener("click", () => requestCancel(state.drawerJobId));
    $("resolveRetryBtn").addEventListener("click", () => resolveExecution("requeue"));
    $("resolveEndBtn").addEventListener("click", () => resolveExecution("fail"));
    $("drawerFilesList").addEventListener("click", (e) => {
      const row = e.target.closest(".rfile-row");
      if (row && row.dataset.rfile) previewFile(row.dataset.rfile);
    });
  }

  async function boot() {
    initTheme();
    bindEvents();
    try {
      const res = await JQApi.me();
      await enterApp(res.user);
    } catch {
      showAuthScreen();
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
