from copy import deepcopy
from io import BytesIO
from re import findall
from threading import Lock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from xml.etree.ElementTree import fromstring

from PIL import Image

from sewing_document import _part_sheet, registry_part_document
from sewing_pdf import (_cut_rows, _drawing_grid, _paired_part_pages, _para, _product_image, _seam_rows, _table_pages,
                        _text, render_kit_cutting_pdf, render_part_preview_svg, render_sewing_pdf)
from server import Handler


OUTLINE = {"closed": True, "points": [[20, 40], [420, 40], [420, 340], [20, 340]]}


class SewingDocumentTests(TestCase):
    def test_reference_notches_are_document_geometry_only(self):
        part = {"name": "Боковина", "paths": [OUTLINE], "entities": [
            {"id": "symbol", "type": "line", "layer": "Метки", "notch": True, "reference": True,
             "start": [120, 40], "end": [120, 38]},
            {"id": "pair", "type": "point", "layer": "Метка П2", "point": [120, 40], "reference": True},
        ]}
        previous = deepcopy(part)
        sheet = _part_sheet(3, part["paths"], part, source_geometry=True)
        self.assertEqual(part, previous)
        self.assertEqual(len(sheet["paths"]), 2)
        self.assertTrue(sheet["paths"][1]["notch"])
        self.assertEqual(sheet["marks"], [{"point": [120, 40]}])

    def test_all_pdf_sections_stay_on_portrait_a4(self):
        path = {"points": [[0, 0], [2100, 0], [2100, 100], [0, 100]], "closed": True,
                "partNumber": 1, "partDisplayNumber": "2/1"}
        part = _part_sheet(1, [path])
        part["pattern"] = {"number": "A", "sewing": [{"name": "Шов", "other": "A"}]}
        self.assertEqual(_cut_rows([part], {"paths": [path]})[0][::3], ("2/1", "Включена"))
        self.assertIn("№ 2/1", _seam_rows([part])[0][2])
        pdf = render_sewing_pdf("Комплект", [part], workspace={"paths": [path]}, context={"widthMm": 1500})
        boxes = findall(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]", pdf)
        self.assertGreaterEqual(len(boxes), 6)
        self.assertEqual({tuple(round(float(value)) for value in box) for box in boxes}, {(595, 842)})

    def test_compact_sewing_map_lists_quantities_and_only_uses_public_part_data(self):
        entry = {
            "kind": "part", "name": "Боковина", "paths": [OUTLINE],
            "entities": [{"id": "grain", "type": "line", "layer": "Долевая", "reference": True,
                          "start": [120, 40], "end": [120, 300]}],
            "partLegend": {"developer": "А. Петров", "date": "11.2026", "comments": "PUBLIC_SENTINEL",
                           "designerComments": "PRIVATE_SENTINEL"},
            "cadAnnotations": [{"id": "note", "type": "text", "text": "CAD_INTERNAL_SENTINEL"}],
        }
        part = {**registry_part_document(entry), "partId": "one", "number": 1, "displayNumber": "1/1"}
        copy = {**part, "number": 2, "displayNumber": "1/2"}
        self.assertEqual(part["partLegend"], {"developer": "А. Петров", "date": "11.2026", "comments": "PUBLIC_SENTINEL"})
        self.assertNotIn("cadAnnotations", part)
        self.assertEqual([entity["layer"] for entity in part["drawingGuides"]], ["Долевая"])
        additional = [{**part, "partId": f"part-{number}", "number": number, "name": f"Деталь {number}"}
                      for number in range(3, 7)]
        with (patch("sewing_pdf._table_pages", wraps=_table_pages) as sections,
              patch("sewing_pdf._drawing_grid", wraps=_drawing_grid) as grids,
              patch("sewing_pdf._text", wraps=_text) as captions,
              patch("sewing_pdf._para", wraps=_para) as paragraphs):
            pdf = render_sewing_pdf("Комплект", [part, copy, *additional], workspace={"paths": [OUTLINE]}, style=2)
        self.assertEqual(sections.call_count, 1)
        self.assertEqual(sections.call_args.args[0], "Перечень деталей")
        self.assertEqual(sections.call_args.args[3][0], (1, "Боковина", 2, "400 × 300", None))
        self.assertEqual([len(call.args[0]) for call in grids.call_args_list], [4, 1])
        self.assertEqual([call.args[1] for call in captions.call_args_list if isinstance(call.args[1], int)],
                         [1, 2, 3, 4, 5])
        printed = [str(call.args[0]) for call in paragraphs.call_args_list]
        self.assertEqual(printed.count("Наименование детали"), 5)
        self.assertEqual(printed.count("Ткань"), 1)
        for value in ("Боковина", "2 шт.", "А. Петров", "11.2026", "PUBLIC_SENTINEL"):
            self.assertIn(value, printed)
        for value in ("Масштаб", "PRIVATE_SENTINEL", "CAD_INTERNAL_SENTINEL", "Наименование листа"):
            self.assertFalse(any(value in text for text in printed))
        self.assertEqual(len(findall(rb"/Type\s*/Page\b", pdf)), 4)
        self.assertNotIn(b"/Subtype /Image", pdf)

    def test_compact_sewing_map_keeps_part_quantities_separate_by_fabric(self):
        part = {**_part_sheet(1, [OUTLINE]), "partId": "side", "name": "Боковина", "fabric": "Рогожка Север"}
        parts = [part, {**part, "number": 2}, {**part, "number": 3, "fabric": "Велюр Юг"}]
        with (patch("sewing_pdf._drawing_grid", wraps=_drawing_grid) as grids,
              patch("sewing_pdf._table_pages", wraps=_table_pages) as sections,
              patch("sewing_pdf._para", wraps=_para) as paragraphs):
            render_sewing_pdf("Наряд", parts, style=2)
        cards = grids.call_args.args[0]
        self.assertEqual([(item["fabric"], position, quantity) for item, _, position, quantity, *_ in cards],
                         [("Рогожка Север", 1, 2), ("Велюр Юг", 2, 1)])
        self.assertEqual(sections.call_args.args[1], ("Поз.", "Наименование", "Кол., шт.", "Габариты, мм", "Ткань"))
        self.assertEqual(sections.call_args.args[3], [
            (1, "Боковина", 2, "400 × 300", "Рогожка Север"),
            (2, "Боковина", 1, "400 × 300", "Велюр Юг"),
        ])
        printed = [call.args[0] for call in paragraphs.call_args_list]
        self.assertEqual(printed.count("Ткань"), 3)
        self.assertIn("Рогожка Север", printed)
        self.assertIn("Велюр Юг", printed)

    def test_compact_cover_formats_placement_and_prints_fabrics_as_separate_rows(self):
        context = {"placedOn": "2026-11-27", "placedAt": "2026-11-27T11:05:00+00:00",
                   "dueOn": "2026-12-02", "fabrics": ["Велюр, партия 3", "Рогожка Север"]}
        with patch("sewing_pdf._para", wraps=_para) as paragraphs:
            render_sewing_pdf("Наряд", [], context=context, style=2)
        printed = [call.args[0] for call in paragraphs.call_args_list]
        for label, value in (("Дата постановки", "27.11.2026 14:05"), ("Срок выполнения", "02.12.2026"),
                             ("Ткань 1", "Велюр, партия 3"), ("Ткань 2", "Рогожка Север")):
            self.assertEqual(printed[printed.index(label) + 1], value)
        with patch("sewing_pdf._para", wraps=_para) as paragraphs:
            render_sewing_pdf("Наряд", [], context={"placedOn": "2026-11-27"}, style=2)
        values = [call.args[0] for call in paragraphs.call_args_list]
        self.assertEqual(values[values.index("Дата постановки") + 1], "27.11.2026")

    def test_compact_order_cover_embeds_an_oriented_product_drawing(self):
        source = Image.new("RGB", (40, 24), "white")
        exif = Image.Exif()
        exif[274] = 6
        stream = BytesIO()
        source.save(stream, "JPEG", exif=exif)
        drawing = {"contentType": "image/jpeg", "data": stream.getvalue()}
        self.assertEqual(_product_image(drawing)[1:], (24, 40))
        pdf = render_sewing_pdf("Комплект", [], context={"number": "101", "productDrawing": drawing}, style=2)
        self.assertIn(b"/Subtype /Image", pdf)
        self.assertEqual(len(findall(rb"/Type\s*/Page\b", pdf)), 2)

    def test_cutting_map_specification_groups_physical_copies_by_registry_id(self):
        parts, paths = [], []
        for index, (identifier, number) in enumerate((("first", "2/1"), ("first", "2/2"), ("second", "3")), 1):
            part = {**_part_sheet(index, [OUTLINE]), "partId": identifier, "name": "Боковина", "displayNumber": number}
            parts.append(part)
            paths.append({**OUTLINE, "partNumber": index,
                          "points": [[x + 500 * (index - 1), y] for x, y in OUTLINE["points"]]})
        with patch("sewing_pdf._table_pages", wraps=_table_pages) as sections:
            pdf = render_kit_cutting_pdf("Комплект", parts, context={"widthMm": 1500, "revision": 3},
                                         workspace={"paths": paths})
        specification = sections.call_args.args
        self.assertEqual(specification[0], "Спецификация")
        self.assertEqual([row[:-1] for row in specification[3]],
                         [("2", "Боковина", "2/1 - 2/2", 2), ("3", "Боковина", "3", 1)])
        self.assertEqual(len(findall(rb"/Type\s*/Page\b", pdf)), 3)

    def test_paired_parts_are_paginated_in_both_sewing_styles_and_cutting_map(self):
        pairs = [{"id": f"peer-{number}", "name": f"Партнёр {number}",
                  "locations": [{"fabric": "Рогожка", "number": number}]} for number in range(1, 81)]
        pairs.append({"id": "outside", "name": "Деталь вне комплекта", "locations": [], "outside": True})
        path = {**OUTLINE, "partNumber": 1}
        first = {**_part_sheet(1, [path]), "name": "Боковина", "fabric": "Велюр", "partId": "side",
                 "displayNumber": "2/1", "pairedParts": pairs}
        second = {**first, "number": 2, "displayNumber": "2/2"}
        workspace = {"paths": [path, {**path, "partNumber": 2}]}
        for renderer in (lambda: render_sewing_pdf("Наряд", [first, second]),
                         lambda: render_sewing_pdf("Наряд", [first, second], style=2),
                         lambda: render_kit_cutting_pdf("Комплект", [first, second], context={"widthMm": 1500, "revision": 1},
                                                        workspace=workspace)):
            with patch("sewing_pdf._para", wraps=_para) as paragraphs:
                pdf = renderer()
            printed = [call.args[0] for call in paragraphs.call_args_list]
            self.assertEqual(printed.count("Партнёр 1"), 1)
            self.assertIn("Партнёр 80", printed)
            self.assertIn("№80\nРогожка", printed)
            self.assertIn("№2\nВелюр", printed)
            self.assertIn("Вне состава", printed)
            self.assertIn("Парные детали", printed)
            self.assertIn("Парная деталь", printed)
            self.assertNotIn("Сшиваемые детали", printed)
            self.assertGreaterEqual(len(findall(rb"/Type\s*/Page\b", pdf)), 6)

    def test_sewing_stamp_lists_paired_parts_with_their_locations(self):
        part = {**_part_sheet(1, [OUTLINE]), "name": "Боковина", "fabric": "Велюр", "pairedParts": [
            {"name": "Спинка", "locations": [{"number": 7, "fabric": "Рогожка"}]},
            {"name": "Кант", "locations": []},
        ]}
        for style in (1, 2):
            with self.subTest(style=style), patch("sewing_pdf._para", wraps=_para) as paragraphs:
                render_sewing_pdf("Наряд", [part], style=style)
            printed = [call.args[0] for call in paragraphs.call_args_list]
            self.assertIn("Спинка · №7 Рогожка\nКант · Вне состава", printed)

    def test_paired_parts_table_groups_both_directions_and_locations_in_one_row(self):
        side = {"name": "Боковина", "number": 3, "displayNumber": "3/1", "fabric": "Велюр",
                "pairSourceId": "side", "pairedParts": [
                    {"id": "back", "name": "Спинка", "locations": [{"number": 9, "fabric": "Рогожка"}]},
                    {"id": "trim", "name": "Кант", "locations": []},
                ]}
        back = {"name": "Спинка", "number": 9, "fabric": "Рогожка", "partId": "back", "pairedParts": [
            {"id": "side", "name": "Боковина", "locations": [
                {"number": 3, "fabric": "Велюр"}, {"number": 1, "fabric": "Микровелюр"},
            ]},
        ]}
        parts = [side, {**side, "displayNumber": "3/2"}, back,
                 {**side, "displayNumber": "1", "fabric": "Микровелюр"}]
        with patch("sewing_pdf._table_pages", return_value=[]) as table:
            list(_paired_part_pages(parts))
        self.assertEqual(table.call_args.args[3], [
            ("№3\nВелюр\n№1\nМикровелюр", "Боковина", "Спинка", "№9\nРогожка"),
            ("№3\nВелюр\n№1\nМикровелюр", "Боковина", "Кант", "Вне состава"),
        ])

    def test_registry_part_sheet_uses_source_geometry_and_full_properties(self):
        entry = {"kind": "part", "name": "Боковина <левая> & правая", "paths": [OUTLINE], "entities": [
            {"id": "notch", "type": "line", "layer": "Метки", "notch": True, "reference": True,
             "start": [120, 40], "end": [120, 38]},
        ], "partLegend": {"developer": "В. В. Иванов", "date": "11.2026",
                          "comments": "Проверить кромку. " * 50 + "\nПоследняя контрольная строка."}}
        preview = registry_part_document(entry)
        self.assertIsNone(preview["number"])
        self.assertTrue(preview["paths"][1]["notch"])
        root = fromstring(render_part_preview_svg(preview))
        labels = [node.text for node in root.findall(".//{*}text")]
        self.assertEqual(root.find("{*}title").text, entry["name"])
        for removed in (entry["name"], "Чертёж детали", "Наименование листа", "Лист", "Листов", "Формат", "А4"):
            self.assertNotIn(removed, labels)
        self.assertFalse(any("Масштаб" in label for label in labels))
        self.assertIn("В. В. Иванов", labels)
        self.assertIn("11.2026", labels)
        self.assertIn("Последняя контрольная строка.", labels)
        self.assertIn("400", labels)
        self.assertIn("300", labels)
        self.assertNotIn("№", labels)
        self.assertTrue(root.findall(".//{*}clipPath"))
        self.assertFalse(root.findall(".//{*}script"))

    def test_part_preview_compact_aspect_follows_contour(self):
        def dimensions(width, height):
            part = {"name": "Боковина", "number": None, "paths": [
                {"closed": True, "points": [[0, 0], [width, 0], [width, height], [0, height]]}
            ]}
            root = fromstring(render_part_preview_svg(part))
            return float(root.get("width")), float(root.get("height"))

        wide_width, wide_height = dimensions(1250, 160)
        tall_width, tall_height = dimensions(160, 1250)
        self.assertGreater(wide_width, 2 * wide_height)
        self.assertGreater(tall_height, tall_width)
        self.assertLessEqual(wide_width, 644)
        self.assertLess(tall_height, 550)

    def test_part_svg_companion_uses_registry_proxy_and_returns_inline_image(self):
        entry = {"kind": "part", "name": "Спинка", "paths": [OUTLINE], "pattern": {"number": "Д02"}}
        proxy = Mock(return_value=entry)
        backend = SimpleNamespace(local_companion_ui=True, workspace=SimpleNamespace(production_request=proxy),
                                  sewing_pdf_lock=Lock())
        handler = SimpleNamespace(server=backend, respond=Mock())
        identifier = "1" * 32
        Handler.get_part_preview(handler, "id=" + identifier)
        proxy.assert_called_once_with("/api/registry?id=" + identifier)
        contents, mime = handler.respond.call_args.args
        self.assertEqual(mime, "image/svg+xml; charset=utf-8")
        labels = [node.text for node in fromstring(contents).findall(".//{*}text")]
        self.assertIn("Д02", labels)
        self.assertNotIn("Спинка", labels)
