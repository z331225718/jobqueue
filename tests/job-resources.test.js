// node --test tests/job-resources.test.js
const test = require("node:test");
const assert = require("node:assert/strict");
const { create } = require("../static/js/job-resources.js");

test("resource telemetry does not masquerade as solver acceptance or scheduler reservations", () => {
  const report = create();
  const job = { status: "RUNNING", req_cores: 8, req_ram_gb: 32, assigned_worker_host: "node" };
  report.ingest({ stream: "resources", ts: 100, line: JSON.stringify({
    cores: 8, ram_percent: 33, total_ram_gb: 95.56,
    cpu_cores: 5.8, memory_gb: 26.5, peak_memory_gb: 30.9, memory_kind: "job_commit",
  }) });
  let snap = report.snapshot(job);
  assert.deepEqual(snap.configured, { cores: 8, percent: 33 });
  assert.equal(snap.accepted, null);
  assert.equal(snap.reserved, true);
  report.ingest({ line: "[AEDT] [info] localhost RAM: 90%, 8 cores, 0 GPUs" });
  snap = report.snapshot(job);
  assert.deepEqual(snap.accepted, { cores: 8, percent: 90 });
  assert.deepEqual(snap.measured, { ts: 100, cpu: 5.8, memory: 26.5, peak: 30.9, total: 95.56, kind: "job_commit" });
  for (const status of ["RECONCILING", "DISPATCHED", "RUNNING", "STAGE_OUT"]) {
    assert.equal(report.snapshot({ ...job, status }).reserved, true);
  }
  for (const status of ["QUEUED", "FAILED", "CANCELLED", "SUCCEEDED"]) {
    assert.equal(report.snapshot({ ...job, status }).reserved, false);
  }
  assert.equal(report.snapshot({ ...job, assigned_worker_host: "" }).reserved, false);
});

test("older workers provide commands and echo independently, attempts reset readings", () => {
  const report = create();
  report.ingest({ line: "[Worker node] Executing REAL solver command: ansysedt.exe -Machinelist list=localhost:-1:1:33%:0" });
  assert.deepEqual(report.snapshot({}).configured, { cores: 1, percent: 33 });
  assert.equal(report.snapshot({}).accepted, null);
  report.ingest({ line: "[AEDT] localhost RAM: 33%, 1 core, 0 GPUs" });
  assert.deepEqual(report.snapshot({}).accepted, { cores: 1, percent: 33 });
  report.ingest({ line: "[Worker another] Preparing isolated scratch: work/" });
  assert.deepEqual(report.snapshot({}), { configured: null, accepted: null, measured: null, reserved: false, samples: [] });
});

test("latest activity samples are bounded and scoped to one launch", () => {
  const report = create();
  for (let ts = 1; ts <= 100; ts++) report.ingest({ stream: "resources", ts, line: '{"cpu_cores":13.95}' });
  const { samples } = report.snapshot({});
  assert.equal(samples.length, 90);
  assert.equal(samples[0].ts, 11);
  assert.equal(samples.at(-1).cpu, 13.95);
  report.ingest({ line: "[Worker zzm] Preparing isolated scratch: work/" });
  assert.equal(report.snapshot({}).samples.length, 0);
});

test("invalid or unavailable counters stay distinct from measured zero", () => {
  const report = create();
  report.ingest({ stream: "resources", line: "{invalid" });
  assert.equal(report.snapshot({}).measured, null);
  report.ingest({ stream: "resources", line: '{"cpu_cores":null,"memory_gb":0,"peak_memory_gb":-1}' });
  const { measured } = report.snapshot({});
  assert.equal(measured.cpu, null);
  assert.equal(measured.memory, 0);
  assert.equal(measured.peak, null);
});
