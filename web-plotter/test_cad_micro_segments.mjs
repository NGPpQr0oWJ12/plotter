import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const cad = readFileSync(new URL("./static/designer-cad.js", import.meta.url), "utf8");
const { microSegmentIds, canvasShows } = runInNewContext(
  cad.slice(cad.indexOf("const EPSILON"), cad.indexOf("const mix =")).replaceAll("export ", "")
  + cad.slice(cad.indexOf("function canvasShows("), cad.indexOf("function showMeasurements("))
  + `
    const canvasLayers = new Set(["cut", "notches", "guides"]);
    let ignoredSegments;
    ({ microSegmentIds, canvasShows(items) {
      ignoredSegments = microSegmentIds(items);
      return items.filter(canvasShows).map(item => item.id);
    } })`);

test("canvas excludes collapsed segments from picking but keeps notches, their owners and short edges", () => {
  const micro = { type: "line", start: [20, 0], end: [20.000001, 0.0000000134] };
  const tiny = { type: "polyline", points: [micro.start, micro.end] };
  const items = [{ ...micro, id: "micro" }, { ...tiny, id: "tiny" }, { ...micro, id: "guide", reference: true },
    { ...micro, id: "short", end: [20.001, 0] }, { ...micro, id: "owner" },
    { ...micro, id: "notch", notch: true, parentId: "owner" }, { ...tiny, id: "arc", bulges: [1, 0] }];
  assert.deepEqual([...microSegmentIds(items)], ["micro", "tiny", "guide"]);
  assert.deepEqual(canvasShows(items), ["short", "owner", "notch", "arc"]);
});
