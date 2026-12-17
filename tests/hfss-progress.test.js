// Run with node --test tests/hfss-progress.test.js
const test = require("node:test");
const assert = require("node:assert/strict");
const { create, archiveSources, describe } = require("../static/js/hfss-progress.js");

test("batch messages supply a stage and output size but never a synthetic point count", () => {
  const p = create();
  p.ingest({ line: "[AEDT] Starting Batch Run: 12:00" });
  assert.equal(p.snapshot().stage, 0);
  p.ingest({ line: "[AEDT] [info] Mesh pre-processing took: 1.240sec" });
  assert.equal(p.snapshot().stage, 1);
  p.ingest({ line: "[AEDT] An interpolating frequency sweep with 1341 points has been started using HFSS" });
  p.ingest({ line: "ProfileItem('Initial Meshing', 0, 0, 0)" });
  p.ingest({ line: "Name='Frequency - 1MHz'" });
  assert.equal(p.snapshot().output, 1341);
  assert.equal(p.snapshot().points.length, 0);
  assert.equal(p.snapshot().title, "插值扫频");
});

test("adaptive and interpolating errors stay separate even after a late convergence update", () => {
  const p = create(), stream = "hfss:Design/DV1_S2_V3";
  const add = (line) => p.ingest({ stream, line });
  add("[HFSS profile] Name='Initial Meshing'");
  assert.equal(p.snapshot().stage, 2);
  add("[HFSS profile] Name='Adaptive Pass 2'");
  add("[HFSS profile] ProfileFootnote('I(1, 3, \\'Max Mag. Delta S\\', 0.1234, \\'%.5f\\')', 0)");
  assert.equal(p.snapshot().passes.at(-1).delta, 0.1234);
  add("[HFSS profile] Name='Frequency Sweep'");
  add("[HFSS profile] Basis Element # 1, Frequency: 1MHz; Additional basis points are needed");
  const point = "[HFSS profile] Basis Element # 2, Frequency: 29.59GHz; S Matrix Error = 5.217%";
  add(point);
  add(point);
  add("[HFSS convergence] MaxPasses='20'");
  add("[HFSS convergence] ConvTarget='0.02'");
  add("[HFSS convergence] IsConverged=true");
  add("[HFSS convergence] c(pn=1, t=100)");
  add("[HFSS convergence] c(dn=1.63185e-2, pn=7, t=448803)");
  const s = p.snapshot();
  assert.equal(s.title, "插值扫频");
  assert.equal(s.pass, 7);
  assert.equal(s.limit, 20);
  assert.equal(s.target, 0.02);
  assert.equal(s.converged, true);
  assert.equal(s.passes.at(-1).delta, 0.0163185);
  assert.equal(s.points.length, 2);
  assert.equal(s.points[0].error, undefined);
  assert.equal(s.points[1].error, 5.217);
  assert.match(describe(point), /29.59GHz.*5.217%/);
});

test("archived reports and temporary reports share identities, other designs stay separate", () => {
  const files = ["a/temp/DV1_S2_V3/profile.txt", "a/DV1_S2_V3/convergence.txt", "b/DV1_S2_V3/profile.txt", "notes.txt"]
    .map((path) => ({ path: "demo.aedtresults/" + path }));
  const [first, second, third] = archiveSources(files);
  assert.equal(first.stream, second.stream);
  const p = create();
  p.ingest({ stream: first.stream, line: "Name='Adaptive Pass 5'" }, true);
  p.ingest({ stream: third.stream, line: "Name='Initial Meshing'" }, true);
  assert.equal(p.snapshot().pass, 0);
  assert.equal(p.snapshot(first.stream.slice(5)).pass, 5);
  assert.equal(p.snapshot().archived, true);
  assert.equal(p.snapshot().detailed, false);
});

test("discrete point indices and completed counts are distinct", () => {
  const p = create();
  p.ingest({ line: "Discrete HFSS Frequency Sweep" });
  p.ingest({ line: "Frequency point 8 of 21" });
  assert.deepEqual(p.snapshot().discrete, { current: 8, total: 21 });
  p.ingest({ line: "Completed 8 of 21 frequency points" });
  assert.deepEqual(p.snapshot().discrete, { done: 8, total: 21 });
  assert.equal(p.snapshot().points.length, 0);
});
