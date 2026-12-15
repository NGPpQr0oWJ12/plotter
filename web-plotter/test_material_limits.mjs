import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const app = readFileSync(new URL("./static/app.js", import.meta.url), "utf8");
const functions = ["materialLimits", "outsideMaterial", "boundarySnap"].map(name =>
  app.match(new RegExp(`^function ${name}\\([\\s\\S]*?^}`, "m"))[0]).join("\n");

test("manual placement snaps the whole part to the usable roll edge", () => {
  for (const marginMm of [0, 10]) {
    const { materialLimits, outsideMaterial, boundarySnap } = runInNewContext(
      functions + "\n({ materialLimits, outsideMaterial, boundarySnap })",
      { machine: { height: 1650 }, nestingSettings: { widthMm: 1390, marginMm } });
    const box = { minX: 100, maxX: 1090, minY: 740, maxY: 1390 };
    const limits = materialLimits();
    assert.ok(outsideMaterial(box));
    const moving = [{ box, outlineBox: { ...box, maxY: 1388 } }];
    const [snap] = boundarySnap({ moving, limits }, 0, 0, 15);
    assert.equal(snap.value, 1389.99 - marginMm);
    assert.ok(!outsideMaterial({ ...box, maxY: box.maxY + snap.delta }));
    assert.ok(outsideMaterial({ ...box, maxY: snap.value + 5e-7 }));
  }
});
