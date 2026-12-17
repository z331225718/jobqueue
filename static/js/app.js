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
    demoRoot: "",
    workers: [],
    jobs: [],
    users: [],
    statusFilter: "ALL",
    solverFilter: "ALL",
    searchQuery: "",
    selectedSolver: "hspice",
    submitMode: "server_path",
    drawerJobId: null,
    drawerLastLogId: 0,
    drawerLogsText: "",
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
    state.user = null;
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
        : `预估可用 ${ov.cores_available} / ${ov.cores_total} 核`;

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

  function renderHostLoad(w) {
    const cpuDetail = needsWorkerUpdate(w) ? "请更新 Worker"
      : w.status === "DRAINED" ? "已暂停分发"
      : w.available_cores == null ? `— / ${w.core_capacity} 核`
      : `预估可用 ${w.available_cores} / ${w.core_capacity} 核`;
    const ramDetail = `已用 ${gb(w.ram_used_gb)} / ${gb(w.total_ram_gb)} GB`;
    function meter(label, value, detail, color) {
      return `<div class="load-meter">
        <div class="bar-lbl"><span>${label}</span><strong>${percent(value)}</strong></div>
        <div class="progress-bar"><div class="progress-fill ${color}" style="width:${value ?? 0}%"></div></div>
        <div class="load-detail">${detail}</div>
      </div>`;
    }
    return `<div class="host-bars">
      ${meter("CPU", w.cpu_usage_percent, cpuDetail, "blue")}
      ${meter("内存", w.ram_usage_percent, ramDetail, "amber")}
    </div>`;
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
            return `<span class="solver-badge solver-${esc(sname)}" title="${esc(sinfo.exe || "Prototype Mock Engine")}">${esc(sname.toUpperCase())}·${tag}</span>`;
          })
          .join("");

        const isDrained = w.status === "DRAINED";
        const isOffline = w.status === "OFFLINE";
        const hardware = w.physical_cores ? `${w.physical_cores} 物理核` : "物理核数未知";
        const threads = w.logical_cores ? ` · ${w.logical_cores} 逻辑处理器` : "";
        const sampledAt = Math.max(w.cpu_sample_at || 0, w.ram_sample_at || 0);
        const sample = w.cpu_usage_percent == null && w.ram_used_gb == null
          ? (isOffline ? "节点离线" : "暂无有效采样") : `采样于 ${fmtTime(sampledAt)}`;
        const outdatedNotice = needsWorkerUpdate(w)
          ? '<div class="host-warn">此节点未上报 CPU 负载。待作业结束后，请下载下方新版 Worker 套件并重启节点进程。</div>'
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
              <div class="host-ip">${esc(w.ip_address)} · ${esc(w.os_info)}</div>
            </div>
            <span class="pill-badge st-${esc(w.status)}">${esc(w.status)}</span>
          </div>

          ${renderHostLoad(w)}
          <div class="host-capacity">
            <div>${hardware}${threads}${!w.physical_cores && w.logical_cores ? "（按逻辑处理器估算）" : ""}</div>
            <div>调度预留 ${w.allocated_cores} / ${w.cpu_cores} 核 · ${gb(w.allocated_ram_gb)} GB</div>
            <div class="sample-time">${sample}</div>
          </div>

          <div class="host-solvers">${solverChips}</div>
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
    const opts = ['<option value="">自动负载均衡 (Auto Schedule)</option>'];
    for (const w of state.workers) {
      const label = `${w.hostname} (${w.ip_address} · ${w.cpu_cores}C/${w.total_ram_gb.toFixed(0)}G · ${w.status})`;
      opts.push(`<option value="${esc(w.hostname)}">${esc(label)}</option>`);
    }
    sel.innerHTML = opts.join("");
    if (current) sel.value = current;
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
    return `<div class="muted-sm">等待回传</div>`;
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

    const isAdmin = state.user?.role === "admin";
    const curUsername = state.user?.username || "";

    tbody.innerHTML = filtered
      .map((j) => {
        const isTerminal = ["SUCCEEDED", "FAILED", "CANCELLED"].includes(j.status);
        const canControl = isAdmin || j.submit_user === curUsername;
        const cleanTag = j.cleanup_verified
          ? `<span class="clean-tag" title="${esc(j.cleanup_detail)}">零残留已验证</span>`
          : isTerminal
          ? `<span class="clean-tag" style="color:var(--amber);background:var(--amber-soft);border-color:var(--amber-border)">清理核查中</span>`
          : "";
        const hasZip = Boolean(j.result_zip_path && (j.returned_files || []).length > 0 && canControl);
        const queueReasonHtml =
          j.status === "QUEUED" && j.queue_reason ? `<div class="queue-reason">${esc(j.queue_reason)}</div>` : "";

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
            <div class="muted-sm">q:${esc(j.queue)}${j.target_host ? " → " + esc(j.target_host) : ""}</div>
          </td>
          <td class="mono">${esc(j.assigned_worker_host || "-")}</td>
          <td>
            <span class="pill-badge st-${esc(j.status)}">${esc(j.status)}</span>
            ${queueReasonHtml}
          </td>
          <td>
            ${formatReturnCell(j)}
            ${cleanTag}
          </td>
          <td class="text-right" onclick="event.stopPropagation()">
            <div style="display:inline-flex;gap:5px;">
              <button type="button" class="btn btn-xs btn-secondary" data-action="inspect" data-jid="${j.job_id}">详情</button>
              ${hasZip ? `<a class="btn btn-xs btn-secondary" href="/api/jobs/${j.job_id}/result.zip">ZIP</a>` : ""}
              ${!isTerminal && canControl ? `<button type="button" class="btn btn-xs btn-danger" data-action="kill" data-jid="${j.job_id}">bkill</button>` : ""}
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
  function updateCliPreview() {
    const s = state.selectedSolver;
    const n = $("subCores").value || 2;
    const m = $("subRam").value || 4;
    const q = $("subQueue").value || "normal";
    const h = $("subTargetHost").value;
    const d = state.submitMode === "server_path" ? $("subOperatorDir").value.trim() || "D:\\sims\\project" : ".\\project";
    const e =
      state.submitMode === "server_path"
        ? $("subEntryFilePath").value.trim() || "top.sp"
        : $("subEntryFileUpload").value.trim() || "top.sp";
    const a = $("subExtraArgs").value.trim();

    let cmd = `bsub -s ${s} -q ${q} -n ${n} -M ${m} -d "${d}" -e "${e}"`;
    if (h) cmd += ` -m ${h}`;
    if (a) cmd += ` -a "${a}"`;
    cmd += " --wait";
    $("cliPreviewText").textContent = cmd;
  }

  function openModal(id) {
    $(id).classList.remove("hidden");
  }
  function closeModal(id) {
    $(id).classList.add("hidden");
  }

  async function handleSubmitJob() {
    const errEl = $("submitErrorBanner");
    errEl.classList.add("hidden");

    const cores = parseInt($("subCores").value, 10) || 2;
    const ram = parseFloat($("subRam").value) || 4;
    const queue = $("subQueue").value;
    const targetHost = $("subTargetHost").value;
    const solverMode = $("subSolverMode").value;
    const jobName = $("subJobName").value.trim();
    const extraArgs = $("subExtraArgs").value.trim();
    const opHost = state.user?.default_operator_host || "";

    try {
      $("confirmSubmitBtn").disabled = true;
      $("confirmSubmitBtn").textContent = "打包分发中...";

      let res;
      if (state.submitMode === "server_path") {
        const operatorDir = $("subOperatorDir").value.trim();
        const entryFile = $("subEntryFilePath").value.trim();
        if (!operatorDir || !entryFile) throw new Error("请填写操作机仿真工程目录与入口主文件名。");
        res = await JQApi.submitPath({
          job_name: jobName,
          operator_host: opHost,
          operator_dir: operatorDir,
          queue,
          solver: state.selectedSolver,
          solver_mode: solverMode,
          entry_file: entryFile,
          extra_args: extraArgs,
          req_cores: cores,
          req_ram_gb: ram,
          target_host: targetHost,
          return_mode: "outputs_only",
        });
      } else {
        const folderFiles = Array.from($("uploadFolderInput").files || []);
        const zipFile = ($("uploadZipInput").files || [])[0];
        const entryFile = $("subEntryFileUpload").value.trim();
        if (!entryFile) throw new Error("请填写压缩包/文件夹内的入口主文件名。");
        if (!folderFiles.length && !zipFile) throw new Error("请选择一个工程文件夹或 .ZIP 压缩包。");

        const fd = new FormData();
        fd.append("job_name", jobName);
        fd.append("operator_host", opHost);
        fd.append("submit_mode", "web_upload");
        fd.append("queue", queue);
        fd.append("solver", state.selectedSolver);
        fd.append("solver_mode", solverMode);
        fd.append("entry_file", entryFile);
        fd.append("extra_args", extraArgs);
        fd.append("req_cores", String(cores));
        fd.append("req_ram_gb", String(ram));
        fd.append("target_host", targetHost);
        fd.append("return_mode", "outputs_only");

        if (zipFile) {
          fd.append("archive", zipFile);
        } else {
          const rels = folderFiles.map((f) => f.webkitRelativePath || f.name);
          fd.append("relative_paths", JSON.stringify(rels));
          for (const f of folderFiles) {
            fd.append("files", f, f.name);
          }
        }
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

  async function openJobDrawer(jobId) {
    state.drawerJobId = jobId;
    state.drawerLastLogId = 0;
    state.drawerLogsText = "";
    state.drawerPreviewFile = "";
    $("drawerTerminal").textContent = "正在连接任务日志...";
    $("previewFileName").textContent = "文件预览";
    $("previewFileContent").textContent = "选择左侧任意文本 / Touchstone / CSV 结果文件进行检查...";
    $("jobDrawer").classList.remove("hidden");
    await refreshDrawer();
  }

  async function refreshDrawer() {
    if (!state.drawerJobId || $("jobDrawer").classList.contains("hidden")) return;
    const jid = state.drawerJobId;
    try {
      const [detailRes, logsRes] = await Promise.all([
        JQApi.getJobDetail(jid),
        JQApi.getJobLogs(jid, state.drawerLastLogId),
      ]);
      const job = detailRes.job;
      const isAdmin = state.user?.role === "admin";
      const canControl = isAdmin || job.submit_user === state.user?.username;

      $("drawerJobIdTag").textContent = `#${job.job_id}`;
      $("drawerJobTitle").textContent = job.job_name;
      $("drawerStatusBadge").textContent = job.status;
      $("drawerStatusBadge").className = `pill-badge st-${job.status}`;
      $("drawerJobSub").textContent = `${job.submit_user}@${job.operator_host || "web"} · ${job.solver.toUpperCase()} (${job.solver_mode}) · ${job.req_cores}C/${job.req_ram_gb}G · 执行机: ${job.assigned_worker_host || "待分配"}`;

      const isTerminal = ["SUCCEEDED", "FAILED", "CANCELLED"].includes(job.status);
      $("drawerKillBtn").classList.toggle("hidden", isTerminal || !canControl);
      const hasZip = Boolean(job.result_zip_path && (job.returned_files || []).length > 0 && canControl);
      $("drawerDownloadZipBtn").classList.toggle("hidden", !hasZip);
      if (hasZip) $("drawerDownloadZipBtn").href = `/api/jobs/${job.job_id}/result.zip`;

      const steps = $("drawerStepper").querySelectorAll(".step-pill");
      const st = job.status;
      const flags = {
        submitted: true,
        dispatched: ["DISPATCHED", "RUNNING", "STAGE_OUT", "SUCCEEDED", "FAILED"].includes(st) || Boolean(job.assigned_worker_host),
        running: ["RUNNING", "STAGE_OUT", "SUCCEEDED", "FAILED"].includes(st),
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
        $("drawerCleanupStatus").textContent = "仿真结束后自动擦除计算节点本地临时目录...";
      }
      $("drawerCleanupDetail").textContent =
        job.status === "QUEUED" && job.queue_reason
          ? `排队原因: ${job.queue_reason}`
          : job.cleanup_detail || (job.error_message ? `Error: ${job.error_message}` : "-");

      const newLogs = logsRes.logs || [];
      if (newLogs.length) {
        const lines = newLogs.map((l) => `[${fmtTime(l.ts)}] ${l.line}`).join("\n");
        state.drawerLogsText = state.drawerLogsText ? `${state.drawerLogsText}\n${lines}` : lines;
        state.drawerLastLogId = logsRes.last_id;
        const term = $("drawerTerminal");
        term.textContent = state.drawerLogsText;
        if ($("autoScrollChk").checked) term.scrollTop = term.scrollHeight;
      } else if (!state.drawerLogsText && isTerminal) {
        $("drawerTerminal").textContent = job.error_message || "(无控制台输出)";
      }

      const files = job.returned_files || [];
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
      // ignore transient error
    }
  }

  async function previewFile(filePath) {
    if (!state.drawerJobId) return;
    state.drawerPreviewFile = filePath;
    $("previewFileName").textContent = `预览: ${filePath}`;
    $("previewFileContent").textContent = "加载中...";
    try {
      const data = await JQApi.previewResultFile(state.drawerJobId, filePath);
      $("previewFileContent").textContent = data.content || "(空文件)";
    } catch (err) {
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
      updateCliPreview();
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
        state.selectedSolver = btn.dataset.solver;
        const def = SOLVER_DEFAULTS[state.selectedSolver] || SOLVER_DEFAULTS.custom;
        $("subEntryFilePath").value = def.entry;
        $("subEntryFileUpload").value = def.entry;
        $("subExtraArgs").value = def.args;
        updateCliPreview();
      });
    });

    $("submitModeTabs").querySelectorAll(".seg-btn").forEach((tab) => {
      tab.addEventListener("click", () => {
        $("submitModeTabs").querySelectorAll(".seg-btn").forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        state.submitMode = tab.dataset.mode;
        $("modeServerPathPane").classList.toggle("hidden", state.submitMode !== "server_path");
        $("modeUploadPane").classList.toggle("hidden", state.submitMode !== "upload");
        updateCliPreview();
      });
    });

    $("uploadFolderInput").addEventListener("change", (e) => {
      const files = Array.from(e.target.files || []);
      $("uploadFolderStat").textContent = files.length ? `已选 ${files.length} 个文件` : "未选择文件夹";
      if (files.length && !$("subEntryFileUpload").value) $("subEntryFileUpload").value = files[0].name;
    });
    $("uploadZipInput").addEventListener("change", (e) => {
      const f = (e.target.files || [])[0];
      $("uploadZipStat").textContent = f ? `${f.name} (${fmtBytes(f.size)})` : "未选择 ZIP";
    });
    ["subCores", "subRam", "subQueue", "subTargetHost", "subOperatorDir", "subEntryFilePath", "subEntryFileUpload", "subExtraArgs"].forEach((id) => {
      $(id).addEventListener("input", updateCliPreview);
      $(id).addEventListener("change", updateCliPreview);
    });
    $("confirmSubmitBtn").addEventListener("click", handleSubmitJob);

    // Folder Browser
    $("openBrowseBtn").addEventListener("click", () => {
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
    $("jobsTableBody").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-action]");
      if (btn) {
        const jid = Number(btn.dataset.jid);
        if (btn.dataset.action === "inspect") openJobDrawer(jid);
        else if (btn.dataset.action === "kill") {
          try {
            await JQApi.cancelJob(jid);
            toast(`已发送终止信号至任务 #${jid}`);
            refreshJobs();
            refreshDrawer();
          } catch (err) {
            toast(err.message, true);
          }
        }
        return;
      }
      const tr = e.target.closest("tr[data-job-id]");
      if (tr) openJobDrawer(Number(tr.dataset.jobId));
    });

    // Job Drawer
    $("closeDrawerBtn").addEventListener("click", () => {
      $("jobDrawer").classList.add("hidden");
      state.drawerJobId = null;
    });
    $("drawerKillBtn").addEventListener("click", async () => {
      if (!state.drawerJobId) return;
      try {
        await JQApi.cancelJob(state.drawerJobId);
        toast(`已发送终止信号至任务 #${state.drawerJobId}`);
        refreshDrawer();
        refreshJobs();
      } catch (err) {
        toast(err.message, true);
      }
    });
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
