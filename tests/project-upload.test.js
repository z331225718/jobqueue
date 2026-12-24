const test = require("node:test");
const assert = require("node:assert/strict");
const { aedt, aedb, isLayout, folder, choices, appendFiles } = require("../static/js/project-upload.js");

function file(path) {
  return { name: path.split("/").at(-1), size: 12, webkitRelativePath: path };
}

test("ANSYS takes one .aedt as the root entry and never appends siblings", () => {
  const selected = file("板卡 1.AEDT");
  const project = aedt([selected]);
  const fields = [];
  appendFiles({ append: (...args) => fields.push(args) }, project);
  assert.equal(project.name, selected.name);
  assert.deepEqual(fields, [
    ["relative_paths", JSON.stringify([selected.name])],
    ["files", selected, selected.name],
  ]);
  for (const invalid of [[], [selected, file("other.aedt")], [file("board.aedt.lock")], [file("board.aedb")]]) {
    assert.throws(() => aedt(invalid), /单个 .aedt/);
  }
});

test("recognizes Layout design sections locally without scanning large files in full", async () => {
  assert.equal(await isLayout(new Blob(["$begin 'AnsoftProject'\r\n\t$begin 'PlanarEMCircuit'\n"])), true);
  assert.equal(await isLayout(new Blob([Buffer.from("DesignType='HFSS 3D Layout Design'", "utf16le")])), true);
  assert.equal(await isLayout(new Blob(["$begin 'HFSSModel'\nName='PlanarEMCircuit'"])), false);
  const large = " ".repeat(5 * 1024 * 1024);
  assert.equal(await isLayout(new Blob([large, "\n$end 'PlanarEMCircuit'"])), true);
  assert.equal(await isLayout(new Blob([large, "\n$begin 'PlanarEMCircuit'", large])), false);
});

test("3D Layout sends the entry beside one complete AEDB tree with original nested paths", () => {
  const entry = file("板卡 1.aedt");
  const project = { ...aedt([entry]), layout: true };
  const fields = [];
  const form = { append: (...args) => fields.push(args) };
  assert.throws(() => appendFiles(form, project), /3D Layout/);
  const db = [file("板卡 1.AEDB/edb.def"), file("板卡 1.AEDB/子目录/data.bin")];
  project.aedb = aedb(db);
  appendFiles(form, project);
  assert.deepEqual(fields, [
    ["relative_paths", JSON.stringify([entry.name, ...db.map(f => f.webkitRelativePath)])],
    ["files", entry, entry.name], ["files", db[0], "edb.def"], ["files", db[1], "data.bin"],
  ]);
  project.layout = false;
  fields.length = 0;
  appendFiles(form, project);
  assert.deepEqual(fields.map(f => f[1]), [JSON.stringify([entry.name]), entry]);
});

test("rejects parent folders, mixed roots, missing definitions and too many AEDB members", () => {
  const def = file("board.aedb/edb.def");
  assert.throws(() => aedb([file("project/board.aedb/edb.def")]), /文件夹本身/);
  assert.throws(() => aedb([def, file("other.aedb/data")]), /文件夹本身/);
  assert.throws(() => aedb([def, file("board.aedb/../secret")]), /文件夹本身/);
  assert.throws(() => aedb([file("board.aedb/sub/edb.def")]), /缺少 edb.def/);
  const many = Array.from({ length: 998 }, (_, i) => file("board.aedb/" + i));
  assert.equal(aedb([def, ...many]).files.length, 999);
  assert.throws(() => aedb([def, ...many, file("board.aedb/full")]), /1001.*上限/);
});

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
