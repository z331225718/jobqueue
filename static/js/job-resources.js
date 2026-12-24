/* Keep scheduler requests, solver settings and process measurements independent. */
(() => {
  const reservedStates = new Set(["DISPATCHED", "RUNNING", "STAGE_OUT", "RECONCILING"]);
  const value = (v) => Number.isFinite(v) && v >= 0 ? v : null;
  const settings = (cores, ram) => ({
    cores: Number.isInteger(cores) && cores > 0 ? cores : null,
    percent: ram > 0 && ram <= 100 ? ram : null,
  });

  function create() {
    let configured = null, accepted = null, measured = null;
    const samples = [];
    function ingest({ line, stream, ts }) {
      if (stream === "resources") {
        let sample;
        try { sample = JSON.parse(line); } catch { return; }
        if (!sample || typeof sample !== "object") return;
        const sent = settings(sample.cores, sample.ram_percent);
        if (sent.cores || sent.percent) configured = sent;
        measured = {
          ts: value(ts), cpu: value(sample.cpu_cores), memory: value(sample.memory_gb),
          peak: value(sample.peak_memory_gb), total: value(sample.total_ram_gb),
          kind: sample.memory_kind,
        };
        samples.push(measured);
        if (samples.length > 90) samples.shift();
        return;
      }
      if (typeof line !== "string") return;
      if (/^\[Worker [^\]]+\] Preparing isolated scratch:/i.test(line)) {
        // The same job may be dispatched again after a preflight failure.
        configured = accepted = measured = null;
        samples.length = 0;
        return;
      }
      const echo = line.match(/^\s*(?:\[AEDT\]\s*)?(?:\[info\]\s*)?localhost\s+RAM:\s*([\d.]+)\s*%,\s*(\d+)\s+cores?\b/i);
      if (echo) accepted = settings(+echo[2], +echo[1]);
      // Read the launch command only for older workers without structured settings.
      if (!configured && /^\[Worker [^\]]+\] Executing REAL solver command:/.test(line)) {
        const args = line.match(/\blist=localhost:-?\d+:(\d+):([\d.]+)%:/i);
        if (args) configured = settings(+args[1], +args[2]);
      }
    }
    function snapshot(job) {
      const reserved = reservedStates.has(job.status) && Boolean(job.assigned_worker_host);
      return { reserved, configured, accepted, measured, samples: samples.slice() };
    }
    return { ingest, snapshot };
  }

  const api = { create };
  if (typeof module !== "undefined") module.exports = api;
  else window.JobResources = api;
})();
