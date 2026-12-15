import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const cad = readFileSync(new URL("./static/designer-cad.js", import.meta.url), "utf8");
const { arcMeasurement, bulgeArc } = runInNewContext(
  cad.slice(cad.indexOf("const EPSILON"), cad.indexOf("function samples(")).replaceAll("export ", "")
  + "\n({ arcMeasurement, bulgeArc })");

test("arc length follows the signed sweep, including major arcs and circles", () => {
  for (const sweep of [90, -90, -270, 360]) {
    const shape = { center: [0, 0], radius: 50, ...(sweep === 360 ? {} : { startAngle: 30, sweep }) };
    const measure = arcMeasurement(shape, [0, 50]);
    assert.ok(Math.abs(measure.length - 50 * Math.abs(sweep) * Math.PI / 180) < 1e-10);
  }
});

test("a bulged polyline edge measures the arc instead of its chord", () => {
  for (const bulge of [-1, 1]) {
    const arc = bulgeArc([0, 0], [100, 0], bulge);
    assert.equal(arcMeasurement(arc, [50, 50]).length, 50 * Math.PI);
  }
});
