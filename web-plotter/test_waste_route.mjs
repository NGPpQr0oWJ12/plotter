import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const scripts = name => readFileSync(new URL("./static/" + name, import.meta.url), "utf8");
const app = scripts("app.js");
const helpers = ["makeDrawingProgressModel", "snapshotRunPlan", "samePassTrimRange", "passTrimEnabled",
  "passTrimPlanStatus", "validSp4Compensation", "sameSp4Compensation", "sp4PlanUnsupported", "cutSettingsSnapshot"].map(name =>
  app.match(new RegExp(`^function ${name}\\([\\s\\S]*?^}`, "m"))[0]).join("\n");

test("trim is a separate final knife operation in simulation, time and live telemetry", () => {
  runInNewContext(`${scripts("simulation.js")}\n${helpers}
    const regular = {index: 0, points: [[0, 2], [5, 2]], closed: false};
    const trim = {operation: "wasteTrim", points: [[6, -30], [6, 1420]], closed: false};
    const page = {number: 1, startX: 0, feedAfterMm: 10, paths: [regular], pathEndIndices: [2],
      wasteTrim: {paths: [trim], pathEndIndices: [4]}};
    const plan = {pages: [page], estimatedWorkSeconds: 20, cutSpeedMmS: 2, travelSpeedMmS: 4, feedSpeedMmS: 10};
    function partProgressKey() { return 17; }
    const model = makeDrawingProgressModel(plan, [42]);
    assert.equal(model.total, 1);
    assert.equal(model.pathTotals.size, 1);
    const [part, waste] = model.pathsByPage.get(1);
    assert.equal(part.key, 17);
    assert.equal(waste.key, undefined);
    assert.equal(waste.end, 4);
    assert.equal(model.verticesByPage.get(1)[3], trim.points[0]);
    const sim = Object.create(CutSimulation.prototype);
    sim.buildTimeline(plan);
    assert.equal(sim.moves.at(-1).phase, "feed");
    assert.equal(sim.moves.at(-2).from, trim.points[0]);
    assert.equal(sim.moves.at(-2).to, trim.points[1]);
    assert.equal(sim.moves.at(-2).phase, "cut");
    assert.equal(sim.moves.at(-3).phase, "travel");
    assert.equal(sim.moves.at(-2).short, false);
    assert.equal(snapshotRunPlan(plan, 4).samples.at(-1), sim.workDuration);
  `, { assert });
});

test("global trim switch and manual ranges require confirmation on every relevant pass", () => {
  runInNewContext(`${helpers}
    const range = { minY: -10.25, maxY: 700.5 };
    const disabled = { enabled: false, paths: [] };
    const legacyCutSettings = null;
    let wasteTrimEnabled = true, wasteTrimRange = null;
    const passTrimRanges = [{ pass: 1, ...range }, { pass: 2, ...range }, { pass: 9, ...range }];
    const actual = { enabled: true, range };
    const plan = (first, second = actual, enabled = true) => ({ wasteTrimEnabled: enabled, pages: [
      { number: 1, wasteTrim: first }, { number: 2, wasteTrim: second },
    ] });
    assert.equal(passTrimPlanStatus(plan(actual)), null);
    assert.equal(passTrimPlanStatus(plan({ range })), "unsupported");
    assert.equal(passTrimPlanStatus(plan({ enabled: true })), "unsupported");
    assert.equal(passTrimPlanStatus(plan({ ...actual, range: { ...range, maxY: 700 } })), "unsupported");
    assert.equal(passTrimPlanStatus(plan(disabled)), "unsupported");
    assert.equal(passTrimPlanStatus(plan({ ...actual, range: null, requestedRange: range })), "invalid");
    assert.equal(passTrimPlanStatus(plan(actual, {})), "unsupported");

    wasteTrimRange = range;
    const commonPlan = { ...plan(actual), wasteTrimRange: range };
    commonPlan.pages.push({ number: 3, wasteTrim: actual });
    assert.equal(passTrimPlanStatus(commonPlan), null);
    assert.equal(passTrimPlanStatus({ ...commonPlan, wasteTrimRange: null }), "unsupported");
    assert.equal(passTrimPlanStatus({ ...commonPlan, pages: [...commonPlan.pages.slice(0, 2),
      { number: 3, wasteTrim: { enabled: true, range: null, requestedRange: range } }] }), "invalid");

    wasteTrimRange = null;
    wasteTrimEnabled = false;
    assert.equal(passTrimPlanStatus(plan(disabled, disabled, false)), null);
    assert.equal(passTrimPlanStatus(plan(disabled, disabled)), "unsupported");
    assert.equal(passTrimPlanStatus(plan(disabled, {}, false)), "unsupported");
    assert.equal(passTrimPlanStatus(plan(disabled, { ...disabled, paths: [{}] }, false)), "unsupported");
  `, { assert });
});

test("frozen legacy settings retain their plan identity", () => {
  runInNewContext(`${helpers}
    let legacyCutSettings = { legacyTrim: true, legacySp4: true, skipTrimPasses: [2] };
    const wasteTrimEnabled = false, passTrimRanges = [], sp4Compensation = null, wasteTrimRange = null;
    assert.equal(JSON.stringify(cutSettingsSnapshot()), '{"skipTrimPasses":[2]}');
    assert.equal(passTrimEnabled(1), true);
    assert.equal(passTrimEnabled(2), false);
    assert.equal(sp4PlanUnsupported({}), false);
    legacyCutSettings = null;
    assert.equal(JSON.stringify(cutSettingsSnapshot()), '{"wasteTrimEnabled":false,"sp4Compensation":null}');
    assert.equal(passTrimEnabled(1), false);
  `, { assert });
});

test("SP4 plans confirm the requested mode, values and direct route geometry", () => {
  runInNewContext(`${helpers}
    const legacyCutSettings = null;
    let sp4Compensation = null;
    const auto = { sp4CompensationMode: "auto", sp4Compensation: { clockwiseMm: 1.75, counterclockwiseMm: -1.75 },
      sp4CompensationApplied: true, canUpload: true };
    assert.equal(sp4PlanUnsupported(auto), false);
    assert.equal(sp4PlanUnsupported({ ...auto, sp4CompensationMode: "legacy" }), true);
    assert.equal(sp4PlanUnsupported({ ...auto, sp4Compensation: undefined }), true);
    assert.equal(sp4PlanUnsupported({ ...auto, sp4CompensationApplied: false }), true);
    assert.equal(sp4PlanUnsupported({ ...auto, sp4CompensationApplied: false, canUpload: false }), false);

    sp4Compensation = { clockwiseMm: 0, counterclockwiseMm: 0 };
    const custom = { ...auto, sp4CompensationMode: "custom", sp4Compensation, sp4CompensationApplied: false };
    assert.equal(sp4PlanUnsupported(custom), false);
    assert.equal(sp4PlanUnsupported({ ...custom, sp4CompensationMode: "auto" }), true);
    assert.equal(sp4PlanUnsupported({ ...custom, sp4Compensation: auto.sp4Compensation }), true);
  `, { assert });
});
