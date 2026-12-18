// Browser directory uploads include a wrapper folder. The Master removes it
// once when packaging, so entry_file must be relative to the selected folder.
(() => {
  const entryTypes = {
    ansys: /\.aedt$/i,
    hspice: /\.(sp|spi|spice|cir)$/i,
    sigrity: /\.spd$/i,
    ads: /\.net$/i,
  };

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
    if (project.archive) {
      form.append("archive", project.archive);
    } else {
      form.append("relative_paths", JSON.stringify(project.paths));
      for (const f of project.files) form.append("files", f, f.name);
    }
  }

  const api = { folder, choices, appendFiles };
  if (typeof module !== "undefined") module.exports = api;
  else window.ProjectUpload = api;
})();
