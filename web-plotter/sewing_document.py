import json
from collections import Counter

from designer_cad import MAX_POINTS, CadDesignError, _smooth_path, prepare_design
from nesting import identify_parts
from production_store import (PART_LEGEND_PRINT_FIELDS, RecordNotFound, check_kit_geometry, paths_by_part, quantity,
                              restore_part_labels, same_part_geometry, verify_arrangement, width_mm)
from workspace import WorkspaceConflict, validate_workspace


def _numbered(workspace):
    paths = workspace["paths"]
    if paths and any(not path.get("partNumber") for path in paths):
        paths = list(paths)
        for part in identify_parts(paths):
            notches = set(part["notchIndices"])
            for index in part["indices"]:
                paths[index] = {**paths[index], "partNumber": part["number"], "notch": index in notches}
    return {**workspace, "paths": paths}


def _reference_notches(entities):
    references = {entity["id"] for entity in entities if entity.get("reference")}
    symbols = [{key: value for key, value in entity.items() if key not in ("reference", "parentId")}
               for entity in entities if entity.get("notch") and
               (entity["id"] in references or entity.get("parentId") in references)]
    return prepare_design(symbols)["paths"] if symbols else []


def part_drawing_guides(entities):
    """Sample the public reference geometry without repairing it into cut contours."""
    paths = []
    remaining = MAX_POINTS
    for entity in entities:
        try:
            path = _smooth_path(entity, remaining)
        except CadDesignError:
            continue
        paths.append(path)
        remaining -= len(path["points"])
        if remaining <= 0:
            break
    return paths


def _part_sheet(number, paths, entry=None, *, source_geometry=False):
    title = next((path["partName"] for path in paths if path.get("partName")), None)
    display = next((path["partDisplayNumber"] for path in paths if path.get("partDisplayNumber")), number)
    sheet = {"number": number, "displayNumber": display,
             "name": title or (entry and entry["name"]) or "Деталь", "paths": paths}
    if entry:
        if "pattern" in entry:
            sheet["pattern"] = entry["pattern"]
        if "partLegend" in entry:
            legend = entry["partLegend"] or {}
            sheet["partLegend"] = {field: legend[field] for field in PART_LEGEND_PRINT_FIELDS if field in legend}
    if entry and source_geometry:
        entities = entry.get("entities", [])
        sheet["paths"] = [*entry["paths"], *_reference_notches(entities)]
        sheet["marks"] = [{"point": entity["point"]} for entity in entities if entity.get("type") == "point"
                          and entity.get("layer", "").startswith("Метка ")]
        sheet["drawingGuides"] = [entity for entity in entities if entity.get("reference") and not entity.get("notch")
                                  and entity.get("type") != "point"]
    return sheet


def registry_part_document(entry):
    if entry.get("kind") != "part":
        raise RecordNotFound("Деталь не найдена.")
    number = (entry.get("pattern") or {}).get("number")
    return {**_part_sheet(number, entry["paths"], entry, source_geometry=True), "name": entry["name"]}


def _arranged(workspace, width):
    try:
        if width is not None:
            verify_arrangement(workspace, width)
            return workspace
    except ValueError:
        pass
    return None


def _kit_parts(store, db, kit, amount):
    records = {}
    paths = store.expand_parts(db, kit["members"], amount, part_records=records)
    pairs = store.layout_part_pairs(db, records, paths)
    parts, templates = [], {}
    for number, contours in sorted(paths_by_part(paths).items()):
        part = records[number]
        if part["id"] not in templates:
            templates[part["id"]] = _part_sheet(number, contours, part, source_geometry=True)
        parts.append({**templates[part["id"]], "partId": part["id"], "number": number,
                      "displayNumber": contours[0]["partDisplayNumber"],
                      "pairedParts": pairs.get(number, pairs.get(str(number), ()))})
    return paths, parts


def kit_document(store, kit_id, amount=1, width=None):
    amount = quantity(amount)
    with store.connect() as db:
        kit = store.layout_kit(db, kit_id)
        paths, parts = _kit_parts(store, db, kit, amount)
        layout = None
        if width is not None:
            width = width_mm(width)
            slot = store.kit_layout_slot(db, kit_id, width, amount)
            if slot and slot["basis"] == store.kit_layout_basis(db, kit):
                layout = restore_part_labels(_numbered(json.loads(slot["data"])), paths, refresh=True)
        return kit["name"], parts, {"quantity": amount, "widthMm": width if layout else None}, layout


def kit_cutting_document(store, kit_id, width, revision=None):
    width = width_mm(width)
    with store.connect() as db:
        kit = store.layout_kit(db, kit_id)
        if store.registry_entry_in_trash(db, kit["id"]):
            raise RecordNotFound("Комплект не найден.")
        slot = store.kit_layout_slot(db, kit["id"], width, 1)
        if slot is None or slot["basis"] != store.kit_layout_basis(db, kit):
            raise WorkspaceConflict("Сохраните актуальную раскладку на один комплект для этой ширины полотна.")
        if revision is not None and slot["revision"] != revision:
            raise WorkspaceConflict("Сохранённая раскладка изменилась. Откройте её заново.")
        paths, parts = _kit_parts(store, db, kit, 1)
        try:
            layout = validate_workspace(json.loads(slot["data"]))
            if layout is None:
                raise ValueError
            check_kit_geometry(paths, layout)
            verify_arrangement(layout, width)
        except ValueError as error:
            raise WorkspaceConflict("Сохраните актуальную раскладку на один комплект для этой ширины полотна.") from error
        layout = restore_part_labels(layout, paths, refresh=True)
        return kit["name"], parts, {"quantity": 1, "widthMm": width, "revision": slot["revision"]}, layout


def _snapshot_parts(store, db, cut, order, workspace, part_pairs):
    records = {}
    try:
        originals = paths_by_part(store.expand_parts(db, cut["members"], order["quantity"], part_records=records))
    except (ValueError, RecordNotFound):
        originals, records = {}, {}
    pair_sources = store.cut_registry_ids(db, cut, order, workspace["paths"]) if part_pairs else {}
    return _workspace_sheets(store, db, workspace, originals, records, part_pairs, pair_sources)


def cut_document(store, cut_id, mode, *, include_product_drawing=False):
    with store.connect() as db:
        cut = store.cut_record(db, cut_id)
        snapshot = store.matching_workspace(db, cut, mode)
        order = snapshot["order"]
        header = store.order_header(db, cut["order_id"])
        workspace = _numbered(snapshot["workspace"])
        parts = _snapshot_parts(store, db, cut, header, workspace, snapshot.get("partPairs", {}))
        for part in parts:
            part["fabric"] = cut["name"]
        width = cut.get("widthMm") or workspace["optimization"].get("nesting", {}).get("widthMm")
        context = {**order, "fabric": cut["name"], "widthMm": width}
        if include_product_drawing:
            context.update({field: header.get(field) for field in ("placedOn", "placedAt", "dueOn", "quantity")})
            context["productDrawing"] = store.read_order_product_drawing(db, order["id"])
        return order["designation"] or order["modelName"] or cut["name"], parts, context, _arranged(workspace, width)


def order_document(store, order_id, mode, *, include_product_drawing=False):
    if mode not in ("design", "preview", "operator", "demo"):
        raise ValueError("Неизвестное рабочее место.")
    with store.connect() as db:
        order = store.order_header(db, order_id)
        published_only = mode in ("operator", "demo")
        if published_only and not order["published"]:
            raise WorkspaceConflict("Наряд ещё не отправлен оператору.")
        cuts = store.cuts(db, order["id"])
        fabric_counts = Counter(cut["name"] for cut in cuts)
        mode = "preview" if mode == "design" and order["published"] else mode
        parts = []
        for cut in cuts:
            if published_only and not cut["released"]:
                raise WorkspaceConflict("Конструктор обновляет раскладку. Дождитесь её отправки.")
            base = store.find_workspace(db, cut["id"], "design")
            if base and base.get("workspace"):
                snapshot = store.matching_workspace(db, cut, mode)
                workspace = _numbered(snapshot["workspace"])
                source = _snapshot_parts(store, db, cut, order, workspace, snapshot.get("partPairs", {}))
            else:
                _, source = _kit_parts(store, db, cut, order["quantity"])
                pairs = store.cut_part_pairs(db, cut, order)
                for part in source:
                    number = part["number"]
                    part["pairedParts"] = pairs.get(number, pairs.get(str(number), ()))
            fabric = cut["name"]
            pair_fabric = fabric if fabric_counts[fabric] == 1 else f'{fabric} · пункт {cut["position"]}'
            parts.extend({**part, "number": number, "fabric": fabric, "pairFabric": pair_fabric}
                         for number, part in enumerate(source, len(parts) + 1))
        context = {**order, "fabrics": list(dict.fromkeys(cut["name"] for cut in cuts))}
        if include_product_drawing:
            context["productDrawing"] = store.read_order_product_drawing(db, order["id"])
        title = order["designation"] or order["modelName"] or f"Наряд № {order['number']}"
        return title, parts, context, None


def _workspace_sheets(store, db, workspace, originals, records, part_pairs, pair_sources):
    by_name = {}
    parts = []
    for number, contours in sorted(paths_by_part(workspace["paths"]).items()):
        source = records.get(number)
        exact = bool(source and same_part_geometry(originals[number], contours))
        title = next((path["partName"] for path in contours if path.get("partName")), None)
        if not exact and title and (not source or title != source["name"]):
            if title not in by_name:
                candidates = []
                for (ident,) in db.execute("SELECT id FROM registry WHERE kind='part' AND name=?", (title,)):
                    labels = {}
                    try:
                        geometry = store.expand_parts(db, [{"id": ident, "quantity": 1}], part_records=labels)
                    except ValueError:
                        continue
                    candidates.append((geometry, labels[1]))
                by_name[title] = candidates
            matches = [record for geometry, record in by_name[title] if same_part_geometry(geometry, contours)]
            source = matches[0] if len(matches) == 1 else None
            exact = source is not None
        elif not exact and not title:
            source = None
        part = _part_sheet(number, contours, source, source_geometry=exact)
        if exact:
            part["partId"] = source["id"]
        part["pairedParts"] = part_pairs.get(number, part_pairs.get(str(number), ()))
        if part["pairedParts"] and number in pair_sources:
            part["pairSourceId"] = pair_sources[number]
        parts.append(part)
    return parts


def standalone_document(store, workspace):
    if not workspace or not workspace["paths"]:
        raise ValueError("Добавьте детали в раскладку.")
    workspace = _numbered(workspace)
    with store.connect() as db:
        part_pairs = store.standalone_part_pairs(db, workspace["paths"])
        pair_sources = {path.get("partNumber"): path["registryPartId"] for path in workspace["paths"]
                        if path.get("registryPartId")}
        parts = _workspace_sheets(store, db, workspace, {}, {}, part_pairs, pair_sources)
    width = workspace["optimization"].get("nesting", {}).get("widthMm")
    return "Самостоятельный раскрой", parts, {"widthMm": width}, _arranged(workspace, width)
