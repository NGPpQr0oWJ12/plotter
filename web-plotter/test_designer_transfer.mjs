import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";
import { insertionOffsets, registryCadParts } from "./static/designer-transfer.js";

test("two windows share a snapshot of the selection without putting geometry in the text clipboard", async t => {
  const code = readFileSync(new URL("./static/designer-transfer.js", import.meta.url), "utf8").replaceAll("export ", "");
  class TestChannel extends BroadcastChannel {
    constructor(name) {
      super(name);
      t.after(() => this.close());
    }
  }
  const open = () => runInNewContext(code + "\n({copyCadSelection, readCadSelection})",
    { BroadcastChannel: TestChannel, structuredClone, setTimeout, clearTimeout });
  const first = open(), second = open();
  const entity = { id: "original", start: [10, 20] };
  const token = first.copyCadSelection({ ids: new Set([entity.id]), entities: [entity], anchor: [10, 20] }, "sample");
  entity.start[0] = 45;
  assert.equal(token, "LaroccaCAD/sample");
  const source = await second.readCadSelection(token);
  assert.ok(source.ids.has("original"));
  assert.deepEqual(source.entities[0].start, [10, 20]);
  assert.deepEqual(source.anchor, [10, 20]);
});

test("files keep their original origin or clear the selected side of an existing drawing", () => {
  const batch = [{ bounds: [-50, -20, -10, 10], quantity: 1 }];
  const drawing = [-10, -40, 100, 90];
  assert.deepEqual(insertionOffsets(batch, null, "right"), [[0, 0]]);
  assert.deepEqual(insertionOffsets(batch, drawing, "right"), [[170, -20]]);
  assert.deepEqual(insertionOffsets(batch, drawing, "left"), [[-20, -20]]);
  assert.deepEqual(insertionOffsets(batch, drawing, "above"), [[40, 130]]);
  assert.deepEqual(insertionOffsets(batch, drawing, "below"), [[40, -70]]);
  assert.deepEqual(insertionOffsets(batch, drawing, "right", [0, 0]), [[30, 5]]);
});

test("a kit is centered at the drop point with a gap between differently sized pieces", () => {
  const offsets = insertionOffsets([
    { quantity: 2, bounds: [-20, -15, 20, 15] },
    { quantity: 1, bounds: [10, 10, 90, 60] },
  ], null, null, [100, 200]);
  assert.deepEqual(offsets, [[70, 165], [130, 165], [40, 190]]);
});

test("registry drops read each saved part once and preserve kit quantities without private notes", async () => {
  const records = {
    kit: { kind: "kit", members: [{ id: "part", quantity: 3 }] },
    part: { kind: "part", entities: [{ id: "line" }], cadAnnotations: [{ text: "private" }] },
    empty: { kind: "kit", members: [] },
    folder: { kind: "folder" },
  };
  const loaded = [];
  const read = ids => registryCadParts(ids, id => records[id], async id => {
    loaded.push(id);
    return records[id];
  });
  assert.deepEqual(await read(["part", "kit"]), [{ part: true, entities: records.part.entities, quantity: 4 }]);
  assert.deepEqual(loaded, ["kit", "part"]);
  await assert.rejects(read(["folder"]), /деталь или комплект/);
  await assert.rejects(read(["empty"]), /нет деталей/);
  delete records.part;
  await assert.rejects(read(["kit"]), /состав комплекта/);
});

const cad = readFileSync(new URL("./static/designer-cad.js", import.meta.url), "utf8");
const snippet = (from, to) => cad.slice(cad.indexOf(from), cad.indexOf(to, cad.indexOf(from)));

function editor() {
  return runInNewContext(
    snippet("const EPSILON", "const mix =").replaceAll("export ", "")
    + snippet("function controls(", "function pathMidpoint(")
    + snippet("function transform(", "function linkedGroups(")
    + snippet("function canvasLayer(", "function canvasShows(")
    + snippet("function storedPointCount(", "function copyClipboard(")
    + snippet("function insertDrawings(", "function importFiles(")
    + `
      let seq = 0;
      const newId = () => "id" + ++seq;
      const activeGroup = [], canvasLayers = new Set();
      const fields = { placement: { value: "right" } }, views = {warnings: {}}, lifecycle = {signal: {}};
      const current = {entities: [{id: "outline"}], warnings: ["old"]};
      const result = { current, insertDrawings };
      function selectionBounds(entities) { return entities === current.entities ? [0,0,50,20] : [2,3,32,3]; }
      function choose() {}
      function log(message) { result.message = message; }
      function fit(entities) { result.fitted = entities; }
      function commit(entities, options) { result.entities = entities; result.options = options; }
      function showRepairDiagnostics(issues, ids) { result.issues = issues; result.ids = ids; }
      result`, { insertionOffsets });
}

const line = { id: "outline", type: "line", start: [2, 3], end: [32, 3], groupPath: ["original"] };
const notch = { id: "notch", type: "line", start: [6, 3], end: [6, 6], notch: true, parentId: "outline" };

test("append remaps notch parents, groups, diagnostics and selection, fitting only the new geometry", () => {
  const result = editor();
  result.insertDrawings([{ entities: [line, notch], warnings: ["new"], diagnosticIds: [line.id],
    diagnostics: [{ point: [6, 3], ids: [line.id], endpoints: [[2, 3], [6, 3]] }] }]);
  const [original, copy, cut] = result.entities;
  assert.equal(original, result.current.entities[0]);
  assert.notEqual(copy.id, line.id);
  assert.equal(cut.parentId, copy.id);
  assert.notEqual(copy.groupPath[0], "original");
  assert.equal(result.fitted.length, 2);
  assert.equal(result.fitted[0], copy);
  assert.deepEqual([...result.options.ids], [copy.id]);
  assert.deepEqual([...result.options.warnings], ["old", "new"]);
  assert.equal(result.options.importing, true);
  assert.equal(result.options.nextAnnotations, undefined);
  assert.equal(result.options.nextMeasurements, undefined);
  assert.deepEqual([...result.ids], [copy.id]);
  assert.deepEqual([...result.issues[0].ids], [copy.id]);
  assert.deepEqual([...result.issues[0].point], [74, 0]);
  assert.deepEqual([...result.issues[0].endpoints[0]], [70, 0]);
  assert.deepEqual([...cut.start], [74, 0]);
  assert.deepEqual(line.start, [2, 3]);
});

test("repeated parts have independent groups and oversized batches leave the drawing untouched", () => {
  const result = editor();
  result.insertDrawings([{ entities: [line, { ...line, id: "other" }], part: true, quantity: 2 }]);
  const [, a, b, c, d] = result.entities;
  assert.equal(a.groupPath[0], b.groupPath[0]);
  assert.equal(c.groupPath[0], d.groupPath[0]);
  assert.notEqual(a.groupPath[0], c.groupPath[0]);
  assert.equal(new Set(result.entities.map(entity => entity.id)).size, 5);
  const overflow = editor();
  assert.throws(() => overflow.insertDrawings([{ entities: [line] }, { entities: [line], quantity: 50000 }]), /не помещается/);
  assert.equal(overflow.entities, undefined);
});
