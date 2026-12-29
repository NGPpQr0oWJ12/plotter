import io
import json
import os
import re
import unittest
from base64 import b64encode
from contextlib import closing
from email.message import Message
from http import HTTPStatus
from http.client import HTTPConnection
from pathlib import Path
from secrets import randbelow, token_bytes
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import ezdxf
from PIL import Image

from controller import ControllerError
from cut_journal import CutJournal
from server import (CompanionWorkspace, CutProgress, PlotterServer, RequestError, RollRun, drawing_key, load_designer_pin,
                    load_registry_trash_pin, registry_trash_pin_digest)
from workspace import WorkspaceConflict, WorkspaceStore

EXAMPLE_PROFILE = Path(__file__).resolve().parent.parent / "research" / "machine-profile.example.json"


def fixture_pin_pair():
    value = randbelow(10_000)
    return f"{value:04d}", f"{(value + 1) % 10_000:04d}"


def drawing():
    return {
        "source": {"filename": "Лекало.dxf", "warnings": []},
        "paths": [
            {"layer": "Разметка", "closed": False, "points": [[20, 30], [30, 40]]},
            {"layer": "Крой", "closed": True,
             "points": [[40, 50], [60, 50], [60, 70], [40, 50], [40, 50]]},
            {"layer": "Исключён", "closed": False, "points": [[100, 120], [150, 170]]},
        ],
        "excluded": [2],
        "view": {"zoom": 1, "focusX": 0, "focusY": 0, "grid": True},
        "optimization": {"route": True, "join": True},
    }


class ServerFlowTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.controller = Mock()
        self.controller.upload_page_add.return_value = 0.12
        self.controller.upload_job.side_effect = self.acknowledge_transfer
        self.controller.operate.return_value = {"sent": True}
        self.controller.actuator_snapshot.return_value = {
            "epoch": "test-epoch", "revision": 0, "clampLowered": None, "vacuumEnabled": None,
        }
        self.controller.upload_uncertain = False
        self.controller.upload_in_progress = False
        with patch("server.Controller", return_value=self.controller):
            self.server = PlotterServer(0, Path(self.directory.name) / "workspace.json", profile_path=EXAMPLE_PROFILE)
        self.worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.worker.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.worker.join()
        self.server.server_close()

    @staticmethod
    def acknowledge_transfer(job, finish, page_add, **kwargs):
        return {"uploaded": True, "phase": "confirmed", "commitSent": True,
                "points": job.point_count, "jobReceipt": "fake-receipt", "baselineEvent": {"code": 5}}

    def request(self, path, data, expected=HTTPStatus.OK, *, headers=None):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request("POST", path, json.dumps(data).encode("utf-8"),
                           {"Content-Type": "application/json", **(headers or {})})
            response = client.getresponse()
            payload = json.loads(response.read())
        self.assertEqual(response.status, expected, payload)
        return payload

    def publish_demo_material(self, name, length=60):
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": name, "entities": [
            {"id": "outline", "type": "polyline", "layer": "0", "closed": True,
             "points": [[0, 0], [length, 0], [length, 20], [0, 20]]}]})
        order = self.request("/api/orders", {"action": "save", "number": name})
        order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"], "orderRevision": order["revision"],
                                             "name": "Ткань", "widthMm": 1380,
                                             "members": [{"id": part["id"], "quantity": 1}]})
        self.request("/api/orders", {"action": "publish", "id": order["id"], "revision": order["revision"]})
        return order["cutId"]

    def scoped_demo_request(self, cut_id, path, data, expected=HTTPStatus.OK):
        return self.request("/demo/api/" + path, data, expected, headers={"X-Plotter-Demo-Cut": cut_id})

    def test_scoped_demo_cuts_can_run_independently_with_private_state_and_existing_save_guards(self):
        first = self.publish_demo_material("Длинный", 3150)
        second = self.publish_demo_material("Короткий")
        self.controller.reset_mock()
        clock = [100.]

        def start(cut_id):
            select = self.scoped_demo_request(cut_id, "cut-context", {"action": "select", "cutId": cut_id})
            job, name = self.server.workspace_drawing(select["workspace"])
            job["cutContext"] = [cut_id, select["cutRevision"]]
            plan = self.scoped_demo_request(cut_id, "cut-plan", {"job": job, "filename": name})
            token = self.scoped_demo_request(cut_id, "control-session", {"action": "arm", "ready": True})["controlToken"]
            options = {"cutId": cut_id, "controlToken": token, "planId": plan["planId"], "advanceConfirmed": True}
            upload = self.scoped_demo_request(cut_id, "controller-upload", options)
            self.scoped_demo_request(cut_id, "controller-operation", {**options, "action": "cut", "jobVerified": True,
                                                                       "jobReceipt": upload["jobReceipt"]})
            return token

        with patch("demo_controller.monotonic", side_effect=lambda: clock[0]):
            token = start(first)
            clock[0] += 35
            pending = self.scoped_demo_request(first, "controller-live", {})
            self.assertEqual((pending["selectedCut"], pending["roll"]["state"], pending["roll"]["nextPage"]),
                             (first, "advance", 2))
            before = self.scoped_demo_request(second, "controller-live", {})
            self.assertIsNone(before["roll"])
            self.assertIsNone(before["cutProgress"])
            self.assertFalse(before["cutJournal"])
            self.scoped_demo_request(second, "controller-operation", {"action": "vacuum", "controlToken": token},
                                     HTTPStatus.BAD_REQUEST)
            self.scoped_demo_request(second, "cut-context", {"action": "select", "cutId": first}, HTTPStatus.CONFLICT)
            self.scoped_demo_request(first, "cut-context", {"action": "select", "cutId": None}, HTTPStatus.CONFLICT)
            self.scoped_demo_request(second, "controller-upload", {"cutId": first, "controlToken": token}, HTTPStatus.CONFLICT)
            self.scoped_demo_request(second, "controller-operation", {"action": "cut", "cutId": first}, HTTPStatus.CONFLICT)
            self.scoped_demo_request(first, "new-cut", {"revision": 0, "stopped": True}, HTTPStatus.CONFLICT)
            start(second)
            clock[0] += 35
            finished = self.scoped_demo_request(second, "controller-live", {})
            self.assertEqual((finished["selectedCut"], finished["cutProgress"]["state"]), (second, "completed"))
            resumed = self.scoped_demo_request(first, "cut-context", {"action": "select", "cutId": first})
            self.assertEqual(resumed["roll"], pending["roll"])
            self.assertEqual(resumed["cutProgress"]["pages"], pending["cutProgress"]["pages"])
            self.assertIsNone(self.request("/demo/api/controller-live", {})["selectedCut"])

            for material, expected in ((first, HTTPStatus.CONFLICT), (second, HTTPStatus.OK)):
                saved = self.server.production.workspace(material, "demo")
                with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
                    client.request("GET", f"/api/operator-workspace?mode=demo&cutId={material}")
                    response = client.getresponse()
                    view = json.loads(response.read())
                self.assertEqual(response.status, HTTPStatus.OK)
                self.assertNotIn("roll", view)
                self.assertEqual(view["revision"], saved["revision"])
                if material == second:
                    self.server.selected_cut, self.server.loaded_plan = second, ("real", "physical", 1)
                self.request("/api/operator-workspace", {"action": "save", "cutId": material, "mode": "demo",
                                                         "revision": saved["revision"], "workspace": saved["workspace"]}, expected)
        self.controller.upload_job.assert_not_called()
        self.controller.operate.assert_not_called()

    def test_scoped_demo_never_replaces_live_legacy_and_can_take_over_an_empty_selection(self):
        first = self.publish_demo_material("Прежний")
        second = self.publish_demo_material("Новый")
        self.request("/demo/api/cut-context", {"action": "select", "cutId": first})
        token = self.request("/demo/api/control-session", {"action": "arm", "ready": True})["controlToken"]
        conflict = self.scoped_demo_request(first, "cut-context", {"action": "select", "cutId": first}, HTTPStatus.CONFLICT)
        self.assertEqual(conflict["code"], "demo_legacy_cut")
        self.assertEqual(self.request("/demo/api/cut-context", {"action": "select", "cutId": first, "resumeOnly": True})["selectedCut"], first)
        self.request("/demo/api/cut-context", {"action": "select", "cutId": second, "resumeOnly": True}, HTTPStatus.CONFLICT)
        self.assertEqual(self.scoped_demo_request(second, "cut-context", {"action": "select", "cutId": second})["selectedCut"], second)
        duplicate = self.request("/demo/api/cut-context", {"action": "select", "cutId": second}, HTTPStatus.CONFLICT)
        self.assertEqual(duplicate["code"], "demo_cut_in_use")
        self.request("/demo/api/control-session", {"action": "disarm", "controlToken": token})
        self.assertEqual(self.scoped_demo_request(first, "cut-context", {"action": "select", "cutId": first})["selectedCut"], first)
        self.assertIsNone(self.server.demo.selected_cut)

    def test_reopen_cut_blocks_loaded_demo_then_detaches_only_its_idle_scope(self):
        target = self.publish_demo_material("Ткань")
        other = self.publish_demo_material("Подкладка")
        for cut_id in (target, other):
            self.scoped_demo_request(cut_id, "cut-context", {"action": "select", "cutId": cut_id})
        orders = self.server.production.orders()["orders"]
        order = next(item for item in orders if item["materials"][0]["id"] == target)
        request = {"action": "reopen-cut", "id": target, "orderId": order["id"], "orderRevision": order["revision"]}
        scope = self.server.demo_scopes[target].plotter
        scope.loaded_plan = ("demo", "plan", 1)
        error = self.request("/api/orders", request, HTTPStatus.CONFLICT)
        self.assertEqual(error["code"], "workspace_in_use")
        self.assertEqual(scope.selected_cut, target)

        self.controller.reset_mock()
        scope.loaded_plan = None
        reopened = self.request("/api/orders", request)
        self.assertTrue(reopened["published"])
        self.assertFalse(reopened["cuts"][0]["released"])
        self.assertIsNone(scope.selected_cut)
        self.assertEqual(self.server.demo_scopes[other].plotter.selected_cut, other)
        self.scoped_demo_request(target, "cut-context", {"action": "select", "cutId": target}, HTTPStatus.CONFLICT)
        self.assertEqual(self.controller.mock_calls, [])

    def test_scoped_demo_capacity_keeps_unfinished_and_does_not_cache_unknown_materials(self):
        first = self.publish_demo_material("Первый")
        second = self.publish_demo_material("Второй")
        self.scoped_demo_request("e" * 32, "controller-live", {}, HTTPStatus.NOT_FOUND)
        self.assertFalse(self.server.demo_scopes)
        with patch("server.DEMO_CUT_CAPACITY", 1):
            self.scoped_demo_request(first, "cut-context", {"action": "select", "cutId": first})
            state = self.server.demo_scopes[first].plotter
            state.loaded_plan = ("receipt", "plan", 1)
            self.scoped_demo_request(second, "cut-context", {"action": "select", "cutId": second}, HTTPStatus.CONFLICT)
            self.assertIs(self.server.demo_scopes[first].plotter, state)
            self.assertFalse(state.label_shutdown.is_set())
            state.loaded_plan = None
            self.scoped_demo_request(second, "cut-context", {"action": "select", "cutId": second})
            self.assertEqual(set(self.server.demo_scopes), {second})
            self.assertTrue(state.label_shutdown.is_set())

    def save(self, workspace, revision=0):
        return self.request("/api/workspace", {"revision": revision, "workspace": workspace})["revision"]

    def test_independent_part_correction_checks_revision_and_plotter_transfer_lock(self):
        original = drawing()
        revision = self.save(original)
        corrected = drawing()
        corrected["paths"][1]["points"][1] = [65, 50]
        data = {"revision": revision, "workspace": corrected, "partCorrection": True}
        with self.server.upload_lock:
            self.assertEqual(self.request("/api/workspace", data, HTTPStatus.CONFLICT),
                             {"error": "Дождитесь завершения передачи задания."})
        self.assertEqual(self.server.workspace.read()["revision"], revision)
        saved = self.request("/api/workspace", data)
        self.assertEqual(saved["workspace"], corrected)
        self.assertEqual(self.request("/api/workspace", data, HTTPStatus.CONFLICT),
                         {"error": "Рабочая область изменилась в другой вкладке. Обновите страницу.",
                          "code": "workspace_revision_conflict"})
        self.assertEqual(self.server.workspace.read(), saved)

    def test_kit_layout_and_registry_move_through_production_api(self):
        folder = self.request("/api/registry", {"action": "save", "kind": "folder", "name": "Комплекты"})
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Боковина", "entities": [
            {"id": "piece", "layer": "0", "type": "polyline", "closed": True,
             "points": [[0, 0], [40, 0], [40, 30], [0, 30]]},
        ]})
        kit = self.request("/api/registry", {"action": "save", "kind": "kit", "name": "Пара",
                                             "members": [{"id": part["id"], "quantity": 2}]})
        link = f"/api/registry?id={kit['id']}&mode=kit-layout&widthMm=1500&quantity=1"
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request("GET", link)
            response = client.getresponse()
            layout = json.loads(response.read())
            self.assertEqual(response.status, HTTPStatus.OK, layout)
        self.assertEqual((layout["name"], layout["widthMm"], layout["quantity"], layout["revision"]),
                         ("Пара", 1500, 1, 0))
        for path in layout["workspace"]["paths"]:
            path["points"] = [[x + path["partNumber"] * 50, y] for x, y in path["points"]]
        saved = self.request("/api/registry", {**layout, "action": "save-kit-layout"})
        self.assertTrue(saved["valid"])
        moved = self.request("/api/registry", {"action": "move", "id": kit["id"], "revision": kit["revision"],
                                               "parent": folder["id"]})
        self.assertEqual(moved["members"], kit["members"])
        renamed = self.request("/api/registry", {"action": "rename", "id": moved["id"], "revision": moved["revision"],
                                                 "name": "Новый комплект"})
        self.assertEqual((renamed["name"], renamed["parent"], renamed["members"]),
                         ("Новый комплект", folder["id"], kit["members"]))
        self.assertTrue(self.request("/api/registry", {**folder, "action": "delete"})["trashedAt"])
        self.assertEqual(self.server.production.registry(moved["id"])["members"], kit["members"])

    def test_order_product_drawing_is_inline_and_proxied_without_embedding_it_in_orders(self):
        with io.BytesIO() as output:
            Image.new("RGB", (40, 20), "navy").save(output, "PNG")
            binary = output.getvalue()
        image = {"name": "Изделие.png", "contentType": "image/png", "data": b64encode(binary).decode("ascii")}
        order = self.request("/api/orders", {"action": "save", "number": "Чертёж", "productDrawing": image})
        self.assertNotIn("data", order["productDrawing"])
        endpoint = f"/api/order-product-drawing?id={order['id']}"
        origin = f"http://127.0.0.1:{self.server.server_port}"
        bridge = CompanionWorkspace(Path(self.directory.name) / "photo-remote", origin)
        self.assertEqual(bridge.production_request(endpoint, image=True), (binary, "image/png"))
        with self.assertRaises(RequestError) as denied:
            bridge.production_request(endpoint + "&published=1", image=True)
        self.assertEqual(denied.exception.status, HTTPStatus.NOT_FOUND)

        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request("GET", endpoint)
            response = client.getresponse()
            self.assertEqual(response.status, HTTPStatus.OK)
            self.assertEqual(response.getheader("Content-Type"), "image/png")
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertIsNone(response.getheader("Content-Disposition"))
            self.assertEqual(response.read(), binary)
        cleared = self.request("/api/orders", {"action": "update-meta", "id": order["id"], "revision": order["revision"],
                                               "productDrawing": None})
        self.assertNotIn("productDrawing", cleared)
        with self.assertRaises(RequestError) as missing:
            bridge.production_request(endpoint, image=True)
        self.assertEqual(missing.exception.status, HTTPStatus.NOT_FOUND)

    def test_style_two_sewing_map_embeds_the_order_product_drawing(self):
        with io.BytesIO() as output:
            Image.new("RGB", (40, 20), "navy").save(output, "PNG")
            image = {"name": "Изделие.png", "contentType": "image/png", "data": b64encode(output.getvalue()).decode("ascii")}
        order = self.request("/api/orders", {"action": "save", "number": "Фото изделия", "productDrawing": image})
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Деталь", "entities": [{
            "id": "outline", "type": "polyline", "layer": "0", "closed": True, "points": [[0, 0], [50, 0], [50, 30], [0, 30]],
        }]})
        order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"], "orderRevision": order["revision"],
                                             "name": "Ткань", "widthMm": 1500, "members": [{"id": part["id"], "quantity": 1}]})

        def download(query, expected=HTTPStatus.OK):
            with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
                client.request("GET", "/api/sewing-map.pdf?" + query)
                response = client.getresponse()
                contents = response.read()
            self.assertEqual(response.status, expected, contents[:1024] if response.status != expected else None)
            return contents

        whole = f"mode=preview&orderId={order['id']}"
        cut = f"mode=preview&cutId={order['cutId']}"
        for query in (whole, cut):
            pdf = download(query + "&style=2")
            self.assertTrue(pdf.startswith(b"%PDF-"))
            self.assertIn(b"/Subtype /Image", pdf)
        self.assertNotIn(b"/Subtype /Image", download(whole + "&style=1"))

    def test_cad_clipboard_only_imports_native_selection_for_local_origin(self):
        endpoint = "/api/cad/clipboard"
        headers = {"Origin": f"http://127.0.0.1:{self.server.server_port}"}
        with patch("server.read_autocad_clipboard", return_value=None) as read, patch("server.import_design") as convert:
            self.request(endpoint, {}, HTTPStatus.FORBIDDEN)
            self.request(endpoint, {}, HTTPStatus.FORBIDDEN, headers={"Origin": "https://example.invalid"})
            self.request(endpoint, {"filename": "drawing.dwg"}, HTTPStatus.FORBIDDEN, headers=headers)
            self.request("/demo" + endpoint, {}, HTTPStatus.FORBIDDEN, headers=headers)
            with patch.object(self.server, "central_mode", True):
                self.request(endpoint, {}, HTTPStatus.FORBIDDEN, headers=headers)
            read.assert_not_called()
            result = self.request(endpoint, {}, HTTPStatus.BAD_REQUEST, headers=headers)
            self.assertIn("AutoCAD", result["error"])
            convert.assert_not_called()
            read.return_value = b"AC1032-test"
            convert.return_value = {"entities": [{"type": "line"}]}
            self.assertEqual(self.request(endpoint, {}, headers=headers), convert.return_value)
            convert.assert_called_once_with(read.return_value, "clipboard.dwg")

    def test_drawing_parts_api_lists_saved_parts_before_and_after_source_drawing_save(self):
        draft_key = "c" * 32
        entities = [{"id": "outline", "layer": "0", "type": "polyline", "closed": True,
                     "points": [[0, 0], [40, 0], [40, 30], [0, 30]]}]
        base = {"action": "save", "entities": entities, "sourceDrawingKey": draft_key}
        part = self.request("/api/registry", {**base, "kind": "part", "name": "Деталь",
                                             "sourceEntityIds": ["outline"]})
        self.assertEqual(part["sourceEntityIds"], ["outline"])

        def linked(query):
            with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
                client.request("GET", f"/api/registry?mode=drawing-parts&{query}")
                response = client.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, HTTPStatus.OK, result)
                return result["entries"]

        draft_entries = linked(f"sourceDrawingKey={draft_key}")
        self.assertEqual([(entry["id"], entry["sourceEntityIds"]) for entry in draft_entries], [(part["id"], ["outline"])])
        drawing = self.request("/api/registry", {**base, "kind": "drawing", "name": "Исходник"})
        self.assertEqual(linked(f"id={drawing['id']}"), draft_entries)
        self.request("/api/registry", {**part, "action": "trash"})
        self.assertEqual(linked(f"id={drawing['id']}"), [])

    def test_drawing_sync_previews_then_repacks_colliding_kit_copies(self):
        entity = {"id": "panel", "layer": "0", "type": "polyline", "closed": True,
                  "points": [[0, 0], [40, 0], [40, 30], [0, 30]]}
        base = {"action": "save", "entities": [entity], "sourceDrawingKey": "d" * 32}
        drawing = self.request("/api/registry", {**base, "kind": "drawing", "name": "Источник"})
        part = self.request("/api/registry", {**base, "kind": "part", "name": "Деталь", "sourceEntityIds": ["panel"]})
        kit = self.server.production.save_registry({"kind": "kit", "name": "Комплект",
                                                    "members": [{"id": part["id"], "quantity": 2}]})
        draft = self.server.production.kit_layout(kit["id"], 1390, 1)
        for path in draft["workspace"]["paths"]:
            path["points"] = [[x + 50 * path["partNumber"], y + 20] for x, y in path["points"]]
        self.request("/api/registry", {**draft, "action": "save-kit-layout"})
        drawing["entities"][0]["points"][1][0] = 100
        drawing["entities"][0]["points"][2][0] = 100
        updates = self.request("/api/registry", {**drawing, "action": "drawing-updates"})["entries"]
        self.assertEqual([update["id"] for update in updates], [part["id"]])
        result = self.request("/api/registry", {**drawing, "action": "save", "updateParts": updates, "repack": True})
        self.assertEqual(result["sync"], {"parts": 1, "layouts": 1, "repacked": 1, "review": []})
        updated = self.server.production.kit_layout(kit["id"], 1390, 1)
        self.assertTrue(updated["valid"])
        self.server.verify_production_layout(updated["workspace"], 1390)

    def test_cutting_map_download_requires_current_saved_one_kit_layout(self):
        contour = {"id": "outline", "layer": "0", "type": "polyline", "closed": True,
                   "points": [[0, 0], [400, 0], [400, 300], [0, 300]]}
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Боковина",
                                             "entities": [contour]})
        kit = self.request("/api/registry", {"action": "save", "kind": "kit", "name": "Комплект",
                                            "members": [{"id": part["id"], "quantity": 2}]})
        endpoint = f"/api/kit-cutting-map.pdf?id={kit['id']}&widthMm=1500"

        def export(url=endpoint):
            with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
                client.request("GET", url)
                response = client.getresponse()
                return response.status, response.headers, response.read()

        def store_layout(quantity):
            layout = self.server.production.kit_layout(kit["id"], 1500, quantity)
            for path in layout["workspace"]["paths"]:
                path["points"] = [[x + path["partNumber"] * 450, y + 30] for x, y in path["points"]]
            return self.request("/api/registry", {**layout, "action": "save-kit-layout"})

        self.assertEqual(export()[0], HTTPStatus.CONFLICT)
        store_layout(2)
        self.assertEqual(export()[0], HTTPStatus.CONFLICT)
        first = store_layout(1)
        status, headers, pdf = export(f"{endpoint}&revision={first['revision']}")
        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(headers["Content-Type"], "application/pdf")
        self.assertIn("attachment; filename=kit-cutting-map.pdf", headers["Content-Disposition"])
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertEqual(export(endpoint.replace("1500", "1400"))[0], HTTPStatus.CONFLICT)
        self.assertEqual(export(endpoint + "&quantity=2")[0], HTTPStatus.BAD_REQUEST)
        second = store_layout(1)
        self.assertGreater(second["revision"], first["revision"])
        self.assertEqual(export(f"{endpoint}&revision={first['revision']}")[0], HTTPStatus.CONFLICT)

        self.request("/api/registry", {**part, "action": "save",
                    "entities": [{**contour, "points": [[0, 0], [420, 0], [420, 300], [0, 300]]}]})
        self.assertEqual(export()[0], HTTPStatus.CONFLICT)

    def test_private_cad_content_never_reaches_geometry_documents_or_labels(self):
        from sewing_pdf import render_kit_cutting_pdf, render_sewing_pdf

        private = ("CAD_PRIVATE_NOTE", "STAMP_EMPLOYEE_PRIVATE", "STAMP_DESIGNER_PRIVATE")
        legend = {"developer": "Разработчик", "comments": "PUBLIC_COMMENT",
                  "employeeComments": private[1], "designerComments": private[2]}
        contour = {"id": "outline", "layer": "0", "type": "polyline", "closed": True,
                   "points": [[0, 0], [400, 0], [400, 300], [0, 300]]}
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Боковина",
                                             "entities": [contour], "partLegend": legend, "cadAnnotations": [
                                                 {"id": "annotation", "kind": "text", "text": private[0], "position": [200, 40]},
                                             ]})
        kit = self.request("/api/registry", {"action": "save", "kind": "kit", "name": "Комплект",
                                             "members": [{"id": part["id"], "quantity": 1}]})
        layout = self.server.production.kit_layout(kit["id"], 1500, 1)
        self.request("/api/registry", {**layout, "action": "save-kit-layout"})

        def file_response(path, payload=None):
            with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
                if payload is None:
                    client.request("GET", path)
                else:
                    client.request("POST", path, json.dumps(payload).encode(), {"Content-Type": "application/json"})
                response = client.getresponse()
                contents = response.read()
            self.assertEqual(response.status, HTTPStatus.OK)
            for token in private:
                self.assertNotIn(token.encode(), contents)
            return contents

        self.assertIn(b"PUBLIC_COMMENT", file_response(f"/api/part-preview.svg?id={part['id']}"))
        with (patch("sewing_pdf.render_sewing_pdf", wraps=render_sewing_pdf) as sew,
              patch("sewing_pdf.render_kit_cutting_pdf", wraps=render_kit_cutting_pdf) as cutting):
            self.assertTrue(file_response(f"/api/sewing-map.pdf?kitId={kit['id']}").startswith(b"%PDF-"))
            self.assertTrue(file_response(f"/api/kit-cutting-map.pdf?id={kit['id']}&widthMm=1500").startswith(b"%PDF-"))
        for renderer in (sew, cutting):
            sheet, = renderer.call_args.args[1]
            self.assertEqual(sheet["partLegend"], {field: part["partLegend"][field] for field in ("developer", "date", "comments")})
            self.assertNotIn("cadAnnotations", sheet)

        paths = self.server.production.collect([{"id": part["id"], "quantity": 1}])["paths"]
        plan = self.request("/api/cut-plan", {"job": {"paths": paths}, "filename": "cut.dxf"})
        for token in private:
            self.assertNotIn(token, json.dumps(plan))
        dxf = file_response("/api/export", {"job": {"paths": paths}, "filename": "cut.dxf"})
        entity, = ezdxf.read(io.StringIO(dxf.decode("cp1251"))).modelspace()
        self.assertEqual(entity.dxftype(), "LWPOLYLINE")
        order = self.request("/api/orders", {"action": "save", "number": "Тест"})
        order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"], "orderRevision": order["revision"],
                                             "name": "Ткань", "widthMm": 1500, "members": [{"id": part["id"], "quantity": 1}]})
        self.request("/api/orders", {"action": "publish", "id": order["id"], "revision": order["revision"]})
        bundle = self.request("/api/label-source", {"cutId": order["cutId"], "mode": "operator"})
        self.assertEqual(bundle["parts"]["1"]["comment"], "PUBLIC_COMMENT")
        for token in private:
            self.assertNotIn(token, json.dumps(bundle))

    def test_part_pair_snapshot_is_shared_by_operator_pdf_and_label_source(self):
        from sewing_pdf import render_sewing_pdf

        contour = {"id": "outline", "type": "polyline", "layer": "0", "closed": True,
                   "points": [[0, 0], [60, 0], [60, 40], [0, 40]]}
        front, side = [self.request("/api/registry", {"action": "save", "kind": "part", "name": title,
                                                      "entities": [contour]}) for title in ("Перед", "Боковина")]
        self.request("/api/registry", {"action": "part-pairs", "id": front["id"], "add": [side["id"]]})
        order = self.request("/api/orders", {"action": "save", "number": "42"})
        cuts = []
        for fabric, part in (("Велюр", front), ("Лён", side)):
            order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"],
                                 "orderRevision": order["revision"], "name": fabric, "widthMm": 1380,
                                 "members": [{"id": part["id"], "quantity": 1}]})
            cuts.append(order["cutId"])
        issued = self.request("/api/orders", {"action": "publish", "id": order["id"], "revision": order["revision"]})
        self.request("/api/registry", {"action": "part-pairs", "id": side["id"], "remove": [front["id"]]})

        def file_response(path, data=None):
            with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
                if data is None:
                    client.request("GET", path)
                else:
                    client.request("POST", path, json.dumps(data).encode(), {"Content-Type": "application/json"})
                response = client.getresponse()
                contents = response.read()
            self.assertEqual(response.status, HTTPStatus.OK, contents[:200])
            return contents

        expected = [{"id": side["id"], "name": side["name"], "locations": [{"fabric": "Лён", "number": "1"}],
                     "outside": False}]
        workspace = json.loads(file_response(f"/api/operator-workspace?mode=operator&cutId={cuts[0]}"))
        self.assertEqual(workspace["partPairs"]["1"], expected)
        label_request = {"cutId": cuts[0], "mode": "operator"}
        self.assertEqual(self.request("/api/label-source", label_request)["parts"]["1"]["pairedParts"], expected)
        with patch("sewing_pdf.render_sewing_pdf", wraps=render_sewing_pdf) as render:
            file_response(f"/api/sewing-map.pdf?orderId={order['id']}&mode=operator&style=2")
            sheets = render.call_args.args[1]
            self.assertEqual(next(sheet for sheet in sheets if sheet["name"] == front["name"])["pairedParts"], expected)
        label = file_response("/api/labels-pdf", {"cutId": cuts[0], "key": "1"})
        self.assertEqual(len(re.findall(rb"/Type\s+/Page\b", label)), 1)
        draft = self.request("/api/orders", {"action": "reopen", "id": order["id"], "revision": issued["revision"]})
        self.request("/api/orders", {"action": "publish", "id": order["id"], "revision": draft["revision"]})
        self.assertEqual(self.request("/api/label-source", label_request)["parts"]["1"]["pairedParts"], [])
        self.controller.operate.assert_not_called()

    def test_registry_selection_routes_move_and_trash_multiple_entries(self):
        first, second, destination = [self.request("/api/registry", {"action": "save", "kind": "folder", "name": title})
                                      for title in ("Первая", "Вторая", "Назначение")]
        moved = self.request("/api/registry", {"action": "move-selection", "entries": [first, second],
                                                "parent": destination["id"]})["entries"]
        self.assertEqual([entry["parent"] for entry in moved], [destination["id"], destination["id"]])
        copied = self.request("/api/registry", {"action": "copy-selection", "entries": moved, "parent": None})["entries"]
        self.assertEqual([(entry["name"], entry["parent"], entry["revision"]) for entry in copied],
                         [(first["name"], None, 1), (second["name"], None, 1)])
        self.assertTrue({entry["id"] for entry in moved}.isdisjoint(entry["id"] for entry in copied))
        trashed = self.request("/api/registry", {"action": "trash-selection", "entries": moved})["entries"]
        self.assertEqual([entry["id"] for entry in trashed], [first["id"], second["id"]])
        self.assertTrue(all(entry["trashedAt"] for entry in trashed))

    def test_registry_trash_requires_pin_only_to_delete_permanently(self):
        pin, wrong = fixture_pin_pair()
        salt = b"fixture-pin-salt"
        self.server.registry_trash_pin = (salt, registry_trash_pin_digest(pin, salt))
        folder = self.request("/api/registry", {"action": "save", "kind": "folder", "name": "Каталог"})
        trashed = self.request("/api/registry", {**folder, "action": "trash"})
        self.assertTrue(trashed["trashedAt"])
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request("GET", "/api/registry?mode=trash")
            response = client.getresponse()
            trash = json.loads(response.read())
            self.assertEqual(response.status, HTTPStatus.OK)
        self.assertEqual([entry["id"] for entry in trash["entries"]], [folder["id"]])
        self.request("/api/registry", {**trashed, "action": "purge-trash"}, HTTPStatus.FORBIDDEN)
        self.request("/api/registry", {"action": "empty-trash", "pin": wrong}, HTTPStatus.FORBIDDEN)
        restored = self.request("/api/registry", {**trashed, "action": "restore-trash"})
        self.assertEqual(restored["id"], folder["id"])
        trashed = self.request("/api/registry", {**restored, "action": "trash"})
        purged = self.request("/api/registry", {**trashed, "action": "purge-trash", "pin": pin})
        self.assertTrue(purged["deleted"])
        self.assertEqual(self.request("/api/registry", {"action": "empty-trash", "pin": pin})["deleted"], 0)

    def test_designer_access_validates_pin_and_rejects_forged_or_expired_tokens(self):
        endpoint = "/api/designer-access"
        pin, wrong = fixture_pin_pair()
        salt = token_bytes(16)
        self.server.designer_pin_configured = False
        self.server.registry_trash_pin = None
        self.request(endpoint, {"action": "enter", "pin": pin}, HTTPStatus.SERVICE_UNAVAILABLE)
        self.server.registry_trash_pin = (salt, registry_trash_pin_digest(pin, salt))
        with patch("server.monotonic", return_value=1000):
            self.request(endpoint, {"action": "enter"}, HTTPStatus.BAD_REQUEST)
            self.request(endpoint, {"action": "enter", "pin": wrong}, HTTPStatus.FORBIDDEN)
            token = self.request(endpoint, {"action": "enter", "pin": pin})["token"]
            self.assertEqual(self.request(endpoint, {"action": "check", "token": token}), {"allowed": True})
            forged = token[:-1] + ("1" if token[-1] == "0" else "0")
            self.request(endpoint, {"action": "check", "token": forged}, HTTPStatus.UNAUTHORIZED)
        with patch("server.monotonic", return_value=1000 + 12 * 60 * 60):
            self.request(endpoint, {"action": "check", "token": token}, HTTPStatus.UNAUTHORIZED)
        folder = self.request("/api/registry", {"action": "save", "kind": "folder", "name": "Реестр"})
        self.assertEqual(folder["name"], "Реестр")

    def test_cad_developer_directory_requires_designer_token_and_accepts_companion_requests(self):
        endpoint = "/api/cad-developers"
        pin, _ = fixture_pin_pair()
        salt = token_bytes(16)
        self.server.designer_pin_configured = False
        self.server.registry_trash_pin = (salt, registry_trash_pin_digest(pin, salt))
        bridge = CompanionWorkspace(Path(self.directory.name) / "remote", f"http://127.0.0.1:{self.server.server_port}")
        change = {"action": "remember", "name": "Анна"}
        self.request(endpoint, change, HTTPStatus.UNAUTHORIZED)
        with self.assertRaises(RequestError) as rejected:
            bridge.production_request(endpoint)
        self.assertEqual(rejected.exception.status, HTTPStatus.UNAUTHORIZED)
        with patch("server.monotonic", return_value=1000):
            token = self.request("/api/designer-access", {"action": "enter", "pin": pin})["token"]
            authorization = "Bearer " + token
            self.assertEqual(bridge.production_request(endpoint, authorization=authorization),
                             {"names": [], "defaultName": ""})
            self.assertEqual(bridge.production_request(endpoint, change, authorization=authorization),
                             {"names": ["Анна"], "defaultName": ""})
            self.assertEqual(self.request(endpoint, {"action": "set-default", "name": "АННА"},
                                          headers={"Authorization": authorization}),
                             {"names": ["Анна"], "defaultName": "Анна"})
        with patch("server.monotonic", return_value=1000 + 12 * 60 * 60):
            with self.assertRaises(RequestError) as expired:
                bridge.production_request(endpoint, authorization=authorization)
            self.assertEqual(expired.exception.status, HTTPStatus.UNAUTHORIZED)

    def test_designer_pin_attempt_limit_expires(self):
        endpoint = "/api/designer-access"
        self.server.designer_pin_configured = False
        self.server.registry_trash_pin = (b"fixture-salt", b"test-digest")
        pin = {"action": "enter", "pin": fixture_pin_pair()[0]}
        with patch("server.registry_pin_matches", return_value=False) as verify:
            with patch("server.monotonic", return_value=1000):
                for _ in range(8):
                    self.request(endpoint, pin, HTTPStatus.FORBIDDEN)
                self.request(endpoint, pin, HTTPStatus.TOO_MANY_REQUESTS)
            self.assertEqual(verify.call_count, 8)
            with patch("server.monotonic", return_value=1030):
                self.request(endpoint, pin, HTTPStatus.FORBIDDEN)
            self.assertEqual(verify.call_count, 9)

    def test_explicit_designer_pin_is_separate_and_invalid_config_fails_closed(self):
        designer, trash = fixture_pin_pair()
        variables = {}
        for variable, pin in (("PLOTTER_DESIGNER_PIN_HASH", designer), ("PLOTTER_REGISTRY_TRASH_PIN_HASH", trash)):
            salt = token_bytes(16)
            variables[variable] = f"{salt.hex()}:{registry_trash_pin_digest(pin, salt).hex()}"
        with patch.dict(os.environ, variables):
            self.server.designer_pin_configured, self.server.designer_pin = load_designer_pin()
            self.server.registry_trash_pin = load_registry_trash_pin()
        enter, registry = "/api/designer-access", "/api/registry"
        self.assertTrue(self.request(enter, {"action": "enter", "pin": designer})["token"])
        self.request(enter, {"action": "enter", "pin": trash}, HTTPStatus.FORBIDDEN)
        self.request(registry, {"action": "empty-trash", "pin": designer}, HTTPStatus.FORBIDDEN)
        self.assertEqual(self.request(registry, {"action": "empty-trash", "pin": trash})["deleted"], 0)
        with patch.dict(os.environ, {"PLOTTER_DESIGNER_PIN_HASH": ""}):
            self.server.designer_pin_configured, self.server.designer_pin = load_designer_pin()
        self.request(enter, {"action": "enter", "pin": trash}, HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(self.request(registry, {"action": "empty-trash", "pin": trash})["deleted"], 0)

    def test_windows_designer_pin_file_distinguishes_absent_from_invalid(self):
        with patch("server.os") as system, patch("server.DESIGNER_PIN_PATH") as path:
            system.name, system.environ = "nt", {}
            path.read_text.side_effect = FileNotFoundError
            self.assertEqual(load_designer_pin(), (False, None))
            path.read_text.side_effect = PermissionError
            self.assertEqual(load_designer_pin(), (True, None))
            path.read_text.side_effect = None
            path.read_text.return_value = "bad setting"
            self.assertEqual(load_designer_pin(), (True, None))

    def test_local_companion_serves_ui_and_only_allows_same_origin_mutations(self):
        with patch("server.Controller", return_value=self.controller), patch("server.ssl.create_default_context"), \
                PlotterServer(0, Path(self.directory.name) / "companion.json", profile_path=EXAMPLE_PROFILE,
                              companion_origin="https://plotter.example.invalid", central_ca=Path("cert.pem")) as companion:
            worker = Thread(target=companion.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker.start()
            host = f"127.0.0.1:{companion.server_port}"

            def request(method, path, expected, headers=None, body=None):
                with closing(HTTPConnection(host, timeout=5)) as connection:
                    connection.request(method, path, headers=headers or {}, body=body)
                    response = connection.getresponse()
                    self.assertEqual(response.status, expected)
                    self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
                    return response.read()

            try:
                request("GET", "/", HTTPStatus.OK, {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})
                request("GET", "/api/status", HTTPStatus.FORBIDDEN, {"Sec-Fetch-Site": "cross-site"})
                self.assertTrue(json.loads(request("GET", "/api/status", HTTPStatus.OK))["companionMode"])
                payload = json.dumps({"revision": 0, "workspace": drawing()})
                headers = {"Content-Type": "application/json"}
                request("POST", "/api/workspace", HTTPStatus.FORBIDDEN, headers, payload)
                headers["Origin"] = "http://" + host
                with patch("server.read_autocad_clipboard", return_value=b"AC1032-test") as read, \
                        patch.object(companion.workspace, "production_request", return_value={"entities": []}) as convert:
                    data = request("POST", "/api/cad/clipboard", HTTPStatus.OK, headers, "{}")
                    self.assertEqual(json.loads(data), convert.return_value)
                    convert.assert_called_once_with("/api/cad/import?filename=clipboard.dwg", raw=read.return_value)
                directory_path = "/api/cad-developers"
                auth = {"Authorization": "Bearer fixture-token"}
                directory = {"names": ["Анна"], "defaultName": "Анна"}
                update = {"action": "set-default", "name": "Анна"}
                with patch.object(companion.workspace, "production_request", return_value=directory) as fetch:
                    self.assertEqual(json.loads(request("GET", directory_path, HTTPStatus.OK, auth)), directory)
                    fetch.assert_called_once_with(directory_path, None, authorization=auth["Authorization"])
                    fetch.reset_mock()
                    self.assertEqual(json.loads(request("POST", directory_path, HTTPStatus.OK, {**headers, **auth},
                                                        json.dumps(update))), directory)
                    fetch.assert_called_once_with(directory_path, update, authorization=auth["Authorization"])
                with patch.object(companion.workspace, "write", return_value={"revision": 1, "workspace": drawing()}) as save:
                    request("POST", "/api/workspace", HTTPStatus.OK, headers, payload)
                    save.assert_called_once_with(0, drawing())
                    save.side_effect = WorkspaceConflict("shared revision advanced")
                    self.assertEqual(json.loads(request("POST", "/api/workspace", HTTPStatus.CONFLICT, headers, payload)),
                                     {"error": "shared revision advanced"})

                reopen = {"action": "reopen-cut", "id": "a" * 32, "orderId": "b" * 32, "orderRevision": 1}
                reopened = {"id": reopen["orderId"], "published": 1, "revision": 2,
                            "cuts": [{"id": reopen["id"], "released": False}]}
                with patch.object(companion.workspace, "production_request", return_value=reopened) as fetch:
                    response = request("POST", "/api/orders", HTTPStatus.OK, headers, json.dumps(reopen))
                    self.assertEqual(json.loads(response), reopened)
                    fetch.assert_called_once_with("/api/orders", reopen)

                companion.registry_trash_pin = None
                access_path = "/api/designer-access"
                with patch.object(companion.workspace.opener, "open") as open_central:
                    enter = {"action": "enter", "pin": fixture_pin_pair()[0]}
                    open_central.return_value = io.BytesIO(b'{"token":"central-token"}')
                    self.assertEqual(json.loads(request("POST", access_path, HTTPStatus.OK, headers, json.dumps(enter))),
                                     {"token": "central-token"})
                    forwarded = open_central.call_args.args[0]
                    self.assertEqual((forwarded.selector, json.loads(forwarded.data)), (access_path, enter))
                    for status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.TOO_MANY_REQUESTS,
                                   HTTPStatus.SERVICE_UNAVAILABLE):
                        open_central.side_effect = HTTPError("", status, status.phrase, {}, io.BytesIO(b'{"error":"central"}'))
                        result = request("POST", access_path, status, headers, json.dumps({"action": "check", "token": "expired"}))
                        self.assertEqual(json.loads(result), {"error": "central"})

                workspace_error = "Рабочая область изменилась в другой вкладке. Обновите страницу."
                record_error = "Запись изменилась в другой вкладке. Заново откройте её."
                revision_code = "workspace_revision_conflict"
                operator_save = {"action": "save", "mode": "operator", "cutId": "a" * 32, "revision": 0}
                cases = (
                    ("/api/workspace", json.loads(payload), {"error": workspace_error}, revision_code),
                    ("/api/operator-workspace", operator_save, {"error": record_error}, revision_code),
                    ("/api/operator-workspace", {**operator_save, "revision": None}, {"error": record_error}, None),
                    ("/api/orders", {"action": "save", "revision": 0}, {"error": record_error}, None),
                    ("/api/operator-workspace", operator_save, {"error": record_error, "code": "workspace_in_use"},
                     "workspace_in_use"),
                )
                with patch.object(companion.workspace.opener, "open") as open_central:
                    for path, body, error, code in cases:
                        with self.subTest(path=path, body=body, code=code):
                            open_central.side_effect = HTTPError("", 409, "Conflict", {},
                                                                 io.BytesIO(json.dumps(error).encode("utf-8")))
                            result = json.loads(request("POST", path, HTTPStatus.CONFLICT, headers, json.dumps(body)))
                            self.assertEqual(result, {"error": error["error"], **({"code": code} if code else {})})
                    companion.selected_cut = operator_save["cutId"]
                    with patch.object(companion, "owns_drawing", return_value=True):
                        result = json.loads(request("POST", "/api/operator-workspace", HTTPStatus.CONFLICT,
                                                    headers, json.dumps(operator_save)))
                    self.assertEqual(result, {"error": "Сначала освободите раскладку на плоттере.",
                                              "code": "workspace_in_use"})
                    self.assertEqual(open_central.call_count, len(cases))
                self.controller.operate.assert_not_called()
            finally:
                companion.shutdown()
                worker.join()

    @unittest.skipIf(os.name == "nt", "central workspaces use Linux file locking")
    def test_shared_export_remains_available_with_the_companion_cut_plan(self):
        origin = "https://plotter.example.invalid:8447"
        with PlotterServer(0, Path(self.directory.name) / "central.json",
                           profile_path=EXAMPLE_PROFILE, public_origin=origin) as central:
            central.workspace.write(0, drawing())
            job, filename = central.workspace_drawing(central.workspace.read()["workspace"])
            central_plan = central.cut_plan(job, filename)
            with patch("server.Controller", return_value=self.controller), \
                    PlotterServer(0, Path(self.directory.name) / "companion.json",
                                  profile_path=EXAMPLE_PROFILE, companion_origin=origin) as companion:
                linked_plan = companion.cut_plan(job, filename, self.controller.upload_page_add())
            self.assertNotEqual(central_plan["planId"], linked_plan["planId"])
            self.assertEqual(central_plan["exportPlanId"], linked_plan["exportPlanId"])
            _, contents = central.prepare_xiao(linked_plan["exportPlanId"], shared_export=True)
            self.assertTrue(contents)
            central.workspace.write(1, {**drawing(), "excluded": [0, 2]})
            with self.assertRaisesRegex(ValueError, "Сохранённая раскладка изменилась"):
                central.prepare_xiao(linked_plan["exportPlanId"], shared_export=True)

    @unittest.skipIf(os.name == "nt", "central workspaces use Linux file locking")
    def test_central_release_advertises_and_streams_the_local_installer(self):
        from server import APP_VERSION, COMPANION_INSTALLER, COMPANION_UPDATE

        directory = Path(self.directory.name)
        installer = directory / COMPANION_INSTALLER
        with PlotterServer(0, directory / "central.json", profile_path=EXAMPLE_PROFILE,
                           public_origin="https://plotter.example.invalid", companion_installer=installer) as central:
            worker = Thread(target=central.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker.start()
            try:
                with closing(HTTPConnection("127.0.0.1", central.server_port, timeout=5)) as connection:
                    connection.request("GET", "/api/release-notes")
                    self.assertFalse(json.loads(connection.getresponse().read())["companionDownload"])
                    connection.request("GET", "/api/companion-installer")
                    response = connection.getresponse()
                    self.assertEqual(response.status, HTTPStatus.NOT_FOUND)
                    response.read()

                    payload = b"MZ" + b"\0" * (512 * 1024)
                    installer.write_bytes(payload)
                    connection.request("GET", "/api/release-notes")
                    notes = json.loads(connection.getresponse().read())
                    self.assertTrue(notes["companionDownload"])
                    self.assertEqual(notes["version"], APP_VERSION)
                    connection.request("GET", "/api/companion-installer")
                    response = connection.getresponse()
                    self.assertEqual(response.status, HTTPStatus.OK)
                    self.assertEqual(response.getheader("Content-Type"), "application/octet-stream")
                    self.assertIn(COMPANION_INSTALLER, response.getheader("Content-Disposition"))
                    self.assertEqual(int(response.getheader("Content-Length")), len(payload))
                    self.assertEqual(response.read(), payload)
                    connection.request("GET", "/api/app-update")
                    self.assertTrue(json.loads(connection.getresponse().read())["companionDownload"])
                    connection.request("GET", "/api/companion-update")
                    response = connection.getresponse()
                    self.assertEqual(response.status, HTTPStatus.NOT_FOUND)
                    response.read()

                    manifest = {"version": APP_VERSION, "revision": 1, "size": 4, "digest": "a" * 64}
                    (directory / "companion-update.json").write_text(json.dumps(manifest), encoding="ascii")
                    (directory / COMPANION_UPDATE).write_bytes(b"PK12")
                    connection.request("GET", "/api/companion-update")
                    self.assertEqual(json.loads(connection.getresponse().read()), manifest)
                    connection.request("GET", "/api/companion-update.zip")
                    response = connection.getresponse()
                    self.assertEqual(response.getheader("Content-Type"), "application/zip")
                    self.assertEqual(response.read(), b"PK12")
            finally:
                central.shutdown()
                worker.join()

    def test_local_companion_streams_installer_from_configured_central_server(self):
        origin = "https://plotter.example.invalid"
        directory = Path(self.directory.name)
        with PlotterServer(0, directory / "companion.json", profile_path=EXAMPLE_PROFILE,
                           companion_origin=origin) as companion:
            companion.local_companion_ui = True
            payload = io.BytesIO(b"MZ-setup")
            payload.headers = Message()
            payload.headers["Content-Length"] = "8"
            filename = "Plotter-Companion-Setup-2.5.0-x64.exe"
            payload.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
            worker = Thread(target=companion.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            worker.start()
            try:
                with patch.object(companion.workspace.opener, "open", return_value=payload) as fetch:
                    with closing(HTTPConnection("127.0.0.1", companion.server_port, timeout=5)) as connection:
                        connection.request("GET", "/api/release-notes")
                        self.assertTrue(json.loads(connection.getresponse().read())["companionDownload"])
                        connection.request("GET", "/api/companion-installer")
                        response = connection.getresponse()
                        self.assertEqual(response.status, HTTPStatus.OK)
                        self.assertIn(filename, response.getheader("Content-Disposition"))
                        self.assertEqual(response.read(), b"MZ-setup")
                    fetch.assert_called_once_with(origin + "/api/companion-installer", timeout=20)
            finally:
                companion.shutdown()
                worker.join()

    def test_notches_are_identified_and_persisted_without_changing_cut_paths(self):
        document = ezdxf.new(units=ezdxf.units.MM)
        document.layers.new("Надсечки")
        model = document.modelspace()
        model.add_lwpolyline([(0, 0), (20, 0), (20, 20), (0, 20)], close=True)
        model.add_line((20.5, 5), (25.5, 5))
        model.add_line((6, 10), (11, 10))
        model.add_line((6, 0), (11, 0))
        model.add_line((30, 0), (30, 5), dxfattribs={"layer": "Надсечки"})
        file = Path(self.directory.name) / "notches.dxf"
        document.saveas(file)
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request("POST", "/api/import?filename=notches.dxf", file.read_bytes(),
                           {"Content-Type": "application/octet-stream"})
            response = client.getresponse()
            self.assertEqual(response.status, HTTPStatus.OK)
            imported = json.loads(response.read())["paths"]

        self.assertEqual([path["notch"] for path in imported], [False, True, False, False, True])
        paths = [{**path, "partNumber": 12} for path in imported]
        workspace = {**drawing(), "paths": paths, "excluded": [4]}
        self.save(workspace)
        self.assertEqual(self.server.workspace.read()["workspace"], workspace)
        cut = self.preview(workspace)
        self.assertEqual(len(cut["pages"][0]["paths"]), 4)
        self.assertEqual(cut["cutDistanceMm"], 95)

        legacy = [{key: value for key, value in path.items() if key != "notch"} for path in paths]
        parts = self.request("/api/nest-parts", {"paths": legacy})["parts"]
        self.assertEqual(parts, [{"number": 12, "indices": [0, 1, 2, 3, 4], "notchIndices": [1, 4]}])
        moved = [{**path, "points": [[x + 100, y] for x, y in path["points"]]} if index == 1 else path
                 for index, path in enumerate(paths)]
        self.assertEqual(self.request("/api/nest-parts", {"paths": moved})["parts"], parts)

    def test_close_contours_leaves_the_saved_draft_and_exclusions_intact(self):
        def contour(points):
            return {"layer": "Крой", "closed": False, "points": points, "partNumber": 1}

        paths = [contour([[0, 0], [20, 0]]), contour([[10, 3], [10, 8]]),
                 contour([[20, -5], [20, 0], [20, 10], [0, 10], [0, 0]])]
        workspace = {**drawing(), "paths": paths, "excluded": [1]}
        self.save(workspace)

        repaired = self.request("/api/close-contours", {"paths": paths, "excluded": [1]})

        self.assertEqual(repaired["closedCount"], 1)
        self.assertEqual(repaired["sources"], [[1], [2], [0, 2]])
        self.assertEqual(repaired["excluded"], [0])
        self.assertEqual(repaired["paths"][0], {**paths[1], "notch": False})
        self.assertTrue(repaired["paths"][1]["notch"])
        self.assertTrue(repaired["paths"][-1]["closed"])
        self.assertEqual(self.server.workspace.read()["workspace"], workspace)
        self.controller.operate.assert_not_called()

    def test_close_contours_bridges_a_small_gap_only_on_explicit_repair(self):
        outline = {"layer": "Крой", "closed": False, "partNumber": 4,
                   "points": [[10, 10], [110, 10], [110, 110], [10, 110], [10, 10.01153]]}
        notch = {"layer": "Крой", "closed": False, "partNumber": 4, "notch": False,
                 "points": [[10, 10], [5, 10]]}
        workspace = {**drawing(), "paths": [outline, notch], "excluded": []}
        self.save(workspace)
        plan = self.preview(workspace)
        self.assertEqual(plan["repairableContourCount"], 1)
        self.assertEqual(plan["material"]["openContourCount"], 1)

        repaired = self.request("/api/close-contours", {"paths": workspace["paths"]})

        self.assertEqual(repaired["closedCount"], 1)
        self.assertEqual(repaired["paths"], [{**outline, "closed": True, "notch": False}, {**notch, "notch": True}])
        self.assertEqual(self.server.workspace.read()["workspace"], workspace)
        fixed_plan = self.preview({**workspace, "paths": repaired["paths"]})
        self.assertEqual(fixed_plan["repairableContourCount"], 0)
        self.assertEqual(fixed_plan["material"]["partsAreaMm2"], 10_000)
        self.assertAlmostEqual(fixed_plan["cutDistanceMm"] - plan["cutDistanceMm"], 0.01153)

    def preview(self, workspace):
        paths = [path for index, path in enumerate(workspace["paths"]) if index not in workspace["excluded"]]
        optimize = workspace["optimization"].get("routeApplied", True)
        return self.request("/api/cut-plan", {"job": {"paths": paths, "optimize": optimize},
                                              "filename": workspace["source"]["filename"]})

    def upload(self, plan, expected=HTTPStatus.OK, **options):
        return self.request("/api/controller-upload", {
            "controlToken": "control", "planId": plan["planId"], "tool": 7, **options,
        }, expected)

    def start(self, plan, upload, expected=HTTPStatus.OK, *, verified=True):
        return self.request("/api/controller-operation", {
            "action": "cut", "controlToken": "control", "planId": plan["planId"],
            "jobReceipt": upload["jobReceipt"], "jobVerified": verified,
        }, expected)

    def roll_plan(self, *, start_points=(20, 2600, 5100), route_applied=True):
        workspace = drawing()
        workspace["paths"] = [
            {"layer": "Крой", "closed": False, "partNumber": index,
             "points": [[x, 50], [x + 10, 70]]}
            for index, x in enumerate(start_points, 1)
        ]
        workspace["excluded"] = []
        workspace["optimization"]["routeApplied"] = route_applied
        revision = self.save(workspace)
        plan = self.preview(workspace)
        self.assertEqual((plan["mode"], len(plan["pages"]), plan["seams"], plan["canUpload"]),
                         ("roll", len(start_points), [], True))
        return workspace, revision, plan

    def report_live(self, upload, event, state, *, index=0, **run_fields):
        report = {"responded": True, "busy": False, "position": {"x": 0, "y": 0, "z": 0},
                  "lastEvent": {"code": event}, "currentIndex": index, "indexLimit": upload["points"],
                  "run": {"state": state, "fresh": True, "index": index, "indexLimit": upload["points"],
                          **run_fields}}
        self.controller.read_live.return_value = report
        return report

    def position_next_head(self, plan, page, *, state="reached"):
        target = plan["pages"][page - 2]["feedAfterMm"]
        self.controller.move_x.return_value = {"coordinateMove": {"state": state, "x": target, "y": 30.25}}
        return self.request("/api/controller-operation", {"action": "advance-roll", "controlToken": "control",
                                                         "planId": plan["planId"], "page": page, "automatic": True})

    def test_status_reports_material_control_capabilities(self):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request("GET", "/api/status")
            response = client.getresponse()
            status = json.loads(response.read())
        self.assertEqual(response.status, HTTPStatus.OK)
        self.assertEqual(status["apiVersion"], 27)
        self.assertIs(status["machine"]["liveCutProgress"], True)
        self.assertIs(status["nestingKeepsNotches"], True)
        self.assertIs(status["nestingPartRotation"], True)
        self.assertIs(status["pageRouteOptimization"], True)
        self.assertIs(status["prepareXiao"], True)
        self.assertIs(status["machine"]["directRoll"], True)
        self.assertEqual(status["machine"]["rollPassLengthMm"], 2450)
        self.assertIs(status["machine"]["continuousRoll"], True)
        self.assertIs(status["machine"]["coordinateMove"], True)
        self.assertIs(status["machine"]["rollHeadPositioning"], True)
        self.assertIs(status["machine"]["stopDuringExternalRun"], True)
        self.assertIs(status["machine"]["independentVacuumControl"], True)
        self.assertIs(status["machine"]["clampControl"], True)
        self.assertIsNot(status["machine"].get("independentClampControl"), True)
        self.assertEqual(status["machine"]["actuators"], self.controller.actuator_snapshot.return_value)
        self.controller.read_live.assert_not_called()
        self.controller.operate.assert_not_called()

    def test_label_designer_and_single_material_demo_follow_the_verified_cut(self):
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Царга", "entities": [
            {"id": "outline", "type": "polyline", "layer": "0", "closed": True,
             "points": [[20, 20], [80, 20], [80, 60], [20, 60]]}]})
        order = self.request("/api/orders", {"action": "save", "number": "42"})
        order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"],
                             "orderRevision": order["revision"], "name": "Велюр", "widthMm": 1380,
                             "members": [{"id": part["id"], "quantity": 1}]})
        cut = {"cutId": order["cutId"]}
        preview = {**cut, "kind": "part"}
        self.assertEqual(self.request("/api/label-preview", preview)["parts"][0]["name"], "Царга")
        self.request("/api/orders", {"action": "publish", "id": order["id"], "revision": order["revision"]})
        self.assertTrue(self.request("/api/label-preview", preview)["image"].startswith("data:image/png;base64,"))
        bundle = self.request("/api/label-source", {**cut, "mode": "demo"})
        self.assertEqual(bundle["master"]["order"], bundle["master"]["ticket"])
        def demo(path, data):
            return self.request("/demo/api/" + path, data)
        def pdf(path, data, expected=HTTPStatus.OK, *, base="/demo/api/"):
            with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
                client.request("POST", base + path, json.dumps(data).encode("utf-8"),
                               {"Content-Type": "application/json"})
                response = client.getresponse()
                content = response.read()
                self.assertEqual(response.status, expected, content[:200] if response.status != expected else None)
                return response.headers, content
        headers, content = pdf("labels-pdf", cut)
        self.assertEqual(headers.get_content_type(), "application/pdf")
        self.assertEqual(len(re.findall(rb"/Type\s+/Page\b", content)), 2)
        self.assertEqual(len(re.findall(rb"/Type\s+/Page\b", pdf("labels-pdf", {**cut, "key": "1"})[1])), 1)
        self.assertFalse(demo("labels-status", cut)["runId"])
        with patch.object(self.server, "central_mode", True):
            self.assertEqual(len(re.findall(rb"/Type\s+/Page\b", pdf("labels-pdf", cut, base="/api/")[1])), 2)
            pdf("labels-auto", cut, HTTPStatus.FORBIDDEN, base="/api/")
        pdf("labels-auto", cut, HTTPStatus.NO_CONTENT)
        clock = [100.]
        with patch("demo_controller.monotonic", side_effect=lambda: clock[0]), patch("server.platform", "win32"), \
                patch("label_printer.printers", return_value=["Thermal"]), patch("label_printer.print_label", return_value=19) as spool:
            record = demo("cut-context", {**cut, "action": "select"})
            self.assertTrue(demo("labels-status", cut)["enabled"])
            source, filename = self.server.workspace_drawing(record["workspace"])
            source["cutContext"] = [cut["cutId"], record["cutRevision"]]
            plan = demo("cut-plan", {"job": source, "filename": filename})
            token = demo("control-session", {"action": "arm", "ready": True})["controlToken"]
            options = {**cut, "controlToken": token, "planId": plan["planId"]}
            upload = demo("controller-upload", options)
            self.assertFalse(demo("labels-status", cut)["ready"])
            demo("controller-operation", {**options, "action": "cut", "jobVerified": True,
                                          "jobReceipt": upload["jobReceipt"]})
            clock[0] += 60
            for _ in range(2):
                self.assertEqual(demo("controller-live", {})["cutProgress"]["state"], "completed")
            tape = demo("labels-status", cut)
            self.assertEqual([job["kind"] for job in tape["jobs"]], ["part", "master"])
            self.assertEqual(len(tape["ready"]), 1)
            self.assertTrue(tape["masterReady"])
            self.assertTrue(tape["enabled"])
            deadline = monotonic() + 3
            while any(job["status"] == "queued" for job in tape["jobs"]) and monotonic() < deadline:
                sleep(.02)
                tape = demo("labels-status", cut)
            self.assertTrue(tape["autoMessage"])
            spool.assert_not_called()
            pdf("labels-auto", cut, HTTPStatus.NO_CONTENT)
            self.request("/api/label-printers", {"printer": "Thermal"})
            deadline = monotonic() + 3
            while (tape["jobs"][-1]["status"] != "submitted" and monotonic() < deadline):
                sleep(.02)
                tape = demo("labels-status", cut)
            self.assertEqual([job["status"] for job in tape["jobs"]], ["submitted", "submitted"])
            self.assertEqual([call.args[4] for call in spool.call_args_list], ["Бирка №1 · заказ 42", "Мастер-бирка · заказ 42"])
            pdf("labels-auto", {**cut, "release": "old-client-claim"}, HTTPStatus.NO_CONTENT)
            self.controller.upload_job.assert_not_called()

    def test_remote_label_relay_offer_is_scoped_to_controlled_demo_run(self):
        cut = "f" * 32
        state = self.server.demo
        state.selected_cut = cut
        with patch.object(self.server.labels, "kick"), patch.object(self.server, "central_mode", True), \
                patch.object(self.server, "public_origin", "https://plotter.example.invalid"):
            state.label_run = self.server.labels.begin(cut, "demo", 7, 1, [])
            control = self.request("/demo/api/control-session", {"action": "arm", "ready": True})["controlToken"]
            for unverified in ({"cutId": cut}, {"cutId": cut, "controlToken": "observer"}):
                response = self.request("/demo/api/labels-status", unverified)
                self.assertFalse(response["autoRelay"])
                self.assertNotIn("relayKey", response)
            payload = {"cutId": cut, "controlToken": control}
            owner = self.request("/demo/api/labels-status", payload)
            self.assertTrue(owner["autoRelay"])
            with patch.object(state, "upload", return_value={"jobReceipt": "confirmed"}):
                uploaded = self.request("/demo/api/controller-upload", payload)
                self.assertEqual(uploaded["relayKey"], owner["relayKey"])
                self.assertTrue(uploaded["enabled"])
            self.request("/demo/api/labels-settings", {"cutId": cut, "enabled": False})
            self.assertFalse(self.request("/demo/api/labels-status", payload)["autoRelay"])

    def test_direct_label_requires_explicit_part_printer_and_local_windows(self):
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Панель", "entities": [
            {"id": "outline", "type": "polyline", "layer": "0", "closed": True,
             "points": [[0, 0], [40, 0], [40, 20], [0, 20]]}]})
        order = self.request("/api/orders", {"action": "save", "number": "42"})
        order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"], "orderRevision": order["revision"],
                                             "name": "Ткань", "widthMm": 1380,
                                             "members": [{"id": part["id"], "quantity": 1}]})
        self.request("/api/orders", {"action": "publish", "id": order["id"], "revision": order["revision"]})
        cut = order["cutId"]
        revision = self.server.production.workspace(cut, "demo")["cutRevision"]
        payload = {"cutId": cut, "cutRevision": revision, "partKey": "1", "mode": "demo",
                   "printer": "Thermal", "requestId": "direct-label-42", "confirmed": True}
        with patch("server.platform", "win32"), patch.object(self.server, "central_mode", True), \
                patch("label_printer.printers", return_value=["Thermal", "Other"]), \
                patch("label_printer.print_label", return_value=42) as driver:
            self.request("/api/label-printers", {"printer": "Thermal"})
            for body in ({**payload, "confirmed": False}, {**payload, "partKey": "master"}, {**payload, "partKey": "99"}):
                self.request("/api/label-print-part", body, HTTPStatus.BAD_REQUEST)
            self.request("/demo/api/label-print-part", {**payload, "mode": "operator"}, HTTPStatus.BAD_REQUEST)
            self.request("/api/label-print-part", {**payload, "cutRevision": revision + 1}, HTTPStatus.CONFLICT)
            self.request("/api/label-print-part", {**payload, "printer": "Other"}, HTTPStatus.CONFLICT)
            with patch.object(self.server, "public_origin", "https://plotter.example.invalid"):
                self.request("/api/label-printers", {"printer": "Thermal"}, HTTPStatus.FORBIDDEN)
                self.request("/demo/api/label-print-part", payload, HTTPStatus.FORBIDDEN)
            driver.assert_not_called()
            for _ in range(2):
                result = self.request("/api/label-print-part", payload)
                self.assertEqual((result["status"], result["spoolId"]), ("submitted", 42))
            driver.assert_called_once()
            self.assertTrue(driver.call_args.args[1].startswith(b"\x89PNG"))
        self.assertFalse(self.server.labels.status(cut, "demo")["jobs"])

    def test_windows_companion_requests_explicit_demo_bundle_for_direct_print(self):
        from label_layout import defaults

        origin, cut = "https://plotter.example.invalid", "a" * 32
        payload = {"cutId": cut, "cutRevision": 7, "partKey": "1", "mode": "demo", "printer": "Thermal",
                   "requestId": "direct-demo-label", "confirmed": True}
        bundle = {"templates": defaults(), "parts": {"1": {"name": "Спинка"}}, "cutRevision": 7, "master": {}}
        for local_ui in (False, True):
            with self.subTest(local_ui=local_ui), patch("server.platform", "win32"), \
                    patch("server.Controller", return_value=self.controller), patch("server.ssl.create_default_context"), \
                    patch("label_printer.printers", return_value=["Thermal"]), patch("label_printer.print_label", return_value=92) as driver, \
                    PlotterServer(0, Path(self.directory.name) / str(local_ui) / "workspace.json", profile_path=EXAMPLE_PROFILE,
                                  companion_origin=origin, central_ca=Path("cert.pem") if local_ui else None) as helper:
                worker = Thread(target=helper.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
                worker.start()
                host = f"127.0.0.1:{helper.server_port}"
                headers = {"Origin": "http://" + host if local_ui else origin, "X-Plotter-Companion": "1",
                           "Content-Type": "application/json"}

                def request(method, path, body=None):
                    with closing(HTTPConnection(host, timeout=5)) as connection:
                        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
                        response = connection.getresponse()
                        data = json.loads(response.read())
                        self.assertEqual(response.status, HTTPStatus.OK, data)
                        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), None if local_ui else origin)
                        return data

                try:
                    with patch.object(helper.workspace, "production_request", return_value=bundle) as load:
                        self.assertEqual(request("GET", "/api/label-printers")["preferred"], "")
                        self.assertEqual(request("POST", "/api/label-printers", {"printer": "Thermal"})["preferred"], "Thermal")
                        self.assertEqual(request("POST", "/api/label-print-part", payload)["status"], "submitted")
                        self.assertEqual(request("POST", "/demo/api/label-print-part", payload)["status"], "submitted")
                        load.assert_called_once_with("/api/label-source", {"cutId": cut, "mode": "demo", "cutRevision": 7})
                    driver.assert_called_once()
                finally:
                    helper.shutdown()
                    worker.join()

    def test_order_analysis_matches_operator_cut_plan(self):
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Панель", "entities": [
            {"id": "outline", "type": "polyline", "layer": "0", "closed": True,
             "points": [[20, 20], [80, 20], [80, 60], [20, 60]]}]})
        order = self.request("/api/orders", {"action": "save", "number": "Тест"})
        order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"], "orderRevision": order["revision"],
                                             "name": "Ткань", "widthMm": 1380, "members": [{"id": part["id"], "quantity": 1}]})
        self.request("/api/orders", {"action": "publish", "id": order["id"], "revision": order["revision"]})
        self.controller.read_live.return_value = {"responded": False}
        with patch("production_store.utc_now", return_value="2026-11-24T10:00:00Z"):
            working = self.request("/api/cut-context", {"action": "select", "cutId": order["cutId"]})
        job, filename = self.server.workspace_drawing(working["workspace"])
        plan = self.request("/api/cut-plan", {"filename": filename, "job": job})
        with patch("production_store.utc_now", return_value="2026-11-24T11:00:00Z"):
            self.request("/api/cut-context", {"action": "finish", "cutId": order["cutId"], "revision": working["revision"]})
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request("GET", "/api/order-analysis?from=2026-11-24&to=2026-11-24&tz=Europe%2FMoscow")
            response = client.getresponse()
            report = json.loads(response.read())
            self.assertEqual(response.status, HTTPStatus.OK, report)
        stats = report["orders"][0]["stats"]
        for field in ("cutDistanceMm", "travelDistanceMm", "estimatedWorkSeconds"):
            self.assertAlmostEqual(stats[field], plan[field])
        for field in ("lengthMm", "utilizationPercent"):
            self.assertAlmostEqual(report["summary"][field], plan["material"][field])
        self.assertEqual((stats["actualSeconds"], report["summary"]["pairedCount"]), (3600, 1))

    def test_registered_cut_cannot_use_another_revision_or_replace_running_cut(self):
        folder = self.request("/api/registry", {"action": "save", "kind": "folder", "name": "Диван", "model": True})
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Сиденье", "entities": [
            {"id": "perimeter", "type": "polyline", "layer": "0", "closed": True,
             "points": [[20, 20], [60, 20], [60, 70], [20, 70]]},
        ]})
        order = self.request("/api/orders", {"action": "save", "number": "260550", "modelId": folder["id"], "quantity": 1})
        order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"], "orderRevision": order["revision"],
                                             "name": "Крой", "widthMm": 1380, "members": [{"id": part["id"], "quantity": 1}]})
        cut_id = order["cutId"]
        self.request("/api/orders", {"action": "publish", "id": order["id"], "revision": order["revision"]})
        self.controller.read_live.return_value = {"responded": False}
        working = self.request("/api/cut-context", {"action": "select", "cutId": cut_id})
        published_paths = self.server.production.workspace(cut_id, "preview")["workspace"]["paths"]
        job, filename = self.server.workspace_drawing(working["workspace"])
        first = self.request("/api/cut-plan", {"job": {**job, "cutContext": [cut_id, working["cutRevision"]]}, "filename": filename})
        working["workspace"]["paths"][0]["points"] = [[x + 5, y] for x, y in job["paths"][0]["points"]]
        save = {"mode": "operator", "action": "save", "cutId": cut_id, "partCorrection": True, **working}
        changed = self.request("/api/operator-workspace", save)
        self.assertEqual(changed["workspace"], working["workspace"])
        record_error = "Запись изменилась в другой вкладке. Заново откройте её."
        self.assertEqual(self.request("/api/operator-workspace", save, HTTPStatus.CONFLICT),
                         {"error": record_error, "code": "workspace_revision_conflict"})
        self.assertEqual(self.request("/api/operator-workspace", {**save, "revision": False}, HTTPStatus.CONFLICT),
                         {"error": record_error})
        self.assertEqual(self.server.production.workspace(cut_id, "preview")["workspace"]["paths"], published_paths)
        self.upload(first, HTTPStatus.CONFLICT, cutId=cut_id, autoRunOff=True)
        job, filename = self.server.workspace_drawing(changed["workspace"])
        second = self.request("/api/cut-plan", {"job": {**job, "cutContext": [cut_id, changed["cutRevision"]]}, "filename": filename})
        upload = self.upload(second, cutId=cut_id, autoRunOff=True)
        self.start(second, upload, HTTPStatus.CONFLICT)
        self.report_live(upload, 3, "running", startedAt=1, startedReceipt=upload["jobReceipt"])
        for part_correction in (True, False):
            blocked = self.request("/api/operator-workspace", {**save, **changed, "partCorrection": part_correction},
                                   HTTPStatus.CONFLICT)
            self.assertEqual(blocked, {"error": "Раскладка используется плоттером. Завершите или сбросьте раскрой.",
                                       "code": "workspace_in_use"})
        self.request("/api/cut-context", {"action": "select", "cutId": None}, HTTPStatus.CONFLICT)
        self.request("/api/cut-context", {"action": "finish", "cutId": cut_id, "revision": changed["revision"]}, HTTPStatus.CONFLICT)
        self.assertEqual(self.controller.upload_job.call_count, 1)
        self.controller.operate.assert_not_called()

    def test_registered_order_can_reopen_and_delete_through_api(self):
        model = self.request("/api/registry", {"action": "save", "kind": "folder", "name": "Диван", "model": True})
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Сиденье", "entities": [
            {"id": "outline", "type": "polyline", "closed": True,
             "points": [[20, 20], [60, 20], [60, 70], [20, 70]]},
        ]})
        order = self.request("/api/orders", {"action": "save", "number": "260551", "modelId": model["id"], "quantity": 1})
        order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"], "orderRevision": order["revision"],
                                             "name": "Крой", "widthMm": 1380, "members": [{"id": part["id"], "quantity": 1}]})
        cut_id, order_id = order["cutId"], order["id"]
        published = self.request("/api/orders", {"action": "publish", "id": order_id, "revision": order["revision"]})
        reopened = self.request("/api/orders", {"action": "reopen", "id": order_id, "revision": published["revision"]})
        self.assertFalse(reopened["published"])
        self.request("/api/orders", {"action": "delete", "id": order_id, "revision": published["revision"]}, HTTPStatus.CONFLICT)
        deleted = self.request("/api/orders", {"action": "delete", "id": order_id, "revision": reopened["revision"]})
        self.assertEqual(deleted, {"id": order_id, "deleted": True})
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            for path in (f"/api/orders?id={order_id}", f"/api/operator-workspace?cutId={cut_id}&mode=preview"):
                client.request("GET", path)
                response = client.getresponse()
                self.assertEqual(response.status, HTTPStatus.NOT_FOUND)
                response.read()
        self.controller.operate.assert_not_called()

    def test_deferred_cut_cannot_transfer_or_export_a_partial_layout_with_tentative_width(self):
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Сиденье", "entities": [
            {"id": "perimeter", "type": "polyline", "layer": "0", "closed": True,
             "points": [[20, 20], [60, 20], [60, 70], [20, 70]]},
        ]})
        order = self.request("/api/orders", {"action": "save", "number": "Без указанной ткани"})
        order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"], "orderRevision": order["revision"],
                                             "name": "Крой", "members": [{"id": part["id"], "quantity": 2}]})
        cut_id = order["cutId"]
        self.request("/api/orders", {"action": "publish", "id": order["id"], "revision": order["revision"]})
        self.controller.read_live.return_value = {"responded": False}
        working = self.request("/api/cut-context", {"action": "select", "cutId": cut_id})
        draft = working["workspace"]
        draft["excluded"] = [1]
        draft["optimization"]["nesting"] = {"widthMm": 1380, "gapMm": 3, "marginMm": 0,
                                             "rotation": "quarter", "widthExplicit": True}
        saved = self.request("/api/operator-workspace", {"mode": "operator", "action": "save", "cutId": cut_id, **working})
        self.assertIsNone(saved["widthMm"])
        job, filename = self.server.workspace_drawing(saved["workspace"])
        plan = self.request("/api/cut-plan", {"job": {**job, "cutContext": [cut_id, saved["cutRevision"]]},
                                              "filename": filename})
        self.assertTrue(plan["canPrepareXiao"])
        self.upload(plan, HTTPStatus.CONFLICT, cutId=cut_id, autoRunOff=True)
        self.request("/api/prepare-xiao", {"planId": plan["planId"], "cutId": cut_id}, HTTPStatus.CONFLICT)
        self.controller.upload_job.assert_not_called()

    def test_unloaded_registered_cut_returns_to_queue_only_when_controller_is_idle(self):
        model = self.request("/api/registry", {"action": "save", "kind": "folder", "name": "Диван", "model": True})
        part = self.request("/api/registry", {"action": "save", "kind": "part", "name": "Сиденье", "entities": [
            {"id": "outline", "type": "polyline", "closed": True,
             "points": [[20, 20], [60, 20], [60, 70], [20, 70]]},
        ]})
        order = self.request("/api/orders", {"action": "save", "number": "260552", "modelId": model["id"], "quantity": 1})
        order = self.request("/api/orders", {"action": "save-cut", "orderId": order["id"], "orderRevision": order["revision"],
                                             "name": "Крой", "widthMm": 1380, "members": [{"id": part["id"], "quantity": 1}]})
        cut_id = order["cutId"]
        self.request("/api/orders", {"action": "publish", "id": order["id"], "revision": order["revision"]})
        idle = {"responded": True, "busy": False, "position": {"x": 0, "y": 0, "z": 0},
                "run": {"fresh": True, "state": "idle"}}
        self.controller.read_live.return_value = idle
        select = {"action": "select", "cutId": cut_id}
        opened = self.request("/api/cut-context", select)
        self.assertTrue(opened["canReleaseCut"])
        self.assertTrue(self.request("/api/cut-context", select)["canReleaseCut"])
        release = {"action": "release", "cutId": cut_id, "revision": opened["revision"]}
        self.controller.read_live.return_value = {**idle, "responded": False}
        self.request("/api/cut-context", release, HTTPStatus.CONFLICT)
        self.controller.read_live.return_value = {**idle, "busy": True}
        self.request("/api/cut-context", release, HTTPStatus.CONFLICT)
        self.controller.read_live.return_value = idle
        self.request("/api/cut-context", {**release, "revision": release["revision"] + 1}, HTTPStatus.CONFLICT)
        result = self.request("/api/cut-context", release)
        self.assertEqual(result["status"], "pending")
        self.assertIsNone(result["selectedCut"])
        self.assertFalse(result["canReleaseCut"])
        reopened = self.request("/api/cut-context", select)
        self.assertTrue(reopened["canReleaseCut"])
        self.request("/api/cut-context", {"action": "select", "cutId": None})
        self.assertFalse(self.request("/api/cut-context", select)["canReleaseCut"])
        self.request("/api/cut-context", {**release, "revision": reopened["revision"]}, HTTPStatus.CONFLICT)
        self.controller.operate.assert_not_called()

    def test_new_cut_clears_persisted_drawing_offline_and_keeps_both_journals(self):
        revision = self.save(drawing())
        for plotter in (self.server, self.server.demo):
            plotter.roll = RollRun("plan", 1, 1, 1, 0, "completed", 1)
            plotter.cut_progress = CutProgress("plan", "Лекало.dxf", 1, 1, 1, 2, 0, 50, state="completed")
            plotter.cut_journal.record("Лекало.dxf", 1, "cut_completed", "Раскрой завершён.")
        self.controller.read_live.return_value = {"responded": False, "busy": False,
                                                 "run": {"state": "completed", "fresh": False}}
        self.request("/api/new-cut", {"revision": revision, "stopped": False}, HTTPStatus.BAD_REQUEST)
        stale = self.request("/api/new-cut", {"revision": revision - 1, "stopped": True}, HTTPStatus.CONFLICT)
        self.assertEqual(stale, {"error": "Рабочая область изменилась в другой вкладке. Обновите страницу.",
                                 "code": "workspace_revision_conflict"})
        self.controller.read_live.assert_not_called()
        result = self.request("/api/new-cut", {"revision": revision, "stopped": True})
        self.assertEqual(result["revision"], revision + 1)
        self.assertIsNone(result["workspace"])
        self.assertIsNone(result["roll"])
        self.assertIsNone(result["cutProgress"])
        self.assertEqual(len(result["cutJournal"]), 1)
        self.assertIsNone(self.server.demo.roll)
        self.assertIsNone(self.server.demo.cut_progress)
        self.assertEqual(len(self.server.demo.cut_journal.snapshot()), 1)
        self.assertIsNone(WorkspaceStore(self.server.workspace.path).read()["workspace"])
        self.assertEqual(CutJournal(self.server.cut_journal.path).snapshot(), result["cutJournal"])
        self.controller.operate.assert_not_called()

    def test_new_cut_leaves_drawing_and_metadata_intact_if_controller_is_unsafe(self):
        revision = self.save(drawing())
        progress = CutProgress("plan", "Лекало.dxf", 1, 1, 1, 2, 0, 50, state="ready", receipt="receipt")
        self.server.loaded_plan = ("receipt", "plan", 1)
        self.server.cut_progress = progress
        data = {"revision": revision, "stopped": True}
        idle = {"responded": True, "position": {"x": 0, "y": 0}, "run": {"state": "ready", "fresh": True}}
        for unsafe in ({"busy": True}, {"responded": False}, {"uploadUncertain": True},
                       {"motionInhibited": True}, {"coordinateMove": {"state": "moving"}},
                       {"coordinateMove": {"state": "unconfirmed"}}, {"externalMotion": "running"},
                       {"lastEvent": {"code": 3}}, {"run": {"state": "paused", "fresh": True}}):
            with self.subTest(unsafe=unsafe):
                self.controller.read_live.return_value = {**idle, **unsafe}
                self.request("/api/new-cut", data, HTTPStatus.CONFLICT)
                self.assertIs(self.server.cut_progress, progress)
                self.assertEqual(self.server.workspace.read()["revision"], revision)
        self.controller.read_live.return_value = idle
        with self.server.upload_lock:
            self.request("/api/new-cut", data, HTTPStatus.CONFLICT)
        with (patch.object(self.server.workspace, "write", side_effect=OSError("write failed")),
              self.assertLogs("plotter", level="ERROR")):
            self.request("/api/new-cut", data, HTTPStatus.INTERNAL_SERVER_ERROR)
        self.assertIs(self.server.cut_progress, progress)
        self.assertEqual(self.server.loaded_plan, ("receipt", "plan", 1))
        self.assertEqual(self.server.workspace.read()["revision"], revision)
        self.controller.operate.assert_not_called()

    def test_demo_new_cut_blocks_other_job_and_virtual_jog_without_touching_real_controller(self):
        revision = self.save(drawing())
        data = {"revision": revision, "stopped": True}
        self.server.roll = RollRun("plan", 1, 2, 1, 40, "advance", 1)
        self.request("/demo/api/new-cut", data, HTTPStatus.CONFLICT)
        self.server.roll = None
        token = self.request("/demo/api/control-session", {"action": "arm", "ready": True})["controlToken"]
        hold = {"session": "new-cut-demo-hold", "axis": "x", "direction": 1, "controlToken": token}
        self.request("/demo/api/controller-hold", {**hold, "action": "start"})
        self.request("/demo/api/new-cut", data, HTTPStatus.CONFLICT)
        self.request("/demo/api/controller-hold", {**hold, "action": "stop"})
        self.assertIsNone(self.request("/demo/api/new-cut", data)["workspace"])
        self.controller.read_live.assert_not_called()
        self.controller.operate.assert_not_called()

    def test_demo_runs_a_roll_without_calling_the_real_controller_or_journal(self):
        workspace = drawing()
        workspace["paths"] = [
            {"layer": "Крой", "closed": True, "points": [[x, 50], [x + 10, 50], [x + 10, 70], [x, 70]]}
            for x in (20, 2600)
        ]
        workspace["excluded"] = []
        workspace["optimization"]["nesting"] = {"widthMm": 1380, "gapMm": 3, "marginMm": 0,
                                                  "rotation": "quarter", "widthExplicit": True}
        self.save(workspace)
        job, filename = self.server.workspace_drawing(self.server.workspace.read()["workspace"])
        self.controller.reset_mock()
        clock = [100.0]

        def demo(path, data, expected=HTTPStatus.OK):
            return self.request("/demo/api/" + path, data, expected)

        with patch("demo_controller.monotonic", side_effect=lambda: clock[0]):
            plan = demo("cut-plan", {"job": job, "filename": filename})
            self.assertTrue(plan["canUpload"])
            self.assertEqual(len(plan["pages"]), 2)
            for page in plan["pages"]:
                trim, = page["wasteTrim"]["paths"]
                self.assertEqual([point[1] for point in trim["points"]], [-50, 1480])
                self.assertEqual(page["wasteTrim"]["pathEndIndices"], [7])
            armed = demo("control-session", {"action": "arm", "ready": True})
            token = armed["controlToken"]
            options = {"planId": plan["planId"], "controlToken": token}
            demo("controller-upload", {**options, "controlToken": "real-token"}, HTTPStatus.BAD_REQUEST)
            for page in (1, 2):
                upload = demo("controller-upload", {**options, "page": page, "advanceConfirmed": True})
                self.assertEqual(upload["cutProgress"]["state"], "ready")
                demo("controller-operation", {**options, "action": "cut", "jobVerified": True,
                                              "jobReceipt": upload["jobReceipt"]})
                clock[0] += 2
                running = demo("controller-live", {})
                self.assertEqual(running["cutProgress"]["state"], "running")
                self.assertIn("drawingPosition", running)
                if page == 1:
                    demo("controller-operation", {"action": "pause-cut", "controlToken": token})
                    paused = demo("controller-live", {})
                    self.assertEqual(paused["cutProgress"]["state"], "paused")
                    clock[0] += 35
                    self.assertEqual(demo("controller-live", {})["position"], paused["position"])
                    demo("controller-operation", {"action": "resume-cut", "controlToken": token})
                clock[0] += 35
                finished = demo("controller-live", {})
                self.assertEqual(finished["roll"]["state"], "advance" if page == 1 else "completed")
                self.assertEqual(finished["cutProgress"]["completedPages"], page)
                self.assertEqual(finished["cutProgress"]["index"], upload["points"])

        self.assertEqual(finished["cutJournal"][-1]["kind"], "cut_completed")
        self.assertIsNone(self.server.cut_progress)
        self.assertIsNone(self.server.roll)
        self.assertEqual(self.server.cut_journal.snapshot(), [])
        self.assertFalse(self.server.cut_journal.path.exists())
        self.assertEqual(self.controller.mock_calls, [])

    def test_demo_advances_by_pass_origins_with_and_without_continuations(self):
        width = self.server.simulator.width

        def rectangle(left, right):
            return {"layer": "Крой", "closed": True,
                    "points": [[left, 50], [right, 50], [right, 70], [left, 70]]}

        separate = [rectangle(10, width - 1000), rectangle(width - 120, 2 * width - 400),
                    rectangle(2 * width - 195, 2 * width + 50)]
        carried = [rectangle(40, 2 * width + 100)]
        for paths, continuations in ((separate, False), (carried, True)):
            with self.subTest(continuations=continuations):
                self.server.demo.roll = None
                self.server.demo.cut_progress = None
                self.server.demo.controller = type(self.server.demo.controller)(width, self.server.simulator.height)
                workspace = {**drawing(), "paths": paths, "excluded": []}
                revision = self.server.workspace.read()["revision"]
                self.save(workspace, revision)
                clock = [100.0]

                def demo(path, data, expected=HTTPStatus.OK):
                    return self.request("/demo/api/" + path, data, expected)

                with patch("demo_controller.monotonic", side_effect=lambda: clock[0]):
                    plan = demo("cut-plan", {"job": {"paths": paths, "optimize": True},
                                             "filename": workspace["source"]["filename"]})
                    self.assertEqual((len(plan["pages"]), plan["hasContinuations"], plan["canUpload"]),
                                     (3, continuations, True))
                    self.assertEqual(plan["pages"][1]["feedAfterMm"], 2450 if continuations else 2425)
                    token = demo("control-session", {"action": "arm", "ready": True})["controlToken"]
                    options = {"planId": plan["planId"], "controlToken": token}
                    upload = demo("controller-upload", {**options, "page": 1, "advanceConfirmed": True})
                    total = 0
                    for page in (1, 2):
                        command = {**options, "action": "advance-roll", "page": page + 1, "feedMm": 10}
                        demo("controller-operation", command, HTTPStatus.CONFLICT)
                        demo("controller-operation", {**options, "action": "cut", "jobVerified": True,
                                                      "jobReceipt": upload["jobReceipt"]})
                        clock[0] += 35
                        finished = demo("controller-live", {})
                        self.assertEqual(finished["roll"]["state"], "advance")
                        demo("controller-upload", {**options, "page": page + 1}, HTTPStatus.BAD_REQUEST)
                        demo("controller-operation", {**command, "page": page}, HTTPStatus.CONFLICT)
                        advance = demo("controller-operation", command)
                        distance = plan["pages"][page]["startX"] - plan["pages"][page - 1]["startX"]
                        total += distance
                        self.assertEqual((advance["feedMm"], advance["materialOffsetMm"]), (distance, total))
                        self.assertTrue(advance["roll"]["materialAdvanced"])
                        self.assertTrue(demo("controller-operation", command)["roll"]["materialAdvanced"])
                        upload = demo("controller-upload", {**options, "page": page + 1})
                        self.assertEqual(upload["cutProgress"]["state"], "ready")
                    self.assertEqual(self.server.demo.controller._material_offset_mm, total)

    def test_advance_roll_is_rejected_before_real_controller_calls(self):
        self.controller.reset_mock()
        self.request("/api/controller-operation", {"action": "advance-roll", "page": 2}, HTTPStatus.CONFLICT)
        self.assertEqual(self.controller.mock_calls, [])

    def test_roll_head_positions_once_and_next_pass_uses_controller_motion_check(self):
        workspace = drawing()
        workspace["paths"] = [
            {"layer": "Крой", "closed": True, "points": [[40, 50], [3100, 50], [3100, 70], [40, 70]]},
            {"layer": "Крой", "closed": False, "points": [[2004.8, 100], [2700, 150]]},
        ]
        workspace["excluded"] = []
        self.save(workspace)
        plan = self.preview(workspace)
        self.assertTrue(plan["hasContinuations"])
        self.assertEqual((plan["pages"][0]["feedAfterMm"], plan["pages"][1]["startX"]), (2004.8, 2004.8))
        first = self.upload(plan, advanceConfirmed=True)
        self.report_live(first, 8, "ready")
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 11}}
        self.start(plan, first)
        command = {"action": "advance-roll", "controlToken": "control", "planId": plan["planId"],
                   "page": 2, "automatic": True}
        self.request("/api/controller-operation", command, HTTPStatus.CONFLICT)
        report = self.report_live(first, 4, "completed", startedAt=11, endedAt=12, completedPages=1,
                                  followupFeedPending=True)
        state = self.request("/api/controller-live", {})["roll"]
        self.assertEqual(state["headPositioning"], "pending")
        self.request("/api/controller-operation", command, HTTPStatus.CONFLICT)
        self.controller.move_x.assert_not_called()
        report["run"]["followupFeedPending"] = False

        moving = self.position_next_head(plan, 2, state="moving")
        self.assertEqual((moving["roll"]["headPositioning"], moving["feedMm"]), ("moving", 2004.8))
        self.assertEqual(self.request("/api/controller-operation", command)["roll"]["headPositioning"], "moving")
        self.controller.move_x.assert_called_once_with(2004.8, control_token="control")
        self.controller.require_coordinate_move_idle.side_effect = ControllerError("Есть незавершённое перемещение.")
        self.upload(plan, HTTPStatus.BAD_REQUEST, page=2, advanceConfirmed=True)

        report["coordinateMove"] = {**moving["coordinateMove"], "state": "unconfirmed"}
        self.assertEqual(self.request("/api/controller-live", {})["roll"]["headPositioning"], "unconfirmed")
        self.assertEqual(self.request("/api/controller-operation", command)["roll"]["headPositioning"], "unconfirmed")
        self.upload(plan, HTTPStatus.BAD_REQUEST, page=2, advanceConfirmed=True)

        # The controller clears its motion block after the operator verifies a stop.
        self.controller.require_coordinate_move_idle.side_effect = None
        report["coordinateMove"] = None
        self.upload(plan, HTTPStatus.BAD_REQUEST, page=2)
        self.assertEqual(self.upload(plan, page=2, advanceConfirmed=True)["roll"]["page"], 2)
        self.controller.move_x.assert_called_once()
        self.controller.advance_material.assert_not_called()

    def test_status_explains_unavailable_direct_upload_profile(self):
        self.controller.upload_page_add.return_value = None
        self.server.xiao_path = Path()
        machine = self.server.status()["machine"]
        self.assertFalse(machine["directUpload"])
        self.assertIn("не указан путь", machine["uploadProfileIssue"])

        self.server.xiao_path = Path(self.directory.name) / "Xiao.exe"
        self.assertIn("xparam.dat", self.server.status()["machine"]["uploadProfileIssue"])
        self.server.xiao_path.with_name("xparam.dat").write_bytes(b"invalid")
        self.assertIn("не прошли проверку", self.server.status()["machine"]["uploadProfileIssue"])

        self.controller.upload_page_add.return_value = 0.12
        machine = self.server.status()["machine"]
        self.assertTrue(machine["directUpload"])
        self.assertIsNone(machine["uploadProfileIssue"])

    def test_demo_disallows_xiao_handoff_and_keeps_real_status(self):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request("GET", "/demo/api/status")
            response = client.getresponse()
            status = json.loads(response.read())
        self.assertEqual(response.status, HTTPStatus.OK)
        self.assertTrue(status["demoMode"])
        self.assertTrue(status["demoAvailable"])
        self.assertTrue(status["machine"]["directUpload"])
        self.assertIsNone(status["machine"]["ip"])
        self.assertFalse(status["machine"]["xiaoAvailable"])
        self.assertFalse(self.server.status()["demoMode"])

        with patch("server.Handler.stage") as stage, patch("server.Handler.open_in_xiao") as handoff:
            self.request("/demo/api/prepare-xiao", {"openInXiao": True}, HTTPStatus.FORBIDDEN)
            self.request("/demo/api/open-in-xiao", {}, HTTPStatus.FORBIDDEN)
            stage.assert_not_called()
            handoff.assert_not_called()

    def test_demo_has_its_own_material_controls_and_jog_position(self):
        self.controller.reset_mock()
        clock = [100.0]
        with patch("demo_controller.monotonic", side_effect=lambda: clock[0]):
            token = self.request("/demo/api/control-session", {
                "action": "arm", "ready": True,
            })["controlToken"]
            self.request("/demo/api/controller-operation", {"action": "vacuum", "controlToken": token})
            self.request("/demo/api/controller-operation", {"action": "clamp", "controlToken": token})
            before = self.request("/demo/api/controller-live", {})
            self.assertTrue(before["actuators"]["vacuumEnabled"])
            self.assertTrue(before["actuators"]["clampLowered"])
            self.request("/demo/api/controller-operation", {"action": "raise-clamp", "controlToken": token})

            held = self.request("/demo/api/controller-hold", {
                "action": "start", "session": "00000000-0000-4000-8000-000000000001",
                "axis": "x", "direction": 1, "controlToken": token,
            })
            self.assertEqual(held["phase"], "holding")
            clock[0] += 0.2
            stopped = self.request("/demo/api/controller-hold", {
                "action": "stop", "session": "00000000-0000-4000-8000-000000000001",
            })
            self.assertTrue(stopped["positionStable"])
            after = self.request("/demo/api/controller-live", {})
            self.assertGreater(after["position"]["x"], before["position"]["x"])
            self.assertFalse(after["actuators"]["vacuumEnabled"])
            self.assertFalse(after["actuators"]["clampLowered"])
        self.assertEqual(self.controller.mock_calls, [])

    def test_coordinate_move_passes_target_and_control_session_to_controller(self):
        move = {"state": "moving", "x": 100.25, "y": 42}
        self.controller.operate.return_value = {"sent": True, "coordinateMove": move}
        result = self.request("/api/controller-operation", {"action": "move-to", "controlToken": "control",
                                                            "x": move["x"], "y": move["y"]})
        self.assertEqual(result["coordinateMove"], move)
        self.controller.operate.assert_called_once_with("move-to", None, None, None, None, "control",
                                                        job_receipt=None, job_verified=None, x=100.25, y=42)

    def test_coordinate_move_and_upload_cannot_invalidate_each_others_state(self):
        with self.server.upload_lock:
            self.request("/api/controller-operation", {"action": "move-to", "controlToken": "control", "x": 0, "y": 0},
                         HTTPStatus.CONFLICT)
        self.controller.operate.assert_not_called()

        loaded = ("test-receipt", "test-plan", 1)
        self.server.loaded_plan = loaded
        self.controller.require_coordinate_move_idle.side_effect = ControllerError("Перемещение ещё выполняется.")
        self.request("/api/controller-upload", {"controlToken": "control"}, HTTPStatus.BAD_REQUEST)
        self.controller.upload_job.assert_not_called()
        self.assertEqual(self.server.loaded_plan, loaded)

    def test_single_page_preview_matches_the_sp4_wire_geometry(self):
        workspace = drawing()
        workspace["paths"][0]["points"].reverse()
        self.save(workspace)
        plan = self.preview(workspace)
        self.assertTrue(plan["canUpload"])
        self.assertEqual((plan["mode"], plan["tool"], plan["issues"]), ("single", 4, []))
        self.assertEqual(self.upload(plan)["planId"], plan["planId"])
        encoded, finish, _ = self.controller.upload_job.call_args.args
        vertices = []
        for block in encoded.chunks:
            ascii_data = block.payload.split(b"<", 1)[0].decode("ascii")
            vertices.extend(re.findall(r"\(([01]),(\d),(\d+\.\d{3}),(\d+\.\d{3}),1\.00\)", ascii_data))

        page, = plan["pages"]
        self.assertEqual([path["layer"] for path in page["paths"]], ["Разметка", "Крой"])
        self.assertEqual(page["paths"][0]["points"], [[20, 30], [30, 40]])
        expected = []
        for path in page["paths"]:
            route = path["points"] + [path["points"][0]] if path["closed"] else path["points"]
            expected.extend(("0" if index == 0 else "1", "4", f"{x + 0.01:.3f}", f"{y + 0.01:.3f}")
                            for index, (x, y) in enumerate(route))
        self.assertEqual(vertices, expected)
        self.assertEqual(encoded.point_count, len(expected))
        self.assertEqual(finish.packet, b"end60120)\0")

    def test_changing_applied_route_requires_new_upload_but_checkbox_alone_does_not(self):
        workspace = drawing()
        revision = self.save(workspace)
        plan = self.preview(workspace)
        receipt = self.upload(plan)
        workspace["optimization"]["route"] = False
        revision = self.save(workspace, revision)
        self.assertEqual(self.preview(workspace)["planId"], plan["planId"])
        workspace["optimization"]["routeApplied"] = False
        self.save(workspace, revision)
        updated = self.preview(workspace)
        self.assertNotEqual(updated["planId"], plan["planId"])
        self.start(plan, receipt, HTTPStatus.CONFLICT)
        self.upload(plan, HTTPStatus.CONFLICT)
        self.assertEqual(self.upload(updated)["planId"], updated["planId"])

    def test_view_only_save_keeps_start_grant_but_geometry_edit_revokes_it(self):
        workspace = drawing()
        revision = self.save(workspace)
        plan = self.preview(workspace)
        receipt = self.upload(plan)
        workspace["view"].update(zoom=2, grid=False)
        workspace["optimization"]["join"] = False
        revision = self.save(workspace, revision)
        self.assertEqual(self.preview(workspace)["planId"], plan["planId"])
        self.start(plan, receipt, HTTPStatus.BAD_REQUEST, verified=False)
        self.controller.operate.assert_not_called()
        self.assertTrue(self.start(plan, receipt)["sent"])
        self.controller.operate.assert_called_once()
        self.assertTrue(self.controller.operate.call_args.kwargs["job_verified"])
        self.controller.operate.reset_mock()

        workspace["paths"][0]["points"][0][0] += 1
        revision = self.save(workspace, revision)
        updated = self.preview(workspace)
        self.assertNotEqual(updated["planId"], plan["planId"])
        self.start(plan, receipt, HTTPStatus.CONFLICT)
        self.start(updated, receipt, HTTPStatus.CONFLICT)
        workspace["paths"][0]["points"][0][0] -= 1
        self.save(workspace, revision)
        self.start(plan, receipt, HTTPStatus.CONFLICT)
        self.controller.operate.assert_not_called()

    def test_stale_preview_cannot_upload_a_different_saved_drawing(self):
        workspace = drawing()
        revision = self.save(workspace)
        plan = self.preview(workspace)
        workspace["excluded"] = [0, 2]
        self.save(workspace, revision)
        self.upload(plan, HTTPStatus.CONFLICT)
        self.controller.upload_job.assert_not_called()

    def test_roll_transfers_a_long_outline_as_two_open_sections_joined_at_local_zero(self):
        workspace = drawing()
        width = self.server.simulator.width
        outline = {**workspace["paths"][1], "partNumber": 76,
                   "points": [[40, 50], [width + 100, 50], [width + 100, 70], [40, 70]]}
        workspace["paths"] = [outline]
        workspace["excluded"] = []
        self.save(workspace)
        plan = self.preview(workspace)
        self.assertEqual((plan["mode"], plan["issues"], plan["canUpload"], plan["hasContinuations"]),
                         ("roll", [], True, True))
        first_page, second_page = plan["pages"]
        boundary = first_page["endX"]
        self.assertTrue(first_page["canStart"])
        self.assertFalse(second_page["canStart"])
        self.assertEqual(first_page["outgoingSeams"], second_page["incomingSeams"])
        self.assertEqual(first_page["outgoingSeams"], plan["seams"])
        self.assertEqual({(seam["x"], seam["y"]) for seam in plan["seams"]}, {(boundary, 50), (boundary, 70)})

        self.controller.auto_run_readback = None
        self.upload(plan, HTTPStatus.BAD_REQUEST, autoRunOff=True)
        self.upload(plan, HTTPStatus.CONFLICT, page=2, autoRunOff=True, advanceConfirmed=True)
        self.controller.upload_job.assert_not_called()
        first = self.upload(plan, autoRunOff=True, advanceConfirmed=True)
        self.report_live(first, 8, "ready")
        self.upload(plan, HTTPStatus.BAD_REQUEST, autoRunOff=True)  # A ready-section retry still requires alignment.
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 11}}
        self.start(plan, first)
        self.upload(plan, HTTPStatus.CONFLICT, page=2, autoRunOff=True, advanceConfirmed=True)

        self.report_live(first, 4, "completed", index=first["points"], startedAt=11, endedAt=12, completedPages=1)
        self.assertEqual(self.request("/api/controller-live", {})["roll"]["nextPage"], 2)
        self.upload(plan, HTTPStatus.BAD_REQUEST, page=2, autoRunOff=True)
        self.report_live(first, 50, "feeding")
        self.request("/api/controller-operation", {"action": "advance-roll", "controlToken": "control",
                                                   "planId": plan["planId"], "page": 2}, HTTPStatus.CONFLICT)
        self.upload(plan, HTTPStatus.CONFLICT, page=2, autoRunOff=True, advanceConfirmed=True)
        live = self.report_live(first, 5, "completed", startedAt=11, endedAt=12, completedPages=1)
        # Releasing the material can reset the controller's last job index after observed completion.
        live["indexLimit"] = 0
        live["run"].update(index=None, indexLimit=None)
        self.position_next_head(plan, 2)
        second = self.upload(plan, page=2, autoRunOff=True, advanceConfirmed=True)
        self.assertEqual((second["roll"]["completedPages"], second["roll"]["page"]), (1, 2))

        def vertices(call):
            job, finalization, _ = call.args
            self.assertEqual(finalization.acknowledgement, b"endok")
            body = b"".join(chunk.payload.split(b"<", 1)[0] for chunk in job.chunks)
            return [(int(move), float(x), float(y)) for move, x, y in
                    re.findall(rb"\(([01]),4,([0-9.]+),([0-9.]+),1\.00\)", body)]

        # Each section starts raised (0), then follows only original contour segments (1).
        # No additional line along the boundary closes either section's contour.
        before, after = map(vertices, self.controller.upload_job.call_args_list)
        end_x = round(boundary + 0.01, 3)
        remainder_x = round(width + 100 - boundary + 0.01, 3)
        self.assertEqual(before, [(0, end_x, 70.01), (1, 40.01, 70.01),
                                  (1, 40.01, 50.01), (1, end_x, 50.01)])
        self.assertEqual(after, [(0, 0.01, 50.01), (1, remainder_x, 50.01),
                                 (1, remainder_x, 70.01), (1, 0.01, 70.01)])
        self.report_live(second, 8, "ready")
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 21}}
        self.start(plan, second)
        self.report_live(second, 4, "completed", index=second["points"], startedAt=21, endedAt=22, completedPages=1)
        self.assertEqual(self.request("/api/controller-live", {})["roll"]["state"], "completed")
        self.request("/api/roll-reset", {"planId": plan["planId"], "controlToken": "control", "stopped": True})
        self.upload(plan, HTTPStatus.CONFLICT, page=2, autoRunOff=True, advanceConfirmed=True)
        self.assertEqual(self.controller.upload_job.call_count, 2)

    def test_xiao_ignores_stationary_notches_but_keeps_the_other_cut_paths(self):
        workspace = drawing()
        width = self.server.simulator.width
        outline = {"layer": "Крой", "closed": True, "partNumber": 1,
                   "points": [[10, 10], [20, 10], [20, 20], [10, 20]]}
        artifact = {"layer": "Насечки", "notch": True, "partNumber": 1,
                    "points": [[20, 15], [20.000001, 15]]}
        notch = {**artifact, "points": [[20, 17], [25, 17]]}
        next_pass = {**outline, "partNumber": 2,
                     "points": [[x + width, y] for x, y in outline["points"]]}
        workspace["excluded"] = []
        workspace["optimization"]["routeApplied"] = False

        for mode, extra in (("single", []), ("roll", [next_pass])):
            with self.subTest(mode=mode):
                workspace["paths"] = [outline, artifact, notch, *extra]
                plan = self.preview(workspace)
                self.assertEqual(plan["mode"], mode)
                self.assertTrue(plan["canUpload"], plan.get("uploadIssue") or plan["issues"])
                page = plan["pages"][0]
                self.assertEqual([path["index"] for path in page["paths"]], [0, 2])
                self.assertEqual(page["paths"][1]["points"], notch["points"])
                self.assertEqual(page["pathEndIndices"], [5, 7])
                if extra:
                    self.assertEqual(plan["pages"][1]["pathEndIndices"], [5])

    def test_xiao_omits_only_stationary_lines_on_a_numbered_outline(self):
        workspace = drawing()
        workspace["excluded"] = []
        workspace["optimization"]["routeApplied"] = False
        first = {"layer": "Крой", "closed": True, "partNumber": 1,
                 "points": [[10, 10], [20, 10], [20, 20], [10, 20]]}
        line = {"layer": "Крой", "closed": False, "partNumber": 2}

        for mode, offset in (("single", 0), ("roll", self.server.simulator.width)):
            with self.subTest(mode=mode):
                previous = [first] if offset else []
                outline = {**first, "partNumber": 2, "points": [[x + offset, y] for x, y in first["points"]]}
                x = offset + 15
                workspace["paths"] = [*previous, outline,
                                      {**line, "points": [[x, 12], [x, 12.0001]]},
                                      {**line, "points": [[x, 14], [x, 14.005]]},
                                      {**line, "points": [[x, 16.0004], [x, 16.0006]]}]
                plan = self.preview(workspace)
                self.assertEqual(plan["mode"], mode)
                self.assertTrue(plan["canUpload"], plan.get("uploadIssue") or plan["issues"])
                page = plan["pages"][len(previous)]
                self.assertEqual([path["index"] for path in page["paths"]], [len(previous) + i for i in (0, 2, 3)])
                self.assertEqual(page["pathEndIndices"], [5, 7, 9])

    def test_roll_prevalidates_a_later_section_before_transferring_the_first(self):
        workspace = drawing()
        width = self.server.simulator.width
        workspace["paths"] = [
            {"layer": "Крой", "closed": False, "points": [[10, 30], [width + 100, 30]]},
            {"layer": "Крой", "closed": False, "points": [[width + 100, 50], [width + 100, 50.0001]]},
        ]
        workspace["excluded"] = []
        self.save(workspace)
        plan = self.preview(workspace)
        self.assertFalse(plan["canUpload"])
        self.assertTrue(plan["canPrepareXiao"])
        self.assertIn("Проход 2 нельзя загрузить", plan["uploadIssue"])
        self.assertIn("после округления координат Xiao до 0,001 мм", plan["uploadIssue"])
        self.upload(plan, HTTPStatus.BAD_REQUEST, advanceConfirmed=True)
        self.controller.upload_job.assert_not_called()

    def test_trim_plan_identity_tracks_protected_geometry_without_route_optimization(self):
        job = {"paths": drawing()["paths"], "optimize": False, "materialWidthMm": 200}
        original = drawing_key(job, "test", 500, 500, 0)
        job["paths"][0]["partNumber"] = 1
        numbered = drawing_key(job, "test", 500, 500, 0)
        self.assertNotEqual(original, numbered)
        job["paths"][0]["notch"] = True
        self.assertNotEqual(numbered, drawing_key(job, "test", 500, 500, 0))

    def test_manual_trim_range_persists_and_changes_safe_direct_upload(self):
        self.server.extended_waste_trim = False
        draft = drawing()
        draft["paths"] = [{"layer": "part", "closed": True, "partNumber": 1,
                           "points": [[10, 10], [50, 10], [50, 30], [10, 30]]}]
        draft["excluded"] = []
        draft["optimization"]["nesting"] = {"widthMm": 90, "gapMm": 3, "marginMm": 6, "rotation": "none"}

        def preview_saved():
            saved = self.server.workspace.read()["workspace"]
            job, filename = self.server.workspace_drawing(saved)
            return self.request("/api/cut-plan", {"job": job, "filename": filename})

        revision = self.save(draft)
        baseline = preview_saved()

        selected = {"minY": 12.5004, "maxY": 73.0006}
        draft["optimization"]["passTrimRanges"] = [{"pass": 1, **selected}]
        revision = self.save(draft, revision)
        saved = self.server.workspace.read()["workspace"]
        job, filename = self.server.workspace_drawing(saved)
        self.assertEqual(job["passTrimRanges"], [{"pass": 1, **selected}])
        plan = self.request("/api/cut-plan", {"job": job, "filename": filename})
        self.assertNotEqual(plan["planId"], baseline["planId"])
        trim = plan["pages"][0]["wasteTrim"]
        self.assertEqual(trim["range"], selected)
        self.assertEqual(sorted(trim["paths"][0]["points"]), [[56, 12.501], [56, 73]])
        self.upload(plan)
        encoded = self.controller.upload_job.call_args.args[0]
        self.assertEqual(sorted(encoded.vertex(index)[0][1] for index in (6, 7)), [12.511, 73.01])

        invalid_range = {"minY": 0, "maxY": 91}
        draft["optimization"]["passTrimRanges"] = [{"pass": 1, **invalid_range}]
        revision = self.save(draft, revision)
        invalid = preview_saved()
        self.assertFalse(invalid["canUpload"])
        self.assertFalse(invalid["canPrepareXiao"])
        self.assertEqual(invalid["issues"][0]["code"], "invalid_pass_trim_range")
        self.assertEqual(invalid["pages"][0]["wasteTrim"]["requestedRange"], invalid_range)
        self.upload(invalid, expected=HTTPStatus.BAD_REQUEST)
        self.controller.upload_job.assert_called_once()

        draft["optimization"]["skipTrimPasses"] = [1]
        self.save(draft, revision)
        disabled = preview_saved()
        self.assertTrue(disabled["canUpload"])
        self.assertEqual(disabled["pages"][0]["wasteTrim"]["requestedRange"], invalid_range)

    def test_common_trim_range_from_workspace_controls_each_pass_and_plan_identity(self):
        self.server.extended_waste_trim = False
        draft = drawing()
        draft["paths"] = [{"layer": "part", "closed": True, "partNumber": index,
                           "points": [[x, 10], [x + 40, 10], [x + 40, 30], [x, 30]]}
                          for index, x in enumerate((10, 2600), 1)]
        draft["excluded"] = []
        selected = {"minY": 12, "maxY": 73}
        legacy_range = {"minY": 0, "maxY": 80}
        draft["optimization"].update(nesting={"widthMm": 90, "gapMm": 3, "marginMm": 6, "rotation": "none"},
                                     wasteTrimRange=selected, passTrimRanges=[{"pass": 1, **legacy_range}])
        self.save(draft)
        job, filename = self.server.workspace_drawing(self.server.workspace.read()["workspace"])
        self.assertEqual(job["wasteTrimRange"], selected)

        def preview(job):
            return self.request("/api/cut-plan", {"job": job, "filename": filename})

        common = preview(job)
        self.assertEqual(common["wasteTrimRange"], selected)
        self.assertEqual([page["wasteTrim"]["range"] for page in common["pages"]], [selected, selected])
        changed_legacy = preview({**job, "passTrimRanges": [{"pass": 2, "minY": 2, "maxY": 70}]})
        self.assertEqual(changed_legacy["planId"], common["planId"])

        changed_common = preview({**job, "wasteTrimRange": {**selected, "maxY": 74}})
        self.assertNotEqual(changed_common["planId"], common["planId"])
        legacy = preview({key: value for key, value in job.items() if key != "wasteTrimRange"})
        self.assertIsNone(legacy["wasteTrimRange"])
        self.assertEqual([page["wasteTrim"]["range"] for page in legacy["pages"]],
                         [legacy_range, {"minY": 0, "maxY": 90}])
        self.assertNotEqual(legacy["planId"], common["planId"])
        self.controller.upload_job.assert_not_called()

    def test_waste_trim_is_last_in_direct_job_but_absent_from_xiao_dxf(self):
        draft = drawing()
        draft["paths"] = [{"layer": "part", "closed": True, "partNumber": 1,
                           "points": [[10, 10], [50, 10], [50, 30], [10, 30]]}]
        draft["excluded"] = []
        draft["optimization"]["nesting"] = {"widthMm": 90, "gapMm": 3, "marginMm": 6,
                                            "rotation": "quarter", "widthExplicit": True}
        revision = self.save(draft)
        job, filename = self.server.workspace_drawing(self.server.workspace.read()["workspace"])
        plan = self.request("/api/cut-plan", {"job": job, "filename": filename})
        page, = plan["pages"]
        self.assertEqual(page["pathEndIndices"], [5])
        self.assertEqual(page["wasteTrim"]["pathEndIndices"], [7])
        trim, = page["wasteTrim"]["paths"]
        self.assertEqual(sorted(trim["points"]), [[56, 0], [56, 90]])
        _, contents = self.server.prepare_xiao(plan["planId"])
        path = Path(self.directory.name) / "test.dxf"
        path.write_bytes(contents)
        self.assertEqual(len(ezdxf.readfile(path).modelspace().query("LWPOLYLINE")), 1)
        self.upload(plan)
        encoded = self.controller.upload_job.call_args.args[0]
        self.assertEqual(encoded.point_count, 7)
        for i, (x, y) in enumerate(trim["points"], start=6):
            point, knife_down = encoded.vertex(i)
            self.assertEqual(point, (x + .01, y + .01))
            self.assertEqual(knife_down, i == 7)
        draft["optimization"]["nesting"]["widthMm"] = 80
        self.save(draft, revision)
        self.upload(plan, expected=HTTPStatus.CONFLICT)
        self.controller.upload_job.assert_called_once()

    def test_roll_upload_advances_one_verified_page_at_a_time(self):
        _, _, plan = self.roll_plan()

        self.controller.auto_run_readback = None
        self.upload(plan, HTTPStatus.BAD_REQUEST)
        self.upload(plan, HTTPStatus.CONFLICT, page=2, autoRunOff=True)
        first = self.upload(plan, page=1, autoRunOff=True)
        self.assertEqual((first["roll"]["state"], first["roll"]["nextPage"]), ("ready", 1))
        self.assertTrue(self.controller.upload_job.call_args.kwargs["auto_run_off"])
        self.report_live(first, 8, "ready")
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 11}}
        self.assertEqual(self.start(plan, first)["roll"]["state"], "running")
        self.start(plan, first, HTTPStatus.CONFLICT)
        self.upload(plan, HTTPStatus.CONFLICT, page=2, advanceConfirmed=True, autoRunOff=True)

        def finish(started_at, upload, *, event=4):
            self.controller.read_live.return_value = {
                "responded": True, "busy": False, "position": {"x": 0, "y": 0, "z": 0},
                "lastEvent": {"code": event},
                "run": {"state": "completed", "startedAt": started_at, "endedAt": started_at + 1,
                        "fresh": True, "completedPages": 1, "index": 0, "indexLimit": upload["points"]},
            }
            return self.request("/api/controller-live", {})["roll"]

        self.assertEqual(finish(10, first)["state"], "running")
        self.assertEqual(finish(11, first, event=50)["state"], "running")
        after_first = finish(11, first)
        self.assertEqual((after_first["state"], after_first["completedPages"], after_first["nextPage"]),
                         ("advance", 1, 2))
        self.assertEqual(after_first["feedAfterMm"], plan["pages"][0]["feedAfterMm"])
        self.upload(plan, HTTPStatus.BAD_REQUEST, page=2, autoRunOff=True)
        self.upload(plan, HTTPStatus.CONFLICT, page=3, advanceConfirmed=True, autoRunOff=True)
        finish(11, first, event=50)
        self.upload(plan, HTTPStatus.CONFLICT, page=2, advanceConfirmed=True, autoRunOff=True)
        finish(11, first, event=11)
        self.position_next_head(plan, 2)
        second = self.upload(plan, page=2, advanceConfirmed=True, autoRunOff=True)
        self.assertEqual((second["roll"]["state"], second["roll"]["completedPages"]), ("ready", 1))
        encoded, _, _ = self.controller.upload_job.call_args.args
        x = plan["pages"][1]["paths"][0]["points"][0][0] - plan["pages"][1]["startX"]
        self.assertIn(f"(0,4,{x + 0.01:.3f},50.010,1.00)".encode(), encoded.chunks[0].payload)
        self.report_live(second, 8, "ready")
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 21}}
        self.start(plan, second)
        self.assertEqual(finish(21, second)["nextPage"], 3)

        self.position_next_head(plan, 3)
        third = self.upload(plan, page=3, advanceConfirmed=True, autoRunOff=True)
        self.report_live(third, 8, "ready")
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 31}}
        self.start(plan, third)
        complete = finish(31, third)
        self.assertEqual((complete["state"], complete["completedPages"], complete["nextPage"]),
                         ("completed", 3, None))
        self.upload(plan, HTTPStatus.CONFLICT, page=1, autoRunOff=True)
        actions = [call.args[0] for call in self.controller.operate.call_args_list]
        self.assertEqual(actions, ["cut", "cut", "cut"])
        self.assertEqual(self.controller.upload_job.call_count, 3)
        reset = {"planId": plan["planId"], "controlToken": "control", "stopped": False}
        self.request("/api/roll-reset", reset, HTTPStatus.BAD_REQUEST)
        self.assertIsNone(self.request("/api/roll-reset", {**reset, "stopped": True})["roll"])

    def test_live_cut_progress_tracks_verified_points_and_retains_final_journal(self):
        workspace = drawing()
        workspace["paths"] = [
            {"layer": "Крой", "closed": False, "points": [[x, 50], [x + 10, 70]]}
            for x in (20, 60, 2600)
        ]
        workspace["excluded"] = []
        self.save(workspace)
        plan = self.preview(workspace)
        self.assertEqual([page["pathEndIndices"] for page in plan["pages"]], [[2, 4], [2]])
        first = self.upload(plan)
        self.assertEqual((first["cutProgress"]["state"], first["cutProgress"]["page"]), ("ready", 1))
        self.report_live(first, 8, "ready")
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 11}}
        self.start(plan, first)

        self.report_live(first, 3, "running", startedAt=10, completedIndex=4)
        self.assertEqual(self.request("/api/controller-live", {})["cutProgress"]["index"], 0)
        self.report_live(first, 3, "running", startedAt=11, startedReceipt="other", completedIndex=4)
        live = self.request("/api/controller-live", {})
        self.assertEqual(live["cutProgress"]["index"], 0)
        self.assertNotIn("drawingPosition", live)
        self.report_live(first, 3, "running", startedAt=11, completedIndex=2)
        progress = self.request("/api/controller-live", {})["cutProgress"]
        self.assertEqual((progress["index"], progress["indexLimit"], progress["completedPages"]), (2, 4, 0))
        self.report_live(first, 3, "running", startedAt=11, completedIndex=0)
        self.assertEqual(self.request("/api/controller-live", {})["cutProgress"]["index"], 2)

        self.report_live(first, 4, "completed", startedAt=11, endedAt=12, completedPages=1)
        progress = self.request("/api/controller-live", {})["cutProgress"]
        self.assertEqual((progress["state"], progress["page"], progress["index"]), ("advance", 1, 4))
        self.position_next_head(plan, 2)
        second = self.upload(plan, page=2, advanceConfirmed=True)
        self.assertEqual((second["cutProgress"]["index"], second["cutProgress"]["completedPages"]), (0, 1))
        self.assertEqual(second["cutProgress"]["events"][-2]["kind"], "page_completed")
        self.report_live(second, 8, "ready")
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 21}}
        self.start(plan, second)
        report = self.report_live(second, 3, "running", index=2, completedIndex=1, startedAt=21,
                                  startedReceipt=second["jobReceipt"])
        report["position"] = {"x": 40.01, "y": 50.01, "z": 0}
        live = self.request("/api/controller-live", {})
        point = live["drawingPosition"]
        self.assertEqual((point["planId"], point["page"]), (plan["planId"], 2))
        self.assertAlmostEqual(point["x"], plan["pages"][1]["startX"] + 40)
        self.assertAlmostEqual(point["y"], 50)
        self.assertEqual(live["position"], report["position"])
        route = live["routePosition"]
        self.assertEqual((route["page"], route["index"]), (2, 1))
        expected_x, expected_y = plan["pages"][1]["paths"][0]["points"][0]
        self.assertAlmostEqual(route["x"], expected_x)
        self.assertAlmostEqual(route["y"], expected_y)
        self.report_live(second, 3, "running", startedAt=21)["busy"] = True
        self.assertNotIn("drawingPosition", self.request("/api/controller-live", {}))
        self.report_live(second, 4, "completed", startedAt=21, endedAt=22, completedPages=1)
        live = self.request("/api/controller-live", {})
        self.assertNotIn("drawingPosition", live)
        self.assertEqual((live["cutProgress"]["state"], live["cutProgress"]["completedPages"]), ("completed", 2))
        self.assertEqual(live["cutJournal"][-1]["kind"], "cut_completed")
        self.assertEqual(sum(entry["kind"] == "cut_completed" for entry in live["cutJournal"]), 1)
        self.assertEqual(CutJournal(self.server.cut_journal.path).snapshot(), live["cutJournal"])
        reset = self.request("/api/roll-reset", {"planId": plan["planId"], "controlToken": "control", "stopped": True})
        self.assertIsNone(reset["cutProgress"])
        self.assertEqual(reset["cutJournal"], live["cutJournal"])

    def test_single_cut_progress_is_reported_without_roll_session(self):
        workspace = drawing()
        self.save(workspace)
        plan = self.preview(workspace)
        self.assertEqual(plan["pages"][0]["pathEndIndices"], [2, 6])
        upload = self.upload(plan)
        self.assertIsNone(upload["roll"])
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 11}}
        self.start(plan, upload)
        self.report_live(upload, 4, "completed", startedAt=11, endedAt=12, completedPages=1)
        live = self.request("/api/controller-live", {})
        self.assertEqual(live["cutProgress"]["state"], "completed")
        self.assertEqual(live["cutJournal"][-1]["kind"], "cut_completed")

    def test_live_route_position_uses_only_the_bound_run_and_current_encoded_segment(self):
        workspace = drawing()
        self.save(workspace)
        plan = self.preview(workspace)
        upload = self.upload(plan)
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 11}}
        self.start(plan, upload)
        receipt = {"startedAt": 11, "startedReceipt": upload["jobReceipt"]}

        self.report_live(upload, 3, "running", index=1, completedIndex=0, **receipt)
        self.assertNotIn("routePosition", self.request("/api/controller-live", {}))

        report = self.report_live(upload, 3, "running", index=2, completedIndex=1, **receipt)
        report["position"] = {"x": 125, "y": 330, "z": 0}
        live = self.request("/api/controller-live", {})
        self.assertEqual(live["position"], report["position"])
        self.assertEqual(live["routePosition"], {"planId": plan["planId"], "page": 1, "index": 1,
                                                "x": 20, "y": 30, "kind": "cut", "source": "completed-index"})
        self.assertEqual(self.request("/api/controller-live", {})["routePosition"], live["routePosition"])

        report = self.report_live(upload, 9, "paused", index=3, completedIndex=2, **receipt)
        report["position"] = {"x": 35.01, "y": 45.01, "z": 0}
        point = self.request("/api/controller-live", {})["routePosition"]
        self.assertEqual((point["index"], point["kind"], point["source"]), (2, "travel", "controller-position"))
        self.assertAlmostEqual(point["x"], 35)
        self.assertAlmostEqual(point["y"], 45)

        for overrides in ({"startedReceipt": "another"}, {"startedAt": 12}, {"fresh": False},
                          {"indexRegressed": True}, {"index": 1}, {"indexLimit": upload["points"] + 1}):
            with self.subTest(overrides=overrides):
                self.report_live(upload, 3, "running", **{**receipt, "completedIndex": 2, "index": 3, **overrides})
                live = self.request("/api/controller-live", {})
                self.assertNotIn("routePosition", live)
                self.assertEqual(live["cutProgress"]["index"], 2)

    def test_roll_can_start_at_selected_page_and_only_advance_from_there(self):
        _, _, plan = self.roll_plan()
        self.upload(plan, HTTPStatus.CONFLICT, page=2)
        second = self.upload(plan, page=2, advanceConfirmed=True)
        self.assertEqual((second["page"], second["roll"]["firstPage"], second["roll"]["completedPages"]), (2, 2, 0))
        self.report_live(second, 8, "ready")
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 21}}
        self.start(plan, second)
        self.report_live(second, 4, "completed", startedAt=21, endedAt=22, completedPages=1)
        advance = self.request("/api/controller-live", {})["roll"]
        self.assertEqual((advance["state"], advance["completedPages"], advance["nextPage"]), ("advance", 1, 3))
        self.upload(plan, HTTPStatus.CONFLICT, page=1, advanceConfirmed=True)
        self.upload(plan, HTTPStatus.CONFLICT, page=2, advanceConfirmed=True)

        self.position_next_head(plan, 3)
        third = self.upload(plan, page=3, advanceConfirmed=True)
        self.report_live(third, 8, "ready")
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 31}}
        self.start(plan, third)
        self.report_live(third, 4, "completed", startedAt=31, endedAt=32, completedPages=1)
        complete = self.request("/api/controller-live", {})["roll"]
        self.assertEqual((complete["state"], complete["firstPage"], complete["completedPages"], complete["nextPage"]),
                         ("completed", 2, 2, None))

    def test_roll_adopts_verified_panel_start_and_advances_the_loaded_section(self):
        workspace, revision, plan = self.roll_plan(route_applied=False)
        first = self.upload(plan)
        workspace["view"].update(zoom=2, grid=False)
        self.save(workspace, revision)
        panel_run = {"startedAt": 11, "startedFromPanel": True, "startedReceipt": first["jobReceipt"]}
        self.report_live(first, 3, "running", index=1, **panel_run)

        # A retry before the next live poll also notices that the panel already started this page.
        self.upload(plan, HTTPStatus.CONFLICT)
        roll = self.request("/api/controller-live", {})["roll"]
        self.assertEqual((roll["state"], roll["nextPage"]), ("running", None))
        self.start(plan, first, HTTPStatus.CONFLICT)
        self.controller.operate.assert_not_called()
        self.controller.upload_job.assert_called_once()

        self.report_live(first, 4, "completed", endedAt=22, completedPages=1, **panel_run)
        after_first = self.request("/api/controller-live", {})["roll"]
        self.assertEqual((after_first["state"], after_first["completedPages"], after_first["nextPage"]),
                         ("advance", 1, 2))
        self.position_next_head(plan, 2)
        second = self.upload(plan, page=2, advanceConfirmed=True)
        self.assertEqual((second["roll"]["page"], second["roll"]["state"]), (2, "ready"))

    def test_unattributed_panel_completion_cannot_advance_or_reload_page(self):
        _, _, plan = self.roll_plan()
        first = self.upload(plan)
        self.report_live(first, 4, "ready")
        self.start(plan, first, HTTPStatus.CONFLICT)
        roll = self.request("/api/controller-live", {})["roll"]
        self.assertEqual((roll["state"], roll["completedPages"], roll["nextPage"]), ("unknown", 0, None))
        self.upload(plan, HTTPStatus.CONFLICT)
        self.upload(plan, HTTPStatus.CONFLICT, page=2, advanceConfirmed=True)
        self.controller.operate.assert_not_called()
        self.controller.upload_job.assert_called_once()

    def test_sticky_completion_event_from_before_upload_does_not_block_new_page(self):
        def transfer_after_completion(job, finish, page_add, **options):
            return {**self.acknowledge_transfer(job, finish, page_add, **options), "baselineEvent": {"code": 4}}

        _, _, plan = self.roll_plan()
        self.controller.upload_job.side_effect = transfer_after_completion
        first = self.upload(plan)
        self.report_live(first, 4, "ready")
        self.assertEqual(self.request("/api/controller-live", {})["roll"]["state"], "ready")
        self.controller.operate.return_value = {"sent": True, "run": {"state": "starting", "startedAt": 11}}
        self.assertEqual(self.start(plan, first)["roll"]["state"], "running")

    def test_roll_never_binds_a_panel_run_with_a_different_upload_receipt(self):
        _, _, plan = self.roll_plan()
        first = self.upload(plan)
        panel_run = {"startedAt": 11, "startedFromPanel": True, "startedReceipt": "another-upload"}
        self.report_live(first, 3, "running", index=1, **panel_run)
        self.assertEqual(self.request("/api/controller-live", {})["roll"]["state"], "unknown")
        self.report_live(first, 4, "completed", endedAt=22, completedPages=1, **panel_run)
        roll = self.request("/api/controller-live", {})["roll"]
        self.assertEqual((roll["state"], roll["completedPages"], roll["nextPage"]), ("unknown", 0, None))

    def test_confirmed_browser_stop_does_not_require_control_session(self):
        self.request("/api/controller-operation", {"action": "cancel-cut"})
        self.controller.require_control.assert_not_called()
        self.controller.operate.assert_called_once()
        self.assertEqual(self.controller.operate.call_args.args[0], "cancel-cut")
        self.assertIs(self.controller.operate.call_args.kwargs["confirmed_stop"], True)

    def test_roll_detects_a_continuation_of_numbered_part_without_crossing_a_contour(self):
        workspace = drawing()
        workspace["paths"] = [
            {"layer": "Крой", "closed": False, "partNumber": 1, "points": [[x, 50], [x + 10, 70]]}
            for x in (20, 2600)
        ]
        workspace["excluded"] = []
        self.save(workspace)
        plan = self.preview(workspace)
        self.assertEqual((plan["mode"], plan["seams"], plan["canUpload"], plan["hasContinuations"]),
                         ("roll", [], True, True))
        self.assertEqual([page["canStart"] for page in plan["pages"]], [True, False])
        self.upload(plan, HTTPStatus.BAD_REQUEST)
        self.upload(plan, HTTPStatus.CONFLICT, page=2, advanceConfirmed=True)
        self.controller.upload_job.assert_not_called()

    def test_uncertain_roll_transfer_requires_stopped_reset_before_retry(self):
        workspace = drawing()
        workspace["paths"][1]["points"] = [[2600, 50], [2610, 50], [2610, 70]]
        self.save(workspace)
        plan = self.preview(workspace)
        self.controller.upload_job.side_effect = None
        self.controller.upload_job.return_value = {
            "uploaded": False, "phase": "verification", "commitSent": True, "points": 2, "uploadUncertain": True,
        }
        self.assertEqual(self.upload(plan)["roll"]["state"], "unknown")
        self.upload(plan, HTTPStatus.CONFLICT)
        self.controller.upload_job.assert_called_once()

        self.controller.read_live.return_value = {
            "responded": True, "busy": False, "position": {"x": 0, "y": 0, "z": 0},
            "lastEvent": {"code": 50}, "run": {"state": "error", "startedAt": None, "fresh": True},
        }
        reset = {"planId": plan["planId"], "controlToken": "control", "stopped": True}
        self.request("/api/roll-reset", reset, HTTPStatus.BAD_REQUEST)
        self.controller.read_live.return_value["lastEvent"]["code"] = 5
        self.assertIsNone(self.request("/api/roll-reset", reset)["roll"])

    def test_prepare_xiao_download_preserves_optimized_roll_geometry(self):
        workspace = drawing()
        workspace["paths"][1]["points"] = [[5050, 50], [5060, 50], [5060, 70]]
        self.save(workspace)
        plan = self.preview(workspace)
        self.assertEqual((plan["mode"], plan["seams"], plan["canPrepareXiao"]), ("roll", [], True))

        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            client.request("POST", "/api/prepare-xiao", json.dumps({"planId": plan["planId"]}),
                           {"Content-Type": "application/json"})
            response = client.getresponse()
            contents = response.read()
        self.assertEqual(response.status, HTTPStatus.OK)
        self.assertEqual(response.getheader("Content-Type"), "application/dxf")
        self.assertIn("filename*=UTF-8''", response.getheader("Content-Disposition"))
        dxf = ezdxf.read(io.StringIO(contents.decode("cp1251")))
        mark, outline = dxf.modelspace()
        self.assertEqual(dxf.units, 4)
        self.assertEqual(mark.dxftype(), "LINE")
        self.assertEqual(outline.dxftype(), "LWPOLYLINE")
        self.assertEqual([list(mark.dxf.start)[:2], list(mark.dxf.end)[:2]], plan["pages"][0]["paths"][0]["points"])
        self.assertEqual([list(point) for point in outline.get_points("xy")], plan["pages"][-1]["paths"][0]["points"])
        self.assertTrue(outline.closed)
        self.controller.upload_job.assert_not_called()
        self.controller.operate.assert_not_called()

    def test_prepare_xiao_handoff_requires_current_plan_and_uses_whole_contours(self):
        workspace = drawing()
        workspace["paths"][1]["points"] = [[40, 50], [2600, 50], [2600, 70], [40, 70]]
        revision = self.save(workspace)
        plan = self.preview(workspace)
        self.assertTrue(plan["seams"])
        options = {"planId": plan["planId"], "openInXiao": True}
        staging = Path(self.directory.name).resolve() / "staging"
        with patch("server.STAGING", staging), patch("xiao_desktop.open_dxf", return_value="queued") as handoff:
            result = self.request("/api/prepare-xiao", options)
            self.assertTrue(result["opened"])
            path = Path(result["path"])
            self.assertEqual(handoff.call_args.args[1], path)
            outline, = ezdxf.readfile(path).modelspace().query("LWPOLYLINE")
            self.assertTrue(outline.closed)
            self.assertEqual([list(point) for point in outline.get_points("xy")], workspace["paths"][1]["points"])
            workspace["paths"][1]["points"][0][0] += 1
            self.save(workspace, revision)
            self.request("/api/prepare-xiao", options, HTTPStatus.CONFLICT)
            self.assertEqual(handoff.call_count, 1)
            self.assertEqual(list(path.parent.iterdir()), [path])
        self.controller.require_control.assert_not_called()
        self.controller.upload_job.assert_not_called()
        self.controller.operate.assert_not_called()

    def test_nesting_returns_a_draft_without_changing_the_saved_drawing(self):
        workspace = drawing()
        workspace["paths"][1]["points"] = [[1000, 400], [1020, 400], [1020, 420], [1000, 420]]
        self.save(workspace)
        result = self.request("/api/nest", {
            "paths": [workspace["paths"][1]], "widthMm": 100, "gapMm": 5, "marginMm": 10, "rotation": "none",
        })
        self.assertEqual(result["partCount"], 1)
        first = result["paths"][0]
        self.assertEqual(first["layer"], "Крой")
        self.assertTrue(first["closed"])
        self.assertEqual({y for _, y in first["points"]}, {10, 30})
        self.assertEqual(self.server.workspace.read()["workspace"], workspace)
        self.controller.upload_job.assert_not_called()
        self.controller.operate.assert_not_called()

    def test_nesting_reports_which_outline_cannot_fit(self):
        paths = [{"layer": "Крой", "closed": True, "points": [[0, 0], [500, 0], [500, 300], [0, 300]]}]
        error = self.request("/api/nest", {"paths": paths, "widthMm": 100}, HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertEqual(error["indices"], [0])
        self.assertEqual(error["blockedPartCount"], 1)
        self.assertAlmostEqual(error["usableWidthMm"], 79.99)
        self.assertAlmostEqual(error["minimumPartWidthMm"], 300)
        self.assertAlmostEqual(error["minimumWidthMm"], 320.01)
        self.assertAlmostEqual(error["quarterTurnMinimumWidthMm"], 320.01)
        self.assertFalse(error["quarterTurnFits"])
        self.controller.upload_job.assert_not_called()

    def test_part_number_and_rotation_follow_all_paths_of_a_piece(self):
        outline = {"layer": "Крой", "closed": True, "points": [[0, 0], [80, 0], [80, 140], [0, 140]]}
        notch = {"layer": "Насечки", "closed": False, "points": [[40, -2], [40, 3]]}
        other = {"layer": "Крой", "closed": True,
                 "points": [[300, 0], [380, 0], [380, 90], [300, 90]]}
        identified = self.request("/api/nest-parts", {"paths": [notch, other, outline]})
        self.assertEqual(identified["parts"], [{"number": 1, "indices": [0, 2], "notchIndices": [0]},
                                              {"number": 2, "indices": [1], "notchIndices": []}])

        paths = [{**outline, "partNumber": 1, "partRotation": "quarter", "partAngle": 325.5},
                 {**notch, "partNumber": 1, "partAngle": 325.5},
                 {**other, "partNumber": 2, "partRotation": "none"}]
        laid_out = self.request("/api/nest", {"paths": paths, "widthMm": 112, "rotation": "none"})
        self.assertEqual([(part["partNumber"], part["angle"]) for part in laid_out["placements"]], [(1, 90), (2, 0)])
        self.assertEqual([path["partRotation"] for path in laid_out["paths"]], ["quarter", "quarter", "none"])
        self.assertEqual([path["partAngle"] for path in laid_out["paths"]], [55.5, 55.5, 0])
        self.assertEqual([path["notch"] for path in laid_out["paths"]], [False, True, False])
        self.assertEqual(self.request("/api/nest-parts", {"paths": laid_out["paths"]})["parts"], [
            {"number": 1, "indices": [0, 1], "notchIndices": [1], "rotation": "quarter"},
            {"number": 2, "indices": [2], "notchIndices": [], "rotation": "none"},
        ])

        paths[0]["partRotation"] = "none"
        settings = {"paths": paths, "widthMm": 112}
        for rotation in ("none", "quarter"):
            error = self.request("/api/nest", {**settings, "rotation": rotation}, HTTPStatus.UNPROCESSABLE_ENTITY)
            self.assertFalse(error["quarterTurnFits"])
            self.assertAlmostEqual(error["minimumWidthMm"], 162.01)

    def test_numbered_touching_pieces_stay_separate_and_invalid_overrides_are_rejected(self):
        first = {"layer": "Крой", "closed": True,
                 "points": [[0, 0], [100, 0], [100, 100], [0, 100]], "partNumber": 1}
        second = {"layer": "Крой", "closed": True,
                  "points": [[100, 0], [200, 0], [200, 100], [100, 100]], "partNumber": (1 << 53) - 1}
        third = {"layer": "Крой", "closed": False, "points": [[200, 0], [300, 0]]}
        identified = self.request("/api/nest-parts", {"paths": [first, second, third]})
        self.assertEqual(identified["parts"], [{"number": 1, "indices": [0], "notchIndices": []},
                                              {"number": (1 << 53) - 1, "indices": [1], "notchIndices": []},
                                              {"number": 2, "indices": [2], "notchIndices": []}])
        for invalid in (
            [{**first, "partNumber": True}],
            [{**third, "notch": 1}],
            [{**third, "partAngle": True}],
            [{**third, "partAngle": 360}],
            [{**third, "partRotation": "quarter"}],
            [{**first, "partRotation": "quarter"}, {**second, "partNumber": 1, "partRotation": "none"}],
        ):
            self.request("/api/nest-parts", {"paths": invalid}, HTTPStatus.BAD_REQUEST)

    def test_part_grouping_changes_plan_identity_when_used(self):
        path = {"layer": "Крой", "closed": False, "points": [[2380, 10], [2440, 10]]}
        other = {"layer": "Крой", "closed": False, "points": [[2500, 10], [3000, 10]]}
        filename = "Лекало.dxf"

        def preview(paths, optimize=True):
            return self.request("/api/cut-plan", {"filename": filename, "job": {"paths": paths, "optimize": optimize}})

        numbered = {**path, "partNumber": 1}
        rotated = {**numbered, "partRotation": "none"}
        self.assertEqual(preview([numbered])["planId"], preview([rotated])["planId"])
        self.assertEqual(preview([numbered]), preview([{**numbered, "partAngle": 275.25}]))
        self.assertEqual(preview([path], False)["planId"], preview([numbered], False)["planId"])
        separate = preview([path, other])
        together = preview([{**path, "partNumber": 1}, {**other, "partNumber": 1}])
        self.assertNotEqual(separate["planId"], together["planId"])
        self.assertNotEqual(separate["pages"][0]["endX"], together["pages"][0]["endX"])

    def test_nesting_and_cut_plan_share_the_table_pass_limit(self):
        paths = [{"closed": True, "points": [[0, y], [1240, y], [1240, y + 1350], [0, y + 1350]]}
                 for y in (0, 1400)]
        for allowance, limit in ((0.12, 2450), (70, 2430)):
            with self.subTest(allowance=allowance):
                self.controller.upload_page_add.return_value = allowance
                layout = self.request("/api/nest", {"paths": paths})
                plan = self.request("/api/cut-plan", {"job": {"paths": layout["paths"]}, "filename": "roll.dxf"})
                self.assertEqual(plan["passLimitMm"], limit)
                self.assertEqual((len(plan["pages"]), plan["issues"], plan["seams"]), (layout["pageCount"], [], []))
                self.assertTrue(all(page["endX"] - page["startX"] <= limit for page in plan["pages"]))

    def test_nesting_default_width_is_1380_mm_and_can_be_overridden(self):
        paths = [{"layer": "Крой", "closed": True, "points": [[0, 0], [500, 0], [500, 1400], [0, 1400]]}]
        error = self.request("/api/nest", {"paths": paths}, HTTPStatus.UNPROCESSABLE_ENTITY)
        self.assertEqual(error["indices"], [0])
        result = self.request("/api/nest", {"paths": paths, "widthMm": 1450})
        self.assertEqual(result["widthMm"], 1450)

    def test_nesting_reserves_twenty_mm_at_the_next_pass_and_trim_toggle_changes_the_plan(self):
        paths = [{"partNumber": index, "closed": True,
                  "points": [[0, y], [1100, y], [1100, y + 1300], [0, y + 1300]]}
                 for index, y in enumerate((0, 1400, 2800), 1)]
        layout = self.request("/api/nest", {"paths": paths, "widthMm": 1380, "gapMm": 15, "marginMm": 20})
        job = {"paths": layout["paths"], "materialWidthMm": 1380, "materialMarginMm": 20}
        payload = {"filename": "roll.dxf", "job": job}
        plan = self.request("/api/cut-plan", payload)
        first, following = plan["pages"]
        self.assertEqual(layout["pageCount"], 2)
        self.assertTrue(first["wasteTrim"]["enabled"])
        trim, = first["wasteTrim"]["paths"]
        edge = min(x for path in following["paths"] for x, _ in path["points"])
        self.assertGreaterEqual(edge - trim["points"][0][0], 20 - 1e-6)
        self.assertGreaterEqual(edge - following["startX"], 20 - 1e-6)
        updated = self.request("/api/cut-plan", {**payload, "job": {**job, "skipTrimPasses": [1]}})
        self.assertNotEqual(plan["planId"], updated["planId"])
        self.assertFalse(updated["pages"][0]["wasteTrim"]["enabled"])
        self.assertEqual(updated["pages"][0]["wasteTrim"]["paths"], [])
        self.assertEqual(updated["pages"][0]["paths"], first["paths"])
        self.assertEqual(updated["pages"][1]["wasteTrim"], following["wasteTrim"])

    def test_cad_notch_with_a_small_gap_moves_with_allowance_and_cuts_before_its_outline(self):
        outline = {"id": "outline", "type": "polyline", "layer": "Cut", "closed": True,
                   "points": [[20, 20], [100, 20], [100, 70], [20, 70]]}
        mark = {"id": "mark", "type": "line", "layer": "Notches", "notch": True,
                "start": [55, 20.1], "end": [55, 24]}
        resized = self.request("/api/cad/edit", {
            "entities": [outline, mark], "operation": "notch-depth-all", "options": {"depth": 5},
        })
        attached = next(entity for entity in resized["entities"] if entity["id"] == mark["id"])
        self.assertEqual(attached["parentId"], outline["id"])
        self.assertCountEqual([attached["start"], attached["end"]], [[55, 16], [55, 21]])

        offset = self.request("/api/cad/edit", {
            "entities": resized["entities"], "operation": "offset",
            "options": {"id": outline["id"], "distance": 2, "keepOriginal": True},
        })
        prepared = self.request("/api/cad/paths", {"entities": offset["entities"]})
        paths = prepared["paths"]
        self.assertEqual(len(paths), 2)
        notch = next(path for path in paths if path.get("notch"))
        contour = next(path for path in paths if path["closed"])
        self.assertEqual(notch["layer"], mark["layer"])
        self.assertEqual(notch["partNumber"], contour["partNumber"])
        self.assertCountEqual(notch["points"], [[55, 14], [55, 19]])
        self.assertEqual(min(y for _, y in contour["points"]), 18)

        layout = self.request("/api/nest", {"paths": paths, "widthMm": 1380})
        self.assertEqual(layout["partCount"], 1)
        laid_notch = next(path for path in layout["paths"] if path.get("notch"))
        laid_contour = next(path for path in layout["paths"] if path["closed"])
        edge = min(y for _, y in laid_contour["points"])
        self.assertAlmostEqual(edge - min(y for _, y in laid_notch["points"]), 4)
        self.assertAlmostEqual(max(y for _, y in laid_notch["points"]) - edge, 1)
        preview = self.request("/api/cut-plan", {
            "filename": "notch-allowance.dxf", "job": {"paths": layout["paths"], "materialWidthMm": 1380},
        })
        self.assertTrue(preview["canPrepareXiao"])
        notch_cut, outline_cut = preview["pages"][0]["paths"]
        self.assertFalse(notch_cut["closed"])
        self.assertTrue(outline_cut["closed"])

    def test_nesting_default_width_respects_machine_width(self):
        paths = [{"layer": "Крой", "closed": True, "points": [[0, 0], [500, 0], [500, 800], [0, 800]]}]
        self.assertEqual(self.request("/api/nest", {"paths": paths})["widthMm"], 1380)
        self.server.simulator.height = 1000
        self.assertEqual(self.server.default_fabric_width, 1000)
        self.assertEqual(self.request("/api/nest", {"paths": paths, "widthMm": None})["widthMm"], 1000)


if __name__ == "__main__":
    unittest.main()
