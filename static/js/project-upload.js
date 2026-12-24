// Browser directory uploads include a wrapper folder. The Master removes it
// once when packaging, so entry_file must be relative to the selected folder.
(() => {
  const entryTypes = {
    ansys: /\.aedt$/i,
    hspice: /\.(sp|spi|spice|cir)$/i,
    sigrity: /\.spd$/i,
    ads: /\.net$/i,
  };

  function aedt(files) {
    const [file] = files;
    if (files.length !== 1 || !/^[^\\/]+\.aedt$/i.test(file.name)) {
      throw new Error("请选择单个 .aedt 工程文件。");
    }
    return { aedt: file, name: file.name, size: file.size };
  }

  async function isLayout(file) {
    // Inspect both ends locally, keeping reads bounded for large mixed projects.
    // The manual option covers binary data and designs outside these samples.
    const sample = 2 * 1024 * 1024;
    const marker = /^[ \t]*(?:\$(?:begin|end)[ \t]+['"]PlanarEMCircuit['"]|DesignType[ \t]*=[ \t]*['"]HFSS 3D Layout Design['"])/im;
    const matches = (text) => marker.test(text.replaceAll("\0", ""));
    if (file.size <= 2 * sample) return matches(await file.text());
    return matches(await file.slice(0, sample).text()) || matches(await file.slice(-sample).text());
  }

  function aedb(files) {
    if (files.length + 1 > 1000) {
      throw new Error(`含 .aedt 共 ${files.length + 1} 个文件，超过本机上传的 1000 个文件上限。请使用 bsub --aedb 或主控目录直连。`);
    }
    const paths = files.map((f) => f.webkitRelativePath.replaceAll("\\", "/"));
    const name = paths[0]?.split("/")[0];
    if (!name || !/^.+\.aedb$/i.test(name) || paths.some((path, i) =>
      !path.startsWith(name + "/") || path.split("/").some((p) => !p || p === "." || p === "..")
      || !path.endsWith("/" + files[i].name))) {
      throw new Error("请选择 .aedb 文件夹本身，请勿选择工程父目录或结果目录。");
    }
    if (!paths.some((p) => p.slice(name.length + 1).toLowerCase() === "edb.def")) {
      throw new Error("所选 .aedb 文件夹根目录缺少 edb.def，请选择完整的数据库。");
    }
    return { name, paths, files, size: files.reduce((sum, f) => sum + f.size, 0) };
  }

  function folder(files) {
    // The current Master accepts at most 1000 multipart files per request.
    if (files.length > 1000) {
      throw new Error(`已选 ${files.length} 个文件，超过单次上传的 1000 个文件上限。请将工程压缩后点击“选择 ZIP”。`);
    }
    const paths = files.map((f) => f.webkitRelativePath.replaceAll("\\", "/"));
    const root = paths[0]?.split("/")[0];
    if (!root || paths.some((path) => !path.startsWith(root + "/"))) {
      throw new Error("浏览器没有提供完整的文件夹结构，请选择 ZIP 压缩包。");
    }
    return {
      name: root, files, paths,
      size: files.reduce((total, f) => total + f.size, 0),
      entries: paths.map((p) => p.slice(root.length + 1)),
    };
  }

  function choices(entries, solver) {
    const matches = [], others = [];
    for (const entry of entries) {
      (entryTypes[solver]?.test(entry) ? matches : others).push(entry);
    }
    return { matches, others, selected: matches.length === 1 ? matches[0] : "" };
  }

  function appendFiles(form, project) {
    if (project.aedt) {
      if (project.checking) throw new Error("请等待工程类型识别完成。");
      const db = project.layout ? project.aedb : null;
      if (project.layout && !db) throw new Error("3D Layout 需要选择配套的 .aedb 文件夹。");
      form.append("relative_paths", JSON.stringify([project.name, ...(db?.paths || [])]));
      form.append("files", project.aedt, project.name);
      for (const f of db?.files || []) form.append("files", f, f.name);
    } else if (project.archive) {
      form.append("archive", project.archive);
    } else {
      form.append("relative_paths", JSON.stringify(project.paths));
      for (const f of project.files) form.append("files", f, f.name);
    }
  }

  const api = { aedt, isLayout, aedb, folder, choices, appendFiles };
  if (typeof module !== "undefined") module.exports = api;
  else window.ProjectUpload = api;
})();
