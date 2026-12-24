/* Incremental AEDT telemetry. The same parser reads live lines and archived profiles. */
(() => {
  const number = String.raw`(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?`;
  const deltaPattern = new RegExp("(?:Max(?:imum)?\\.?\\s*(?:Mag\\.?\\s*)?)?(?:Delta\\s*S|ΔS)\\s*['\"\\\\]*\\s*[,=:]\\s*(" + number + ")", "i");
  const errorPattern = new RegExp("S\\s*Matrix\\s*Error\\s*[=:]\\s*(" + number + ")\\s*%", "i");
  const freqPattern = new RegExp("Frequency\\s*[:=]\\s*(" + number + "\\s*[kMGT]?Hz)\\b", "i");
  const stageNames = ["求解准备", "网格预处理", "初始网格", "自适应求解", "扫频", "导出结果"];

  function newSeries() {
    return {
      stage: -1, pass: 0, profilePass: 0, limit: null, target: null, converged: null,
      passes: new Map(), basis: new Map(), output: null, discrete: null,
      kind: "", sweep: "", frequencies: new Set(), lastTime: null,
    };
  }

  function recordPass(s, n, delta, tets) {
    if (!Number.isSafeInteger(n) || n < 1) return;
    s.pass = Math.max(s.pass, n);
    const info = s.passes.get(n) || { n };
    // A convergence table has more precision than a profile footnote.
    if (Number.isFinite(delta) && (!info.tets || tets || info.delta == null)) info.delta = delta;
    if (Number.isSafeInteger(tets)) info.tets = tets;
    s.passes.set(n, info);
  }

  function readLine(s, raw, ts) {
    const line = raw.trim().replace(/^\[HFSS (?:convergence|profile)\]\s*/i, "");
    const stage = (i) => { s.stage = Math.max(i, s.stage); };
    let m;
    if ((m = line.match(/^c\((.*)\)$/i))) {
      const fields = {};
      for (const [, key, val] of m[1].matchAll(/\b(pn|dn|t)\s*=\s*([^,\s)]+)/gi)) fields[key.toLowerCase()] = Number(val);
      if (!fields.pn) return false;
      recordPass(s, fields.pn, fields.dn, fields.t);
      stage(3);
    } else if ((m = line.match(/^(ConvTarget|MaxPasses)\s*=\s*['"]?([\d.eE+-]+)/i))) {
      const v = Number(m[2]);
      if (!(v > 0 && Number.isFinite(v))) return false;
      if (m[1].toLowerCase() === "convtarget") s.target = v;
      else s.limit = v;
    } else if ((m = line.match(/^IsConverged\s*=\s*['"]?(true|false)/i))) {
      s.converged = m[1].toLowerCase() === "true";
    } else if ((m = line.match(/\bBasis Element\s*#\s*(\d+)\b/i))) {
      // An interpolating sweep can produce thousands of outputs from a few bases.
      // Replace duplicates by basis number. A missing error is not zero.
      const n = Number(m[1]);
      if (!n) return false;
      const point = s.basis.get(n) || { n };
      const freq = line.match(freqPattern);
      const error = line.match(errorPattern);
      if (freq) point.frequency = freq[1];
      if (error && Number.isFinite(+error[1])) point.error = +error[1];
      s.basis.set(n, point);
      s.kind = "插值";
      stage(4);
    } else if ((m = line.match(/\b(?:completed|solved)\s+(\d+)\s*(?:of|\/)\s*(\d+)\s+(?:frequency|sweep)\s*points?\b/i))) {
      if (+m[2] > 0 && +m[1] <= +m[2]) s.discrete = { done: +m[1], total: +m[2] };
      stage(4);
    } else if ((m = line.match(/\b(?:frequency(?: point)?|sweep point|point)\s*#?\s*(\d+)\s*(?:of|\/)\s*(\d+)\b/i))) {
      if (+m[1] && +m[1] <= +m[2]) s.discrete = { current: +m[1], total: +m[2] };
      stage(4);
    } else if ((m = line.match(/^Name=['"]Frequency - ([\d.eE+-]+\s*[kMGT]?Hz)['"]$/i)) && s.kind === "离散") {
      s.frequencies.add(m[1]);
      s.lastFrequency = m[1];
    } else if ((m = line.match(/^Name=['"]Solution - (.+?)['"]$/i))) {
      stage(4);
      if (s.sweep && s.sweep !== m[1]) {
        s.basis.clear();
        s.frequencies.clear();
        s.lastFrequency = null;
        s.kind = "";
        s.discrete = s.output = null;
      }
      s.sweep = m[1];
    } else if (/^Name=['"]Frequency Sweep|(?:interpolating|discrete|fast)\s+(?:HFSS\s+)?frequency sweep|frequency sweep (?:with|started|completed)/i.test(line)) {
      if (/interpolating/i.test(line)) s.kind = "插值";
      else if (/discrete/i.test(line)) s.kind = "离散";
      else if (/\bfast\b/i.test(line)) s.kind = "快速";
      const points = line.match(/frequency sweep with ([\d,]+) point(?:s|\(s\))?/i);
      if (points) s.output = Number(points[1].replaceAll(",", "")) || null;
      stage(4);
    } else if (/adaptive passes (?:have )?converged/i.test(line)) {
      s.converged = true;
      stage(3);
    } else if (/^Name=['"]Adaptive Meshing|solving adaptive frequency/i.test(line)) {
      stage(3);
    } else if (/^Name=['"]Initial Mesh|(?:generating|starting|creating|building) initial (?:3D tetrahedral )?mesh|initial meshing (?:started|completed)/i.test(line)) {
      stage(2);
    } else if (/mesh pre[- ]processing/i.test(line)) {
      stage(1);
    } else if (/Starting Batch Run|Batch Solve\/Save:|Executing REAL solver command|Opening AEDT design|Waiting for license/i.test(line)) {
      stage(0);
    } else if (/exporting (?:touchstone|s-parameters)|Touchstone export: Writing to/i.test(line)) {
      stage(5);
    } else {
      const pass = line.match(/\badaptive pass\s*(?:#|:)?\s*(\d+)(?:\s*->\s*pass\s*(\d+))?\b/i);
      const delta = line.match(deltaPattern);
      if (!pass && !delta) return false;
      // A complete profile can arrive after per-pass summaries for later passes.
      const n = pass ? Number(pass[2] || pass[1]) : s.profilePass || s.pass;
      if (!n) return false;
      if (pass) s.profilePass = n;
      const latest = pass?.[2] && line.match(/DeltaS\s*=\s*\S+\s*->\s*([\d.eE+-]+)/i);
      recordPass(s, n, latest ? +latest[1] : delta ? +delta[1] : undefined);
      const target = line.match(/target\s*[<=]+\s*([\d.eE+-]+)/i);
      if (target && +target[1] > 0) s.target = +target[1];
      if (/\bCONVERGED\b/.test(line) && !/not converged/i.test(line)) s.converged = true;
      stage(3);
    }
    if (ts) s.lastTime = Math.max(ts, s.lastTime || 0);
    return true;
  }

  function create() {
    const batch = newSeries();
    const series = new Map();
    // Sweep IDs in *_SU.txt differ from the parent adaptive solution ID.
    // Track the observed frequencies separately from solved interpolation bases.
    const frequencies = new Map();
    let lastSample = null;
    let latest = "";
    let mock = false;
    let archived = false;
    let detailed = false;

    function ingest({ line, ts, stream = "" }, archive = false) {
      if (line.includes("PROTOTYPE SIM ENGINE")) mock = true;
      const key = stream.startsWith("hfss:") ? stream.slice(5) : "";
      if (!key) return readLine(batch, line, ts);
      const sample = line.match(/^\[HFSS frequency\] ([\d.eE+-]+GHz)$/i);
      if (sample && !archive) {
        const group = frequencies.get(key) || new Set();
        group.add(sample[1]);
        frequencies.set(key, group);
        lastSample = { key, frequency: sample[1], count: group.size, ts };
        return true;
      }
      const s = series.get(key) || newSeries();
      if (!readLine(s, line, ts)) return false;
      series.set(key, s);
      if (!archive) detailed = true;
      else archived = true;
      latest = key;
      return true;
    }

    function snapshot(selected = "") {
      const key = series.has(selected) ? selected : latest;
      const s = series.get(key) || batch;
      // A batch log has no unique setup id. Do not mix it into multiple solutions.
      const single = series.size <= 1;
      const variation = id => id.replace(/_S\d+_V\d+$/i, "");
      const hasSweepDetails = s.sweep || s.basis.size || s.frequencies.size || s.discrete || (single && batch.discrete);
      const frequencySample = !selected && !archived && !hasSweepDetails && lastSample &&
        (!key || variation(key) === variation(lastSample.key)) ? lastSample : null;
      const stage = Math.max(s.stage, single ? batch.stage : -1, frequencySample ? 4 : -1);
      const kind = s.kind || (single ? batch.kind : "");
      const passes = [...s.passes.values()].sort((a, b) => a.n - b.n);
      const points = [...s.basis.values()].sort((a, b) => a.n - b.n);
      return {
        ...s, key, keys: [...series.keys()], mock, archived, detailed, stage, kind,
        title: stage === 4 ? kind + "扫频" : stageNames[stage] || "等待求解日志",
        output: s.output ?? (single ? batch.output : null),
        discrete: s.discrete ?? (single ? batch.discrete : null),
        lastTime: Math.max(s.lastTime || 0, single ? batch.lastTime || 0 : 0, frequencySample?.ts || 0),
        passes, points, frequencySample, frequencyCount: s.frequencies.size,
      };
    }
    return { ingest, snapshot };
  }

  const previewLimit = 256 * 1024;

  function archiveSources(files, entry = "") {
    const groups = new Map();
    const project = entry.replaceAll("\\", "/").replace(/\.aedt$/i, "").toLowerCase();
    for (const file of files) {
      const path = file.path.replaceAll("\\", "/");
      const native = path.match(/^(.*?)\.aedtresults\/([^/]+)\/(?:temp\/)?(DV\d+_S\d+_V\d+)(?:\/(profile|convergence)\.txt|\.(profile|EMConvData))$/i);
      const m = native || path.match(/^(.*?)\.aedtexport\/([^/]+)\/([^/]+-DV\d+)\.(prof|conv)$/i);
      if (!m || (project && m[1].toLowerCase() !== project)) continue;
      const design = m[2].replace(/\.results$/i, "");
      const dv = m[3].match(native ? /^DV\d+/i : /DV\d+$/i)[0];
      const key = [m[1], design, dv].join("/").toLowerCase();
      if (!groups.has(key)) groups.set(key, { reports: [], exports: [] });
      const group = groups.get(key);
      const stream = "hfss:" + m[2] + "/" + m[3];
      const type = (m[4] || m[5]).toLowerCase();
      (native ? group.reports : group.exports).push({ path: file.path, stream, type, size: file.size });
    }
    // Large native profiles exceed the preview limit. Read the compact AEDT
    // exports as a pair, without merging two setup IDs or replaying both formats.
    return [...groups.values()].flatMap(({ reports, exports }) => {
      const fits = (f) => !(f.size > previewLimit);
      if (!reports.length) return exports;
      if (reports.some(f => f.type === "profile" && fits(f)) && reports.every(fits)) return reports;
      if (exports.some(f => f.type === "prof" && fits(f))) return exports;
      return reports;
    });
  }

  function* archiveLines(source, content) {
    const lines = content.split(/\r?\n/);
    if (source.type === "emconvdata") {
      let pass;
      for (const raw of lines) {
        const line = raw.trim();
        if (line === "$begin 'QuantityValues'") pass = {};
        else if (line === "$end 'QuantityValues'") {
          if (pass?.pn && pass.t != null && !pass.frequency) {
            yield `c(pn=${pass.pn}, t=${pass.t}${pass.dn == null ? "" : ", dn=" + pass.dn})`;
          }
          pass = null;
        } else if (pass) {
          if (/^Intrinsics=/.test(line)) pass.frequency = line !== "Intrinsics=''";
          const pn = line.match(/^PassNo=(\d+)$/);
          if (pn) pass.pn = Number(pn[1]);
          const value = line.match(/^(SolvedElements|MaxMagDeltaS)\(\s*([\d.eE+-]+)\s*,/);
          if (value && Number.isFinite(+value[2])) pass[value[1] === "SolvedElements" ? "t" : "dn"] = +value[2];
        } else if (/^(?:MaxPasses|ConvTarget|IsConverged)=/.test(line)) yield line;
      }
      return;
    }
    if (source.type === "conv") {
      let table = false;
      for (const raw of lines) {
        const line = raw.trim();
        let m;
        if ((m = line.match(/^Maximum\s*:\s*(\d+)$/i))) yield "MaxPasses=" + m[1];
        else if ((m = line.match(/^Target\s*:\s*([\d.eE+-]+)$/i))) yield "ConvTarget=" + m[1];
        else if ((m = line.match(/^Converged\s*:\s*(Yes|No)$/i))) yield "IsConverged=" + /^yes$/i.test(m[1]);
        else if (/^Pass Number\s*\|\s*Solved Elements\s*\|\s*Max Mag\. Delta S/i.test(line)) table = true;
        else if (table && (m = line.match(/^(\d+)\s*\|\s*(\d+)\s*\|\s*(N\/A|[\d.eE+-]+)\s*\|?$/i))) {
          yield `c(pn=${m[1]}, t=${m[2]}${/^N/i.test(m[3]) ? "" : ", dn=" + m[3]})`;
        }
      }
      return;
    }
    if (source.type === "prof") {
      for (const raw of lines) {
        const line = raw.trim();
        const name = line.match(/^Solution - (.+?)\s+((?:Interpolating|Discrete|Fast) (?:HFSS )?Frequency Sweep)/i);
        const frequency = line.match(/^Frequency - ([\d.eE+-]+\s*[kMGT]?Hz)\b/i);
        if (name) {
          yield `Name='Solution - ${name[1]}'`;
          yield name[2];
        } else if (frequency) yield `Name='Frequency - ${frequency[1]}'`;
        else if (/^(Initial Meshing|Adaptive Meshing|Frequency Sweep)\s+Time:/i.test(line)) {
          yield "Name='" + line.split(/\s+Time:/i)[0] + "'";
        } else if (/^(?:Adaptive Pass(?: \d+|es converged)|Max Mag\. Delta S|Basis Element #)/i.test(line)) yield line;
      }
      return;
    }
    yield* lines;
  }
  function describe(raw) {
    if (raw.startsWith("[HFSS frequency] ")) return raw.replace("[HFSS frequency] ", "频点记录 · ");
    const line = raw.trim().replace(/^\[HFSS (?:profile|convergence)\]\s*/i, "");
    const basis = line.match(/\bBasis Element\s*#\s*(\d+)\b/i);
    if (basis) {
      const freq = line.match(freqPattern)?.[1] || "";
      const error = line.match(errorPattern);
      return "插值基点 " + basis[1] + " · " + freq + " · " + (error ? "S 矩阵误差 " + error[1] + "%" : "误差待计算");
    }
    if (/^c\(/i.test(line)) {
      const pn = line.match(/\bpn\s*=\s*(\d+)/i);
      const tets = line.match(/\bt\s*=\s*(\d+)/i);
      const dn = line.match(/\bdn\s*=\s*([\d.eE+-]+)/i);
      if (pn) return "Pass " + pn[1] + (dn ? " · 最大 ΔS " + dn[1] : "") + (tets ? " · 四面体 " + tets[1] : "");
    }
    if (/^ProfileFootnote/.test(line)) {
      const delta = line.match(deltaPattern);
      if (delta) return "最大 ΔS " + delta[1];
      if (/Adaptive Passes converged/i.test(line)) return "自适应求解已收敛";
    }
    return line.replace(/^Name='(.+)'$/, "$1").replace(/^.*?Design:.*?,\s*/, "");
  }
  const api = { create, archiveSources, archiveLines, previewLimit, describe };
  if (typeof module !== "undefined") module.exports = api;
  else window.HfssProgress = api;
})();
