import io
import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from unittest.mock import Mock, patch

import ezdxf

from server import PlotterState, RequestError, RollRun, drawing_key
from workspace import WorkspaceStore


def square(x, y, size=83):
    return {"layer": "Cut", "closed": True,
            "points": [[x, y], [x + size, y], [x + size, y + size], [x, y + size]]}


def span(points, axis=1):
    values = [point[axis] for point in points]
    return max(values) - min(values)


class MachineCompensationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = WorkspaceStore(Path(directory.name) / "workspace.json")
        outline = square(20, 30)
        self.draft = {
            "source": {"filename": "marks.dxf", "warnings": []},
            "paths": [outline, {"layer": "Marks", "closed": False, "notch": True, "points": [[50, 27], [50, 32]]}],
            "excluded": [], "view": {"zoom": 1, "focusX": 0, "focusY": 0, "grid": True},
            "optimization": {"route": False, "join": False, "routeApplied": False},
        }
        self.workspace.write(0, self.draft)
        self.profile = json.loads((Path(__file__).resolve().parents[1] / "research" /
                                   "machine-profile.example.json").read_text("utf-8"))
        self.controller = Mock(auto_run_readback=None)
        self.controller.upload_page_add.return_value = 0.12
        self.controller.upload_job.side_effect = lambda job, *args, **kwargs: {
            "jobReceipt": "receipt", "phase": "confirmed", "points": job.point_count, "commitSent": True,
        }
        self.controller.operate.return_value = {"sent": True}

    def state(self, distance=None, **modes):
        profile = deepcopy(self.profile)
        if distance is not None:
            profile["observedControllerConfiguration"]["sp4LeftCompensationMm"] = distance
        with patch("server.Controller", return_value=self.controller):
            return PlotterState(profile, self.workspace, Lock(), **modes)

    def export(self, state, plan_id, **options):
        _, contents = state.prepare_xiao(plan_id, **options)
        entities = ezdxf.read(io.StringIO(contents.decode("cp1251"))).modelspace()
        outline, = entities.query("LWPOLYLINE")
        self.assertTrue(outline.closed)
        return [list(point) for point in outline.get_points("xy")]

    def test_direct_preview_and_upload_use_compensated_sp4_and_dxf_uses_design(self):
        machine = self.state(1.5)
        job, filename = machine.current_drawing()
        plan = machine.cut_plan(job, filename, 0.12)
        self.assertEqual(machine.status()["machine"]["sp4LeftCompensationMm"], 1.5)
        self.assertEqual(plan["sp4LeftCompensationMm"], 1.5)
        self.assertTrue(plan["canUpload"], plan["issues"])
        machine.upload({"planId": plan["planId"], "autoRunOff": True})
        sent = self.controller.upload_job.call_args.args[0]
        points = [sent.vertex(i)[0] for i in range(1, sent.point_count + 1)]
        first, last = sent.path_end_indices
        self.assertAlmostEqual(span(points[:first]), 80.0)
        self.assertEqual(points[first:last], [(50.01, 27.01), (50.01, 32.01)])
        self.assertEqual(self.export(machine, plan["planId"]), job["paths"][0]["points"])
        self.assertEqual(self.workspace.read()["workspace"]["paths"], self.draft["paths"])
        machine.invalidate_loaded_plan(self.draft)
        self.assertIsNotNone(machine.loaded_plan)
        start = {"action": "range", "planId": plan["planId"], "jobReceipt": "receipt"}
        machine.operate(start)
        self.controller.operate.assert_called_once()
        machine.sp4_left_compensation_mm = -1.5
        with self.assertRaises(RequestError):
            machine.operate(start)
        self.controller.operate.assert_called_once()
        with self.assertRaises(RequestError):
            machine.prepare_xiao(plan["planId"])
        machine.invalidate_loaded_plan(self.draft)
        self.assertIsNone(machine.loaded_plan)

    def test_roll_key_and_nominal_shared_export_when_compensation_crosses_a_page_boundary(self):
        self.draft["paths"] = [square(2440, 50, 10), square(20, 80, 10)]
        self.workspace.write(1, self.draft)
        machine = self.state(-1.5, companion=True)
        central = self.state(-1.5, central=True)
        job, filename = machine.current_drawing()
        direct = machine.cut_plan(job, filename, 0.12)
        nominal = central.cut_plan(job, filename)
        self.assertEqual((direct["mode"], nominal["mode"]), ("roll", "single"))
        self.assertEqual(direct["exportPlanId"], nominal["exportPlanId"])
        for state, identity, shared in ((central, direct["exportPlanId"], True), (machine, direct["planId"], False)):
            _, contents = state.prepare_xiao(identity, shared_export=shared)
            doc = ezdxf.read(io.StringIO(contents.decode("cp1251")))
            self.assertEqual([[list(p) for p in entity.get_points("xy")] for entity in doc.modelspace()],
                             [path["points"] for path in job["paths"]])
        machine.roll = RollRun(direct["planId"], 1, 2, 1, 100, "advance", 1, material_advanced=True)
        advance = {"planId": direct["planId"], "page": 2}
        self.assertEqual(machine.advance_roll_material(advance, "control")["feedMm"], 100)
        machine.sp4_left_compensation_mm = 0
        with self.assertRaises(RequestError):
            machine.advance_roll_material(advance, "control")
        self.controller.move_x.assert_not_called()

    def test_zero_legacy_hash_and_distinct_offsets_on_real_hardware_only(self):
        states = [self.state(), self.state(0), self.state(1.5, demo=True), self.state(-1.5, central=True)]
        job, filename = states[0].current_drawing()
        legacy = "b1a0ca66d29b7706578efd337a59287f28fe73b365d0157df36d991b35cd6ac5"
        self.assertEqual(drawing_key(job, filename, 2500, 1650, 0.12), legacy)
        for state in states:
            plan = state.cut_plan(job, filename, 0.12)
            self.assertEqual(plan["planId"], legacy)
            self.assertEqual(plan["sp4LeftCompensationMm"], 0)
        left, right = self.state(1.5), self.state(-1.5)
        self.assertEqual(len({legacy, left.cut_plan(job, filename, 0.12)["planId"],
                              right.cut_plan(job, filename, 0.12)["planId"]}), 3)
        self.assertEqual(left.cut_plan(job, filename)["sp4LeftCompensationMm"], 0)
        self.controller.upload_page_add.return_value = None
        self.assertEqual(left.status()["machine"]["sp4LeftCompensationMm"], 0)
        unmarked = deepcopy(job)
        unmarked["paths"][1].pop("notch")
        self.assertNotEqual(left.direct_plan_key(job, filename, 0.12, roll=False),
                            left.direct_plan_key(unmarked, filename, 0.12, roll=False))

    def test_nominal_export_is_available_when_compensation_exceeds_the_working_field(self):
        self.draft["paths"] = [square(20, 0)]
        self.workspace.write(1, self.draft)
        machine = self.state(-1.5, companion=True)
        job, filename = machine.current_drawing()
        plan = machine.cut_plan(job, filename, 0.12)
        self.assertFalse(plan["canUpload"])
        self.assertTrue(plan["issues"])
        self.assertTrue(plan["canPrepareXiao"])
        self.assertEqual(self.export(machine, plan["planId"]), job["paths"][0]["points"])
        self.assertEqual(self.export(machine, plan["exportPlanId"], shared_export=True), job["paths"][0]["points"])
        with self.assertRaises(RequestError):
            machine.upload({"planId": plan["planId"], "autoRunOff": True})
        self.controller.upload_job.assert_not_called()

    def test_custom_pair_overrides_profile_in_upload_and_always_exports_nominal_geometry(self):
        pair = {"clockwiseMm": 0.75, "counterclockwiseMm": -2.25}
        self.draft["optimization"]["sp4Compensation"] = pair
        self.workspace.write(1, self.draft)
        for profile in (0, -3):
            with self.subTest(profile=profile):
                machine = self.state(profile)
                job, filename = machine.current_drawing()
                plan = machine.cut_plan(job, filename, 0.12)
                self.assertEqual((plan["sp4CompensationMode"], plan["sp4Compensation"]), ("custom", pair))
                self.assertTrue(plan["sp4CompensationApplied"] and plan["canUpload"])
                self.assertAlmostEqual(span(plan["pages"][0]["paths"][0]["points"]), 78.5)
                machine.upload({"planId": plan["planId"], "autoRunOff": True})
                sent = self.controller.upload_job.call_args.args[0]
                self.assertAlmostEqual(span([sent.vertex(i)[0] for i in range(1, 6)]), 78.5)
                self.assertEqual(self.export(machine, plan["planId"]), job["paths"][0]["points"])

    def test_auto_resolves_profile_for_real_hardware_and_default_for_demo_and_nominal(self):
        self.draft["optimization"]["sp4Compensation"] = None
        self.workspace.write(1, self.draft)
        real = self.state(2.25, companion=True)
        uncalibrated = self.state(0, companion=True)
        demo = self.state(4, demo=True)
        central = self.state(4, central=True)
        job, filename = real.current_drawing()
        self.assertIsNone(job["sp4Compensation"])
        plans = [state.cut_plan(job, filename, page_add) for state, page_add in
                 ((real, .12), (uncalibrated, .12), (demo, None), (central, None))]
        for plan, signed, applied, width in zip(plans, (2.25, 1.5, 1.5, 1.5), (True, True, True, False),
                                               (78.5, 80, 80, 83)):
            self.assertEqual(plan["sp4CompensationMode"], "auto")
            self.assertEqual(plan["sp4CompensationApplied"], applied)
            self.assertEqual(plan["sp4Compensation"], {"clockwiseMm": signed, "counterclockwiseMm": -signed})
            self.assertEqual(span(plan["pages"][0]["paths"][0]["points"]), width)
        self.assertNotEqual(plans[0]["planId"], plans[1]["planId"])
        self.assertEqual(plans[0]["exportPlanId"], plans[1]["exportPlanId"])
        self.assertEqual(plans[0]["exportPlanId"], plans[-1]["exportPlanId"])
        self.assertEqual(self.export(central, plans[0]["exportPlanId"], shared_export=True), job["paths"][0]["points"])
        real.sp4_left_compensation_mm = 1.25
        with self.assertRaises(RequestError):
            real.upload({"planId": plans[0]["planId"], "autoRunOff": True})
        self.controller.upload_job.assert_not_called()

    def test_invalid_custom_compensation_keeps_nominal_pass_for_recovery_and_dxf(self):
        self.draft["paths"] = [square(20, 30, 8)]
        self.draft["optimization"]["sp4Compensation"] = {"clockwiseMm": 1, "counterclockwiseMm": -5}
        self.workspace.write(1, self.draft)
        machine = self.state()
        job, filename = machine.current_drawing()
        plan = machine.cut_plan(job, filename, .12)
        self.assertFalse(plan["canUpload"])
        self.assertTrue(plan["canPrepareXiao"])
        self.assertFalse(plan["sp4CompensationApplied"])
        self.assertIn("убирает контур", plan["issues"][0]["message"])
        self.assertEqual(plan["pages"][0]["paths"][0]["points"], job["paths"][0]["points"])
        self.assertEqual(self.export(machine, plan["planId"]), job["paths"][0]["points"])
        with self.assertRaises(RequestError):
            machine.upload({"planId": plan["planId"], "autoRunOff": True})
        self.controller.upload_job.assert_not_called()

    def test_global_trim_switch_hash_overrides_old_skip_list(self):
        machine = self.state()
        job, filename = machine.current_drawing()
        job["materialWidthMm"] = 130
        off = {**job, "wasteTrimEnabled": False}
        on = {**job, "wasteTrimEnabled": True}
        plan_off = machine.cut_plan(off, filename, .12)
        plan_on = machine.cut_plan(on, filename, .12)
        self.assertNotEqual(plan_off["planId"], plan_on["planId"])
        self.assertEqual(plan_on["planId"], machine.cut_plan({**on, "skipTrimPasses": [1]}, filename, .12)["planId"])
        self.assertFalse(plan_off["pages"][0]["wasteTrim"]["paths"])
        self.assertTrue(plan_on["pages"][0]["wasteTrim"]["paths"])

    def test_real_machine_rejects_invalid_profile_on_startup(self):
        for value in (True, "1.5", float("inf"), float("nan"), -5.001, 5.001):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "SP4"):
                self.state(value)

    def test_real_direct_plan_checks_fragmented_perimeters_even_with_zero_offset(self):
        self.draft["paths"] = [
            {"layer": "Cut", "closed": False, "points": [[20, 20], [103, 20], [103, 103]]},
            {"layer": "Cut", "closed": False, "points": [[20, 20], [20, 103], [103, 103]]},
        ]
        self.workspace.write(1, self.draft)
        machine = self.state()
        job, filename = machine.current_drawing()
        preview = machine.cut_plan(job, filename, 0.12)
        self.assertFalse(preview["canUpload"])
        self.assertTrue(preview["canPrepareXiao"])
        self.assertIn("периметр", preview["issues"][0]["message"].lower())
        self.assertFalse(machine.cut_plan(job, filename)["issues"])
        self.assertFalse(self.state(1.5, demo=True).cut_plan(job, filename, 0.12)["issues"])
        _, contents = machine.prepare_xiao(preview["planId"])
        self.assertEqual(len(ezdxf.read(io.StringIO(contents.decode("cp1251"))).modelspace()), 2)
        with self.assertRaisesRegex(RequestError, "периметр"):
            machine.upload({"planId": preview["planId"], "autoRunOff": True})
        self.controller.upload_job.assert_not_called()


if __name__ == "__main__":
    unittest.main()
