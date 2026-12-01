import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const app = readFileSync(new URL("./static/app.js", import.meta.url), "utf8");
const functions = ["bounds", "updateSelection", "syncPlacementFields", "selectedAngle", "applyPlacement",
  "fieldNumber", "editSelection", "moveSelection", "mapPath", "translatePath", "normalizeAngle", "rotationTransform",
  "rotateSelectionBy", "startFreeRotation", "rotateFabricNapPaths"];
const source = functions.map((name) => {
  const match = app.match(new RegExp(`^function ${name}\\([\\s\\S]*?^}`, "m"));
  assert.ok(match, name);
  return match[0];
}).join("\n");

function run(body) {
  runInNewContext(`${source}
    const placementFields = ["offset-x", "offset-y", "rotation", "size-width", "size-height"];
    const fields = new Map();
    function $(id) {
      if (!fields.has(id)) fields.set(id, { value: "", validity: { valid: true }, get valueAsNumber() { return Number(this.value); } });
      return fields.get(id);
    }
    let placed = [
      { closed: true, points: [[20, 30], [140, 30], [140, 113], [20, 113]] },
      { notch: true, points: [[70, 27], [70, 32]] },
      { notch: true, points: [[80, 111], [80, 116]] },
      { notch: true, points: [[17, 60], [22, 60]] },
    ];
    let selection = new Set(placed.keys()), selectedBounds = null, freeRotation = null;
    const excluded = new Set(), drawingPartsReady = true, camera = {};
    const drawingLocked = () => false, kitLayout = () => false, rememberDrawing = () => {};
    const renderPartHighlight = () => {}, renderPartLabels = () => {}, updatePartLegendSelection = () => {};
    const updateProtractorAngle = () => {}, renderFreeRotation = () => {};
    function updateDrawing() { updateSelection(); }
    function editField(id, value) {
      $(id).value = String(value);
      applyPlacement(id);
    }
    function checkPoint(actual, expected) {
      assert.ok(Math.hypot(actual[0] - expected[0], actual[1] - expected[1]) < 1e-7);
    }
    updateSelection();
    ${body}
  `, { assert });
}

test("selection measures and scales an 83 mm contour independently of crossing notches", () => run(`
  assert.deepEqual(placementFields.map(id => $(id).value), ["20", "30", "0", "83", "120"]);
  assert.deepEqual(bounds(placed), { minX: 17, minY: 27, maxX: 140, maxY: 116 });
  const original = placed;
  editField("size-width", 83);
  assert.equal(placed, original);
  editField("size-width", 166);
  assert.equal($("size-width").value, "166");
  assert.equal($("size-height").value, "240");
  checkPoint(placed[0].points[0], [20, 30]);
  checkPoint(placed[1].points[0], [120, 24]);
  editField("offset-y", 40);
  checkPoint(placed[0].points[0], [20, 40]);
  checkPoint(placed[1].points[0], [120, 34]);
`));

test("quarter turns keep the contour origin, and free rotation and nap use its center", () => run(`
  startFreeRotation();
  checkPoint(freeRotation.pivot, [80, 71.5]);
  const nap = rotateFabricNapPaths(placed, [{ indices: [...selection] }]);
  checkPoint(nap[0].points[0], [140, 113]);
  checkPoint(nap[3].points[0], [143, 83]);
  rotateSelectionBy(90);
  assert.deepEqual(placementFields.map(id => $(id).value), ["20", "30", "90", "120", "83"]);
  checkPoint(placed[0].points[0], [103, 30]);
  checkPoint(placed[3].points[0], [73, 27]);
`));

test("standalone open geometry and selections containing only marks remain measurable", () => run(`
  placed = [{ closed: false, points: [[10, 15], [20, 40]] }, { notch: true, points: [[5, 27], [14, 35]] }];
  selection = new Set(placed.keys());
  updateSelection();
  assert.deepEqual(placementFields.map(id => $(id).value), ["10", "15", "0", "25", "10"]);
  selection = new Set([1]);
  updateSelection();
  assert.deepEqual(placementFields.map(id => $(id).value), ["5", "27", "0", "8", "9"]);
  selection.clear();
  updateSelection();
  assert.equal(selectedBounds, null);
`));
