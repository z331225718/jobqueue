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

  const newState = () => ({
    user: null,
    activeView: "dashboard",
    pollTimer: null,
    loadingOverview: false,
    overviewUrl: "",
    schedulerProtocol: 0,
    demoRoot: "",
    workers: [],
    masterRoots: [],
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
    browseRequest: null,
    revealedToken: "",
    tokenPrompt: null,
    passwordReset: null,
    navigation: null,
  });
  let state = newState();
  let registrationEnabled = false;
  let authBusy = false;
  let historyVersion = 0;
  let sessionChannel = null;
  const sessionSignal = "jobqueue-session-changed";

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

  function formatJobTime(ts) {
    if (!Number.isFinite(ts) || ts <= 0) return '<span class="muted-sm">—</span>';
    const date = new Date(ts * 1000);
    const pad = n => String(n).padStart(2, "0");
    const day = [date.getFullYear(), pad(date.getMonth() + 1), pad(date.getDate())].join("-");
    const clock = [date.getHours(), date.getMinutes(), date.getSeconds()].map(pad).join(":");
    return `<time class="job-time" datetime="${date.toISOString()}"><span>${day}</span> ${clock}</time>`;
  }

  function runningTime(job) {
    if (job.status !== "RUNNING" || !job.started_at || !(job.contact_at >= job.started_at)) return "";
    // Both timestamps come from the Master. Worker clocks may differ by minutes.
    const seconds = Math.floor(job.contact_at - job.started_at);
    return "已运行 " + [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
      .map(n => String(n).padStart(2, "0")).join(":");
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
    if (!state.user || !txt) return;
    const current = state;
    try {
      if (navigator.clipboard) {
        await navigator.clipboard.writeText(txt);
      } else {
        const input = document.createElement("textarea");
        input.value = txt;
        input.style.position = "fixed";
        input.style.opacity = "0";
        document.body.appendChild(input);
        const focused = document.activeElement;
        try {
          input.select();
          if (!document.execCommand("copy")) throw new Error();
        } finally {
          input.remove();
          focused?.focus();
        }
      }
      if (state === current) toast(label);
    } catch {
      if (state === current) toast("复制失败，请手动选中复制", true);
    }
  }

  // -------------------------------------------------------------------------
  // Theme Management (Light Default + Dark Toggle)
  // -------------------------------------------------------------------------
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    try { localStorage.setItem("jq_theme", theme); } catch {}
    $("themeToggleText").textContent = theme === "dark" ? "切换浅色模式" : "切换深色模式";
  }

  function initTheme() {
    let saved;
    try { saved = localStorage.getItem("jq_theme"); } catch {}
    applyTheme(saved === "dark" ? "dark" : "light");
    $("themeToggleBtn").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") || "light";
      applyTheme(cur === "dark" ? "light" : "dark");
    });
  }

  // -------------------------------------------------------------------------
  // Auth Screen vs Authenticated Shell
  // -------------------------------------------------------------------------
  function setAlert(id, message = "") {
    $(id).textContent = message;
    $(id).classList.toggle("hidden", !message);
  }

  function setAuthMode(mode) {
    const register = mode === "register" && registrationEnabled;
    $("authModeTabs").querySelectorAll(".seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.authMode === (register ? "register" : "login"));
    });
    $("loginForm").classList.toggle("hidden", register);
    $("registerForm").classList.toggle("hidden", !register);
    $("loginPassword").value = $("regPassword").value = "";
  }

  function setAuthBusy(busy) {
    authBusy = busy;
    $("loginSubmitBtn").disabled = $("registerSubmitBtn").disabled = busy;
  }

  function applyAuthSettings(settings) {
    registrationEnabled = settings.registration_enabled === true;
    $("authModeTabs").classList.toggle("hidden", !registrationEnabled);
    if (!registrationEnabled && !$("registerForm").classList.contains("hidden")) setAuthMode("login");
    const min = settings.min_password_length;
    if (!Number.isInteger(min) || min < 1) return;
    for (const [input, label] of [
      ["regPassword", "设置密码"], ["profNewPass", "新密码"],
      ["cuPassword", "初始密码"], ["resetPassword", "新密码"],
    ]) {
      $(input).minLength = min;
      $(input + "Label").textContent = `${label}（至少 ${min} 位）`;
    }
  }

  function clearLoginForms() {
    $("loginForm").reset();
    $("registerForm").reset();
    setAlert("loginError");
    setAlert("registerError");
  }

  function showAuthScreen(message = "") {
    JQApi.setSessionContext();
    clearInterval(state.pollTimer);
    state = newState();
    $("appShell").classList.add("hidden");
    for (const modal of document.querySelectorAll(".modal-backdrop")) closeModal(modal.id);
    closeJobDrawer();
    $("demoMenu").classList.add("hidden");
    $("toastStack").replaceChildren();
    window.getSelection()?.removeAllRanges();
    for (const id of [
      "subJobName", "subOperatorDir", "subSolverVersion", "jobSearchInput",
      "uploadFolderInput", "uploadZipInput", "uploadAedtInput", "uploadAedbInput",
    ]) $(id).value = "";
    $("subTargetHost").value = $("subWorkDir").value = "";
    $("subMasterRoot").value = $("subWorkerRoot").value = "";
    $("subPreferHost").checked = false;
    $("subSolverMode").value = "auto";
    $("subCores").value = $("subCores").defaultValue;
    $("subRam").value = $("subRam").defaultValue;
    $("subQueue").value = "normal";
    $("solverFilterSelect").value = "ALL";
    for (const button of $("statusFilterGroup").querySelectorAll(".seg-btn")) {
      button.classList.toggle("active", button.dataset.status === "ALL");
    }
    for (const id of [
      "navJobsBadge", "navNodesBadge", "loadRefreshStatus", "nodesRefreshStatus", "masterLanUrl",
      "kpiNodesOnline", "kpiNodesSub", "kpiNodesMeta", "kpiCpuUsage", "kpiCoreCapacity",
      "kpiRamUsage", "kpiRamCapacity", "kpiJobsActive", "kpiJobsQueued", "kpiJobsSummary",
      "kpiCleanupRate", "kpiCleanupCount", "psBootstrapCmd", "cliCheatsheet",
    ]) $(id).textContent = "";
    $("kpiCoresBar").style.width = $("kpiRamBar").style.width = "0%";
    $("confirmSubmitBtn").disabled = false;
    $("confirmSubmitBtn").textContent = "提交并调度分发";
    selectSolver("hspice");
    switchSubmitMode("upload");
    switchView("dashboard");
    renderIdentity();
    renderJobs();
    renderUsers();
    renderCompactHosts();
    renderWorkers();
    syncTargetHostSelect();
    clearToken();
    clearLoginForms();
    setAuthMode("login");
    setAlert("authNotice", message);
    $("authScreen").classList.remove("hidden");
  }

  function renderIdentity() {
    const user = state.user;
    const disp = user?.display_name || user?.username || "";
    $("userDisplayName").textContent = disp;
    $("userHandleText").textContent = user ? `@${user.username}` : "";
    $("userRolePill").textContent = user ? (user.role === "admin" ? "ADMIN" : "USER") : "";
    $("userAvatarInitials").textContent = disp.slice(0, 2).toUpperCase();

    const isAdmin = user?.role === "admin";
    $("navUsersBtn").classList.toggle("hidden", !isAdmin);
    const allowed = canSelectCustom();
    $("customSolverBtn").classList.toggle("hidden", !allowed);
    $("customSolverBtn").disabled = $("customSolverFilter").disabled = !allowed;
    $("customSolverFilter").hidden = !allowed;
    $("browseRootBtn").textContent = isAdmin ? "驱动器" : "工程根目录";
  }

  function enterApp({ user, session_context }) {
    JQApi.setSessionContext(session_context);
    state.user = user;
    clearLoginForms();
    setAlert("authNotice");
    clearToken();
    renderIdentity();
    $("authScreen").classList.add("hidden");
    $("appShell").classList.remove("hidden");
    refreshAll();

    clearInterval(state.pollTimer);
    state.pollTimer = setInterval(() => {
      refreshOverviewAndWorkers();
      refreshJobs();
      refreshDrawer();
    }, 2000);
  }

  async function verifyIdentity(activity = false, reportError = true) {
    const current = state;
    if (!current.user) return false;
    try {
      const { user } = await JQApi.me({ activity });
      if (state !== current) return false;
      if (user.user_id !== current.user.user_id || user.role !== current.user.role
          || user.allow_custom !== current.user.allow_custom) {
        showAuthScreen("登录会话已变化，请重新登录");
        return false;
      }
      return true;
    } catch {
      if (state === current && reportError) toast("无法核对当前登录账号，请重试", true);
      return false;
    }
  }

  function announceSessionChange() {
    try {
      if (sessionChannel) sessionChannel.postMessage(sessionSignal);
      else localStorage.setItem(sessionSignal, `${Date.now()}-${Math.random()}`);
    } catch {}
  }

  function bindSessionEvents() {
    const lock = () => showAuthScreen("浏览器的登录会话已变化，请重新登录");
    try { sessionChannel = new BroadcastChannel(sessionSignal); } catch {}
    if (sessionChannel) {
      sessionChannel.addEventListener("message", (e) => { if (e.data === sessionSignal) lock(); });
    } else {
      window.addEventListener("storage", (e) => { if (e.key === sessionSignal && e.newValue) lock(); });
    }
    window.addEventListener("focus", () => verifyIdentity(false, false));
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        verifyIdentity(false, false);
      } else {
        clearToken();
        closeModal("tokenModal");
        for (const id of ["profCurPass", "profNewPass", "cuPassword", "resetPassword"]) $(id).value = "";
      }
    });
    window.addEventListener("pagehide", (e) => {
      if (e.persisted) {
        historyVersion += 1;
        setAuthBusy(false);
        showAuthScreen("请重新登录以继续使用工作台");
      }
    });
  }

  async function authenticate(request, errorId) {
    const history = historyVersion;
    setAuthBusy(true);
    setAlert(errorId);
    setAlert("authNotice");
    try {
      const result = await request;
      announceSessionChange();
      if (history !== historyVersion) return;
      if (!result.session_context) throw new Error("主控未返回登录会话，请更新主控后重试");
      const current = state;
      const confirmed = await JQApi.me({ context: result.session_context });
      if (state !== current) return;
      if (confirmed.user.user_id !== result.user?.user_id) throw new Error("登录会话已变化，请重新登录");
      enterApp(confirmed);
    } catch (err) {
      if (history === historyVersion && err.name !== "AbortError") {
        const visibleError = $("registerForm").classList.contains("hidden") ? "loginError" : errorId;
        setAlert(visibleError, err.message);
      }
    } finally {
      if (history === historyVersion) setAuthBusy(false);
    }
  }

  async function signOut() {
    if (!state.user || authBusy) return;
    const request = JQApi.logout();
    showAuthScreen();
    const current = state;
    const history = historyVersion;
    setAuthBusy(true);
    try {
      await request;
      announceSessionChange();
    } catch (err) {
      if (state === current && err.status !== 401) {
        setAlert("authNotice", err.code === "SESSION_CHANGED"
          ? err.message : "无法确认服务器已退出，请重新登录后重试");
      }
    } finally {
      if (history === historyVersion) setAuthBusy(false);
    }
  }

  async function navigate(view) {
    const request = {};
    state.navigation = request;
    if (await verifyIdentity(true) && state.navigation === request) switchView(view);
  }

  function switchView(viewName) {
    if (viewName === "users" && state.user?.role !== "admin") return;
    if (viewName !== "cli") {
      clearToken();
      closeModal("tokenModal");
    }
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
    const current = state;
    if (!current.user || state.loadingOverview) return;
    state.loadingOverview = true;
    try {
      const ovRes = await JQApi.getOverview();
      if (state !== current) return;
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
      state.masterRoots = ovRes.master_roots || [];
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
      if (state === current) showRefreshError("连接中断，数据已暂停刷新");
    } finally {
      current.loadingOverview = false;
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

  function volumeUsage(disk) {
    return disk?.total_gb > 0 ? Math.min(100, Math.max(0, 100 * (1 - disk.free_gb / disk.total_gb))) : null;
  }

  function bestWorkVolume(w) {
    const disks = (w.disk_volumes || []).filter(d => d.roots?.length);
    return disks.sort((a, b) => Number(b.active) - Number(a.active)
      || Number(b.is_system === false) - Number(a.is_system === false) || b.free_gb - a.free_gb)[0];
  }

  function renderDisks(w) {
    const disks = w.disk_volumes || [];
    if (w.status === "OFFLINE" || !disks.length) {
      return '<div class="muted-sm">磁盘 · ' + (w.status === "OFFLINE" ? "节点离线" : "暂无有效采样") + '</div>';
    }
    const verified = disks.filter(d => d.roots.some(root => w.ansys_tmp_roots?.includes(root))).map(d => d.drive);
    const heading = verified.length
      ? '<span class="tmp-ready">ANSYS TMP 可用 ' + esc(verified.join(" / ")) + '</span>'
      : '<span class="tmp-blocked">ANSYS TMP 缺少已核验的数据盘</span>';
    const rows = disks.map(d => {
      const usage = volumeUsage(d);
      const role = d.is_system === true ? "系统盘" : d.is_system == null ? "未核验" : d.roots.length ? "工作盘" : "数据盘";
      const low = d.free_gb < 1 || usage >= 95;
      const paths = d.roots.map(root => '<div class="volume-path mono">' + esc(root) + '</div>').join("");
      return `<div class="volume-row ${d.is_system ? "is-system" : ""} ${low ? "disk-low" : ""}">
        <div class="volume-label">
          <span><b>${esc(d.drive)}</b> · ${role} ${d.active ? '<span class="in-use">TMP 使用中</span>' : ""}</span>
          <span>余 ${gb(d.free_gb)} / ${gb(d.total_gb)} GB · 已用 ${percent(usage)}</span>
        </div>
        <div class="progress-bar"><div class="progress-fill" style="width:${usage ?? 0}%"></div></div>
        ${paths}
      </div>`;
    }).join("");
    return `<div class="volume-list"><div class="volume-head">本机磁盘${heading}</div>${rows}</div>`;
  }

  function renderHostLoad(w, compact = false) {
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
    const disk = compact && w.status !== "OFFLINE" ? bestWorkVolume(w) : null;
    const usage = volumeUsage(disk);
    const diskLabel = disk ? (disk.active ? "TMP " : "工作盘 ") + esc(disk.drive) : "工作盘";
    const diskDetail = disk ? "余 " + gb(disk.free_gb) + " / " + gb(disk.total_gb) + " GB" : "暂无磁盘采样";
    const exclusive = state.schedulerProtocol >= 2 && w.allocated_cores > 0;
    return `<div class="host-bars">
      ${meter("CPU", w.cpu_usage_percent, cpuDetail, "blue")}
      ${meter("内存", w.ram_usage_percent, ramDetail, "amber")}
      ${compact ? meter(diskLabel, usage, diskDetail, disk?.free_gb < 1 || usage >= 95 ? "disk-low" : "disk") : ""}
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
          ${renderHostLoad(w, true)}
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
        const outdatedNotice = needsWorkerUpdate(w)
          ? '<div class="host-warn">此节点未上报 CPU 负载。节点空闲后，使用下方新版 Worker 套件，设置管理员分配的密钥并重启进程。</div>'
          : !isOffline && needsCancelUpdate(w)
          ? '<div class="host-warn">求解器没有输出时，旧版 Worker 可能无法响应 bkill。节点空闲后，请使用下方新版 Worker 套件。</div>'
          : !isOffline && !Object.keys(w.scratch_roots || {}).length
          ? '<div class="host-warn">此节点未上报工作目录，空闲后升级到 Worker v2.9 即可在提交时选盘。</div>'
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

          ${renderDisks(w)}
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

  function showDiskSpace(sel) {
    const opt = sel.selectedOptions[0];
    sel.title = opt.text;
    $(sel.id + "Free").textContent = opt.disabled ? "请重选" : opt.dataset.space || "";
  }

  function syncWorkspaceSelects() {
    const host = $("subTargetHost").value;
    const realAnsys = state.selectedSolver === "ansys" && $("subSolverMode").value !== "mock";
    const disks = new Map();
    const nodes = state.workers.filter(w => w.status === "ONLINE" && (!host || host === w.hostname));
    const data = new Set();
    const system = new Set();
    for (const w of nodes) {
      for (const d of w.disk_volumes || []) {
        for (const root of d.roots) {
          if (d.is_system === true) system.add(root);
          if (d.is_system === false) data.add(root);
        }
      }
      for (const [root, free] of Object.entries(w.scratch_roots || {})) {
        if (realAnsys && !w.ansys_tmp_roots?.includes(root)) continue;
        disks.set(root, Math.max(disks.get(root) || 0, free));
      }
    }
    function fill(id, roots, auto) {
      const sel = $(id);
      if (document.activeElement === sel) return;
      const chosen = sel.value;
      const options = [new Option(auto, "")];
      if (roots.length) options[0].dataset.space = (id === "subMasterRoot" ? "余 " : "最多 ") + gb(roots[0][1]) + " GB";
      for (const [root, free] of roots) {
        const opt = new Option(root + " · 余 " + gb(free) + " GB", root);
        opt.dataset.space = "余 " + gb(free) + " GB";
        options.push(opt);
      }
      if (chosen && !roots.some(([root]) => root === chosen)) {
        const missing = new Option(chosen + " · 不可用，请重选", chosen);
        missing.disabled = true;
        options.push(missing);
      }
      sel.replaceChildren(...options);
      sel.value = chosen;
      showDiskSpace(sel);
    }
    const master = state.masterRoots.map(m => [m.root, m.free_gb]);
    fill("subMasterRoot", master, master.length ? "自动 · " + master[0][0] : "自动选盘");
    const worker = [...disks].sort((a, b) => Number(data.has(b[0])) - Number(data.has(a[0])) || b[1] - a[1]);
    fill("subWorkerRoot", worker, realAnsys ? "自动 · 仅非系统盘" : "自动 · 优先数据盘");
    const choice = $("subWorkerRoot").value;
    const picked = choice || (worker.length === 1 ? worker[0][0] : "");
    const masterChoice = $("subMasterRoot").value;
    const masterInfo = masterChoice ? state.masterRoots.find(m => m.root === masterChoice) : state.masterRoots[0];
    const tmp = picked ? picked + (picked.includes("\\") ? "\\job_…\\tmp" : "/job_…/tmp") : "任务独立目录";
    const blocked = realAnsys && ((choice && !disks.has(choice)) || (nodes.length && !disks.size));
    const risk = !realAnsys && (picked ? system.has(picked) || !data.has(picked)
      : nodes.some(w => !w.disk_volumes?.some(d => d.is_system === false && d.roots.length)));
    let message = blocked ? "ANSYS 的 TMP 需要已核验的非系统盘，请更换节点目录或升级 Worker。"
      : !disks.size ? "暂无节点上报可选目录，等待可用节点。" + (realAnsys ? "ANSYS 仅在非系统盘运行。" : "")
      : realAnsys ? "ANSYS TMP · 已核验非系统盘 · " + tmp
      : risk ? "节点 TMP 可能使用系统盘或尚未核验 · " + tmp
      : "节点 TMP · 非系统盘 · " + tmp;
    if (masterInfo?.is_system) message += "　主控暂存区位于系统盘。";
    $("tmpStatus").textContent = message;
    $("tmpStatus").className = "tmp-status" + (blocked ? " blocked" : risk || !disks.size || masterInfo?.is_system ? " warn" : "");
    $("workspaceHint").textContent = "每个任务单独运行，节点完成后自动清理。"
      + (nodes.length > 1 ? "同名目录显示在线节点中的最大可用空间。" : "");
    return blocked ? message : "";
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
    syncWorkspaceSelects();
    updateCliPreview();
  }

  async function refreshJobs() {
    const current = state;
    if (!current.user) return;
    const { solverFilter, statusFilter } = current;
    const params = { solver: solverFilter, summary: 1 };
    if (state.statusFilter === "MINE" && state.user) {
      params.submit_user = state.user.username;
    } else if (state.statusFilter !== "ALL") {
      params.status = state.statusFilter;
    }
    try {
      const res = await JQApi.getJobs(params);
      if (state !== current || current.statusFilter !== statusFilter || current.solverFilter !== solverFilter) return;
      state.jobs = res.jobs || [];
      renderJobs();
    } catch {
      // ignore transient network blip
    }
  }

  function returnedFileCount(job) {
    return job.returned_file_count ?? job.returned_files?.length ?? 0;
  }

  function hasResultZip(job) {
    return Boolean((job.has_result_zip ?? job.result_zip_path) && returnedFileCount(job));
  }

  function formatReturnCell(job) {
    const rs = job.return_status || "PENDING";
    const fileCnt = returnedFileCount(job);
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
    const current = state;
    if (!current.user || !jid || current.cancelRequests.has(jid)) return;
    state.cancelRequests.add(jid);
    renderJobs();
    if (state.drawerJobId === jid) $("drawerKillBtn").disabled = true;
    try {
      const { job } = await JQApi.cancelJob(jid);
      if (state !== current) return;
      const index = state.jobs.findIndex((j) => j.job_id === jid);
      if (index !== -1) state.jobs[index] = job;
      if (state.drawerJobId === jid) renderDrawerStatus(job);
      toast(`任务 #${jid} · ${jobStatus(job).label}`);
    } catch (err) {
      if (state !== current) return;
      if (state.drawerJobId === jid) $("drawerKillBtn").disabled = false;
      toast(err.message, true);
    } finally {
      current.cancelRequests.delete(jid);
      if (state === current) {
        renderJobs();
        refreshJobs();
        refreshDrawer();
      }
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
      tbody.innerHTML = `<tr><td colspan="10" class="empty-cell">当前筛选条件下暂无仿真任务</td></tr>`;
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
        const hasZip = canControl && hasResultZip(j);
        const reason = warning || (j.status === "QUEUED" && j.queue_reason);
        const elapsed = runningTime(j);

        return `
        <tr data-job-id="${j.job_id}">
          <td class="job-id">#${j.job_id}</td>
          <td>
            <div style="display:flex;align-items:center;gap:6px;">
              <span class="solver-badge solver-${esc(j.solver)}">${esc(j.solver.toUpperCase())}</span>
              <span class="job-title">${esc(j.job_name)}</span>
            </div>
            <div class="job-sub" title="${esc(j.entry_file)}">${esc(j.entry_file)}</div>
          </td>
          <td>
            <div>${esc(j.submit_user)} <span class="muted-sm">@${esc(j.operator_host || "web")}</span></div>
            <div class="job-sub" title="${esc(j.operator_dir || "浏览器上传")}">${esc(j.operator_dir || "浏览器上传工程")}</div>
          </td>
          <td class="mono" style="font-size:12px;">
            <div>${j.req_cores}C / ${j.req_ram_gb}G</div>
            <div class="muted-sm">${esc(j.queue)} · ${esc(placementLabel(j))}</div>
          </td>
          <td class="mono job-host">${esc(j.assigned_worker_host || "-")}</td>
          <td>
            <span class="pill-badge st-${esc(badge)}">${esc(label)}</span>
            ${reason ? `<div class="queue-reason">${esc(reason)}</div>` : elapsed ? `<div class="job-sub">${elapsed}</div>` : ""}
          </td>
          <td>${formatJobTime(j.created_at)}</td>
          <td>${formatJobTime(j.finished_at)}</td>
          <td>
            ${formatReturnCell(j)}
            ${cleanTag}
          </td>
          <td class="text-right" data-job-actions>
            <div style="display:inline-flex;gap:5px;">
              <button type="button" class="btn btn-xs btn-secondary" data-action="inspect" data-jid="${j.job_id}">详情</button>
              ${hasZip ? `<button type="button" class="btn btn-xs btn-secondary" data-action="download" data-jid="${j.job_id}">ZIP</button>` : ""}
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
    $("apiTokenValue").textContent = state.revealedToken || "jq_••••••••••••••••••••";
    $("toggleTokenBtn").textContent = state.revealedToken ? "隐藏" : "显示";
  }

  function clearToken() {
    state.revealedToken = "";
    renderTokenBox();
  }

  async function openTokenPrompt(action) {
    const current = state;
    if (!(await verifyIdentity(true)) || state !== current || current.activeView !== "cli") return;
    current.tokenPrompt = { action };
    $("confirmTokenBtn").disabled = false;
    const labels = { show: "确认并显示", copy: "确认并复制", rotate: "确认并轮换" };
    $("confirmTokenBtn").textContent = labels[action];
    $("tokenModalTitle").textContent = action === "rotate" ? "轮换 API Token" : "确认当前密码";
    $("tokenForm").reset();
    setAlert("tokenError");
    openModal("tokenModal");
    $("tokenPassword").focus();
  }

  async function revealToken(event) {
    event.preventDefault();
    const current = state;
    const prompt = state.tokenPrompt;
    if (!prompt || $("confirmTokenBtn").disabled) return;
    const password = $("tokenPassword").value;
    $("tokenPassword").value = "";
    $("confirmTokenBtn").disabled = true;
    setAlert("tokenError");
    try {
      const { api_token } = await (prompt.action === "rotate" ? JQApi.rotateToken(password) : JQApi.revealToken(password));
      if (state !== current || current.tokenPrompt !== prompt) return;
      if (!api_token) throw new Error("主控未返回 API Token");
      closeModal("tokenModal");
      if (prompt.action === "rotate") {
        clearToken();
        toast("API Token 已轮换，请在 CLI 重新登录");
      } else if (prompt.action === "copy") {
        await copyText(api_token, "已复制 API Token");
      } else {
        current.revealedToken = api_token;
        renderTokenBox();
      }
    } catch (err) {
      if (state === current && state.tokenPrompt === prompt) setAlert("tokenError", err.message);
    } finally {
      if (state === current && state.tokenPrompt === prompt) $("confirmTokenBtn").disabled = false;
    }
  }

  function downloadFile(url, filename) {
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    link.referrerPolicy = "no-referrer";
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  async function downloadResult(jobId) {
    const current = state;
    if (!jobId || !(await verifyIdentity(true)) || state !== current) return;
    downloadFile(JQApi.resultUrl(jobId), `job-${jobId}-result.zip`);
  }

  async function downloadKit(name) {
    const current = state;
    if (await verifyIdentity(true) && state === current) {
      downloadFile(`/api/bootstrap/${name}`, name);
    }
  }

  function updateCliCheatsheet(masterUrl) {
    const uname = state.user?.username || "engineer";
    $("cliCheatsheet").textContent = `# 1. 在当前操作系统账号下登录主控，保存个人令牌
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
    const current = state;
    if (current.user?.role !== "admin") return;
    try {
      const res = await JQApi.listUsers();
      if (state !== current) return;
      state.users = res.users || [];
      renderUsers();
    } catch (err) {
      if (state === current) toast(err.message, true);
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
      worker_root: $("subWorkerRoot").value,
      work_dir: $("subWorkDir").value.trim(),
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
    const localAedt = ansys && state.submitMode === "upload";
    const d = state.submitMode === "server_path" ? $("subOperatorDir").value.trim() || "D:\\sims\\project"
      : localAedt ? "." : ".\\" + (state.upload?.files ? state.upload.name : "project");
    const e = (state.submitMode === "server_path" ? $("subEntryFilePath").value.trim() : uploadEntry())
      || SOLVER_DEFAULTS[s].entry;
    const a = $("subExtraArgs").value.trim();

    let cmd = `bsub -s ${s} -q ${q} -n ${n} -M ${m} -d "${d}" -e "${e}"`;
    $("cliPreviewLabel").textContent = localAedt ? "等效 CLI 命令 · 在工程目录中运行" : "等效 CLI 命令预览";
    if (localAedt) {
      const db = state.upload?.aedb?.name || e.replace(/\.aedt$/i, ".aedb");
      cmd += $("uploadLayout").checked ? ` --aedb "${db}"` : " --aedt-only";
    }
    if ($("subMasterRoot").value) cmd += ' --master-root "' + $("subMasterRoot").value + '"';
    if (opts.worker_root) cmd += ' --worker-root "' + opts.worker_root + '"';
    if (opts.work_dir) cmd += ' --work-dir "' + opts.work_dir + '"';
    if (opts.target_host) cmd += ` -m "${opts.target_host}"`;
    if (opts.preferred_host) cmd += ` --preferred-host "${opts.preferred_host}"`;
    if (opts.solver_version) cmd += ` --solver-version "${opts.solver_version}"`;
    if (opts.solver_mode !== "auto") cmd += ` --mode ${opts.solver_mode}`;
    if (a) cmd += ` -a "${a}"`;
    cmd += " --wait";
    $("cliPreviewText").textContent = cmd;
  }

  function canSelectCustom() {
    return state.user?.role === "admin" && state.user.allow_custom === true;
  }

  function selectSolver(solver) {
    if (solver === "custom" && !canSelectCustom()) return;
    for (const button of $("solverSelector").querySelectorAll(".solver-opt")) {
      button.classList.toggle("active", button.dataset.solver === solver);
    }
    if (state.selectedSolver !== solver && $("subSolverMode").value === "mock") $("subSolverMode").value = "auto";
    const changeUploadKind = (state.selectedSolver === "ansys") !== (solver === "ansys");
    state.selectedSolver = solver;
    const defaults = SOLVER_DEFAULTS[solver];
    $("subEntryFilePath").value = defaults.entry;
    $("subExtraArgs").value = defaults.args;
    syncWorkspaceSelects();
    setUpload(changeUploadKind ? null : state.upload);
  }

  function openModal(id) {
    $(id).classList.remove("hidden");
  }
  function closeModal(id) {
    $(id).classList.add("hidden");
    if (id === "submitModal") {
      setUpload(null);
      $("uploadFolderInput").value = $("uploadZipInput").value = "";
      $("uploadAedtInput").value = $("uploadAedbInput").value = "";
      setAlert("submitErrorBanner");
      setAlert("uploadProblem");
    } else if (id === "browseModal") {
      state.browseRequest = null;
      state.browseCurrentPath = state.browseParentPath = "";
      $("browsePathInput").value = "";
      $("browseList").replaceChildren();
    } else if (id === "profileModal") {
      for (const field of ["profDisplayName", "profOpHost", "profCurPass", "profNewPass"]) $(field).value = "";
      setAlert("profError");
    } else if (id === "createUserModal") {
      $("cuUsername").value = $("cuDisplayName").value = $("cuPassword").value = "";
      $("cuRole").value = "user";
      setAlert("cuError");
    } else if (id === "tokenModal") {
      state.tokenPrompt = null;
      $("tokenForm").reset();
      $("tokenModalTitle").textContent = "确认当前密码";
      setAlert("tokenError");
    } else if (id === "resetPasswordModal") {
      state.passwordReset = null;
      $("resetPasswordForm").reset();
      $("resetPasswordTitle").textContent = "重置密码";
      setAlert("resetPasswordError");
    }
  }

  function uploadEntry() {
    if (state.selectedSolver === "ansys") return state.upload?.aedt?.name || "";
    return $("uploadEntrySelect").hidden ? $("subEntryFileUpload").value.trim() : $("uploadEntrySelect").value;
  }

  function renderUploadEntry() {
    $("uploadProblem").classList.add("hidden");
    const project = state.upload;
    const select = $("uploadEntrySelect");
    const input = $("subEntryFileUpload");
    const ansys = state.selectedSolver === "ansys";
    $("uploadEntryField").classList.toggle("hidden", ansys);
    const manual = Boolean(project && (project.archive || state.selectedSolver === "custom"));
    select.hidden = manual;
    input.classList.toggle("hidden", !manual);
    input.value = "";
    input.placeholder = "请输入相对路径，例如 " + SOLVER_DEFAULTS[state.selectedSolver].entry;
    $("uploadEntryLabel").htmlFor = manual ? input.id : select.id;
    select.replaceChildren(new Option("选择文件夹后自动识别", ""));
    select.disabled = ansys || !project || manual;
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

  function renderAnsysUpload(project) {
    const layout = $("uploadLayout");
    if (project) layout.checked = project.layout;
    layout.disabled = Boolean(project?.detectedLayout || project?.checking);
    $("aedbRow").classList.toggle("hidden", !layout.checked);
    $("openAedbBtn").disabled = $("uploadAedbInput").disabled = !layout.checked || !project || project.checking;
    const db = project?.aedb;
    $("openAedbBtn").textContent = db ? "更换 .aedb 文件夹…" : "选择 .aedb 文件夹…";
    const expected = project?.name.replace(/\.aedt$/i, ".aedb");
    $("uploadSummary").textContent = !project ? "选择单个 .aedt 作为入口，同目录的其他文件不会上传。"
      : project.checking ? "正在本机识别工程类型…"
      : (project.detectedLayout ? "已识别 3D Layout" : "入口主文件") + " · " + fmtBytes(project.size);
    $("aedbSummary").textContent = !project ? "请先选择 .aedt 文件。"
      : !db ? `请选择配套的 ${expected} 文件夹（含 edb.def）。`
      : `${db.name} · ${db.files.length} 个文件 · ${fmtBytes(db.size)}`
        + (db.name.toLowerCase() === expected.toLowerCase() ? "" : " · 名称与工程不同，请核对关联。");
  }

  function setUpload(project) {
    state.upload = project;
    const ansys = state.selectedSolver === "ansys";
    $("openBrowseBtn").textContent = ansys ? "选择 .aedt 文件…" : "浏览目录…";
    $("openZipBtn").classList.toggle("hidden", ansys);
    $("openZipBtn").disabled = $("uploadZipInput").disabled = $("uploadFolderInput").disabled = ansys;
    $("uploadAedtInput").disabled = !ansys;
    $("ansysUploadOptions").classList.toggle("hidden", !ansys);
    if (!project) $("uploadLayout").checked = false;
    if (!ansys) {
      $("uploadAedbInput").disabled = true;
      $("aedbSummary").textContent = "";
    }
    $("uploadName").textContent = project?.name || "选择本机工程";
    $("uploadName").title = project?.name || "";
    if (ansys) renderAnsysUpload(project);
    else $("uploadSummary").textContent = !project ? "提交时上传整个文件夹及其子目录，或选择 ZIP 压缩包。"
      : project.archive ? "ZIP 压缩包 · " + fmtBytes(project.size)
      : `${project.files.length} 个文件 · ${fmtBytes(project.size)} · 含子目录`;
    $("clearUploadBtn").classList.toggle("hidden", !project);
    $("submitErrorBanner").classList.add("hidden");
    renderUploadEntry();
    updateCliPreview();
  }

  async function chooseUpload(input) {
    // Keep the previous selection on cancel. A fresh input also permits
    // picking the same folder again after editing its contents on disk.
    const files = state.user && !$("submitModal").classList.contains("hidden") ? Array.from(input.files) : [];
    input.value = "";
    if (!files.length || input.disabled) return;
    try {
      if (input.id === "uploadAedtInput") {
        const project = ProjectUpload.aedt(files);
        project.layout = $("uploadLayout").checked && !state.upload?.detectedLayout;
        project.checking = true;
        setUpload(project);
        const detected = await ProjectUpload.isLayout(project.aedt).catch(() => null);
        // Closing the dialog, signing out or replacing the file invalidates this read.
        if (state.upload !== project) return;
        if (detected === null) throw new Error("无法读取 .aedt 文件，请重新选择。");
        project.checking = false;
        project.detectedLayout = detected;
        project.layout ||= detected;
        setUpload(project);
      } else if (input.id === "uploadAedbInput") {
        setUpload({ ...state.upload, aedb: ProjectUpload.aedb(files) });
      } else if (input.id === "uploadFolderInput") {
        setUpload(ProjectUpload.folder(files));
      } else {
        const archive = files[0];
        if (!/\.zip$/i.test(archive.name)) throw new Error("请选择 ZIP 压缩包。");
        setUpload({ archive, name: archive.name, size: archive.size });
      }
    } catch (err) {
      setUpload(input.id === "uploadAedbInput" ? { ...state.upload, aedb: null } : null);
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
    const current = state;
    if (!current.user || $("confirmSubmitBtn").disabled) return;
    const errEl = $("submitErrorBanner");
    errEl.classList.add("hidden");
    if (state.submitMode === "upload" && state.selectedSolver === "ansys") {
      const project = state.upload;
      if (!project?.aedt || project.checking || (project.layout && !project.aedb)) {
        const problem = $("uploadProblem");
        if (problem.classList.contains("hidden")) {
          problem.textContent = !project?.aedt ? "请先选择一个 .aedt 工程文件。"
            : project.checking ? "正在识别工程类型，请稍后提交。" : "3D Layout 需要选择配套的 .aedb 文件夹。";
          problem.classList.remove("hidden");
        }
        $(project?.aedt && !project.checking ? "openAedbBtn" : "openBrowseBtn").focus();
        return;
      }
    } else if (state.submitMode === "upload" && (!state.upload || !uploadEntry())) {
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
      if (state.selectedSolver === "custom" && !canSelectCustom()) throw new Error("当前账号无权提交自定义作业。");
      const tmpIssue = syncWorkspaceSelects();
      if (tmpIssue) throw new Error(tmpIssue);
      if ([$("subMasterRoot"), $("subWorkerRoot")].some(sel => sel.selectedOptions[0]?.disabled)) {
        throw new Error("所选工作目录已不可用，请重新选择目录或执行节点。");
      }
      const masterRoot = $("subMasterRoot").value;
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
        res = await JQApi.submitPath({ ...params, master_root: masterRoot, operator_dir: operatorDir, entry_file: entryFile });
      } else {
        const fd = new FormData();
        for (const [field, value] of Object.entries(params)) fd.append(field, String(value));
        fd.append("submit_mode", "web_upload");
        fd.append("entry_file", uploadEntry());

        ProjectUpload.appendFiles(fd, state.upload);
        res = await JQApi.submitUpload(fd, masterRoot);
      }

      if (state !== current) return;
      closeModal("submitModal");
      toast(`任务 #${res.job.job_id} 已提交至队列 <${res.job.queue}>`);
      await refreshAll();
      if (state === current) openJobDrawer(res.job.job_id);
    } catch (err) {
      if (state === current) {
        setAlert("submitErrorBanner", err.message);
        errEl.scrollIntoView({ block: "nearest" });
      }
    } finally {
      if (state === current) {
        $("confirmSubmitBtn").disabled = false;
        $("confirmSubmitBtn").textContent = "提交并调度分发";
      }
    }
  }

  async function loadBrowsePath(path = "") {
    const current = state;
    if (!current.user) return;
    const request = {};
    current.browseRequest = request;
    try {
      const data = await JQApi.browseFs(path);
      if (state !== current || current.browseRequest !== request) return;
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
      if (state === current && current.browseRequest === request) toast(err.message, true);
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

  function activityPlot(samples, key, color) {
    const values = samples.map(s => s[key]).filter(Number.isFinite);
    if (values.length < 2) return '<div class="solve-empty">等待更多采样</div>';
    const max = Math.max(...values, 0.01);
    let path = "", move = true;
    samples.forEach((sample, i) => {
      if (!Number.isFinite(sample[key])) { move = true; return; }
      path += `${move ? "M" : "L"}${4 + i * 442 / (samples.length - 1)} ${58 - 52 * sample[key] / max} `;
      move = false;
    });
    return `<svg viewBox="0 0 450 64" preserveAspectRatio="none" aria-hidden="true">
      <path d="M4 6 H446 M4 32 H446 M4 58 H446" stroke="var(--border)" fill="none" />
      <path d="${path}" fill="none" stroke="${color}" stroke-width="2" vector-effect="non-scaling-stroke"/></svg>
      <div class="solve-caption"><span>${fmtTime(samples[0].ts)}</span><span>${fmtTime(samples.at(-1).ts)}</span></div>`;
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
    const waiting = job.status === "RUNNING" && !mock && s.stage < 2;
    const version = workerVersion(state.workers.find(w => w.worker_id === job.assigned_worker_id));
    const upgradeHint = !ended && !mock && !s.detailed && /^v2\.[1-6]$/.test(version)
      ? `当前 Worker ${version}。HFSS 3D 实时进度需在节点空闲时升级到 v2.7。` : "";
    const label = job.status === "QUEUED" ? "等待分发" : waiting && s.stage <= 0 ? "运行中" : s.title;
    $("solveStage").textContent = (ended ? "最后阶段 · " : "") + [label, runningTime(job)].filter(Boolean).join(" · ");
    const { measured, samples } = view.resources.snapshot(job);
    if (waiting && measured && samples?.length) {
      $("solveSource").textContent = "作业心跳 " + fmtTime(job.contact_at);
      $("solveMetrics").innerHTML = [
        ["cpu", "进程树 CPU", "核", "var(--brand)"],
        ["memory", "进程树内存", "GB", "var(--violet)"],
      ].map(([key, name, unit, color]) => `<div class="solve-cell">
        <div class="solve-heading">${name} · 最近采样</div>
        <div class="solve-values"><b>${measured[key]?.toFixed(2) ?? "—"} ${unit}</b></div>
        <div class="solve-plot">${activityPlot(samples, key, color)}</div></div>`).join("");
      $("solveNote").textContent = "尚未收到 HFSS 网格、迭代或扫频记录。图中为进程负载，收到求解记录后会自动切换。" + upgradeHint;
      return;
    }
    const source = mock ? "模拟数据" : s.archived ? "回传记录" : s.detailed || s.frequencySample ? "求解记录" : "批处理日志";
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
      : s.discrete ? "完成 " + s.discrete.done + " / " + s.discrete.total + " 点"
      : s.frequencyCount ? "已记录 " + s.frequencyCount + " 个频点"
      : s.frequencySample ? "本组已记录 " + s.frequencySample.count + " 个频点" : "—";
    const frequency = basis?.frequency || s.lastFrequency || s.frequencySample?.frequency;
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
          <div><b>${delta ? Number(delta.delta.toPrecision(6)) : "—"}</b><small>${deltaCaption}${s.target != null ? " · 目标 " + s.target : ""}</small></div>
        </div>
        <div class="solve-plot">${trend(s.passes, "delta", "var(--brand)", "Pass", "", s.target, noPass)}</div>
      </div>
      <div class="solve-cell">
        <div class="solve-heading"><span>${s.kind}扫频${s.sweep ? " · " + esc(s.sweep) : ""}</span>
          <span>${s.output ? "输出 " + s.output + " 点" : ""}</span></div>
        <div class="solve-values">
          <div><b>${dotLabel}</b><small>${frequency ? "最近频率 " + esc(frequency) : "频率未上报"}</small></div>
          <div><b>${error ? error.error + "%" : "—"}</b><small>${errorCaption}</small></div>
        </div>
        <div class="solve-plot">${trend(s.points, "error", "var(--violet)", "基点", "%", null, noSweep)}</div>
      </div>`;
    const notes = [];
    if (view.archiveNote) notes.push(view.archiveNote);
    if (upgradeHint) notes.push(upgradeHint);
    if (s.frequencySample) notes.push("频点记录来自 " + s.frequencySample.key + "，按求解编号分组计数。");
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
    const current = state;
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
      if (state === current) toast(`任务 #${job.job_id} 核实结果已提交`);
    } catch (err) {
      if (state === current) toast(err.message, true);
    } finally {
      view.resolving = false;
      if (state.drawerView === view) {
        $("resolveRetryBtn").disabled = $("resolveEndBtn").disabled = false;
        refreshDrawer();
      }
      if (state === current) refreshAll();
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
    const sources = HfssProgress.archiveSources(job.returned_files || [], job.entry_file);
    if (!sources.length) return;
    let partial = sources.length > 16;
    for (const f of sources.slice(0, 16)) {
      if (state.drawerView !== view) return;
      if (f.size > HfssProgress.previewLimit) { partial = true; continue; }
      try {
        const data = await JQApi.previewResultFile(job.job_id, f.path);
        if (state.drawerView !== view) return;
        if (data.truncated || data.is_binary) { partial = true; continue; }
        appendLogs(view, Array.from(HfssProgress.archiveLines(f, data.content), line => ({ line, stream: f.stream })), true);
      } catch { partial = true; }
    }
    if (state.drawerView !== view) return;
    view.archiveNote = partial ? "部分历史记录过大或无法读取，可下载结果 ZIP 核对。" : "";
    renderSolve(view);
    renderLogs(view);
  }

  function closeJobDrawer() {
    $("jobDrawer").classList.add("hidden");
    state.drawerJobId = null;
    state.drawerView = null;
    state.drawerPreviewFile = "";
    for (const id of [
      "drawerJobIdTag", "drawerJobTitle", "drawerStatusBadge", "drawerJobSub", "drawerOperatorDir",
      "drawerWorkDir", "drawerReturnStatus", "drawerCleanupStatus", "drawerCleanupDetail", "drawerTerminal", "drawerFilesList",
      "previewFileName", "previewFileContent", "solveStage", "solveScope", "solveSource", "solveMetrics", "solveNote",
      "dispatchReason", "resourceSummary", "resourceGrid", "resourceNote", "drawerFileCount", "issueCount",
    ]) $(id).replaceChildren();
    $("drawerFiles").open = $("resourcePanel").open = false;
    $("drawerStatusBadge").className = "pill-badge";
    for (const step of $("drawerStepper").querySelectorAll(".step-pill")) step.classList.remove("done", "active");
  }

  async function openJobDrawer(jobId) {
    if (!state.user || !jobId) return;
    closeJobDrawer();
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

      const hasZip = canControl && hasResultZip(job);
      $("drawerDownloadZipBtn").classList.toggle("hidden", !hasZip);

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
      const sep = job.master_dir?.includes("\\") ? "\\" : "/";
      $("drawerWorkDir").textContent = job.master_dir
        ? "主控 " + job.master_dir + sep + job.job_id + "\n节点 " + (job.worker_root || "自动选盘")
          + (job.work_dir ? "\n工作子目录 " + job.work_dir : "")
        : "";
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
    JQApi.setSessionLostHandler((err) => {
      showAuthScreen(err.status === 401 ? "登录会话已失效，请重新登录" : err.message);
    });

    // Auth Tabs
    $("authModeTabs").querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => { if (!authBusy) setAuthMode(btn.dataset.authMode); });
    });

    $("loginForm").addEventListener("submit", (e) => {
      e.preventDefault();
      if (authBusy || state.user) return;
      const password = $("loginPassword").value;
      $("loginPassword").value = "";
      authenticate(JQApi.login($("loginUsername").value.trim(), password), "loginError");
    });

    $("registerForm").addEventListener("submit", (e) => {
      e.preventDefault();
      if (authBusy || state.user || !registrationEnabled) return;
      const registration = {
        username: $("regUsername").value.trim(),
        display_name: $("regDisplayName").value.trim(),
        default_operator_host: $("regOpHost").value.trim(),
        password: $("regPassword").value,
      };
      $("regPassword").value = "";
      authenticate(JQApi.register(registration), "registerError");
    });

    $("logoutBtn").addEventListener("click", signOut);

    // Sidebar Navigation
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => navigate(btn.dataset.view));
    });
    $("jumpToNodesBtn").addEventListener("click", () => navigate("nodes"));
    $("dlWorkerKitBtn").addEventListener("click", () => downloadKit("worker_kit.zip"));
    $("dlCliKitBtn").addEventListener("click", () => downloadKit("cli_kit.zip"));

    // Copy helpers
    $("copyLanBtn").addEventListener("click", () => copyText(state.overviewUrl, "已复制主控 LAN 地址"));
    $("copyPsCmdBtn").addEventListener("click", () => copyText($("psBootstrapCmd").textContent, "已复制 PowerShell 指令"));
    $("copyFwCmdBtn").addEventListener("click", () => copyText($("fwCmd").textContent, "已复制防火墙放行指令"));
    $("copyCliPreviewBtn").addEventListener("click", async () => {
      const current = state;
      if (await verifyIdentity(true) && state === current && !$("submitModal").classList.contains("hidden")) {
        copyText($("cliPreviewText").textContent, "已复制 bsub 命令");
      }
    });
    $("copyLogsBtn").addEventListener("click", async () => {
      const view = state.drawerView;
      if (view && await verifyIdentity(true) && state.drawerView === view) {
        copyText($("drawerTerminal").textContent, "已复制终端日志");
      }
    });

    // Token actions
    $("toggleTokenBtn").addEventListener("click", () => {
      if (state.revealedToken) clearToken();
      else openTokenPrompt("show");
    });
    $("copyTokenBtn").addEventListener("click", () => openTokenPrompt("copy"));
    $("tokenForm").addEventListener("submit", revealToken);
    $("rotateTokenBtn").addEventListener("click", () => {
      clearToken();
      openTokenPrompt("rotate");
    });

    // Quick Demo Dropdown
    $("demoMenuBtn").addEventListener("click", (e) => {
      e.stopPropagation();
      $("demoMenu").classList.toggle("hidden");
    });
    document.addEventListener("click", () => $("demoMenu").classList.add("hidden"));
    $("demoMenu").querySelectorAll(".dropdown-item").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const current = state;
        if (!current.user) return;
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
          if (state !== current) return;
          toast(`已生成 ${solver.toUpperCase()} 测试任务 #${res.job.job_id}`);
          await refreshAll();
          if (state === current) openJobDrawer(res.job.job_id);
        } catch (err) {
          if (state === current) toast(err.message, true);
        }
      });
    });

    // Modals open/close
    $("openSubmitBtn").addEventListener("click", async () => {
      const current = state;
      if (!(await verifyIdentity(true)) || state !== current) return;
      if (!$("subOperatorDir").value && state.demoRoot) $("subOperatorDir").value = state.demoRoot;
      switchSubmitMode("upload");
      openModal("submitModal");
    });
    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.close));
    });

    // Profile Modal
    $("openProfileBtn").addEventListener("click", async () => {
      const current = state;
      if (!(await verifyIdentity(true)) || state !== current) return;
      closeModal("profileModal");
      $("profDisplayName").value = state.user?.display_name || "";
      $("profOpHost").value = state.user?.default_operator_host || "";
      openModal("profileModal");
    });
    $("saveProfileBtn").addEventListener("click", async () => {
      const current = state;
      if (!current.user) return;
      try {
        const res = await JQApi.updateProfile({
          display_name: $("profDisplayName").value.trim(),
          default_operator_host: $("profOpHost").value.trim(),
        });
        if (state !== current) return;
        state.user = res.user;
        renderIdentity();
        toast("个人资料已更新");
      } catch (err) {
        if (state === current) toast(err.message, true);
      }
    });
    $("changePassBtn").addEventListener("click", async () => {
      const current = state;
      const history = historyVersion;
      if (!current.user || authBusy || !$("profCurPass").reportValidity() || !$("profNewPass").reportValidity()) return;
      const currentPassword = $("profCurPass").value;
      const newPassword = $("profNewPass").value;
      $("profCurPass").value = $("profNewPass").value = "";
      setAlert("profError");
      setAuthBusy(true);
      try {
        await JQApi.changePassword(currentPassword, newPassword);
        announceSessionChange();
        if (history === historyVersion && (state === current || !state.user)) {
          showAuthScreen("密码已修改，请使用新密码登录");
        }
      } catch (err) {
        if (state !== current) return;
        if (err.status === 401 || err.code === "SESSION_CHANGED") {
          showAuthScreen(err.status === 401 ? "登录会话已失效，请重新登录" : err.message);
        } else if (!$("profileModal").classList.contains("hidden")) {
          setAlert("profError", err.message);
        }
      } finally {
        if (history === historyVersion) setAuthBusy(false);
      }
    });

    // Admin Users Management
    $("openCreateUserBtn").addEventListener("click", async () => {
      const current = state;
      if (current.user?.role !== "admin" || !(await verifyIdentity(true)) || state !== current) return;
      closeModal("createUserModal");
      openModal("createUserModal");
    });
    $("confirmCreateUserBtn").addEventListener("click", async () => {
      const current = state;
      if (current.user?.role !== "admin" || !$("cuPassword").reportValidity()) return;
      setAlert("cuError");
      const password = $("cuPassword").value;
      $("cuPassword").value = "";
      try {
        await JQApi.createUser({
          username: $("cuUsername").value.trim(),
          display_name: $("cuDisplayName").value.trim(),
          password,
          role: $("cuRole").value,
        });
        if (state !== current) return;
        closeModal("createUserModal");
        toast("用户已创建");
        refreshUsers();
      } catch (err) {
        if (state === current && !$("createUserModal").classList.contains("hidden")) setAlert("cuError", err.message);
      }
    });
    $("usersTableBody").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-uact]");
      const current = state;
      if (!btn || current.user?.role !== "admin") return;
      const uid = Number(btn.dataset.uid);
      const act = btn.dataset.uact;
      try {
        if (act === "role") {
          await JQApi.updateUser(uid, { role: btn.dataset.val });
          if (state !== current) return;
          toast("角色权限已更新");
        } else if (act === "active") {
          await JQApi.updateUser(uid, { is_active: btn.dataset.val === "true" });
          if (state !== current) return;
          toast("账号状态已更新");
        } else if (act === "resetpw") {
          if (!(await verifyIdentity(true)) || state !== current) return;
          closeModal("resetPasswordModal");
          current.passwordReset = { uid };
          $("resetPasswordTitle").textContent = `重置 ${btn.dataset.uname} 的密码`;
          $("confirmResetPasswordBtn").disabled = false;
          openModal("resetPasswordModal");
          $("resetPassword").focus();
          return;
        }
        refreshUsers();
      } catch (err) {
        if (state === current) toast(err.message, true);
      }
    });
    $("resetPasswordForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const current = state;
      const target = current.passwordReset;
      if (!target || current.user?.role !== "admin" || $("confirmResetPasswordBtn").disabled) return;
      $("confirmResetPasswordBtn").disabled = true;
      const password = $("resetPassword").value;
      $("resetPassword").value = "";
      setAlert("resetPasswordError");
      try {
        await JQApi.updateUser(target.uid, { new_password: password });
        if (state !== current) return;
        if (target.uid === current.user.user_id) {
          showAuthScreen("密码已重置，请重新登录");
          announceSessionChange();
        } else {
          if (current.passwordReset === target) closeModal("resetPasswordModal");
          toast("密码已重置");
          refreshUsers();
        }
      } catch (err) {
        if (state === current && current.passwordReset === target) setAlert("resetPasswordError", err.message);
      } finally {
        if (state === current && current.passwordReset === target) $("confirmResetPasswordBtn").disabled = false;
      }
    });

    // Solver & Mode selection in Submit Modal
    $("solverSelector").querySelectorAll(".solver-opt").forEach((btn) => {
      btn.addEventListener("click", () => selectSolver(btn.dataset.solver));
    });

    $("submitModeTabs").querySelectorAll(".seg-btn").forEach((tab) => {
      tab.addEventListener("click", () => switchSubmitMode(tab.dataset.mode));
    });

    $("openBrowseBtn").addEventListener("click", () => {
      if (state.selectedSolver === "ansys") return $("uploadAedtInput").click();
      const picker = $("uploadFolderInput");
      if (!("webkitdirectory" in picker)) return toast("此浏览器不支持文件夹选择，请改用 ZIP 上传。", true);
      picker.click();
    });
    $("openZipBtn").addEventListener("click", () => $("uploadZipInput").click());
    $("uploadLayout").addEventListener("change", (e) => {
      if (state.upload?.aedt) setUpload({ ...state.upload, layout: e.target.checked, aedb: null });
      else {
        renderAnsysUpload(null);
        updateCliPreview();
      }
    });
    $("openAedbBtn").addEventListener("click", () => {
      const picker = $("uploadAedbInput");
      if (!("webkitdirectory" in picker)) return toast("此浏览器不支持文件夹选择，请改用 bsub --aedb。", true);
      picker.click();
    });
    for (const id of ["uploadFolderInput", "uploadZipInput", "uploadAedtInput", "uploadAedbInput"]) {
      $(id).addEventListener("change", (e) => chooseUpload(e.target));
    }
    $("clearUploadBtn").addEventListener("click", () => setUpload(null));
    $("modeUploadPane").addEventListener("input", () => {
      if (uploadEntry()) $("uploadProblem").classList.add("hidden");
    });
    $("subTargetHost").addEventListener("change", () => {
      $("subPreferHost").checked = false;
      syncWorkspaceSelects();
    });
    for (const id of ["subMasterRoot", "subWorkerRoot"]) {
      $(id).addEventListener("change", e => {
        showDiskSpace(e.target);
        syncWorkspaceSelects();
      });
    }
    $("subSolverMode").addEventListener("change", syncWorkspaceSelects);
    ["subCores", "subRam", "subQueue", "subTargetHost", "subPreferHost", "subSolverMode", "subSolverVersion",
      "subMasterRoot", "subWorkerRoot", "subWorkDir",
      "subOperatorDir", "subEntryFilePath", "subEntryFileUpload", "uploadEntrySelect", "subExtraArgs"].forEach((id) => {
      $(id).addEventListener("input", updateCliPreview);
      $(id).addEventListener("change", updateCliPreview);
    });
    $("confirmSubmitBtn").addEventListener("click", handleSubmitJob);

    // Only the direct-writeback mode browses paths on the Master.
    $("openMasterBrowseBtn").addEventListener("click", async () => {
      const current = state;
      if (!(await verifyIdentity(true)) || state !== current || $("submitModal").classList.contains("hidden")) return;
      openModal("browseModal");
      loadBrowsePath($("subOperatorDir").value.trim() || (current.user.role === "admin" ? "" : current.demoRoot));
    });
    $("browseRootBtn").addEventListener("click", () => loadBrowsePath(state.user?.role === "admin" ? "" : state.demoRoot));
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
      const current = state;
      if (!btn || current.user?.role !== "admin") return;
      const wid = btn.dataset.wid;
      try {
        if (btn.dataset.action === "drain") {
          const next = btn.dataset.next === "true";
          await JQApi.drainWorker(wid, next);
          if (state !== current) return;
          toast(next ? `节点 ${wid} 已暂停分发` : `节点 ${wid} 已恢复调度`);
        } else if (btn.dataset.action === "delete-worker") {
          await JQApi.deleteWorker(wid);
          if (state !== current) return;
          toast(`已移除节点 ${wid}`);
        }
        refreshOverviewAndWorkers();
      } catch (err) {
        if (state === current) toast(err.message, true);
      }
    });

    // Jobs Table clicks
    $("jobsTableBody").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-action]");
      if (btn) {
        const jid = Number(btn.dataset.jid);
        if (btn.dataset.action === "inspect") openJobDrawer(jid);
        else if (btn.dataset.action === "download") downloadResult(jid);
        else if (btn.dataset.action === "kill" && !btn.disabled) requestCancel(jid);
        return;
      }
      if (e.target.closest("[data-job-actions]")) return;
      const tr = e.target.closest("tr[data-job-id]");
      if (tr) openJobDrawer(Number(tr.dataset.jobId));
    });

    // Job Drawer
    $("closeDrawerBtn").addEventListener("click", closeJobDrawer);
    $("solveScope").addEventListener("change", (e) => {
      if (!state.drawerView) return;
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
    $("drawerDownloadZipBtn").addEventListener("click", () => downloadResult(state.drawerJobId));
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
    bindSessionEvents();
    JQApi.settings().then(applyAuthSettings).catch(() => {});
    const current = state;
    try {
      const res = await JQApi.me();
      if (state === current) enterApp(res);
    } catch {
      if (state === current) showAuthScreen();
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
