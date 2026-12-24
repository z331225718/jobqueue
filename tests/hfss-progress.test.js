// Run with node --test tests/hfss-progress.test.js
const test = require("node:test");
const assert = require("node:assert/strict");
const { create, archiveSources, archiveLines, describe } = require("../static/js/hfss-progress.js");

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

test("HFSS 3D profile and aggregate EMConvData share a solution, even with frequency rows", () => {
  const files = ["nested/p.aedtresults/D.results/DV1_S2_V3.profile",
    "nested/p.aedtresults/D.results/DV1_S2_V3.EMConvData",
    "other.aedtresults/D.results/DV1_S2_V3.profile",
    "nested/p.aedtexport/D/Setup-DV1.prof"].map(path => ({ path, size: 2000 }));
  const sources = archiveSources(files, "nested/p.aedt");
  assert.equal(sources.length, 2);
  const [profile, conv] = sources;
  assert.equal(profile.stream, conv.stream);
  const p = create();
  function add(f, text) {
    for (const line of archiveLines(f, text)) p.ingest({ line, stream: f.stream }, true);
  }
  add(conv, [
    "IsConverged=true", "MaxPasses='12'", "ConvTarget='0.015'",
    "$begin 'QuantityValues'", "PassNo=1", "Intrinsics=''", "SolvedElements(5.0746e+04, 0)", "$end 'QuantityValues'",
    "$begin 'QuantityValues'", "PassNo=2", "Intrinsics=''", "SolvedElements(6.3199e+04, 0)",
    "MaxMagDeltaS(1.23456789e-02, 0)", "$end 'QuantityValues'",
    "$begin 'QuantityValues'", "PassNo=2", "Intrinsics='Freq=60GHz'", "SolvedElements(321, 0)",
    "MaxMagDeltaS(0.765, 0)", "$end 'QuantityValues'",
    "$begin 'QuantityValues'", "PassNo=3", "SolvedElements(80000, 0)",
  ].join("\n"));
  add(profile, "Name='Adaptive Pass 2'\nMax Mag. Delta S: 0.01235\nName='Frequency Sweep'\nName='Solution - wide'\n"
    + "Basis Element # 3, Frequency: 43GHz; S Matrix Error =   0.78%");
  const s = p.snapshot();
  assert.equal(s.pass, 2);
  assert.equal(s.limit, 12);
  assert.equal(s.target, 0.015);
  assert.equal(s.converged, true);
  assert.equal(s.passes[0].delta, undefined);
  assert.deepEqual(s.passes.at(-1), { n: 2, tets: 63199, delta: 0.0123456789 });
  assert.equal(s.sweep, "wide");
  assert.equal(s.points[0].error, 0.78);
});

test("compact exports replace a large profile and keep successive sweeps separate", () => {
  const files = [
    { path: "P.aedtresults/D.results/DV7_S3_V9.profile", size: 565000 },
    { path: "P.aedtresults/D.results/DV7_S3_V9.EMConvData", size: 2000 },
    { path: "P.aedtexport/D/Setup60G-DV7.conv", size: 1200 },
    { path: "P.aedtexport/D/Setup60G-DV7.prof", size: 100000 },
  ];
  const sources = archiveSources(files);
  assert.deepEqual(sources.map(f => f.type), ["conv", "prof"]);
  const p = create();
  const reports = [
    "Maximum   : 12\nTarget    : 0.015\nConverged : Yes\nPass Number|Solved Elements|Max Mag. Delta S|\n"
      + "  1| 50746| N/A|\n  2| 63199| 0.0071|",
    "Frequency Sweep    Time: 10:02:00\nSolution - wide   Interpolating HFSS Frequency Sweep\n"
      + "Basis Element # 30, Frequency: 40GHz; S Matrix Error = 2.1%\n"
      + "Solution - direct   Discrete HFSS Frequency Sweep\nFrequency - 49.5GHz   node\n"
      + "Solution - wide   Interpolating HFSS Frequency Sweep\n"
      + "Basis Element # 24, Frequency: 41.625GHz; Scattering matrix quantities converged",
  ];
  sources.forEach((f, i) => {
    for (const line of archiveLines(f, reports[i])) p.ingest({ line, stream: f.stream }, true);
  });
  const s = p.snapshot();
  assert.equal(s.keys.length, 1);
  assert.equal(s.pass, 2);
  assert.equal(s.converged, true);
  assert.equal(s.passes[0].delta, undefined);
  assert.equal(s.passes[1].delta, 0.0071);
  assert.equal(s.sweep, "wide");
  assert.deepEqual(s.points, [{ n: 24, frequency: "41.625GHz" }]);
  assert.equal(s.frequencyCount, 0);
});

test("3D per-frequency files track each sweep without mixing bases or adaptive passes", () => {
  const p = create();
  const stream = "hfss:Board.results/DV7_S4_V9";
  const add = line => p.ingest({ line, stream });
  const sample = (key, f) => p.ingest({ stream: "hfss:Board.results/" + key, line: "[HFSS frequency] " + f, ts: 203 });
  add("[HFSS convergence] c(pn=2, t=78500)");
  add("[HFSS convergence] c(pn=3, t=90000)");
  sample("DV8_S8_V9", "3GHz");
  assert.equal(p.snapshot().stage, 3);
  sample("DV7_S8_V9", "1GHz");
  sample("DV7_S8_V9", "1GHz");
  sample("DV7_S8_V9", "2GHz");
  assert.equal(p.snapshot().frequencySample.count, 2);
  sample("DV7_S9_V0", "26.35GHz");
  const s = p.snapshot();
  assert.equal(s.stage, 4);
  assert.equal(s.lastTime, 203);
  assert.equal(s.keys.length, 1);
  assert.equal(s.pass, 3);
  assert.equal(s.points.length, 0);
  assert.equal(s.discrete, null);
  assert.equal(s.frequencySample.count, 1);
  assert.equal(s.frequencySample.frequency, "26.35GHz");
  assert.match(describe("[HFSS frequency] 26.35GHz"), /频点记录.*26.35GHz/);
  add("[HFSS profile] Name='Adaptive Pass 2'");
  add("[HFSS profile] Max Mag. Delta S: 0.03");
  add("[HFSS profile] Name='Solution - Wide'");
  add("[HFSS profile] Basis Element # 1, Frequency: 12GHz");
  const final = p.snapshot();
  assert.equal(final.passes[0].delta, 0.03);
  assert.equal(final.passes[1].delta, undefined);
  assert.equal(final.frequencySample, null);
  assert.deepEqual(final.points, [{ n: 1, frequency: "12GHz" }]);
});

test("a sweep-only run can report frequencies before its profile is available", () => {
  const p = create();
  p.ingest({ line: "A discrete frequency sweep with 7 point(s) has been started" });
  p.ingest({ stream: "hfss:Board.results/DV7_S8_V0", line: "[HFSS frequency] 23GHz" });
  const s = p.snapshot();
  assert.equal(s.title, "离散扫频");
  assert.equal(s.output, 7);
  assert.equal(s.frequencySample.count, 1);
  assert.equal(s.pass, 0);
  assert.equal(s.detailed, false);
  p.ingest({ stream: "hfss:Board/Setup-DV7", line: "Name='Solution - Direct'" }, true);
  assert.equal(p.snapshot().frequencySample, null);
});

test("individual discrete frequencies count observations without claiming completion", () => {
  const p = create();
  p.ingest({ line: "A discrete frequency sweep with 56 point(s) has been started" });
  const stream = "hfss:Design/DV1_S2_V3";
  for (const line of ["Name='Solution - Direct'", "I(0, 'Discrete HFSS Frequency Sweep')",
    "Name='Frequency - 49.5GHz'", "Name='Frequency - 49.5GHz'", "Name='Frequency - 49.4GHz'"]) {
    p.ingest({ stream, line });
  }
  const s = p.snapshot();
  assert.equal(s.kind, "离散");
  assert.equal(s.frequencyCount, 2);
  assert.equal(s.output, 56);
  assert.equal(s.lastFrequency, "49.4GHz");
  assert.equal(s.discrete, null);
});
