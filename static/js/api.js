/* JobQueue Studio REST API Client */
const JQApi = (() => {
  let onUnauthorized = null;

  async function req(url, opts = {}, { skipUnauthHook = false } = {}) {
    const merged = { credentials: "same-origin", ...opts };
    const res = await fetch(url, merged);
    const text = await res.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { detail: text };
    }
    if (res.status === 401 && !skipUnauthHook && typeof onUnauthorized === "function") {
      onUnauthorized();
    }
    if (!res.ok) {
      throw new Error(data.detail || `HTTP ${res.status}`);
    }
    return data;
  }

  return {
    setUnauthorizedHandler: (fn) => {
      onUnauthorized = fn;
    },

    // Auth & Account
    me: () => req("/api/auth/me", {}, { skipUnauthHook: true }),
    login: (username, password) =>
      req(
        "/api/auth/login",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ username, password }),
        },
        { skipUnauthHook: true }
      ),
    register: (payload) =>
      req(
        "/api/auth/register",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        },
        { skipUnauthHook: true }
      ),
    logout: () => req("/api/auth/logout", { method: "POST" }, { skipUnauthHook: true }),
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
      }),
    rotateToken: () => req("/api/auth/token/rotate", { method: "POST" }),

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
      req(`/api/jobs/${jobId}/files/${encodeURI(filePath).replace(/#/g, "%23")}`),
    browseFs: (path = "") => req(`/api/fs/browse?path=${encodeURIComponent(path)}`),
    submitPath: (payload) =>
      req("/api/jobs/submit_path", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),
    submitUpload: (formData) =>
      req("/api/jobs/submit_upload", {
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
