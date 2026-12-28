from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
import gzip
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from production_store import MOSCOW_TIME, ProductionStore, RecordNotFound, check_kit_geometry, verify_arrangement
from workspace import WorkspaceConflict


class ProductionTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = ProductionStore(Path(root.name) / "production.sqlite3")
        self.model = self.store.save_registry({"kind": "folder", "model": True, "name": "Диван"})
        self.folder = self.store.save_registry({"kind": "folder", "parent": self.model["id"], "name": "Обивка"})
        self.part = self.store.save_registry({"kind": "part", "parent": self.folder["id"], "name": "Сиденье",
                                               "entities": [{"id": "closed", "layer": "0", "type": "polyline",
                                                             "points": [[0, 0], [40, 0], [40, 30], [0, 30]], "closed": True}]})
        self.kit = self.store.save_registry({"kind": "kit", "name": "Сиденья", "members": [self.member(self.part, 2)]})
        self.order = self.store.save_order({"number": "260550", "modelId": self.model["id"], "quantity": 2})

    def test_save_part_with_micro_lines_keeps_the_outline_and_notches(self):
        micro = {"type": "line", "start": [0, 0], "end": [0.000001, 0.0000000134]}
        outline = self.part["entities"][0]
        notch = {"id": "mark", "type": "line", "start": [0, 5], "end": [3, 5],
                 "notch": True, "parentId": outline["id"]}
        entities = [dict(micro, id="a"), outline, dict(micro, id="b"), notch]
        payload = {"kind": "part", "name": "Контур", "entities": entities}
        part = self.store.save_registry(payload)
        self.assertEqual(len(part["paths"]), 2)
        self.assertEqual(sum(path["closed"] for path in part["paths"]), 1)
        self.assertEqual(sum(bool(path.get("notch")) for path in part["paths"]), 1)
        self.assertEqual([item["id"] for item in part["entities"]], ["a", outline["id"], "b", "mark"])
        again = self.store.save_registry(dict(payload, name="Копия", entities=part["entities"]))
        self.assertEqual(again["paths"], part["paths"])
        with self.assertRaisesRegex(ValueError, "замкнутую кромку"):
            self.store.save_registry(dict(payload, entities=[entities[0]]))

    @staticmethod
    def member(record, quantity=1):
        return {"id": record["id"], "quantity": quantity}

    def add_cut(self, name):
        self.order = self.store.save_cut({"action": "save-cut", "orderId": self.order["id"],
                                          "orderRevision": self.order["revision"], "name": name, "widthMm": 1500,
                                          "members": [self.member(self.kit)]})
        return self.order["cutId"]

    def arrange(self, cut_id):
        record = self.store.workspace(cut_id, "design")
        draft = record["workspace"]
        for path in draft["paths"]:
            path["points"] = [[x + 50 * path["partNumber"], y] for x, y in path["points"]]
        self.store.save_workspace({"cutId": cut_id, **record}, "design", verify_arrangement)

    def save_backup_layout(self, amount=1):
        draft = self.store.kit_layout(self.kit["id"], 1500, amount)
        for path in draft["workspace"]["paths"]:
            path["points"] = [[x + 50 * path["partNumber"], y] for x, y in path["points"]]
        return self.store.save_kit_layout(draft, verify_arrangement)

    def backup_model(self):
        return {"name": "Обивка.skp", "bounds": [[0, 0, 0], [20, 20, 0]], "nodes": [{
            "id": "root", "parent": None, "name": "Обивка", "visible": True,
            "vertices": [[0, 0, 0], [20, 0, 0], [0, 20, 0]], "triangles": [[0, 1, 2]],
            "faces": ["face"], "edges": [[0, 1], [1, 2], [2, 0]],
        }]}

    def test_part_pairs_survive_move_copy_trash_and_backup(self):
        part, store = self.part, self.store
        sides = [store.save_registry({"kind": "part", "name": title, "entities": part["entities"]})
                 for title in ("Левая боковина", "Правая боковина")]
        other_ids = {side["id"] for side in sides}
        store.update_part_pairs({"id": part["id"], "add": list(other_ids)})
        self.assertEqual(set(store.registry(part["id"])["pairedPartIds"]), other_ids)
        for side in sides:
            self.assertEqual(store.registry(side["id"])["pairedPartIds"], [part["id"]])

        with self.assertRaises(ValueError):
            store.update_part_pairs({"id": part["id"], "add": [self.folder["id"]], "remove": [sides[0]["id"]]})
        self.assertEqual(set(store.registry(part["id"])["pairedPartIds"]), other_ids)
        store.update_part_pairs({"id": sides[0]["id"], "remove": [part["id"]]})
        self.assertNotIn("pairedPartIds", store.registry(sides[0]["id"]))
        store.update_part_pairs({"id": sides[0]["id"], "add": [part["id"]]})

        moved, = store.move_registry_selection({"entries": [sides[0]], "parent": self.folder["id"]})["entries"]
        self.assertEqual(store.registry(moved["id"])["pairedPartIds"], [part["id"]])
        trashed = store.trash_registry(self.folder)
        self.assertNotIn("pairedPartIds", store.registry(sides[1]["id"]))
        store.restore_trashed_registry(trashed)
        copied, = store.copy_registry_selection({"entries": [store.registry(self.folder["id"])], "parent": None})["entries"]
        clones = {entry["name"]: entry for entry in store.registry()["entries"] if entry["parent"] == copied["id"]}
        self.assertEqual(clones[part["name"]]["pairedPartIds"], [clones[moved["name"]]["id"]])
        snapshot = store.export_registry()
        restored = ProductionStore(store.path.with_name("pairs.sqlite3"))
        restored.restore_registry(snapshot)
        self.assertEqual(restored.export_registry(), snapshot)
        restored.purge_registry_trash(restored.trash_registry(restored.registry(sides[1]["id"])))
        self.assertEqual(restored.registry(part["id"])["pairedPartIds"], [moved["id"]])

    def test_published_part_pairs_are_frozen_across_fabrics_until_republication(self):
        store = self.store
        side, outside = [store.save_registry({"kind": "part", "name": name, "entities": self.part["entities"]})
                         for name in ("Боковина", "Донышко")]
        part_id = self.part["id"]
        store.update_part_pairs({"id": part_id, "add": [side["id"], outside["id"]]})
        front = self.add_cut("Основная ткань")
        order = store.save_cut({"action": "save-cut", "orderId": self.order["id"], "orderRevision": self.order["revision"],
                                "name": "Подкладка", "widthMm": 1500, "members": [self.member(side)]})
        back = order["cutId"]
        self.arrange(front)
        self.arrange(back)
        design = store.workspace(front, "design")
        pairs = {pair["name"]: pair for pair in design["partPairs"][1]}
        self.assertEqual(pairs["Боковина"]["locations"], [{"fabric": "Подкладка", "number": "2"}])
        self.assertTrue(pairs["Донышко"]["outside"])
        issued = store.publish_order(order, verify_arrangement)
        before = store.workspace(front, "operator")
        self.assertEqual(before["partPairs"], design["partPairs"])
        store.update_part_pairs({"id": part_id, "remove": [side["id"], outside["id"]]})
        self.assertEqual(store.workspace(front, "operator"), before)
        reopened = store.reopen_order(issued)
        self.assertNotIn("partPairs", store.workspace(front, "design"))
        store.publish_order(reopened, verify_arrangement)
        after = store.workspace(front, "operator")
        self.assertNotIn("partPairs", after)
        self.assertEqual(after["cutRevision"], before["cutRevision"])
        self.assertEqual(after["workspace"], before["workspace"])

    def test_legacy_layout_does_not_assign_pair_to_an_ambiguous_part(self):
        store = self.store
        part = self.part
        twin = store.save_registry({"kind": "part", "name": part["name"], "entities": part["entities"]})
        side = store.save_registry({"kind": "part", "name": "Боковина", "entities": part["entities"]})
        store.update_part_pairs({"id": part["id"], "add": [side["id"]]})
        order = store.save_cut({"action": "save-cut", "orderId": self.order["id"],
                                "orderRevision": self.order["revision"], "name": "Ткань", "widthMm": 1500,
                                "members": [self.member(part), self.member(twin)]})
        cut = order["cutId"]
        self.arrange(cut)
        self.assertIn("partPairs", store.workspace(cut, "design"))
        with store.connect(write=True) as db:
            db.execute("UPDATE cuts SET data=json_remove(data, '$.partRegistryIds') WHERE id=?", (cut,))
        self.assertNotIn("partPairs", store.workspace(cut, "design"))
        store.publish_order(order, verify_arrangement)
        self.assertNotIn("partPairs", store.workspace(cut, "operator"))

    def test_shared_cad_developers_are_atomic_and_survive_database_backup(self):
        self.assertEqual(self.store.cad_developers(), {"names": [], "defaultName": ""})
        update = self.store.update_cad_developers
        self.assertEqual(update({"action": "remember", "name": "  Анна  "}),
                         {"names": ["Анна"], "defaultName": ""})
        self.assertEqual(update({"action": "set-default", "name": "АННА"}),
                         {"names": ["Анна"], "defaultName": "Анна"})
        part = self.store.save_registry({**self.part, "partLegend": {"developer": "Анна"}})
        removed = update({"action": "remove", "name": "анна"})
        self.assertEqual(removed, {"names": [], "defaultName": ""})
        self.store.save_registry({**part, "name": "Переименовано"})
        self.assertEqual(self.store.registry(part["id"])["partLegend"]["developer"], "Анна")
        self.assertEqual(self.store.cad_developers(), removed)
        self.assertEqual(update({"action": "set-default", "name": "Борис"}),
                         {"names": ["Борис"], "defaultName": "Борис"})
        self.assertEqual(update({"action": "set-default", "name": " "}),
                         {"names": ["Борис"], "defaultName": ""})

        developers = [f"Разработчик {index:02}" for index in range(24)]
        with ThreadPoolExecutor(max_workers=8) as workers:
            list(workers.map(lambda developer: update({"action": "remember", "name": developer}), developers))
        expected = {"names": ["Борис", *developers], "defaultName": ""}
        target = ProductionStore(self.store.path.with_name("developers-backup.sqlite3"))
        self.assertEqual(ProductionStore(self.store.path).cad_developers(), expected)
        self.store.backup(target.path)
        self.assertEqual(target.cad_developers(), expected)
        target.restore_registry(self.store.export_registry())
        self.assertEqual(target.cad_developers(), expected)
        for action, value in (("remember", " "), ("remove", ""), ("set-default", None), ("remember", "bad\nname")):
            with self.subTest(action=action), self.assertRaises(ValueError):
                update({"action": action, "name": value})

    def test_cad_developers_seed_only_once_from_active_part_signatures(self):
        payload = {"kind": "part", "name": "Деталь", "entities": self.part["entities"]}
        with patch("production_store.utc_now", return_value="2026-11-25T10:03:00.000Z"):
            self.store.save_registry({**payload, "parent": self.folder["id"], "partLegend": {"developer": "Анна"}})
        with patch("production_store.utc_now", return_value="2026-11-26T10:03:00.000Z"):
            for developer in ("АННА", "Из корзины", ""):
                part = self.store.save_registry({**payload, "partLegend": {"developer": developer}})
                if developer == "Из корзины":
                    self.store.trash_registry(part)
        snapshot = self.store.export_registry()
        self.assertEqual(self.store.cad_developers(), {"names": ["Анна"], "defaultName": ""})
        self.store.update_cad_developers({"action": "remove", "name": "АННА"})
        self.store.restore_registry(snapshot)
        self.assertEqual(ProductionStore(self.store.path).cad_developers(), {"names": [], "defaultName": ""})

        initialized = ProductionStore(self.store.path.with_name("already-initialized.sqlite3"))
        self.assertEqual(initialized.cad_developers(), {"names": [], "defaultName": ""})
        initialized.restore_registry(snapshot)
        self.assertEqual(initialized.cad_developers(), {"names": [], "defaultName": ""})
        fresh = ProductionStore(self.store.path.with_name("fresh.sqlite3"))
        fresh.restore_registry(snapshot)
        self.assertEqual(fresh.cad_developers(), {"names": ["Анна"], "defaultName": ""})

    def test_draft_source_links_parts_without_creating_drawing_and_survives_registry_changes(self):
        draft_key = "a" * 32
        contour = self.part["entities"][0]
        part = self.store.save_registry({"kind": "part", "name": "Из черновика", "entities": [contour],
                                         "pattern": {"id": "pattern", "number": "1", "name": "Деталь"},
                                         "sourceDrawingKey": draft_key, "sourceEntityIds": [contour["id"]]})
        self.assertEqual(part["sourceEntityIds"], [contour["id"]])
        summaries = {item["id"]: item for item in self.store.registry()["entries"]}
        self.assertNotIn("drawing", [item["kind"] for item in summaries.values()])
        self.assertEqual(summaries[part["id"]]["sourceDrawingKey"], draft_key)
        self.assertEqual(self.store.drawing_parts(source_key=draft_key)["entries"][0]["id"], part["id"])
        payload = {"kind": "drawing", "name": "Источник", "entities": [contour], "sourceDrawingKey": draft_key}
        drawing = self.store.save_registry(payload)
        self.assertEqual(drawing["sourceDrawingKey"], draft_key)
        with self.assertRaises(WorkspaceConflict):
            self.store.save_registry(payload)
        with self.assertRaises(WorkspaceConflict):
            self.store.save_registry({**part, "sourceDrawingKey": "b" * 32})

        self.store.move_registry_selection({"entries": [drawing, part], "parent": self.folder["id"]})
        part = self.store.registry(part["id"])
        revised_id = "changed-source-contour"
        part = self.store.save_registry({**part, "sourceEntityIds": [revised_id]})
        self.store.save_registry({"id": part["id"], "revision": part["revision"], "parent": None,
                                  "kind": "part", "name": "Новое название", "entities": [contour]})
        entries = self.store.drawing_parts(drawing["id"])["entries"]
        self.assertEqual([(entry["id"], entry["name"], entry["parent"], entry["sourceEntityIds"]) for entry in entries],
                         [(part["id"], "Новое название", None, [revised_id])])
        trashed = self.store.trash_registry(entries[0])
        self.assertEqual(self.store.drawing_parts(drawing["id"]), {"entries": []})
        self.store.restore_trashed_registry(trashed)
        target = ProductionStore(self.store.path.with_name("restored-sources.sqlite3"))
        target.restore_registry(self.store.export_registry())
        self.assertEqual(target.drawing_parts(drawing["id"])["entries"], self.store.drawing_parts(drawing["id"])["entries"])

    def linked_drawing(self):
        drawing = self.store.save_registry({"kind": "drawing", "name": "Источник", "sourceDrawingKey": "a" * 32,
                                            "entities": self.part["entities"]})
        self.part = self.store.save_registry({**self.part, "sourceDrawingKey": drawing["sourceDrawingKey"],
                                              "sourceEntityIds": ["closed"], "partLegend": {"developer": "Автор"}})
        return drawing

    def test_drawing_sync_preserves_placement_and_updates_drafts_but_not_issued_orders(self):
        drawing = self.linked_drawing()
        layout = self.save_backup_layout()
        cut = self.add_cut("Ткань")
        self.arrange(cut)
        issued = self.store.save_order({"number": "260552"})
        issued = self.store.save_cut({"orderId": issued["id"], "orderRevision": issued["revision"],
                                      "name": "Ткань", "widthMm": 1500, "members": [self.member(self.kit)]})
        sent = issued["cutId"]
        self.store.publish_order(issued, verify_arrangement)
        snapshot = self.store.workspace(sent, "operator")
        for point in drawing["entities"][0]["points"]:
            point[0] += 500
        self.assertEqual(self.store.drawing_updates(drawing)["entries"], [])
        drawing["entities"][0]["points"][2][1] += 5
        updates = self.store.drawing_updates(drawing)["entries"]
        self.assertTrue(updates[0]["matched"])
        saved = self.store.save_registry({**drawing, "updateParts": updates})
        self.assertEqual(saved["sync"], {"parts": 1, "layouts": 2, "repacked": 0, "review": []})
        self.assertEqual(self.store.drawing_updates(saved)["entries"], [])
        self.assertEqual(self.store.registry(self.part["id"])["partLegend"], self.part["partLegend"])
        updated = self.store.kit_layout(self.kit["id"], 1500, 1)
        self.assertTrue(updated["valid"])
        self.assertEqual(updated["revision"], layout["revision"] + 1)
        for workspace in (updated["workspace"], self.store.workspace(cut, "design")["workspace"]):
            for path in workspace["paths"]:
                self.assertEqual(min(x for x, _ in path["points"]), 50 * path["partNumber"])
                self.assertEqual(max(y for _, y in path["points"]), 35)
        self.assertEqual(snapshot, self.store.workspace(sent, "operator"))
        with self.assertRaises(WorkspaceConflict):
            self.store.save_kit_layout(layout, verify_arrangement)

    def test_drawing_sync_relinks_replaced_contour_via_notch_and_preserves_new_notches(self):
        drawing = self.linked_drawing()
        notch = {"id": "mark", "type": "line", "layer": "0", "parentId": "closed", "notch": True,
                 "start": [0, 15], "end": [0, 10]}
        drawing["entities"].append(notch)
        saved = self.store.save_registry({**drawing, "updateParts": [self.part]})
        contour = {**saved["entities"][0], "id": "replacement"}
        contour["points"][2][1] += 30
        mark = {**notch, "parentId": "replacement"}
        changed = {**saved, "entities": [contour, mark, {**mark, "id": "second", "start": [5, 15], "end": [5, 10]}]}
        automatic = self.store.save_registry(changed)
        link, = self.store.drawing_parts(automatic["id"], resolve_contours=True)["entries"]
        self.assertIn("replacement", link["sourceEntityIds"])
        self.assertIn("closed", self.store.registry(self.part["id"])["sourceEntityIds"])
        updates = self.store.drawing_updates(automatic)["entries"]
        self.assertTrue(updates[0]["relinked"])
        self.store.save_registry({**automatic, "updateParts": updates})
        part = self.store.registry(self.part["id"])
        self.assertEqual(set(part["sourceEntityIds"]), {"replacement", "mark", "second"})
        self.assertEqual(sum(bool(path.get("notch")) for path in part["paths"]), 2)

    def test_drawing_sync_missing_contour_requires_selection_and_stale_part_rolls_back(self):
        drawing = self.linked_drawing()
        changed = {**drawing, "entities": [{**drawing["entities"][0], "id": "new"}]}
        update, = self.store.drawing_updates(changed)["entries"]
        self.assertIn("error", update)
        with self.assertRaises(ValueError):
            self.store.save_registry({**changed, "updateParts": [update]})
        self.assertEqual(self.store.registry(drawing["id"]), drawing)
        update["selection"] = ["new"]
        self.store.save_registry(self.part)
        with self.assertRaises(WorkspaceConflict):
            self.store.save_registry({**changed, "updateParts": [update]})
        self.assertEqual(self.store.registry(drawing["id"]), drawing)
        update["revision"] += 1
        self.store.save_registry({**changed, "updateParts": [update]})
        self.assertEqual(self.store.registry(self.part["id"])["sourceEntityIds"], ["new"])

    def test_drawing_sync_does_not_accept_collisions_or_repack_without_opt_in(self):
        drawing = self.linked_drawing()
        self.save_backup_layout()
        drawing["entities"][0]["points"][1][0] += 30
        saved = self.store.save_registry({**drawing, "updateParts": [self.part]}, nest=lambda _: self.fail())
        self.assertEqual(len(saved["sync"]["review"]), 1)
        self.assertFalse(self.store.kit_layout(self.kit["id"], 1500, 1)["valid"])

    def test_main_drawing_developer_persists_without_changing_linked_part_signature(self):
        self.store.update_cad_developers({"action": "set-default", "name": "Из справочника"})
        contour = self.part["entities"][0]
        payload = {"kind": "drawing", "name": "Исходник", "entities": [contour], "sourceDrawingKey": "d" * 32}
        drawing = self.store.save_registry(payload)
        self.assertNotIn("developer", drawing)
        drawing = self.store.save_registry({**drawing, "developer": "  Анна  "})
        self.assertEqual(drawing["developer"], "Анна")
        part = self.store.save_registry({"kind": "part", "name": "Деталь", "entities": [contour],
                                         "sourceDrawingKey": payload["sourceDrawingKey"], "sourceEntityIds": [contour["id"]],
                                         "partLegend": {"developer": "Борис"}})
        for invalid in (None, "Имя\n", "А" * 256):
            with self.subTest(developer=invalid), self.assertRaises(ValueError):
                self.store.save_registry({**drawing, "developer": invalid})
        revised = self.store.save_registry({**payload, "id": drawing["id"], "revision": drawing["revision"]})
        self.assertEqual(revised["developer"], "Анна")
        renamed = self.store.rename_registry({**revised, "name": "Другой исходник"})
        moved = self.store.save_registry({**renamed, "action": "move", "parent": self.folder["id"]})
        self.assertEqual(moved["developer"], "Анна")
        self.assertEqual(self.store.drawing_parts(moved["id"])["entries"][0]["id"], part["id"])
        copied, = self.store.copy_registry_selection({"entries": [moved], "parent": None})["entries"]
        self.assertEqual(self.store.registry(copied["id"])["developer"], "Анна")
        self.assertEqual(self.store.registry(part["id"])["partLegend"]["developer"], "Борис")
        cleared = self.store.save_registry({**moved, "developer": ""})
        self.assertEqual(cleared["developer"], "")
        target = ProductionStore(self.store.path.with_name("restored-drawing-developer.sqlite3"))
        target.restore_registry(self.store.export_registry())
        self.assertEqual(target.registry(drawing["id"])["developer"], "")
        self.assertEqual(target.registry(copied["id"])["developer"], "Анна")
        self.assertEqual(target.drawing_parts(drawing["id"])["entries"][0]["id"], part["id"])
        self.assertEqual(target.registry(part["id"])["partLegend"]["developer"], "Борис")

    def test_legacy_sources_require_unique_same_folder_ids_and_translated_geometry(self):
        contour = {**self.part["entities"][0], "id": "legacy-contour"}
        original = {**contour, "reference": True,
                    "points": [[x + 45, y - 10] for x, y in contour["points"]]}
        part = self.store.save_registry({"kind": "part", "name": "Из источника", "parent": self.folder["id"],
                                         "entities": [contour]})
        main = self.store.save_registry({"kind": "drawing", "name": "Источник", "parent": self.folder["id"],
                                         "entities": [original]})
        different = {**contour, "points": [[x * 2, y] for x, y in contour["points"]]}
        self.store.save_registry({"kind": "part", "name": "Те же ID, другая геометрия", "parent": self.folder["id"],
                                  "entities": [different]})
        self.store.save_registry({"kind": "part", "name": "Другая папка", "entities": [contour]})
        linked, = self.store.drawing_parts(main["id"])["entries"]
        self.assertEqual((linked["id"], linked["sourceEntityIds"]), (part["id"], [contour["id"]]))
        self.assertNotIn("sourceDrawingKey", self.store.registry(part["id"]))

        self.store.move_registry_selection({"entries": [main], "parent": self.model["id"]})
        main = self.store.registry(main["id"])
        self.store.save_registry({**main, "entities": [different]})
        self.assertEqual(self.store.drawing_parts(main["id"])["entries"], [linked])
        self.assertEqual(self.store.registry(part["id"])["sourceDrawingKey"], main["id"])

    def test_copy_remaps_links_and_a_legacy_part_does_not_choose_an_ambiguous_drawing(self):
        contour = self.part["entities"][0]
        drawing = {"kind": "drawing", "name": "Источник", "parent": self.model["id"], "entities": [contour]}
        first = self.store.save_registry(drawing)
        second = self.store.save_registry(drawing)
        legacy = self.store.save_registry({"kind": "part", "name": "Неоднозначная", "parent": self.model["id"],
                                           "entities": [contour]})
        self.assertEqual(self.store.drawing_parts(first["id"]), {"entries": []})
        self.assertEqual(self.store.drawing_parts(second["id"]), {"entries": []})

        part = self.store.save_registry({**legacy, "sourceDrawingKey": first["id"], "sourceEntityIds": [contour["id"]]})
        copied_drawing, copied_part = self.store.copy_registry_selection({"entries": [first, part], "parent": None})["entries"]
        self.assertEqual([entry["id"] for entry in self.store.drawing_parts(copied_drawing["id"])["entries"]], [copied_part["id"]])
        self.assertEqual([entry["id"] for entry in self.store.drawing_parts(first["id"])["entries"]], [part["id"]])

    def test_legacy_links_cover_nested_product_folders_and_survive_folder_move(self):
        contour = {**self.part["entities"][0], "id": "legacy-nested"}
        master_folder = self.store.save_registry({"kind": "folder", "name": "Исходники", "parent": self.model["id"]})
        detail_folder = self.store.save_registry({"kind": "folder", "name": "Детали", "parent": self.folder["id"]})
        main = self.store.save_registry({"kind": "drawing", "name": "Источник", "parent": master_folder["id"],
                                         "entities": [{**contour, "reference": True}]})
        part = self.store.save_registry({"kind": "part", "name": "Деталь", "parent": detail_folder["id"],
                                         "entities": [contour]})
        before, = self.store.drawing_parts(main["id"])["entries"]
        self.assertEqual((before["id"], before["sourceEntityIds"]), (part["id"], ["legacy-nested"]))
        self.assertNotIn("sourceDrawingKey", self.store.registry(part["id"]))
        self.store.move_registry_selection({"entries": [detail_folder], "parent": None})
        self.assertEqual(self.store.registry(part["id"])["sourceDrawingKey"], main["id"])
        self.assertEqual(self.store.drawing_parts(main["id"])["entries"], [before])

    def test_legacy_regenerated_ids_use_unique_congruent_outline_and_current_drawing_ids(self):
        points = [[0, 0], [40, 0], [49, 18], [31, 29], [0, 24]]
        contour = {"id": "source-outline", "layer": "0", "type": "polyline", "closed": True,
                   "points": [[100 - y, 200 + x] for x, y in points], "reference": True}
        lines = [{"id": f"source-edge-{index}", "layer": "0", "type": "line", "reference": True,
                  "start": start, "end": end}
                 for index, (start, end) in enumerate(zip(contour["points"], contour["points"][1:] + contour["points"][:1]))]
        main = self.store.save_registry({"kind": "drawing", "name": "Источник", "parent": self.folder["id"], "entities": lines})
        part = self.store.save_registry({"kind": "part", "name": "Пересобранная", "parent": self.folder["id"],
                                         "entities": [{**contour, "id": "rebuilt-outline",
                                                       "reference": False, "points": list(reversed(points))}]})
        linked, = self.store.drawing_parts(main["id"])["entries"]
        self.assertEqual(linked["id"], part["id"])
        self.assertEqual(set(linked["sourceEntityIds"]), {line["id"] for line in lines})
        exact = self.store.save_registry({"kind": "part", "name": "С исходными ID", "parent": self.folder["id"],
                                          "entities": [{**line, "reference": False} for line in lines]})
        self.assertEqual([entry["id"] for entry in self.store.drawing_parts(main["id"])["entries"]], [exact["id"]])
        duplicate = self.store.save_registry({"kind": "drawing", "name": "Две позиции", "parent": self.folder["id"],
                                              "entities": [contour, {**contour, "id": "second-outline",
                                                                     "points": [[x + 100, y] for x, y in contour["points"]]}]})
        self.assertEqual([entry["id"] for entry in self.store.drawing_parts(main["id"])["entries"]], [exact["id"]])
        self.assertEqual(self.store.drawing_parts(duplicate["id"]), {"entries": []})

    def test_export_restore_roundtrip_keeps_kit_and_attached_models_only(self):
        self.add_cut("Заказ не переносится")
        saved_layout = self.save_backup_layout()
        model = self.backup_model()
        model_id = self.store.stage_model(model)
        self.store.stage_model(model)
        markup = {"panels": [{"id": "front", "nodeId": "root", "faces": ["face"]}]}
        drawings = [self.store.save_registry({"kind": "drawing", "name": title, "parent": self.folder["id"],
                    "entities": self.part["entities"], "model3d": {"id": model_id, "state": markup}}, allow_3d=True)
                    for title in ("Лицевая сторона", "Изнанка")]
        snapshot = json.loads(json.dumps(self.store.export_registry(), ensure_ascii=False))
        self.assertEqual(set(snapshot), {"version", "entries", "kitLayouts", "models", "drawingModels"})
        self.assertEqual([item["id"] for item in snapshot["models"]], [model_id])
        target = ProductionStore(self.store.path.with_name("restored.sqlite3"))
        staged = target.stage_model(model)
        self.assertEqual(target.restore_registry(snapshot), {"entries": 6})
        self.assertEqual(target.export_registry(), snapshot)
        self.assertEqual(target.kit_layout(self.kit["id"], 1500, 1), saved_layout)
        self.assertEqual(target.orders(), {"orders": []})
        self.assertEqual(target.model(model_id), self.store.model(model_id))
        self.assertEqual(json.loads(gzip.decompress(target.model(staged))), model)
        for drawing in drawings:
            self.assertEqual(target.registry(drawing["id"]), drawing)
        target.check()
        damaged = deepcopy(snapshot)
        model["nodes"][0]["triangles"][0][-1] = 20
        damaged["models"][0]["data"] = b64encode(gzip.compress(json.dumps(model).encode())).decode()
        with self.assertRaisesRegex(ValueError, "геометрия SketchUp"):
            target.restore_registry(damaged)
        self.assertEqual(target.export_registry(), snapshot)

    def test_restore_keeps_stale_kit_layout_and_accepts_reordered_json_for_valid_layout(self):
        saved = self.save_backup_layout()
        target = ProductionStore(self.store.path.with_name("restored.sqlite3"))
        reordered = json.loads(json.dumps(self.store.export_registry(), sort_keys=True))
        target.restore_registry(reordered)
        restored = target.kit_layout(self.kit["id"], 1500, 1)
        self.assertTrue(restored["valid"])
        self.assertEqual(restored["workspace"]["paths"], saved["workspace"]["paths"])
        wider = {**self.part["entities"][0], "points": [[0, 0], [48, 0], [48, 30], [0, 30]]}
        self.store.save_registry({**self.part, "entities": [wider]})
        stale_snapshot = self.store.export_registry()
        self.assertFalse(stale_snapshot["kitLayouts"][0]["valid"])
        target.restore_registry(stale_snapshot)
        target_slot = target.export_registry()["kitLayouts"][0]
        self.assertEqual(target_slot["workspace"], stale_snapshot["kitLayouts"][0]["workspace"])
        self.assertEqual(target_slot["basis"], stale_snapshot["kitLayouts"][0]["basis"])
        self.assertFalse(target_slot["valid"])

    def test_restore_advances_existing_entries_and_slots_without_touching_cut_workspace(self):
        cut = self.add_cut("Велюр")
        layout = self.save_backup_layout()
        archived = self.store.export_registry()
        current_part = self.store.save_registry({**self.part, "name": "Переименовано"})
        latest_layout = self.store.save_kit_layout(layout, verify_arrangement)
        workspace, orders = self.store.workspace(cut, "design"), self.store.orders()
        self.store.save_registry({"kind": "folder", "name": "Лишняя папка"})
        self.assertEqual(self.store.restore_registry(archived), {"entries": 4})
        self.assertEqual(self.store.registry(self.part["id"])["revision"], current_part["revision"] + 1)
        restored = self.store.kit_layout(self.kit["id"], 1500, 1)
        self.assertTrue(restored["valid"])
        self.assertEqual(restored["revision"], latest_layout["revision"] + 1)
        self.assertEqual(restored["workspace"], layout["workspace"])
        self.assertEqual(self.store.workspace(cut, "design"), workspace)
        self.assertEqual(self.store.orders(), orders)
        with self.assertRaises(WorkspaceConflict):
            self.store.save_registry({**current_part, "name": "Устаревшая вкладка"})
        with self.assertRaises(WorkspaceConflict):
            self.store.save_kit_layout(latest_layout, verify_arrangement)

    def test_restore_rejects_cycles_or_orphaned_cuts_and_rolls_back_bad_kit_geometry(self):
        cut = self.add_cut("Велюр")
        self.save_backup_layout()
        original = self.store.export_registry()
        workspace = self.store.workspace(cut, "design")
        cycle = deepcopy(original)
        next(record for record in cycle["entries"] if record["id"] == self.model["id"])["parent"] = self.folder["id"]
        without_model = deepcopy(original)
        next(record for record in without_model["entries"] if record["id"] == self.model["id"])["data"]["model"] = False
        without_kit = {**original, "entries": [record for record in original["entries"] if record["id"] != self.kit["id"]],
                       "kitLayouts": []}
        changed_kind = deepcopy(without_kit)
        changed_kind["entries"].append({**next(record for record in original["entries"] if record["id"] == self.part["id"]),
                                         "id": self.kit["id"]})
        bad_geometry = deepcopy(original)
        bad_geometry["kitLayouts"][0]["workspace"]["paths"][0]["points"][1][0] += 1
        for snapshot, error in ((cycle, "циклическую"), (without_model, "существующего наряда"), (without_kit, "существующего раскроя"),
                                (changed_kind, "существующего раскроя"), (bad_geometry, "все исходные резы")):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.store.restore_registry(snapshot)
            self.assertEqual(self.store.export_registry(), original)
            self.assertEqual(self.store.workspace(cut, "design"), workspace)

    def test_folder_color_and_registry_timestamps_follow_edit_move_and_restore(self):
        created = "2026-11-27T10:00:00.000Z"
        edited_at = "2026-11-27T10:01:00.000Z"
        moved_at = "2026-11-27T10:02:00.000Z"
        with patch("production_store.utc_now", side_effect=(created, edited_at, moved_at)):
            saved = self.store.save_registry({"kind": "folder", "name": "Новая папка", "color": "blue",
                                               "createdAt": "2000-01-01T00:00:00.000Z"})
            edited = self.store.save_registry({"id": saved["id"], "revision": saved["revision"],
                                                "kind": "folder", "name": "Переименовано"})
            moved = self.store.save_registry({"action": "move", "id": edited["id"], "revision": edited["revision"],
                                               "parent": self.folder["id"]})
        self.assertEqual((saved["createdAt"], saved["updatedAt"]), (created, created))
        self.assertEqual((edited["color"], edited["createdAt"], edited["updatedAt"]), ("blue", created, edited_at))
        self.assertEqual((moved["color"], moved["createdAt"], moved["updatedAt"]), ("blue", created, moved_at))
        target = ProductionStore(self.store.path.with_name("restored.sqlite3"))
        target.restore_registry(self.store.export_registry())
        self.assertEqual(target.registry(moved["id"]), moved)
        listed = {entry["id"]: entry for entry in target.registry()["entries"]}
        self.assertEqual(listed[moved["id"]], moved)
        for record in (self.part, self.kit):
            self.assertEqual(listed[record["id"]]["createdAt"], record["createdAt"])
            self.assertEqual(listed[record["id"]]["updatedAt"], record["updatedAt"])
        with self.assertRaisesRegex(ValueError, "цвет папки"):
            target.save_registry({**moved, "color": "invalid"})
        self.assertEqual(target.registry(moved["id"]), moved)

    def test_custom_folder_color_survives_reopening_and_restore(self):
        saved = self.store.save_registry({**self.folder, "color": "#0aB3eF"})
        reopened = ProductionStore(self.store.path)
        self.assertEqual(reopened.registry(saved["id"])["color"], "#0aB3eF")
        target = ProductionStore(self.store.path.with_name("restored.sqlite3"))
        target.restore_registry(reopened.export_registry())
        self.assertEqual(target.registry(saved["id"]), saved)
        copied = target.copy_registry_selection({"entries": [saved], "parent": None})["entries"][0]
        self.assertEqual(copied["color"], saved["color"])
        for color in ("#abc", "#abcdeG", "#11223344", "#112233;display:none", None, []):
            with self.subTest(color=color), self.assertRaisesRegex(ValueError, "цвет папки"):
                target.save_registry({**saved, "color": color})
        self.assertEqual(target.registry(saved["id"]), saved)

    def test_legacy_registry_dates_remain_unknown_until_observed(self):
        legacy = self.store.export_registry()
        identifier = self.model["id"]
        entry, = (record for record in legacy["entries"] if record["id"] == identifier)
        del entry["data"]["createdAt"], entry["data"]["updatedAt"]
        target = ProductionStore(self.store.path.with_name("restored.sqlite3"))
        target.restore_registry(legacy)
        old = target.registry(identifier)
        self.assertIsNone(old["createdAt"])
        self.assertIsNone(old["updatedAt"])
        now = "2026-11-27T10:00:00.000Z"
        with patch("production_store.utc_now", return_value=now):
            saved = target.save_registry({**old, "name": "Лекала"})
        self.assertIsNone(saved["createdAt"])
        self.assertEqual(saved["updatedAt"], now)
        self.store.restore_registry(legacy)
        self.assertEqual(self.store.registry(identifier)["createdAt"], self.model["createdAt"])

    def test_registry_trash_hides_linked_folder_descendants_until_restored(self):
        expected_paths = self.store.collect([self.member(self.kit)])
        layout = self.save_backup_layout()
        moved = self.store.trash_registry(self.folder)
        active = {entry["id"] for entry in self.store.registry()["entries"]}
        self.assertFalse({self.folder["id"], self.part["id"]} & active)
        kit = self.store.registry(self.kit["id"])
        self.assertEqual(kit["members"], [])
        self.assertFalse(kit["layouts"][0]["valid"])
        self.assertEqual(self.store.collect([self.member(kit)]), {"paths": []})
        self.assertEqual(self.store.kit_layout(kit["id"], 1500, 1)["workspace"]["paths"], [])
        self.assertEqual(self.store.save_registry({**kit, "members": []})["members"], [])
        trashed, = self.store.registry_trash()["entries"]
        self.assertEqual((trashed["id"], trashed["revision"], trashed["parent"], trashed["parentName"], trashed["trashedAt"]),
                         (moved["id"], moved["revision"], self.model["id"], self.model["name"], moved["trashedAt"]))
        with self.assertRaises(WorkspaceConflict):
            self.store.restore_trashed_registry(self.folder)
        with self.assertRaisesRegex(WorkspaceConflict, "корзины"):
            self.store.save_registry({**self.part, "name": "Скрытая деталь"})
        with self.assertRaisesRegex(WorkspaceConflict, "корзины"):
            self.store.save_registry({"kind": "folder", "name": "Новая", "parent": self.folder["id"]})
        restored = self.store.restore_trashed_registry(trashed)
        self.assertEqual((restored["parent"], restored["createdAt"]), (self.model["id"], self.folder["createdAt"]))
        self.assertNotIn("trashedAt", restored)
        self.assertEqual(self.store.registry_trash(), {"entries": []})
        self.assertIn(self.part["id"], {entry["id"] for entry in self.store.registry()["entries"]})
        self.assertEqual(self.store.registry(kit["id"])["members"], [self.member(self.part, 2)])
        self.assertEqual(self.store.collect([self.member(kit)]), expected_paths)
        self.assertEqual(self.store.kit_layout(kit["id"], 1500, 1), layout)

    def test_nested_trash_survives_archive_and_restores_child_to_desktop(self):
        child = self.store.trash_registry(self.folder)
        parent = self.store.trash_registry(self.model)
        target = ProductionStore(self.store.path.with_name("restored.sqlite3"))
        target.restore_registry(self.store.export_registry())
        self.assertEqual({item["id"]: item["trashedAt"] for item in target.registry_trash()["entries"]},
                         {child["id"]: child["trashedAt"], parent["id"]: parent["trashedAt"]})
        restored = target.restore_trashed_registry(child)
        self.assertIsNone(restored["parent"])
        self.assertEqual(target.registry(self.part["id"])["parent"], child["id"])
        remaining, = target.registry_trash()["entries"]
        self.assertEqual(remaining["id"], parent["id"])

    def test_purge_folder_drops_members_from_surviving_kit_and_preserves_empty_kit_in_backup(self):
        expendable = self.store.save_registry({"kind": "folder", "name": "Без ссылок", "parent": self.folder["id"]})
        folder = self.store.trash_registry(self.folder)
        self.assertEqual(self.store.purge_registry_trash(folder), {"id": folder["id"], "deleted": True})
        self.assertEqual(self.store.registry_trash(), {"entries": []})
        self.assertEqual({entry["id"] for entry in self.store.registry()["entries"]},
                         {self.model["id"], self.kit["id"]})
        kit = self.store.registry(self.kit["id"])
        self.assertEqual(kit["members"], [])
        self.assertEqual(kit["revision"], self.kit["revision"] + 1)
        self.assertEqual(self.store.collect([self.member(kit)]), {"paths": []})
        for entry in (folder, expendable, self.part):
            with self.subTest(identifier=entry["id"]), self.assertRaises(RecordNotFound):
                self.store.registry(entry["id"])
        with self.assertRaisesRegex(ValueError, "нет доступных деталей"):
            self.add_cut("Пустой комплект")
        target = ProductionStore(self.store.path.with_name("restored-empty-kit.sqlite3"))
        target.restore_registry(self.store.export_registry())
        self.assertEqual(target.registry(kit["id"]), kit)
        self.store.check()

    def test_purge_part_leaves_existing_cut_snapshot_and_hides_archived_member_in_active_kit(self):
        cut_id = self.add_cut("Обивка")
        snapshot = self.store.workspace(cut_id, "design")
        part = self.store.trash_registry(self.part)
        self.store.purge_registry_trash(part)
        self.assertTrue(self.store.registry(part["id"])["archivedAt"])
        self.assertEqual(self.store.registry(self.kit["id"])["members"], [])
        self.assertEqual(self.store.collect([self.member(self.kit)]), {"paths": []})
        self.assertEqual(self.store.workspace(cut_id, "design"), snapshot)

    def test_new_cut_uses_active_members_of_kit_while_one_part_is_in_trash(self):
        other = self.store.save_registry({"kind": "part", "name": "Спинка", "entities": self.part["entities"]})
        kit = self.store.save_registry({**self.kit, "members": [self.member(self.part, 2), self.member(other)]})
        hidden = self.store.trash_registry(self.part)
        self.assertEqual(self.store.registry(kit["id"])["members"], [self.member(other)])
        self.store.save_registry({**kit, "members": [self.member(other, 2)]})
        cut_id = self.add_cut("Обивка без сиденья")
        workspace = self.store.workspace(cut_id, "design")["workspace"]
        self.assertEqual([path["partName"] for path in workspace["paths"]], [other["name"]] * 4)
        self.store.restore_trashed_registry(hidden)
        self.assertEqual(self.store.registry(kit["id"])["members"], [self.member(self.part, 2), self.member(other, 2)])
        self.assertEqual(self.store.workspace(cut_id, "design")["workspace"], workspace)

    def test_empty_trash_keeps_order_model_and_cut_kit_with_its_parts(self):
        kit = self.store.save_registry({**self.kit, "action": "move", "parent": self.folder["id"]})
        cut_id = self.add_cut("Обивка")
        before = self.store.workspace(cut_id, "design")
        paths = self.store.collect([self.member(kit)])
        spare = self.store.save_registry({"kind": "folder", "name": "Свободная"})
        child = self.store.save_registry({"kind": "folder", "name": "Дочерняя", "parent": spare["id"]})
        self.store.trash_registry(spare)
        self.store.trash_registry(self.folder)
        self.store.trash_registry(self.model)
        self.assertEqual(self.store.empty_registry_trash(), {"deleted": 2, "retained": 4})
        self.assertEqual(self.store.registry_trash(), {"entries": []})
        self.assertEqual(self.store.registry(), {"entries": []})
        self.assertEqual(self.store.empty_registry_trash(), {"deleted": 0})
        for record in (spare, child):
            with self.subTest(identifier=record["id"]), self.assertRaises(RecordNotFound):
                self.store.registry(record["id"])
        order = self.store.orders(self.order["id"])
        self.assertEqual(order["modelId"], self.model["id"])
        self.assertEqual(order["cuts"][0]["members"], [self.member(kit)])
        self.assertEqual(self.store.workspace(cut_id, "design"), before)
        self.assertEqual(self.store.collect([self.member(kit)]), paths)
        self.store.restore_registry(self.store.export_registry())
        self.assertEqual(self.store.registry(), {"entries": []})
        self.assertEqual(self.store.collect([self.member(kit)]), paths)
        self.store.check()

    def test_empty_trash_removes_both_a_kit_and_its_unreferenced_parts(self):
        self.store.trash_registry(self.folder)
        self.store.trash_registry(self.kit)
        self.assertEqual(self.store.empty_registry_trash(), {"deleted": 3})
        for record in (self.folder, self.part, self.kit):
            with self.subTest(identifier=record["id"]), self.assertRaises(RecordNotFound):
                self.store.registry(record["id"])

    def test_purge_drops_sketchup_data_after_its_last_drawing_is_removed(self):
        model = self.store.stage_model(self.backup_model())
        drawings = [self.store.save_registry({"kind": "drawing", "name": name, "entities": self.part["entities"],
                    "model3d": {"id": model, "state": {}}}, allow_3d=True) for name in ("Первый", "Второй")]
        for drawing in drawings:
            trashed = self.store.trash_registry(drawing)
            self.assertEqual(self.store.purge_registry_trash(trashed), {"id": drawing["id"], "deleted": True})
            if drawing is drawings[0]:
                self.assertTrue(self.store.model(model))
        with self.assertRaises(RecordNotFound):
            self.store.model(model)

    def test_move_registry_selection_is_atomic_and_keeps_nested_structure(self):
        destination = self.store.save_registry({"kind": "folder", "name": "Назначение"})
        selection = [self.kit, self.folder, self.part]
        before = self.store.export_registry()
        stale = {**self.part, "revision": self.part["revision"] + 1}
        with self.assertRaises(WorkspaceConflict):
            self.store.move_registry_selection({"entries": [self.kit, self.folder, stale], "parent": destination["id"]})
        with self.assertRaisesRegex(ValueError, "внутрь"):
            self.store.move_registry_selection({"entries": selection, "parent": self.folder["id"]})
        self.assertEqual(self.store.export_registry(), before)
        moved = self.store.move_registry_selection({"entries": selection, "parent": destination["id"]})["entries"]
        self.assertEqual([(entry["id"], entry["parent"], entry["revision"]) for entry in moved],
                         [(entry["id"], destination["id"], entry["revision"] + 1) for entry in selection[:2]])
        self.assertEqual(self.store.registry(self.part["id"]), self.part)
        self.assertEqual(self.store.move_registry_selection({"entries": [*moved, self.part], "parent": destination["id"]}),
                         {"entries": []})

    def test_trash_registry_selection_checks_all_entries_and_marks_only_roots(self):
        selection = [self.kit, self.folder, self.part]
        stale = {**self.part, "revision": self.part["revision"] + 1}
        with self.assertRaises(WorkspaceConflict):
            self.store.trash_registry_selection({"entries": [self.kit, self.folder, stale]})
        self.assertEqual(self.store.registry_trash(), {"entries": []})
        result = self.store.trash_registry_selection({"entries": selection})["entries"]
        self.assertEqual([entry["id"] for entry in result], [self.kit["id"], self.folder["id"]])
        self.assertEqual(len({entry["trashedAt"] for entry in result}), 1)
        self.assertEqual(self.store.registry(self.part["id"]), self.part)
        self.assertEqual({entry["id"] for entry in self.store.registry()["entries"]}, {self.model["id"]})
        with self.assertRaisesRegex(WorkspaceConflict, "корзины"):
            self.store.trash_registry_selection({"entries": [self.model, self.part]})
        self.assertEqual({entry["id"] for entry in self.store.registry_trash()["entries"]}, {self.kit["id"], self.folder["id"]})

    def test_copy_registry_selection_clones_active_tree_references_and_saved_kit_layout(self):
        model = self.store.save_registry({**self.model, "color": "violet"})
        hidden_part = self.store.save_registry({"kind": "part", "name": "Скрытая деталь", "parent": self.folder["id"],
                                               "entities": self.part["entities"]})
        external_part = self.store.save_registry({"kind": "part", "name": "Внешняя деталь", "entities": self.part["entities"]})
        kit = self.store.save_registry({**self.kit, "members": [self.member(self.part), self.member(hidden_part),
                                                              self.member(external_part)]})
        trashed_part = self.store.trash_registry(hidden_part)
        self.store.purge_registry_trash(trashed_part)
        kit = self.store.registry(kit["id"])
        layout = self.save_backup_layout()
        hidden_folder = self.store.save_registry({"kind": "folder", "name": "Скрытая папка", "parent": self.folder["id"]})
        self.store.save_registry({"kind": "folder", "name": "Скрытый потомок", "parent": hidden_folder["id"]})
        self.store.trash_registry(hidden_folder)
        model_id = self.store.stage_model(self.backup_model())
        drawing = self.store.save_registry({"kind": "drawing", "name": "Модель", "parent": self.folder["id"],
                                            "entities": self.part["entities"], "model3d": {"id": model_id, "state": {}}},
                                           allow_3d=True)
        now = "2026-11-27T10:03:00.000Z"
        with patch("production_store.utc_now", return_value=now):
            copied_model, copied_kit = self.store.copy_registry_selection({"entries": [model, kit, self.part], "parent": None})["entries"]
        self.assertEqual((copied_model["name"], copied_model["model"], copied_model["color"]),
                         (f"{model['name']} — копия", True, "violet"))
        self.assertNotEqual(copied_model["id"], model["id"])
        self.assertEqual((copied_model["createdAt"], copied_model["updatedAt"], copied_model["revision"]), (now, now, 1))
        entries = self.store.registry()["entries"]
        folder, = (entry for entry in entries if entry["parent"] == copied_model["id"])
        children = {entry["kind"]: entry for entry in entries if entry["parent"] == folder["id"]}
        self.assertEqual(set(children), {"drawing", "part"})
        copied_part = self.store.registry(children["part"]["id"])
        copied_drawing = self.store.registry(children["drawing"]["id"])
        self.assertNotEqual(copied_part["id"], self.part["id"])
        self.assertEqual(copied_part["paths"], self.part["paths"])
        self.assertEqual(copied_drawing["model3d"], drawing["model3d"])
        self.assertEqual(copied_drawing["entities"], drawing["entities"])
        copied_kit = self.store.registry(copied_kit["id"])
        self.assertEqual(copied_kit["members"], [self.member(copied_part), self.member(external_part)])
        copied_layout = self.store.kit_layout(copied_kit["id"], 1500, 1)
        self.assertTrue(copied_layout["valid"])
        self.assertEqual(copied_layout["revision"], 1)
        self.assertTrue(copied_layout["workspace"]["source"]["filename"].startswith(f"kit-{copied_kit['id']}-"))
        self.assertEqual([path["points"] for path in copied_layout["workspace"]["paths"]],
                         [path["points"] for path in layout["workspace"]["paths"]])
        self.assertEqual(copied_layout["workspace"]["paths"][0]["productName"], copied_model["name"])
        self.assertEqual(self.store.kit_layout(kit["id"], 1500, 1), layout)
        target = ProductionStore(self.store.path.with_name("restored-copy.sqlite3"))
        target.restore_registry(self.store.export_registry())
        self.assertEqual(target.kit_layout(copied_kit["id"], 1500, 1), copied_layout)
        target.check()

    def test_copy_registry_selection_is_atomic_and_numbers_destination_collisions(self):
        selection = [self.model, self.part]
        before = self.store.export_registry()
        with self.assertRaises(WorkspaceConflict):
            self.store.copy_registry_selection({"entries": [self.model, {**self.part, "revision": 0}], "parent": None})
        with self.assertRaisesRegex(ValueError, "внутрь"):
            self.store.copy_registry_selection({"entries": selection, "parent": self.folder["id"]})
        self.assertEqual(self.store.export_registry(), before)
        copies = [self.store.copy_registry_selection({"entries": selection, "parent": None})["entries"] for _ in range(2)]
        self.assertEqual([copy[0]["name"] for copy in copies], [f"{self.model['name']} — копия", f"{self.model['name']} — копия 2"])
        self.assertTrue(all(len(copy) == 1 for copy in copies))

    def test_registry_rename_changes_only_title_revision_and_edit_time(self):
        folder = self.store.save_registry({**self.folder, "color": "violet"})
        model = self.store.stage_model(self.backup_model())
        drawing = self.store.save_registry({"kind": "drawing", "name": "Чертёж", "entities": self.part["entities"],
                                            "model3d": {"id": model, "state": {}}}, allow_3d=True)
        layout = self.save_backup_layout()
        now = "2026-11-27T10:03:00.000Z"
        with patch("production_store.utc_now", return_value=now):
            for entry in (folder, self.part, drawing, self.kit):
                with self.subTest(kind=entry["kind"]):
                    title = entry["name"] + " новая"
                    payload = {"id": entry["id"], "revision": entry["revision"], "name": f" {title} "}
                    renamed = self.store.rename_registry(payload)
                    self.assertEqual(renamed, {**entry, "name": title, "revision": entry["revision"] + 1, "updatedAt": now})
                    self.assertEqual(self.store.rename_registry({**payload, "revision": renamed["revision"]}), renamed)
                    with self.assertRaises(WorkspaceConflict):
                        self.store.rename_registry(payload)
        saved_layout = self.store.kit_layout(self.kit["id"], 1500, 1)
        self.assertTrue(saved_layout["valid"])
        self.assertEqual(saved_layout["workspace"], {**layout["workspace"], "paths": [
            {**path, "partName": self.part["name"] + " новая"} for path in layout["workspace"]["paths"]
        ]})
        self.store.trash_registry(self.store.registry(folder["id"]))
        part = self.store.registry(self.part["id"])
        with self.assertRaisesRegex(WorkspaceConflict, "корзины"):
            self.store.rename_registry({**part, "name": "Скрытая деталь"})

    def test_registry_tree_and_conflicting_writes(self):
        with self.assertRaises(ValueError):
            self.store.save_registry({**self.model, "parent": self.folder["id"]})
        self.store.save_registry({**self.model, "name": "Диван с подушками"})
        with self.assertRaises(WorkspaceConflict):
            self.store.save_registry({**self.model, "name": "Старая вкладка"})

    def test_saved_part_centers_cut_geometry_and_keeps_legend_internal(self):
        entities = [
            {"id": "cut", "type": "circle", "layer": "Рез", "center": [105, 207], "radius": 23},
            {"id": "notch", "type": "line", "layer": "Надсечки", "parentId": "cut", "notch": True,
             "start": [128, 207], "end": [129, 207]},
            {"id": "axis", "type": "line", "layer": "Долевая", "reference": True,
             "start": [85, 180], "end": [150, 180]},
            {"id": "seam", "type": "spline", "layer": "Шов", "reference": True,
             "fitPoints": [[100, 200], [105, 201], [110, 200]]},
        ]
        draft = {"kind": "part", "parent": self.folder["id"], "name": "Круг", "entities": entities,
                 "partLegend": {"developer": "", "comments": "Уточнить припуск\nПроверить долевую", "date": "01.1999"}}
        saved = self.store.save_registry(draft)
        shapes = {entity["id"]: entity for entity in saved["entities"]}
        self.assertEqual(shapes["cut"]["center"], [0, 0])
        self.assertEqual(shapes["notch"]["start"], [23, 0])
        self.assertEqual(shapes["notch"]["parentId"], "cut")
        self.assertEqual(shapes["axis"]["start"], [-20, -27])
        self.assertEqual(shapes["seam"]["fitPoints"], [[-5, -7], [0, -6], [5, -7]])
        self.assertEqual(saved["partLegend"], {**draft["partLegend"], "date": datetime.now(MOSCOW_TIME).strftime("%m.%Y")})
        self.assertEqual(self.store.registry(saved["id"])["partLegend"], saved["partLegend"])
        resaved = self.store.save_registry({**saved, "partLegend": {**saved["partLegend"], "developer": "  И. Иванов  ", "date": "12.2000"}})
        self.assertEqual(resaved["entities"], saved["entities"])
        self.assertEqual(resaved["partLegend"]["developer"], "И. Иванов")
        self.assertEqual(resaved["partLegend"]["date"], datetime.now(MOSCOW_TIME).strftime("%m.%Y"))
        collected = self.store.collect([self.member(resaved)])["paths"]
        self.assertEqual(len(collected), 2)
        self.assertTrue(all("partLegend" not in path for path in collected))

    def test_cad_annotations_and_private_stamp_survive_centering_copy_move_and_backup(self):
        contour = {"id": "contour", "type": "polyline", "layer": "0", "closed": True,
                   "points": [[100, 70], [140, 70], [140, 90], [100, 90]]}
        annotations = [
            {"id": "plain", "kind": "text", "position": [150, 110], "text": "Пометка\nВторая строка"},
            {"id": "leader", "kind": "leader", "position": [145, 100], "anchor": [120, 70], "text": "Выноска",
             "attachment": {"entityId": "contour", "fraction": 0.165}},
        ]
        legend = {"developer": "Разработчик", "comments": "Общие", "employeeComments": "Цех\nСтрока",
                  "designerComments": "Служебные"}
        drawing = self.store.save_registry({"kind": "drawing", "name": "Схема", "entities": [contour],
                                            "cadAnnotations": annotations})
        part = self.store.save_registry({"kind": "part", "name": "Деталь", "entities": [contour],
                                         "cadAnnotations": annotations, "partLegend": legend})
        self.assertEqual(drawing["cadAnnotations"], annotations)
        self.assertEqual(part["cadAnnotations"], [
            {**annotations[0], "position": [30, 30]},
            {**annotations[1], "position": [25, 20], "anchor": [0, -10]},
        ])
        plain = self.store.save_registry({"kind": "part", "name": part["name"], "entities": [contour]})
        self.assertEqual(self.store.collect([self.member(part)]), self.store.collect([self.member(plain)]))
        edits = {field: part[field] for field in ("id", "revision", "kind", "parent", "name")}
        part = self.store.save_registry({**edits, "partLegend": {"developer": "Новый", "comments": legend["comments"]}})
        self.assertEqual(part["partLegend"]["employeeComments"], legend["employeeComments"])
        self.assertEqual(part["partLegend"]["designerComments"], legend["designerComments"])
        self.assertEqual(part["partLegend"]["date"], datetime.now(MOSCOW_TIME).strftime("%m.%Y"))

        copied_drawing, copied_part = self.store.copy_registry_selection({"entries": [drawing, part],
                                                                          "parent": self.folder["id"]})["entries"]
        moved = self.store.save_registry({"id": part["id"], "revision": part["revision"],
                                          "action": "move", "parent": self.model["id"]})
        self.assertEqual(moved["cadAnnotations"], part["cadAnnotations"])
        self.assertEqual(moved["partLegend"], part["partLegend"])
        snapshot = self.store.export_registry()
        target = ProductionStore(self.store.path.with_name("restored-annotated.sqlite3"))
        target.restore_registry(snapshot)
        self.assertEqual(target.export_registry(), snapshot)
        self.assertEqual(target.registry(copied_drawing["id"])["cadAnnotations"], annotations)
        self.assertEqual(target.registry(copied_part["id"])["partLegend"], part["partLegend"])
        self.assertTrue(all("cadAnnotations" not in summary and "partLegend" not in summary
                            for summary in target.registry()["entries"]))
        part = self.store.save_registry({**moved, "entities": [{**moved["entities"][0], "id": "replacement"}]})
        leader = part["cadAnnotations"][1]
        self.assertEqual(leader["anchor"], [0, -10])
        self.assertNotIn("attachment", leader)
        cleared = self.store.save_registry({**part, "cadAnnotations": [], "partLegend": None})
        self.assertEqual(cleared["cadAnnotations"], [])
        self.assertNotIn("partLegend", cleared)

    def test_canonical_stamp_comment_preserves_both_legacy_values_at_full_length(self):
        general = "А" * 2000
        employee = "\U0001F9F5" * 2000
        merged = general + "\n\n" + employee
        part = self.store.save_registry({**self.part, "partLegend": {
            "comments": general, "employeeComments": employee, "designerComments": general,
        }})
        current = self.store.save_registry({**part, "partLegend": {"comments": merged, "employeeComments": ""}})
        self.assertEqual(current["partLegend"]["comments"], merged)
        self.assertEqual(current["partLegend"]["designerComments"], general)
        self.assertEqual(current["partLegend"]["employeeComments"], "")
        copied, = self.store.copy_registry_selection({"entries": [current], "parent": None})["entries"]
        target = ProductionStore(self.store.path.with_name("restored-stamp.sqlite3"))
        target.restore_registry(self.store.export_registry())
        self.assertEqual(target.registry(copied["id"])["partLegend"], current["partLegend"])
        for field, value in (("comments", merged + "!"), ("designerComments", general + "!"),
                             ("employeeComments", employee + "!")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.store.save_registry({**current, "partLegend": {field: value}})

    def test_cad_annotations_reject_invalid_fields_and_points_atomically(self):
        document = {"kind": "drawing", "name": "Схема", "entities": []}
        saved = self.store.save_registry(document)
        text = {"id": "text", "kind": "text", "position": [1, 2], "text": "Текст"}
        leader = {**text, "kind": "leader", "anchor": [2, 3]}
        for annotations in ([text, text], [{**text, "position": [True, 0]}],
                            [{**text, "position": [float("inf"), 0]}],
                            [{**text, "anchor": [1, 2]}], [{**text, "text": "  "}],
                            [{**leader, "attachment": {"entityId": "outline", "fraction": 1.1}}]):
            with self.subTest(annotations=annotations), self.assertRaises(ValueError):
                self.store.save_registry({**saved, "cadAnnotations": annotations})
        self.assertEqual(self.store.registry(saved["id"]), saved)

    def test_registry_move_preserves_content_and_delete_respects_history(self):
        with self.assertRaises(WorkspaceConflict):
            self.store.delete_registry(self.folder)
        with self.assertRaises(WorkspaceConflict):
            self.store.delete_registry(self.part)
        with self.assertRaises(ValueError):
            self.store.save_registry({"action": "move", "id": self.model["id"], "revision": self.model["revision"],
                                      "parent": self.folder["id"]})

        moved = self.store.save_registry({"action": "move", "id": self.kit["id"], "revision": self.kit["revision"],
                                          "parent": self.folder["id"]})
        self.assertEqual(moved["members"], self.kit["members"])
        self.assertEqual(moved["name"], self.kit["name"])
        self.assertEqual(moved["parent"], self.folder["id"])
        with self.assertRaises(WorkspaceConflict):
            self.store.delete_registry(self.kit)

        cut_id = self.add_cut("Велюр")
        with self.store.connect() as db:
            before = self.store.find_workspace(db, cut_id, "design")
        self.store.delete_order(self.order)
        with self.assertRaises(WorkspaceConflict):
            self.store.delete_registry(moved)
        with self.store.connect() as db:
            self.assertEqual(self.store.find_workspace(db, cut_id, "design"), before)

        loose = self.store.save_registry({"kind": "folder", "name": "Пусто"})
        model = self.store.save_registry({"action": "move", "id": self.model["id"], "revision": self.model["revision"],
                                          "parent": loose["id"]})
        self.assertTrue(model["model"])
        leaf = self.store.save_registry({"kind": "folder", "name": "Удалить", "parent": self.model["id"]})
        self.assertEqual(self.store.delete_registry(leaf), {"id": leaf["id"], "deleted": True})
        with self.assertRaises(RecordNotFound):
            self.store.registry(leaf["id"])

    def test_saved_kit_layout_seeds_only_matching_new_materials_as_independent_copies(self):
        old_cut = self.add_cut("До сохранения")
        before = self.store.workspace(old_cut, "design")
        draft = self.store.kit_layout(self.kit["id"], 1500, 2)
        self.assertEqual((draft["revision"], draft["saved"], draft["valid"], draft["name"]),
                         (0, False, False, self.kit["name"]))
        for path in draft["workspace"]["paths"]:
            path["points"] = [[60 * path["partNumber"] - y, x + 10] for x, y in path["points"]]
            path["partAngle"] = 90
        saved = self.store.save_kit_layout(draft, verify_arrangement)
        self.assertEqual((saved["revision"], saved["valid"]), (1, True))
        self.assertEqual(self.store.registry(self.kit["id"])["layouts"],
                         [{"widthMm": 1500, "quantity": 2, "revision": 1, "valid": True}])
        with self.assertRaises(WorkspaceConflict):
            self.store.save_kit_layout(draft, verify_arrangement)
        self.assertEqual(self.store.workspace(old_cut, "design"), before)

        seeded_id = self.add_cut("Точное совпадение")
        seeded = self.store.workspace(seeded_id, "design")
        self.assertTrue(self.order["cuts"][-1]["prepared"])
        self.assertEqual(seeded["workspace"]["paths"], saved["workspace"]["paths"])
        self.assertEqual(seeded["workspace"]["source"]["filename"], f"cut-{seeded_id}.dxf")
        for path in saved["workspace"]["paths"]:
            path["points"] = [[x, y + 20] for x, y in path["points"]]
        changed = self.store.save_kit_layout(saved, verify_arrangement)
        self.assertEqual(changed["revision"], 2)
        self.assertEqual(self.store.workspace(seeded_id, "design"), seeded)

        for width, members in ((1400, [self.member(self.kit)]), (1500, [self.member(self.kit, 2)]),
                               (1500, [self.member(self.kit), self.member(self.part)])):
            self.order = self.store.save_cut({"action": "save-cut", "orderId": self.order["id"],
                                              "orderRevision": self.order["revision"], "name": "Другой материал",
                                              "widthMm": width, "members": members})
            material = self.order["cuts"][-1]
            self.assertFalse(material["prepared"])
            default = self.store.workspace(material["id"], "design")["workspace"]
            self.assertEqual(default["paths"][0]["points"], before["workspace"]["paths"][0]["points"])

    def test_existing_kit_layout_recovers_display_numbers_by_part_identity(self):
        loose = self.store.save_registry({"kind": "part", "name": self.part["name"], "entities": self.part["entities"]})
        kit = self.store.save_registry({**self.kit, "members": [self.member(loose, 3), self.member(self.part, 2)]})
        draft = self.store.kit_layout(kit["id"], 1500, 1)
        for path in draft["workspace"]["paths"]:
            path["points"] = [[50 * path["partNumber"] - y, x + 10] for x, y in path["points"]]
            path["partAngle"] = 90
        saved = self.store.save_kit_layout(draft, verify_arrangement)
        paths = saved["workspace"]["paths"]
        self.assertEqual([(p["partNumber"], p["partDisplayNumber"], p["partName"], p.get("productName")) for p in paths],
                         [(1, "3/1", "Сиденье", None), (2, "3/2", "Сиденье", None), (3, "3/3", "Сиденье", None),
                          (4, "5/1", "Сиденье", "Диван"), (5, "5/2", "Сиденье", "Диван")])
        legacy = {**saved["workspace"], "paths": [{k: v for k, v in path.items() if k != "partDisplayNumber"}
                                                   for path in paths]}
        with self.store.connect(write=True) as db:
            db.execute("UPDATE kit_layouts SET data=? WHERE kit_id=?", (json.dumps(legacy), kit["id"]))
        self.assertEqual(self.store.kit_layout(kit["id"], 1500, 1), saved)

    def test_legacy_operator_layout_recovers_names_without_changing_cut_revision(self):
        cut_id = self.add_cut("Велюр")
        self.arrange(cut_id)
        self.order = self.store.publish_order(self.order, verify_arrangement)
        record = self.store.progress(cut_id, "start", "operator")
        saved = self.store.save_workspace({"cutId": cut_id, **record}, "operator", verify_arrangement)
        legacy = saved["workspace"]
        for path in legacy["paths"]:
            path.pop("partName")
            path.pop("productName")
            path.pop("partDisplayNumber")
        legacy["paths"][0]["points"][1][0] += 5
        with self.store.connect(write=True) as db:
            db.execute("UPDATE workspaces SET data=? WHERE cut_id=? AND mode='operator'", (json.dumps(legacy), cut_id))
        restored = self.store.workspace(cut_id, "operator")
        actual = restored["workspace"]["paths"]
        self.assertEqual([(p.get("partName"), p.get("productName")) for p in actual],
                         [(None, None), *(("Сиденье", "Диван"),) * 3])
        self.assertEqual([p.get("partDisplayNumber") for p in actual], [None, "4/2", "4/3", "4/4"])
        self.assertEqual(restored["cutRevision"], saved["cutRevision"])
        persisted = self.store.save_workspace({"cutId": cut_id, **restored}, "operator", verify_arrangement)
        self.assertEqual(persisted["cutRevision"], saved["cutRevision"])
        self.assertEqual(persisted["workspace"]["paths"], actual)

    def test_kit_layout_rejects_changed_geometry_and_invalidates_after_source_edit(self):
        draft = self.store.kit_layout(self.kit["id"], 1500, 2)
        for path in draft["workspace"]["paths"]:
            path["points"] = [[x + 50 * path["partNumber"], y] for x, y in path["points"]]
        first = draft["workspace"]["paths"][0]
        first["points"][1][0] += 1
        with self.assertRaises(ValueError):
            self.store.save_kit_layout(draft, verify_arrangement)
        first["points"][1][0] -= 1
        saved = self.store.save_kit_layout(draft, verify_arrangement)
        cut_id = self.add_cut("Сохранённый состав")
        before = self.store.workspace(cut_id, "design")

        part = self.store.save_registry({**self.part, "action": "move", "parent": None})
        self.assertEqual(self.store.registry(self.kit["id"])["members"], [self.member(part, 2)])
        part = self.store.save_registry({**part, "name": "Новое название"})
        current = self.store.kit_layout(self.kit["id"], 1500, 2)
        self.assertTrue(current["valid"])
        self.assertEqual(current["workspace"]["paths"], [
            {**{field: value for field, value in path.items() if field != "productName"}, "partName": part["name"]}
            for path in saved["workspace"]["paths"]
        ])
        changed = {**part["entities"][0], "points": [[0, 0], [45, 0], [45, 30], [0, 30]]}
        self.store.save_registry({**part, "entities": [changed]})
        with self.assertRaises(WorkspaceConflict):
            self.store.save_kit_layout(saved, verify_arrangement)
        stale = self.store.kit_layout(self.kit["id"], 1500, 2)
        self.assertEqual((stale["saved"], stale["valid"], stale["revision"]), (True, False, 1))
        self.assertFalse(self.store.registry(self.kit["id"])["layouts"][0]["valid"])
        self.assertNotEqual(stale["workspace"]["source"]["filename"], saved["workspace"]["source"]["filename"])
        self.assertEqual(max(x for path in stale["workspace"]["paths"] for x, _ in path["points"]), 45)
        copied, = self.store.copy_registry_selection({"entries": [self.kit], "parent": None})["entries"]
        self.assertEqual(self.store.registry(copied["id"])["layouts"], [])
        self.add_cut("Новый размер детали")
        self.assertFalse(self.order["cuts"][-1]["prepared"])
        self.assertEqual(self.store.workspace(cut_id, "design"), before)

    def test_kit_preserves_directed_part_requirement_when_reversing_nap(self):
        part = {"partNumber": 1, "partRotation": "none", "layer": "0", "closed": True,
                "points": [[0, 0], [40, 0], [28, 30]]}
        turned = {**part, "partAngle": 180, "points": [[40 - x, 30 - y] for x, y in part["points"]]}
        with self.assertRaisesRegex(ValueError, "направленной ткани"):
            check_kit_geometry([part], {"paths": [turned], "excluded": [], "optimization": {}})
        check_kit_geometry([part], {"paths": [turned], "excluded": [], "optimization": {"napReversed": True}})
        with self.assertRaisesRegex(ValueError, "направленной ткани"):
            check_kit_geometry([part], {"paths": [part], "excluded": [], "optimization": {"napReversed": True}})

    def test_centering_a_legacy_part_preserves_saved_kit_layout(self):
        with self.store.connect(write=True) as db:
            row = db.execute("SELECT data FROM registry WHERE id=?", (self.part["id"],)).fetchone()
            legacy = json.loads(row["data"])
            for shape in legacy["entities"] + legacy["paths"]:
                shape["points"] = [[x + 235, y + 90] for x, y in shape["points"]]
            db.execute("UPDATE registry SET data=? WHERE id=?", (json.dumps(legacy), self.part["id"]))
        draft = self.store.kit_layout(self.kit["id"], 1500, 1)
        for path in draft["workspace"]["paths"]:
            path["points"] = [[80 * path["partNumber"] - y, x + 12] for x, y in path["points"]]
            path["partAngle"] = 90
        saved = self.store.save_kit_layout(draft, verify_arrangement)
        metadata = {key: self.part[key] for key in ("id", "revision", "kind", "name", "parent")}
        centered = self.store.save_registry({**metadata, "partLegend": {}})
        self.assertEqual(centered["entities"], self.part["entities"])
        restored = self.store.kit_layout(self.kit["id"], 1500, 1)
        self.assertTrue(restored["valid"])
        self.assertEqual(restored["revision"], saved["revision"])
        self.assertEqual(restored["workspace"]["paths"], saved["workspace"]["paths"])
        self.assertNotEqual(restored["workspace"]["source"]["filename"], saved["workspace"]["source"]["filename"])
        self.assertTrue(self.store.save_kit_layout(restored, verify_arrangement)["valid"])

    def test_no_width_prefers_newest_distinct_compatible_kit_layout(self):
        def save_variant(width):
            draft = self.store.kit_layout(self.kit["id"], width, 2)
            for path in draft["workspace"]["paths"]:
                path["points"] = [[x + 50 * path["partNumber"], y + width / 10] for x, y in path["points"]]
            return self.store.save_kit_layout(draft, verify_arrangement)

        save_variant(1000)
        latest = save_variant(1400)
        first = save_variant(1000)
        self.assertEqual(first["revision"], 2)

        def reject_latest(draft, width):
            if width == 1400:
                raise ValueError("Недоступная ширина.")
            verify_arrangement(draft, width)

        for options, verifier, expected in (
                ({}, verify_arrangement, latest), ({"widthMm": None}, reject_latest, first),
                ({"widthMm": 1000}, verify_arrangement, first)):
            with self.subTest(options=options, verifier=verifier.__name__):
                self.order = self.store.save_cut({"orderId": self.order["id"], "orderRevision": self.order["revision"],
                                                  "name": "Ткань", "members": [self.member(self.kit)], **options}, verifier)
                cut = self.order["cuts"][-1]
                draft = self.store.workspace(cut["id"], "design")
                self.assertEqual((cut["widthMm"], cut["prepared"], draft["widthMm"]),
                                 (expected["widthMm"], True, expected["widthMm"]))
                self.assertEqual(draft["workspace"]["paths"], expected["workspace"]["paths"])

    def test_new_order_without_model_or_width_can_be_assigned_and_arranged_by_operator(self):
        today = datetime.now(MOSCOW_TIME).date().isoformat()
        order = self.store.save_order({"number": "260555", "notes": "Ткань у оператора"})
        self.assertEqual((order["modelId"], order["modelName"], order["quantity"], order["dueOn"]), (None, None, 1, None))
        self.assertIn(order["placedOn"], (today, datetime.now(MOSCOW_TIME).date().isoformat()))
        order = self.store.save_cut({"orderId": order["id"], "orderRevision": order["revision"], "name": "Ткань",
                                     "members": [self.member(self.part)]})
        cut_id = order["cutId"]
        draft = self.store.workspace(cut_id, "design")
        self.assertIsNone(draft["widthMm"])
        self.assertNotIn("nesting", draft["workspace"]["optimization"])
        draft["workspace"]["excluded"] = [0]
        saved = self.store.save_workspace({"cutId": cut_id, **draft}, "design", verify_arrangement)
        with self.assertRaisesRegex(ValueError, "все детали"):
            self.store.publish_order(order, verify_arrangement)
        saved["workspace"]["excluded"] = []
        self.store.save_workspace({"cutId": cut_id, **saved}, "design", verify_arrangement)
        published = self.store.publish_order(order, verify_arrangement)
        cut, = published["cuts"]
        self.assertEqual((cut["widthMm"], cut["prepared"], cut["released"]), (None, False, True))
        self.assertIsNone(self.store.workspace(cut_id, "operator")["widthMm"])

        demo = self.store.progress(cut_id, "start", "demo")
        nesting = {"widthMm": 700, "gapMm": 3, "marginMm": 0, "rotation": "quarter"}
        demo["workspace"]["optimization"]["nesting"] = nesting
        saved_demo = self.store.save_workspace({"cutId": cut_id, **demo}, "demo", verify_arrangement)
        self.assertIsNone(saved_demo["widthMm"])
        opened = self.store.progress(cut_id, "start", "operator")
        self.assertEqual((opened["widthMm"], opened["opened"], opened["status"]), (None, True, "active"))
        opened["workspace"]["optimization"]["nesting"] = {**nesting, "widthMm": 10}
        invalid = self.store.save_workspace({"cutId": cut_id, **opened}, "operator", verify_arrangement)
        self.assertIsNone(invalid["widthMm"])
        self.assertFalse(self.store.orders(order["id"])["cuts"][0]["prepared"])

        invalid["workspace"]["optimization"]["nesting"] = nesting
        saved = self.store.save_workspace({"cutId": cut_id, **invalid}, "operator", verify_arrangement)
        self.assertEqual(saved["widthMm"], 700)
        released = self.store.release_cut(cut_id, saved["revision"])
        self.assertEqual((released["widthMm"], released["status"]), (700, "pending"))
        public, = self.store.orders(published_only=True)["orders"]
        self.assertEqual((public["materials"][0]["widthMm"], public["materials"][0]["prepared"]), (700, True))
        reopened = self.store.reopen_order(published)
        pending, = reopened["cuts"]
        self.assertEqual((pending["widthMm"], pending["prepared"]), (None, False))
        self.assertNotIn("nesting", self.store.workspace(cut_id, "design")["workspace"]["optimization"])
        republished = self.store.publish_order(reopened, verify_arrangement)
        self.assertEqual((republished["cuts"][0]["widthMm"], republished["cuts"][0]["released"]), (None, True))

    def test_designer_adopts_width_only_after_valid_layout_and_metadata_edits_keep_it(self):
        order = self.store.save_cut({"orderId": self.order["id"], "orderRevision": self.order["revision"],
                                     "name": "Подкладка", "members": [self.member(self.part)]})
        cut_id = order["cutId"]
        record = self.store.workspace(cut_id, "design")
        record["workspace"]["optimization"]["nesting"] = {"widthMm": 750, "gapMm": 3, "marginMm": 0,
                                                             "rotation": "quarter"}
        invalid = self.store.save_workspace({"cutId": cut_id, **record}, "design", verify_arrangement)
        self.assertIsNone(invalid["widthMm"])
        for path in invalid["workspace"]["paths"]:
            path["points"] = [[x + 50 * path["partNumber"], y] for x, y in path["points"]]
        saved = self.store.save_workspace({"cutId": cut_id, **invalid}, "design", verify_arrangement)
        self.assertEqual(saved["widthMm"], 750)
        renamed_order = self.store.save_order({"id": order["id"], "revision": order["revision"], "number": "260556",
                                               "notes": "Сначала подкладка"})
        for field in ("modelId", "modelName", "quantity", "placedOn", "dueOn"):
            self.assertEqual(renamed_order[field], order[field])
        renamed = self.store.save_cut({"id": cut_id, "orderId": order["id"], "orderRevision": renamed_order["revision"],
                                       "name": "Ткань"})
        kept = self.store.workspace(cut_id, "design")
        self.assertEqual((kept["widthMm"], kept["cutRevision"], kept["workspace"]),
                         (750, saved["cutRevision"], saved["workspace"]))
        self.assertTrue(self.store.publish_order(renamed, verify_arrangement)["cuts"][0]["prepared"])

    def test_snapshots_operator_progress_demo_and_reopen(self):
        first, second = self.add_cut("Основная ткань"), self.add_cut("Подкладка")
        self.assertEqual(self.store.orders(published_only=True), {"orders": []})
        with self.assertRaisesRegex(ValueError, "пересекаются"):
            self.store.publish_order(self.order, verify_arrangement)
        for cut_id in (first, second):
            self.arrange(cut_id)
        self.store.publish_order(self.order, verify_arrangement)
        reviewed = self.store.workspace(first, "preview")["workspace"]
        self.store.save_registry({**self.part, "entities": [{**self.part["entities"][0],
            "points": [[0, 0], [25, 0], [25, 20], [0, 20]]}]})
        self.assertEqual(self.store.workspace(first, "operator")["workspace"], reviewed)
        self.assertEqual(len(reviewed["paths"]), 4)
        demo = self.store.progress(first, "start", "demo")
        self.store.save_workspace({"cutId": first, **demo}, "demo", verify_arrangement)
        self.assertEqual(self.store.workspace(first, "operator")["status"], "pending")
        work = self.store.progress(first, "start", "operator")
        work["workspace"]["paths"][0]["points"][0][0] += 1
        saved = self.store.save_workspace({"cutId": first, **work}, "operator", verify_arrangement)
        self.assertGreater(saved["cutRevision"], work["cutRevision"])
        with self.assertRaises(WorkspaceConflict):
            self.store.save_workspace({"cutId": first, **work}, "operator", verify_arrangement)
        self.store.progress(first, "finish", "operator", saved["revision"])
        reopened = ProductionStore(self.store.path)
        self.assertEqual(reopened.workspace(first, "operator")["workspace"], saved["workspace"])
        self.assertEqual(reopened.workspace(first, "preview")["workspace"], reviewed)
        self.assertEqual(reopened.workspace(second, "operator")["status"], "pending")
        self.assertEqual([(o["done"], o["total"]) for o in reopened.orders(published_only=True)["orders"]], [(1, 2)])
        backup = ProductionStore(self.store.path.with_name("backup.sqlite3"))
        self.store.backup(backup.path)
        backup.check()
        self.assertEqual(backup.orders(self.order["id"]), reopened.orders(self.order["id"]))

    def test_empty_operator_layout_persists_after_deleting_final_part(self):
        cut_id = self.add_cut("Основная ткань")
        self.arrange(cut_id)
        self.store.publish_order(self.order, verify_arrangement)
        work = self.store.progress(cut_id, "start", "operator")
        work["workspace"].update(paths=[], excluded=[])

        self.store.save_workspace({"cutId": cut_id, **work}, "operator", verify_arrangement)

        reopened = ProductionStore(self.store.path)
        self.assertEqual(reopened.workspace(cut_id, "operator")["workspace"]["paths"], [])
        self.assertEqual(len(reopened.workspace(cut_id, "preview")["workspace"]["paths"]), 4)

    def test_delete_uses_revision_and_preserves_v1_records(self):
        cut_id = self.add_cut("Основная ткань")
        order_id = self.order["id"]
        with self.store.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            old_data = json.loads(db.execute("SELECT data FROM orders WHERE id=?", (order_id,)).fetchone()[0])
            self.assertNotIn("deleted", old_data)
            cut = tuple(db.execute("SELECT * FROM cuts WHERE id=?", (cut_id,)).fetchone())
            workspace = tuple(db.execute("SELECT * FROM workspaces WHERE cut_id=?", (cut_id,)).fetchone())
        with self.assertRaises(WorkspaceConflict):
            self.store.delete_order({"id": order_id, "revision": self.order["revision"] - 1})
        self.assertEqual(self.store.orders(order_id)["revision"], self.order["revision"])
        self.assertEqual(self.store.delete_order(self.order), {"id": order_id, "deleted": True})
        self.assertEqual(self.store.orders(), {"orders": []})
        for validate in (lambda: self.store.orders(order_id),
                         lambda: self.store.workspace(cut_id, "design"),
                         lambda: self.store.workspace(cut_id, "preview"),
                         lambda: self.store.progress(cut_id, "start", "operator")):
            with self.assertRaises(RecordNotFound):
                validate()
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            self.assertEqual(row["revision"], self.order["revision"] + 1)
            self.assertEqual(json.loads(row["data"]), {**old_data, "deleted": True})
            self.assertEqual(tuple(db.execute("SELECT * FROM cuts WHERE id=?", (cut_id,)).fetchone()), cut)
            self.assertEqual(tuple(db.execute("SELECT * FROM workspaces WHERE cut_id=?", (cut_id,)).fetchone()), workspace)
        self.assertEqual(self.store.registry(self.part["id"]), self.part)

    def test_active_cut_blocks_deletion_and_reopening(self):
        first, second = self.add_cut("Ткань"), self.add_cut("Подкладка")
        for cut_id in (first, second):
            self.arrange(cut_id)
        order = self.store.publish_order(self.order, verify_arrangement)
        work = self.store.progress(first, "start", "operator")
        for update in (self.store.delete_order, self.store.reopen_order):
            with self.assertRaises(WorkspaceConflict):
                update(order)
        self.store.progress(first, "finish", "operator", work["revision"])
        with self.assertRaises(WorkspaceConflict):
            self.store.reopen_order(order)
        self.assertEqual(self.store.delete_order(order), {"id": order["id"], "deleted": True})
        self.assertEqual(self.store.orders(published_only=True), {"orders": []})
        with self.assertRaises(RecordNotFound):
            self.store.progress(second, "start", "operator")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM cuts WHERE id=?", (first,)).fetchone()[0], "done")

    def test_reopening_all_pending_cuts_preserves_design_and_rebases_demo(self):
        cut_id = self.add_cut("Ткань")
        self.arrange(cut_id)
        original = self.store.workspace(cut_id, "design")
        order = self.store.publish_order(self.order, verify_arrangement)
        demo = self.store.progress(cut_id, "start", "demo")
        demo["workspace"]["paths"][0]["points"][0][0] += 1
        self.store.save_workspace({"cutId": cut_id, **demo}, "demo", verify_arrangement)
        with self.assertRaises(WorkspaceConflict):
            self.store.reopen_order(self.order)

        draft = self.store.reopen_order(order)
        self.assertFalse(draft["published"])
        self.assertEqual(draft["revision"], order["revision"] + 1)
        self.assertEqual(draft["cuts"], order["cuts"])
        self.assertEqual(self.store.orders(published_only=True), {"orders": []})
        self.assertEqual(self.store.workspace(cut_id, "design"), original)
        with self.assertRaises(WorkspaceConflict):
            self.store.progress(cut_id, "start", "operator")
        edited = self.store.save_order({**draft, "number": "260551"})
        sent = self.store.publish_order(edited, verify_arrangement)
        self.assertEqual(sent["number"], "260551")
        self.assertEqual(self.store.workspace(cut_id, "demo")["revision"], 0)
        self.assertEqual(self.store.workspace(cut_id, "demo")["workspace"], original["workspace"])

    def test_changing_draft_quantity_rebuilds_each_cut_and_keeps_materials(self):
        first, second = self.add_cut("Ткань"), self.add_cut("Подкладка")
        for cut_id in (first, second):
            self.arrange(cut_id)
        baseline = self.store.orders(self.order["id"])
        existing = self.store.workspace(first, "design")
        self.assertTrue(baseline["cuts"][0]["prepared"])
        other = self.store.save_registry({"kind": "folder", "model": True, "name": "Кресло"})
        with self.assertRaisesRegex(ValueError, "изделие"):
            self.store.save_order({**baseline, "modelId": other["id"], "quantity": 3})
        with self.assertRaises(ValueError):
            self.store.save_order({**baseline, "quantity": 50_000})
        self.assertEqual(self.store.orders(self.order["id"]), baseline)
        self.assertEqual(self.store.workspace(first, "design"), existing)

        updated = self.store.save_order({**baseline, "quantity": 3})
        self.assertEqual(updated["revision"], baseline["revision"] + 1)
        self.assertEqual([item["id"] for item in updated["cuts"]], [first, second])
        for cut, old in zip(updated["cuts"], baseline["cuts"]):
            self.assertEqual(cut["members"], old["members"])
            self.assertEqual(cut["widthMm"], old["widthMm"])
            self.assertEqual(cut["revision"], old["revision"] + 1)
            self.assertEqual(cut["partCount"], 6)
            self.assertFalse(cut["prepared"])
            self.assertEqual(len(self.store.workspace(cut["id"], "design")["workspace"]["paths"]), 6)
        current = self.store.workspace(first, "design")
        self.assertGreater(current["cutRevision"], existing["cutRevision"])
        with self.assertRaises(WorkspaceConflict):
            self.store.save_workspace({"cutId": first, **existing}, "design", verify_arrangement)

    def test_kit_composition_rebuilds_pending_drafts_and_preserves_sent_snapshots(self):
        store = self.store
        first = self.add_cut("Ткань")
        second = self.add_cut("Подкладка")
        extra = store.save_cut({"orderId": self.order["id"], "orderRevision": self.order["revision"],
                                "name": "Отдельная деталь", "members": [self.member(self.part)]})
        independent = extra["cutId"]
        for cut_id in (first, second):
            self.arrange(cut_id)
        baseline = store.orders(self.order["id"])
        existing = store.workspace(first, "design")
        untouched = store.workspace(independent, "design")

        issued = store.save_order({"number": "260551"})
        issued = store.save_cut({"orderId": issued["id"], "orderRevision": issued["revision"],
                                 "name": "Ткань", "widthMm": 1500, "members": [self.member(self.kit)]})
        sent_cut = issued["cutId"]
        self.arrange(sent_cut)
        issued = store.publish_order(issued, verify_arrangement)
        snapshot = store.workspace(sent_cut, "operator")

        kit = store.save_registry({**self.kit, "name": "Комплект сидений"})
        self.assertEqual(store.orders(self.order["id"]), baseline)
        side = store.save_registry({"kind": "part", "name": "Боковина", "entities": self.part["entities"]})

        with self.assertRaises(ValueError):
            store.save_registry({**kit, "members": [self.member(side, 50_000)]})
        self.assertEqual(store.registry(kit["id"])["revision"], kit["revision"])
        self.assertEqual(store.workspace(first, "design"), existing)

        kit = store.save_registry({**kit, "members": [self.member(self.part), self.member(side, 2)]})
        updated = store.orders(self.order["id"])
        self.assertEqual(updated["revision"], baseline["revision"] + 1)
        self.assertEqual(updated["cuts"][-1], baseline["cuts"][-1])
        self.assertEqual(store.workspace(independent, "design"), untouched)
        for old, cut in zip(baseline["cuts"][:2], updated["cuts"][:2], strict=True):
            self.assertEqual((cut["name"], cut["members"], cut["widthMm"]),
                             (old["name"], old["members"], old["widthMm"]))
            self.assertEqual((cut["revision"], cut["partCount"], cut["prepared"], cut["released"]),
                             (old["revision"] + 1, 6, False, False))
            paths = store.workspace(cut["id"], "design")["workspace"]["paths"]
            self.assertEqual([path["partName"] for path in paths], [self.part["name"]] * 2 + [side["name"]] * 4)

        with self.assertRaises(WorkspaceConflict):
            store.save_workspace({"cutId": first, **existing}, "design", verify_arrangement)
        with self.assertRaises(WorkspaceConflict):
            store.save_order(baseline)
        self.assertEqual(store.orders(issued["id"]), issued)
        self.assertEqual(store.workspace(sent_cut, "operator"), snapshot)

        reopened = store.reopen_order(issued)
        self.assertEqual(store.workspace(sent_cut, "design")["workspace"], snapshot["workspace"])
        store.save_registry({**kit, "members": [self.member(side)]})
        reopened = store.orders(reopened["id"])
        cut, = reopened["cuts"]
        self.assertEqual((cut["partCount"], cut["prepared"], cut["released"]), (1, False, False))
        path, = store.workspace(sent_cut, "design")["workspace"]["paths"]
        self.assertEqual(path["partName"], side["name"])

    def test_empty_kit_clears_draft_geometry_and_blocks_publication_without_width(self):
        store = self.store
        order = store.save_cut({"orderId": self.order["id"], "orderRevision": self.order["revision"],
                                "name": "Без ширины", "members": [self.member(self.kit)]})
        cut_id = order["cutId"]
        kit = store.save_registry({**self.kit, "members": []})
        updated = store.orders(order["id"])
        cut, = updated["cuts"]
        self.assertEqual((cut["id"], cut["partCount"], cut["prepared"]), (cut_id, 0, False))
        self.assertEqual(store.workspace(cut_id, "design")["workspace"]["paths"], [])
        with self.assertRaisesRegex(ValueError, "нет доступных деталей"):
            store.publish_order(updated, verify_arrangement)

        store.save_registry({**kit, "members": [self.member(self.part)]})
        self.assertEqual(store.orders(order["id"])["cuts"][0]["partCount"], 2)

    def test_old_order_metadata_defaults_and_validates_dates(self):
        order_id = self.order["id"]
        self.assertRegex(self.order["placedOn"], r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
        with self.store.connect(write=True) as db:
            data = json.loads(db.execute("SELECT data FROM orders WHERE id=?", (order_id,)).fetchone()[0])
            for field in ("placedOn", "placedAt", "dueOn", "notes"):
                data.pop(field)
            db.execute("UPDATE orders SET data=? WHERE id=?", (json.dumps(data), order_id))
        old = self.store.orders(order_id)
        self.assertIsNone(old["placedOn"])
        self.assertIsNone(old["placedAt"])
        self.assertIsNone(old["dueOn"])
        self.assertEqual(old["notes"], "")
        for overrides in ({"placedOn": "2026-02-29"}, {"placedOn": "2026-2-01"},
                          {"placedOn": "2026-11-20", "dueOn": "2026-11-14"}, {"notes": "x" * 2001}):
            with self.assertRaises(ValueError):
                self.store.update_order_metadata({**old, **overrides})
        self.assertEqual(self.store.orders(order_id), old)
        updated = self.store.update_order_metadata({**old, "placedOn": datetime.now(MOSCOW_TIME).date().isoformat()})
        self.assertIsNone(updated["placedAt"])

    def test_order_placement_time_uses_one_moscow_instant_and_follows_the_original_date(self):
        instant = datetime(2026, 12, 1, 0, 0, 2, tzinfo=MOSCOW_TIME)
        current_date = "2026-12-01"
        timestamp = "2026-12-01T00:00:02+03:00"
        with patch("production_store.datetime", wraps=datetime) as clock:
            clock.now.return_value = instant
            self.order = self.store.save_order({"number": "Сегодня", "placedAt": "2000-01-01T12:34:56Z"})
            clock.now.assert_called_once_with(MOSCOW_TIME)
            for value, expected in (("2026-11-30", None), ("2026-12-02", None), (None, None), (current_date, timestamp)):
                with self.subTest(placedOn=value):
                    manual = self.store.save_order({"number": "Вручную", "placedOn": value})
                    self.assertEqual((manual["placedOn"], manual["placedAt"]), (value, expected))
        self.assertEqual((self.order["placedOn"], self.order["placedAt"]), (current_date, timestamp))
        self.order = self.store.save_order({"id": self.order["id"], "revision": self.order["revision"], "notes": "Правка"})
        self.assertEqual(self.order["placedAt"], timestamp)
        cut_id = self.add_cut("Ткань")
        self.arrange(cut_id)
        order = self.store.publish_order(self.order, verify_arrangement)
        self.assertEqual(order["placedAt"], timestamp)
        self.assertEqual(self.store.workspace(cut_id, "operator")["order"]["placedAt"], timestamp)
        backdated = self.store.update_order_metadata({**order, "placedOn": "2026-11-30"})
        self.assertIsNone(backdated["placedAt"])
        restored = self.store.update_order_metadata({**backdated, "placedOn": current_date})
        self.assertIsNone(restored["placedAt"])

    def test_published_metadata_updates_without_changing_active_cut(self):
        cut_id = self.add_cut("Ткань")
        self.arrange(cut_id)
        order = self.store.publish_order(self.order, verify_arrangement)
        active = self.store.progress(cut_id, "start", "operator")
        metadata = {"number": "260559", "placedOn": "2026-11-14", "dueOn": "2026-11-19", "notes": "Сначала подкладка"}
        new = self.store.update_order_metadata({**metadata, "id": order["id"], "revision": order["revision"], "quantity": 12})
        self.assertEqual({field: new[field] for field in metadata}, metadata)
        self.assertEqual(new["quantity"], order["quantity"])
        self.assertEqual(new["revision"], order["revision"] + 1)
        self.assertEqual(new["cuts"][0]["status"], "active")
        self.assertEqual(self.store.workspace(cut_id, "operator")["workspace"], active["workspace"])
        shown, = self.store.orders(published_only=True)["orders"]
        self.assertEqual(shown["active"], 1)
        self.assertEqual(shown["materials"], [{"id": cut_id, "name": "Ткань", "widthMm": 1500,
                                               "status": "active", "prepared": True, "released": True,
                                               "stats": new["cuts"][0]["stats"]}])
        with self.assertRaises(WorkspaceConflict):
            self.store.update_order_metadata({**order, "notes": "старая вкладка"})

    def test_product_drawing_saves_independently_of_order_cut_state(self):
        def fixture(image_format, dimensions, filename):
            with BytesIO() as output:
                Image.new("RGB", dimensions, "navy").save(output, image_format)
                data = output.getvalue()
            return data, {"name": filename, "contentType": f"image/{image_format.lower()}",
                          "data": b64encode(data).decode("ascii")}

        stamp = self.order["placedAt"]
        original, png = fixture("PNG", (24, 16), "Изделие.png")
        self.order = self.store.save_order({**self.order, "productDrawing": png})
        self.assertEqual(self.order["placedAt"], stamp)
        identifier = self.order["id"]
        metadata = {"name": png["name"], "contentType": "image/png", "width": 24, "height": 16,
                    "sizeBytes": len(original)}
        self.assertEqual(self.order["productDrawing"], metadata)
        self.assertEqual(self.store.order_product_drawing(identifier), {**metadata, "data": original})
        listed, = self.store.orders()["orders"]
        self.assertEqual(listed["productDrawing"], metadata)
        with self.assertRaises(RecordNotFound):
            self.store.order_product_drawing(identifier, published_only=True)
        self.order = self.store.save_order({field: value for field, value in self.order.items() if field != "productDrawing"})
        self.assertEqual(self.order["productDrawing"], metadata)
        cut_id = self.add_cut("Ткань")
        self.arrange(cut_id)
        order = self.store.publish_order(self.order, verify_arrangement)
        self.store.progress(cut_id, "start", "operator")
        before = self.store.workspace(cut_id, "operator")
        self.assertEqual(before["order"]["productDrawing"], metadata)

        replacement, jpeg = fixture("JPEG", (18, 20), "Новый вид.jpg")
        update = {"id": identifier, "revision": order["revision"], "productDrawing": jpeg}
        changed = self.store.update_order_metadata(update)
        self.assertEqual(changed["revision"], order["revision"] + 1)
        self.assertEqual(changed["placedAt"], stamp)
        self.assertEqual(self.store.order_product_drawing(identifier, published_only=True)["data"], replacement)
        after = self.store.workspace(cut_id, "operator")
        self.assertEqual((after["cutRevision"], after["workspace"], after["status"]),
                         (before["cutRevision"], before["workspace"], "active"))
        same = self.store.update_order_metadata({**update, "revision": changed["revision"]})
        self.assertEqual(same["revision"], changed["revision"])
        with self.assertRaises(WorkspaceConflict):
            self.store.update_order_metadata({**update, "productDrawing": None})
        cleared = self.store.update_order_metadata({**update, "revision": changed["revision"], "productDrawing": None})
        self.assertNotIn("productDrawing", cleared)
        self.assertIsNone(self.store.order_product_drawing(identifier))

    def test_product_drawing_rejects_invalid_images_atomically(self):
        with BytesIO() as output:
            Image.new("1", (8193, 1)).save(output, "PNG")
            too_wide = b64encode(output.getvalue()).decode("ascii")
        invalid = (("image/svg+xml", b64encode(b"<svg/>").decode("ascii")),
                   ("image/jpeg", too_wide), ("image/png", too_wide),
                   ("image/png", "invalid!"),
                   ("image/png", b64encode(b"\x89PNG\r\n\x1a\ntruncated").decode("ascii")))
        for content_type, encoded in invalid:
            with self.subTest(content_type=content_type), self.assertRaises(ValueError):
                self.store.update_order_metadata({**self.order, "notes": "Не сохранить", "productDrawing": {
                    "name": "Изделие.png", "contentType": content_type, "data": encoded,
                }})
        self.assertEqual(self.store.orders(self.order["id"]), self.order)

    def test_reopen_published_cut_preserves_design_and_invalidates_old_workspaces(self):
        store = self.store
        target, active, done = (self.add_cut(name) for name in ("Ткань", "Подкладка", "Карман"))
        for cut_id in (target, active, done):
            self.arrange(cut_id)
        order = store.publish_order(self.order, verify_arrangement)
        design = store.workspace(target, "preview")
        original_demo = store.workspace(target, "demo")
        saved_demo = store.save_workspace({"cutId": target, **original_demo}, "demo", verify_arrangement)
        store.progress(active, "start", "operator")
        completed = store.progress(done, "start", "operator")
        store.progress(done, "finish", "operator", completed["revision"])
        before = store.orders(order["id"])
        active_layout = store.workspace(active, "operator")

        request = {"id": target, "orderId": order["id"], "orderRevision": order["revision"]}
        with self.assertRaises(WorkspaceConflict):
            store.reopen_cut({**request, "orderRevision": order["revision"] - 1})
        other = store.save_order({"number": "260559"})
        with self.assertRaisesRegex(ValueError, "другому наряду"):
            store.reopen_cut({**request, "orderId": other["id"], "orderRevision": other["revision"]})
        for cut_id in (active, done):
            with self.assertRaisesRegex(WorkspaceConflict, "не начат"):
                store.reopen_cut({**request, "id": cut_id})

        reopened = store.reopen_cut(request)
        first = reopened["cuts"][0]
        self.assertTrue(reopened["published"])
        self.assertEqual(reopened["revision"], before["revision"] + 1)
        self.assertEqual((first["revision"], first["status"], first["released"], first["prepared"], first["widthMm"]),
                         (before["cuts"][0]["revision"] + 1, "pending", False, True, 1500))
        self.assertEqual(reopened["cuts"][1:], before["cuts"][1:])
        self.assertEqual(store.workspace(active, "operator"), active_layout)
        self.assertEqual(store.workspace(target, "design"), design)
        self.assertNotIn("operatorRevisionFloor", first)
        for mode in ("operator", "demo"):
            with self.assertRaises(WorkspaceConflict):
                store.progress(target, "start", mode)
        publish = {**request, "orderRevision": reopened["revision"]}
        with self.assertRaises(WorkspaceConflict):
            store.reopen_cut(publish)
        self.assertTrue(store.publish_cut(publish, verify_arrangement)["cuts"][0]["released"])

        fresh = store.workspace(target, "demo")
        self.assertEqual(fresh["workspace"], design["workspace"])
        self.assertGreater(fresh["revision"], saved_demo["revision"])
        self.assertGreater(fresh["cutRevision"], saved_demo["cutRevision"])
        for stale in (original_demo, saved_demo):
            with self.assertRaises(WorkspaceConflict):
                store.save_workspace({"cutId": target, **stale}, "demo", verify_arrangement)

    def test_reopen_published_cut_clears_width_assigned_only_by_operator(self):
        store = self.store
        draft = store.save_order({"number": "260560"})
        draft = store.save_cut({"orderId": draft["id"], "orderRevision": draft["revision"],
                                "name": "Ткань", "members": [self.member(self.part)]})
        cut_id = draft["cutId"]
        sent = store.publish_order(draft, verify_arrangement)
        started = store.progress(cut_id, "start", "operator")
        started["workspace"]["optimization"]["nesting"] = {
            "widthMm": 700, "gapMm": 3, "marginMm": 0, "rotation": "quarter",
        }
        saved = store.save_workspace({"cutId": cut_id, **started}, "operator", verify_arrangement)
        self.assertEqual(store.release_cut(cut_id, saved["revision"])["widthMm"], 700)
        reopened = store.reopen_cut({"id": cut_id, "orderId": sent["id"], "orderRevision": sent["revision"]})
        material, = reopened["cuts"]
        self.assertEqual((material["widthMm"], material["prepared"], material["released"]), (None, False, False))
        self.assertNotIn("nesting", store.workspace(cut_id, "design")["workspace"]["optimization"])

    def test_published_pending_cut_requires_fresh_publication_while_others_are_active(self):
        first, second, third = self.add_cut("Ткань"), self.add_cut("Подкладка"), self.add_cut("Карман")
        for cut_id in (first, second, third):
            self.arrange(cut_id)
        order = self.store.publish_order(self.order, verify_arrangement)
        active = self.store.progress(first, "start", "operator")
        before = self.store.workspace(second, "operator")
        renamed = self.store.save_cut({"action": "save-cut", "orderId": order["id"], "orderRevision": order["revision"],
                                       "id": second, "name": "Подкладочная ткань", "widthMm": 1500,
                                       "members": [self.member(self.kit)]})
        self.assertTrue(renamed["cuts"][1]["released"])
        self.assertEqual(self.store.workspace(second, "operator")["workspace"], before["workspace"])
        pending = {"action": "save-cut", "orderId": order["id"], "orderRevision": renamed["revision"],
                   "id": second, "name": "Новая ткань", "widthMm": 1300,
                   "members": [self.member(self.part)]}
        with self.assertRaises(WorkspaceConflict):
            self.store.save_cut({**pending, "id": first})
        changed = self.store.save_cut(pending)
        self.assertFalse(changed["cuts"][1]["released"])
        self.assertFalse(changed["cuts"][1]["prepared"])
        with self.assertRaises(WorkspaceConflict):
            self.store.progress(second, "start", "operator")
        with self.assertRaises(WorkspaceConflict):
            self.store.progress(second, "start", "demo")
        publication = {"id": second, "orderId": order["id"], "orderRevision": changed["revision"]}
        with self.assertRaisesRegex(ValueError, "пересекаются"):
            self.store.publish_cut(publication, verify_arrangement)
        self.arrange(second)
        self.assertFalse(self.store.orders(order["id"])["cuts"][1]["released"])
        sent = self.store.publish_cut(publication, verify_arrangement)
        self.assertTrue(sent["cuts"][1]["released"])
        self.assertGreater(self.store.workspace(second, "operator")["cutRevision"], before["cutRevision"])
        self.assertEqual(self.store.workspace(first, "operator")["workspace"], active["workspace"])
        remaining = self.store.save_cut({"action": "remove-cut", "id": third, "orderId": order["id"],
                                         "orderRevision": sent["revision"]})
        self.assertEqual([cut["id"] for cut in remaining["cuts"]], [first, second])
        self.assertEqual(self.store.progress(second, "start", "operator")["status"], "active")
