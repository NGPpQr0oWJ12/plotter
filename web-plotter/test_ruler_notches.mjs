import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const app = readFileSync(new URL("./static/app.js", import.meta.url), "utf8");
function appFunction(name, context = {}) {
  const match = app.match(new RegExp(`^function ${name}\\([\\s\\S]*?^}`, "m"));
  assert.ok(match, name);
  return runInNewContext(`(${match[0]})`, context);
}

test("ruler snaps to the edge of an 83 mm strip even at the tip of a crossing notch", () => {
  const snap = appFunction("findMeasurementPoint");
  const outline = { points: [[0, 0], [100, 0], [100, 83], [0, 83]], closed: true };
  const mark = { points: [[50, 81], [50, 86]], notch: true };
  for (const paths of [[outline, mark], [mark, outline]]) {
    const start = snap([50, 0], paths, null, 5);
    const end = snap([50, 86], paths, null, 5);
    assert.equal(end.notch, false);
    assert.equal(end.point[1] - start.point[1], 83);
    assert.equal(snap([50, 83], paths, null, 5).notch, false);
    const tip = snap([50, 86], paths, null, 5, true);
    assert.equal(tip.notch, true);
    assert.equal(tip.point[1], 86);
  }
});

test("a crossing notch cannot turn an interior point of a fragmented outline into an exterior point", () => {
  const placed = [
    { points: [[0, 0], [100, 0], [100, 83]] },
    { points: [[100, 83], [0, 83], [0, 0]] },
    { points: [[48, 81], [53, 86]], notch: true },
  ];
  const part = { indices: [0, 1, 2], box: { minX: 0, minY: 0, maxX: 100, maxY: 86 } };
  const pick = appFunction("fragmentedPartAt", { placed, drawingParts: new Map([[1, part]]) });
  assert.equal(pick([50, 80]), part);
  assert.equal(pick([52, 84]), undefined);
});
