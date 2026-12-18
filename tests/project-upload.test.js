const test = require("node:test");
const assert = require("node:assert/strict");
const { folder, choices, appendFiles } = require("../static/js/project-upload.js");

function file(path) {
  return { name: path.split("/").at(-1), size: 12, webkitRelativePath: path };
}

test("folder entry drops the wrapper once while multipart paths keep it", () => {
  const files = [file("板卡 1/模型/DDR.AEDT"), file("板卡 1/模型/材料.txt")];
  const project = folder(files);
  assert.equal(project.name, "板卡 1");
  assert.equal(project.size, 24);
  assert.equal(choices(project.entries, "ansys").selected, "模型/DDR.AEDT");
  const fields = [];
  appendFiles({ append: (...args) => fields.push(args) }, project);
  assert.deepEqual(fields, [
    ["relative_paths", JSON.stringify(files.map((f) => f.webkitRelativePath))],
    ["files", files[0], "DDR.AEDT"], ["files", files[1], "材料.txt"],
  ]);
});

test("different subfolders and an unmatched solver require explicit selection", () => {
  const paths = ["A/board.aedt", "B/board.aedt", "netlist/top.sp", "board.aedt.lock"];
  const ansys = choices(paths, "ansys");
  assert.deepEqual(ansys.matches, paths.slice(0, 2));
  assert.equal(ansys.selected, "");
  assert.equal(choices(paths, "hspice").selected, "netlist/top.sp");
  assert.equal(choices(paths, "ads").selected, "");
});

test("ZIP submission sends only the chosen archive", () => {
  const archive = { name: "batch.zip" };
  const fields = [];
  appendFiles({ append: (...args) => fields.push(args) }, { archive });
  assert.deepEqual(fields, [["archive", archive]]);
});

test("incomplete paths and oversized folders are not silently truncated", () => {
  assert.throws(() => folder([file("no-root.aedt")]), /文件夹结构/);
  const many = Array.from({ length: 1000 }, (_, i) => file("project/" + i + ".txt"));
  assert.equal(folder(many).entries.length, 1000);
  assert.throws(() => folder([...many, file("project/top.aedt")]), /1001.*ZIP/);
});
