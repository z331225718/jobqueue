/* JobQueue Studio REST API Client */
const JQApi = (() => {
  let session = { context: "", controller: new AbortController() };
  let onSessionLost = null;

  function setSessionContext(context = "") {
    const previous = session;
    session = { context, controller: new AbortController() };
    previous.controller.abort();
  }

  function sessionChanged() {
    return Object.assign(new Error("登录会话已变化，请重新登录"), { status: 409, code: "SESSION_CHANGED" });
  }

  async function req(url, { headers, signal, ...opts } = {}, {
    allowAnonymous = false, detached = false, expectedContext = session.context,
    checkIdentity = false, activity = false,
  } = {}) {
    const current = session;
    if (!allowAnonymous && !expectedContext) throw sessionChanged();

    const requestHeaders = new Headers(headers);
    if (expectedContext) {
      requestHeaders.set("X-JQ-Session-Context", expectedContext);
      if (activity) requestHeaders.set("X-JQ-Session-Activity", "1");
    }
    if (!detached) {
      const sessionSignal = current.controller.signal;
      signal = signal && AbortSignal.any ? AbortSignal.any([sessionSignal, signal]) : sessionSignal;
    }
    const res = await fetch(url, {
      credentials: "same-origin", mode: "same-origin", cache: "no-store", redirect: "error",
      ...opts, headers: requestHeaders, signal,
    });
    const text = await res.text();
    if (!detached && current !== session) throw sessionChanged();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { detail: text };
    }
    let error;
    if (res.status === 409 && data?.detail === "SESSION_CHANGED") {
      error = sessionChanged();
    } else if (!res.ok) {
      const detail = typeof data?.detail === "string" ? data.detail : `HTTP ${res.status}`;
      error = Object.assign(new Error(detail), { status: res.status });
    } else if (checkIdentity && (
      !data?.user || typeof data.session_context !== "string" || !data.session_context
      || (expectedContext && data.session_context !== expectedContext)
    )) {
      error = sessionChanged();
    }
    if (error) {
      if (!detached && current.context === expectedContext && expectedContext
          && (error.status === 401 || error.code === "SESSION_CHANGED")) {
        onSessionLost?.(error);
      }
      throw error;
    }
    return data;
  }

  return {
    setSessionContext,
    setSessionLostHandler: (fn) => {
      onSessionLost = fn;
    },

    // Auth & Account
    settings: () => req("/api/auth/settings", {}, { allowAnonymous: true, detached: true }),
    me: ({ context = session.context, activity = false } = {}) =>
      req("/api/auth/me", { signal: AbortSignal.timeout?.(6000) }, {
        allowAnonymous: true, expectedContext: context, checkIdentity: true, activity,
      }),
    login: (username, password) =>
      req(
        "/api/auth/login",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ username, password }),
        },
        { allowAnonymous: true, detached: true }
      ),
    register: (payload) =>
      req(
        "/api/auth/register",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        },
        { allowAnonymous: true, detached: true }
      ),
    logout: () => req("/api/auth/logout", { method: "POST", signal: AbortSignal.timeout?.(6000) }, { detached: true }),
    updateProfile: (payload) =>
      req("/api/auth/profile", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),
    changePassword: (current_password, new_password) =>
      req("/api/auth/password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ current_password, new_password }),
      }, { detached: true }),
    revealToken: (password) =>
      req("/api/auth/token/reveal", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      }),
    rotateToken: (password) =>
      req("/api/auth/token/rotate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      }),

    // Admin Users
    listUsers: () => req("/api/users"),
    createUser: (payload) =>
      req("/api/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),
    updateUser: (userId, payload) =>
      req(`/api/users/${userId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),

    // Cluster & Jobs
    getOverview: () => req("/api/overview", { signal: AbortSignal.timeout?.(6000) }),
    drainWorker: (workerId, drained) =>
      req(`/api/workers/${encodeURIComponent(workerId)}/drain`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ drained }),
      }),
    deleteWorker: (workerId) =>
      req(`/api/workers/${encodeURIComponent(workerId)}`, { method: "DELETE" }),
    getJobs: (params = {}) => {
      const sp = new URLSearchParams();
      Object.entries(params).forEach(([k, v]) => {
        if (v && v !== "ALL") sp.set(k, v);
      });
      const qs = sp.toString();
      return req(`/api/jobs${qs ? "?" + qs : ""}`);
    },
    getJobDetail: (jobId) => req(`/api/jobs/${jobId}`, { signal: AbortSignal.timeout?.(6000) }),
    getJobLogs: (jobId, afterId = 0) => req(`/api/jobs/${jobId}/logs?after_id=${afterId}`, { signal: AbortSignal.timeout?.(6000) }),
    cancelJob: (jobId) => req(`/api/jobs/${jobId}/cancel`, { method: "POST" }),
    resolveJob: (jobId, action, reconcileAt) =>
      req(`/api/jobs/${jobId}/resolve`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action, reconcile_at: reconcileAt, confirmed_stopped: true }),
      }),
    previewResultFile: (jobId, filePath) =>
      req(`/api/jobs/${jobId}/files/${filePath.split("/").map(encodeURIComponent).join("/")}`),
    resultUrl: (jobId) => {
      if (!session.context) throw sessionChanged();
      const params = new URLSearchParams({ session_context: session.context });
      return `/api/jobs/${encodeURIComponent(jobId)}/result.zip?${params}`;
    },
    browseFs: (path = "") => req(`/api/fs/browse?path=${encodeURIComponent(path)}`),
    submitPath: (payload) =>
      req("/api/jobs/submit_path", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),
    submitUpload: (formData, masterRoot = "") =>
      req("/api/jobs/submit_upload" + (masterRoot ? "?master_root=" + encodeURIComponent(masterRoot) : ""), {
        method: "POST",
        body: formData,
      }),
    createAndSubmitDemo: (payload) =>
      req("/api/demo/create_and_submit", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),
  };
})();
