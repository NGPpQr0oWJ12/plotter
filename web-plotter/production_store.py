from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
import gzip
import hashlib
from io import BytesIO
import json
import math
from pathlib import Path
import re
import sqlite3
from sys import float_info
from uuid import uuid4
from zlib import error as CompressionError

from cad import MAX_ABS_COORDINATE_MM, MAX_ENTITIES, MAX_POINTS, POINT_EPSILON_MM
from designer_cad import center_part_geometry, prepare_design, validate_design
from machine import PlotterError
from nesting import validate_placed_parts
from order_metrics import cut_metrics, plan_snapshot, summarize_cuts, utc_now
from registry_archive import MAX_REGISTRY_JSON
from sketchup_design import MAX_MODEL_BYTES, markup
from workspace import (MAX_REVISION, MAX_WORKSPACE_BYTES, PART_LABEL_FIELDS, WORKSPACE_REVISION_CONFLICT,
                       WorkspaceConflict, drawing_paths, validate_workspace)


SCHEMA_VERSION = 1
MAX_QUANTITY = 50_000
REGISTRY_BACKUP_VERSION = 2
REGISTRY_TIMESTAMP_FIELDS = ("createdAt", "updatedAt")
REGISTRY_FOLDER_COLORS = {"yellow", "blue", "green", "pink", "violet", "gray"}
MAX_CAD_ANNOTATIONS = 2000
MAX_ORDER_PRODUCT_DRAWING_BYTES = 8 * 1024 * 1024
MAX_ORDER_PRODUCT_DRAWING_SIDE = 8192
MAX_ORDER_PRODUCT_DRAWING_PIXELS = 4096 ** 2
ORDER_PRODUCT_DRAWING_FORMATS = {"image/png": ("PNG", b"\x89PNG\r\n\x1a\n"), "image/jpeg": ("JPEG", b"\xff\xd8\xff")}
PART_LEGEND_PRIVATE_FIELDS = ("employeeComments", "designerComments")
PART_LEGEND_PRINT_FIELDS = ("developer", "date", "comments")
REGISTRY_SUBTREE = """
    WITH RECURSIVE registry_subtree(id) AS (
        SELECT id FROM registry WHERE id=:root OR (
            :root IS NULL AND (json_type(data, '$.trashedAt')='text'
                OR (:include_archived AND json_type(data, '$.archivedAt')='text'))
        )
        UNION
        SELECT registry.id FROM registry JOIN registry_subtree ON registry.parent=registry_subtree.id
    )
"""
REGISTRY_SUMMARY_COLUMNS = """
    id, kind, parent, name, revision,
    json_extract(data, '$.createdAt') AS createdAt, json_extract(data, '$.updatedAt') AS updatedAt,
    CASE WHEN kind = 'folder' THEN data
         WHEN kind = 'part' AND json_type(data, '$.pattern') = 'object' THEN
              json_patch(json_object('patternId', json_extract(data, '$.pattern.id'),
                                     'patternQuantity', json_extract(data, '$.pattern.quantity')),
                         json_object('sourceDrawingKey', json_extract(data, '$.sourceDrawingKey')))
         ELSE '{}' END AS data
"""
MOSCOW_TIME = timezone(timedelta(hours=3))
RECORD_REVISION_MESSAGE = "Запись изменилась в другой вкладке. Заново откройте её."
KIT_LAYOUT_SCHEMA = """
    CREATE TABLE IF NOT EXISTS kit_layouts (
        kit_id TEXT NOT NULL REFERENCES registry(id) ON DELETE CASCADE,
        width_mm REAL NOT NULL, quantity INTEGER NOT NULL, revision INTEGER NOT NULL,
        basis TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(kit_id, width_mm, quantity)
    )
"""
CUT_STATISTICS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS cut_statistics (
        cut_id TEXT PRIMARY KEY REFERENCES cuts(id) ON DELETE CASCADE,
        workspace_mode TEXT, cut_revision INTEGER, width_mm REAL, prepared INTEGER,
        metrics TEXT, started_at TEXT, finished_at TEXT
    )
"""
REGISTRY_SETTINGS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS registry_settings (key TEXT PRIMARY KEY, data TEXT NOT NULL)
"""
PART_PAIRS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS part_pairs (
        first_id TEXT NOT NULL REFERENCES registry(id) ON DELETE CASCADE,
        second_id TEXT NOT NULL REFERENCES registry(id) ON DELETE CASCADE,
        PRIMARY KEY(first_id, second_id), CHECK(first_id < second_id)
    )
"""
ORDER_PRODUCT_DRAWINGS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS order_product_drawings (
        order_id TEXT PRIMARY KEY REFERENCES orders(id) ON DELETE CASCADE,
        name TEXT NOT NULL, content_type TEXT NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL, data BLOB NOT NULL
    )
"""
CUTS_WITH_STATISTICS = """
    SELECT cuts.*, stats.metrics AS _metrics, stats.started_at AS _startedAt, stats.finished_at AS _finishedAt
    FROM cuts LEFT JOIN cut_statistics AS stats ON stats.cut_id=cuts.id
"""
MODEL_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS sketchup_models (
        id TEXT PRIMARY KEY, expires INTEGER NOT NULL, data BLOB NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS drawing_models (
        drawing_id TEXT PRIMARY KEY REFERENCES registry(id) ON DELETE CASCADE,
        model_id TEXT NOT NULL REFERENCES sketchup_models(id), markup TEXT NOT NULL
    )""",
)


class RecordNotFound(PlotterError):
    pass


def uid():
    return uuid4().hex


def name(value, label="название"):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 255 or any(ord(c) < 32 for c in value):
        raise ValueError(f"Укажите {label} (до 255 символов).")
    return value.strip()


def part_comment(value, *, limit=2000):
    if (not isinstance(value, str) or len(value) > limit
            or any(ord(ch) < 32 and ch not in "\r\n\t" or 0xD800 <= ord(ch) <= 0xDFFF for ch in value)):
        raise ValueError(f"Особые отметки должны содержать до {limit} символов.")
    return value


def developer_name(value):
    if not isinstance(value, str) or len(value) > 255 or any(ord(ch) < 32 for ch in value):
        raise ValueError("Укажите разработчика длиной до 255 символов.")
    return value.strip()


def part_legend(value, previous=None):
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - {*PART_LEGEND_PRINT_FIELDS, *PART_LEGEND_PRIVATE_FIELDS}:
        raise ValueError("Некорректная легенда детали.")
    result = {"developer": developer_name(value.get("developer", "")), "date": datetime.now(MOSCOW_TIME).strftime("%m.%Y"),
              "comments": part_comment(value.get("comments", ""), limit=4002)}
    private = {**(previous or {}), **value}
    result.update({field: part_comment(private[field]) for field in PART_LEGEND_PRIVATE_FIELDS if field in private})
    return result


def annotation_id(value):
    if (not isinstance(value, str) or not 0 < len(value) <= 128 or not value.strip()
            or any(ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF for ch in value)):
        raise ValueError("Некорректный идентификатор пометки чертежа.")
    return value


def annotation_point(point, offset):
    limit = MAX_ABS_COORDINATE_MM
    if (not isinstance(point, list) or len(point) != 2
            or any(type(value) not in (int, float) or not -limit <= value <= limit for value in point)):
        raise ValueError("Некорректные координаты пометки чертежа.")
    shifted = [value + shift for value, shift in zip(point, offset, strict=True)]
    if any(not -limit <= value <= limit for value in shifted):
        raise ValueError("Пометка чертежа вышла за пределы координат.")
    return shifted


def cad_annotations(values, entities, *, offset=(0, 0)):
    if not isinstance(values, list) or len(values) > MAX_CAD_ANNOTATIONS:
        raise ValueError(f"Допускается до {MAX_CAD_ANNOTATIONS} пометок чертежа.")
    identifiers = set()
    entity_ids = {entity["id"] for entity in entities}
    annotations = []
    for value in values:
        item = object_value(value)
        kind = item.get("kind")
        base = {"id", "kind", "text", "position"}
        if not (kind == "text" and item.keys() == base
                or kind == "leader" and base | {"anchor"} <= item.keys() <= base | {"anchor", "attachment"}):
            raise ValueError("Некорректная структура пометки чертежа.")
        identifier = annotation_id(item["id"])
        if identifier in identifiers:
            raise ValueError("Идентификаторы пометок чертежа должны быть уникальными.")
        identifiers.add(identifier)
        text = part_comment(item["text"])
        if not text.strip():
            raise ValueError("Введите текст пометки чертежа.")
        result = {"id": identifier, "kind": kind, "text": text, "position": annotation_point(item["position"], offset)}
        if kind == "leader":
            result["anchor"] = annotation_point(item["anchor"], offset)
            if "attachment" in item:
                attachment = object_value(item["attachment"])
                if attachment.keys() != {"entityId", "fraction"}:
                    raise ValueError("Некорректная привязка выноски.")
                entity_id = annotation_id(attachment["entityId"])
                fraction = attachment["fraction"]
                if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                    raise ValueError("Некорректное положение привязки выноски.")
                if entity_id in entity_ids:
                    result["attachment"] = {"entityId": entity_id, "fraction": fraction}
        annotations.append(result)
    return annotations


def quantity(value):
    if type(value) is not int or not 1 <= value <= MAX_QUANTITY:
        raise ValueError(f"Количество должно быть целым от 1 до {MAX_QUANTITY}.")
    return value


def width_mm(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 1 <= value <= 1_000_000:
        raise ValueError("Укажите рабочую ширину полотна в миллиметрах.")
    return value


def encode(value):
    result = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(result.encode("utf-8")) > MAX_WORKSPACE_BYTES:
        raise ValueError("Данные превышают допустимый размер.")
    return result


def object_value(value):
    if not isinstance(value, dict):
        raise ValueError("Неверные данные записи.")
    return value


def pattern_record(value):
    value = object_value(value)
    direction, side = value.get("direction", "free"), value.get("side", "")
    if direction not in ("free", "grain", "nap") or side not in ("", "left", "right"):
        raise ValueError("Проверьте сторону детали и направление ткани.")
    sewing = value.get("sewing", [])
    if not isinstance(sewing, list) or len(sewing) > 800:
        raise ValueError("В карте швов слишком много записей.")
    edges = []
    for edge in sewing:
        edge = object_value(edge)
        marks = edge.get("marks", [])
        mark_ids = edge.get("markIds", [])
        if not isinstance(marks, list) or len(marks) > 100:
            raise ValueError("Проверьте обозначения насечек.")
        if not isinstance(mark_ids, list) or mark_ids and len(mark_ids) != len(marks):
            raise ValueError("Проверьте соответствие номеров насечек.")
        method = edge.get("method", "stitch")
        if method not in ("stitch", "closure"):
            raise ValueError("Некорректный способ соединения кромок.")
        edges.append({"name": name(edge.get("name"), "название шва"),
                      "other": name(edge.get("other"), "номер сопряжённой детали"),
                      "marks": [name(mark, "обозначение насечки") for mark in marks],
                      "markIds": [name(mark, "идентификатор насечки") for mark in mark_ids], "method": method})
    signature = value.get("seamSignature")
    if signature is not None and (not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature)):
        raise ValueError("Некорректная версия линии стачивания.")
    return {"id": name(value.get("id"), "идентификатор лекала"),
            "number": name(value.get("number"), "номер детали"),
            "name": name(value.get("name"), "название детали"),
            "fabricName": name(value["fabricName"], "название ткани") if value.get("fabricName") else "",
            "direction": direction, "side": side, "quantity": quantity(value.get("quantity", 1)), "sewing": edges,
            **({"seamSignature": signature} if signature else {}),
            **({"checkSewing": True} if value.get("checkSewing") is True else {})}


def key(value):
    if not isinstance(value, str) or len(value) != 32 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("Неверный идентификатор записи.")
    return value


def check_revision(value, revision, *, mismatch_code=None):
    if type(value) is not int or value != revision:
        code = mismatch_code if type(value) is int and 0 <= value <= MAX_REVISION else None
        raise WorkspaceConflict(RECORD_REVISION_MESSAGE, code=code)


def backup_revision(value, previous=None):
    if type(value) is not int or not 1 <= value <= MAX_REVISION:
        raise ValueError("Некорректная версия записи в резервной копии реестра.")
    if previous is not None:
        return backup_revision(max(value, previous) + 1)
    return value


def backup_object(value, fields):
    if not isinstance(value, dict) or value.keys() != fields:
        raise ValueError("Некорректная структура резервной копии реестра.")
    return value


def backup_list(value):
    if not isinstance(value, list) or len(value) > MAX_ENTITIES:
        raise ValueError("Превышен предел количества записей резервной копии реестра.")
    return value


def tree_order(records):
    children = defaultdict(list)
    for identifier, record in records.items():
        parent = record.get("parent")
        if parent is not None and (not isinstance(parent, str) or parent not in records):
            raise ValueError("Резервная копия содержит ссылку на отсутствующего родителя.")
        children[parent].append(identifier)
    ordered = children[None].copy()
    for identifier in ordered:
        ordered.extend(children[identifier])
    if len(ordered) != len(records):
        raise ValueError("Резервная копия содержит циклическую иерархию.")
    return ordered


def registry_folder_color(value):
    if isinstance(value, str) and (value in REGISTRY_FOLDER_COLORS or re.fullmatch(r"#[0-9a-fA-F]{6}", value)):
        return value
    raise ValueError("Выберите допустимый цвет папки.")


def registry_source_entity_ids(values):
    if (not isinstance(values, list) or not 0 < len(values) <= MAX_ENTITIES
            or any(not isinstance(value, str) or not 0 < len(value) <= 128 or value != value.strip()
                   or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value) for value in values)
            or len(set(values)) != len(values)):
        raise ValueError("Некорректные идентификаторы объектов исходного чертежа.")
    return values


def validate_registry_entry(record):
    kind = record["kind"]
    data = object_value(record["data"]).copy()
    for field in (*REGISTRY_TIMESTAMP_FIELDS, "trashedAt", "archivedAt"):
        if field in data:
            stamp = data.pop(field)
            try:
                if not isinstance(stamp, str) or not re.fullmatch(
                        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", stamp):
                    raise ValueError
                datetime.fromisoformat(stamp[:-1] + "+00:00")
            except ValueError:
                raise ValueError("Некорректная дата записи в резервной копии реестра.") from None
    if kind == "folder":
        if data.keys() - {"model", "color"} or type(data.get("model", False)) is not bool:
            raise ValueError("Некорректная папка в резервной копии реестра.")
        if "color" in data:
            registry_folder_color(data["color"])
    elif kind == "kit":
        backup_object(data, {"members"})
        members = backup_list(data["members"])
        identifiers = set()
        for member in members:
            backup_object(member, {"id", "quantity"})
            identifiers.add(key(member["id"]))
            quantity(member["quantity"])
        if len(identifiers) != len(members):
            raise ValueError("Некорректный состав комплекта в резервной копии реестра.")
    elif kind in ("drawing", "part"):
        allowed = {"entities", "warnings", "sourceDrawingKey", "cadAnnotations"} | (
            {"patterns", "developer"} if kind == "drawing" else {"paths", "pattern", "partLegend", "sourceEntityIds"})
        if data.keys() - allowed:
            raise ValueError("Некорректные свойства чертежа или детали в резервной копии реестра.")
        if "sourceDrawingKey" in data:
            key(data["sourceDrawingKey"])
        if kind == "drawing" and "developer" in data:
            developer_name(data["developer"])
        if kind == "part":
            if ("sourceDrawingKey" in data) != ("sourceEntityIds" in data):
                raise ValueError("В резервной копии отсутствуют данные об исходном чертеже детали.")
            if "sourceEntityIds" in data:
                registry_source_entity_ids(data["sourceEntityIds"])
        entities = validate_design(data.get("entities"))
        if "cadAnnotations" in data and cad_annotations(data["cadAnnotations"], entities) != data["cadAnnotations"]:
            raise ValueError("Пометка в резервной копии ссылается на отсутствующий объект.")
        warnings = data.get("warnings", [])
        if (not isinstance(warnings, list) or len(warnings) > 32
                or any(not isinstance(warning, str) or len(warning) > 16_384 for warning in warnings)):
            raise ValueError("Некорректные предупреждения чертежа в резервной копии реестра.")
        if kind == "drawing" and "patterns" in data:
            groups = {entity["groupPath"][1] for entity in entities
                      if len(entity.get("groupPath", [])) >= 2 and entity["groupPath"][0] == "Лекала 3D"}
            for identifier, pattern in object_value(data["patterns"]).items():
                if identifier not in groups:
                    raise ValueError("Лекало ссылается на отсутствующую группу чертежа.")
                pattern_record(pattern)
        if kind == "part":
            paths = drawing_paths(data.get("paths"))
            if (not any(path["closed"] for path in paths)
                    or any(abs(value) > MAX_ABS_COORDINATE_MM for path in paths for point in path["points"] for value in point)):
                raise ValueError("Некорректные контуры детали в резервной копии реестра.")
            if "pattern" in data and pattern_record(data["pattern"])["direction"] != "free":
                if not any(entity["layer"] == "Долевая" and entity.get("reference") and entity["type"] == "line" for entity in entities):
                    raise ValueError("Для направленной ткани нужна линия долевой.")
            if "partLegend" in data:
                legend = object_value(data["partLegend"])
                if (not set(PART_LEGEND_PRINT_FIELDS) <= legend.keys() or not isinstance(legend["date"], str)
                        or not re.fullmatch(r"(?:0[1-9]|1[0-2])\.[0-9]{4}", legend["date"])):
                    raise ValueError("Некорректная дата легенды в резервной копии реестра.")
                part_legend(legend)
    else:
        raise ValueError("Неизвестный тип записи в резервной копии реестра.")


def backup_model(data):
    try:
        blob = b64decode(data, validate=True)
        with gzip.GzipFile(fileobj=BytesIO(blob)) as stream:
            raw = stream.read(MAX_MODEL_BYTES + 1)
        if len(raw) > MAX_MODEL_BYTES:
            raise ValueError("Модель SketchUp превышает допустимый размер.")
        model = object_value(json.loads(raw))
    except (Base64Error, OSError, EOFError, CompressionError, UnicodeError, RecursionError, ValueError) as error:
        raise ValueError("Повреждённая модель SketchUp в резервной копии реестра.") from error

    def coordinates(value, count):
        return isinstance(value, list) and len(value) == count and all(
            type(axis) in (int, float) and -float_info.max <= axis <= float_info.max for axis in value)

    def indices(value, count, size):
        return isinstance(value, list) and len(value) == count and all(type(index) is int and 0 <= index < size for index in value)

    def text(value):
        return isinstance(value, str) and bool(value)

    bounds = model.get("bounds")
    if (not text(model.get("name")) or not isinstance(bounds, list) or len(bounds) != 2
            or not all(coordinates(point, 3) for point in bounds) or any(low > high for low, high in zip(*bounds))):
        raise ValueError("Некорректная модель SketchUp в резервной копии реестра.")
    nodes = {}
    for node in backup_list(model.get("nodes")):
        node = object_value(node)
        identifier = node.get("id")
        vertices, triangles, faces, edges = (node.get(field) for field in ("vertices", "triangles", "faces", "edges"))
        if (not text(identifier) or identifier in nodes or not text(node.get("name"))
                or type(node.get("visible", True)) is not bool or not all(isinstance(items, list) for items in (vertices, triangles, faces, edges))
                or len(triangles) != len(faces) or not all(coordinates(point, 3) for point in vertices) or not all(map(text, faces))
                or "transform" in node and not coordinates(node["transform"], 16)
                or any(not indices(item, 3, len(vertices)) for item in triangles)
                or any(not indices(item, 2, len(vertices)) for item in edges)):
            raise ValueError("Некорректная геометрия SketchUp в резервной копии реестра.")
        if "faceLoops" in node:
            for loops in object_value(node["faceLoops"]).values():
                if not isinstance(loops, list) or any(not isinstance(loop, list) or len(loop) < 3
                        or not indices(loop, len(loop), len(vertices)) for loop in loops):
                    raise ValueError("Некорректный контур грани SketchUp в резервной копии реестра.")
        if "faceFlags" in node:
            for flags in object_value(node["faceFlags"]).values():
                if type(object_value(flags).get("visible", True)) is not bool:
                    raise ValueError("Некорректная видимость грани SketchUp в резервной копии реестра.")
        if "edgeFlags" in node and (not isinstance(node["edgeFlags"], list) or len(node["edgeFlags"]) != len(edges)
                                    or any(any(type(object_value(flag).get(field, False)) is not bool
                                               for field in ("visible", "soft", "smooth")) for flag in node["edgeFlags"])):
            raise ValueError("Некорректные свойства рёбер SketchUp в резервной копии реестра.")
        if (identifier == "root") != (node.get("parent") is None):
            raise ValueError("Некорректный корень модели SketchUp в резервной копии реестра.")
        nodes[identifier] = node
    tree_order(nodes)
    if not any(node["triangles"] for node in nodes.values()):
        raise ValueError("В модели SketchUp из резервной копии отсутствуют поверхности.")
    return blob


def order_date(value, label):
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise ValueError(f"Укажите {label} в формате ГГГГ-ММ-ДД.")


def order_metadata(payload, previous=None):
    now = None if previous else datetime.now(MOSCOW_TIME)
    today = now.date().isoformat() if now is not None else None
    previous = previous or {}
    placed = order_date(payload.get("placedOn", previous.get("placedOn", today)), "дату постановки")
    placed_at = None
    if now is not None and placed == today:
        placed_at = now.isoformat(timespec="seconds")
    elif placed is not None and placed == previous.get("placedOn"):
        placed_at = previous.get("placedAt")
    due = order_date(payload.get("dueOn", previous.get("dueOn")), "срок выполнения")
    if placed and due and due < placed:
        raise ValueError("Срок выполнения не может быть раньше даты постановки.")
    notes = payload.get("notes", previous.get("notes", ""))
    if not isinstance(notes, str) or len(notes) > 2000 or any(ord(ch) < 32 and ch not in "\r\n\t" for ch in notes):
        raise ValueError("Введите примечание длиной до 2000 символов.")
    designation = payload.get("designation", previous.get("designation", ""))
    if not isinstance(designation, str) or len(designation) > 255 or any(ord(ch) < 32 for ch in designation):
        raise ValueError("Введите обозначение изделия длиной до 255 символов.")
    return {"number": name(payload.get("number", previous.get("number")), "номер заказа"),
            "placedOn": placed, "placedAt": placed_at, "dueOn": due, "notes": notes, "designation": designation.strip()}


def validate_order_product_drawing(value):
    from PIL import Image

    drawing = object_value(value)
    if drawing.keys() != {"data", "contentType", "name"}:
        raise ValueError("Передайте данные, тип и имя изображения готового изделия.")
    content_type = drawing["contentType"]
    image_format = ORDER_PRODUCT_DRAWING_FORMATS.get(content_type) if isinstance(content_type, str) else None
    if image_format is None:
        raise ValueError("Добавьте изображение готового изделия в формате PNG или JPEG.")
    filename = name(drawing["name"], "имя файла изображения")
    if "/" in filename or "\\" in filename or filename in (".", ".."):
        raise ValueError("Укажите имя файла изображения без пути.")
    encoded = drawing["data"]
    limit = MAX_ORDER_PRODUCT_DRAWING_BYTES
    if not isinstance(encoded, str):
        raise ValueError("Передайте изображение готового изделия в Base64.")
    if len(encoded) > 4 * ((limit + 2) // 3):
        raise ValueError("Изображение готового изделия превышает 8 МБ.")
    try:
        data = b64decode(encoded, validate=True)
    except (Base64Error, ValueError) as error:
        raise ValueError("Повреждённые данные изображения готового изделия.") from error
    if len(data) > limit:
        raise ValueError("Изображение готового изделия превышает 8 МБ.")
    if not data.startswith(image_format[1]):
        raise ValueError("Содержимое изображения не соответствует выбранному формату.")
    try:
        with Image.open(BytesIO(data), formats=(image_format[0],)) as image:
            width, height = image.size
            if (max(width, height) > MAX_ORDER_PRODUCT_DRAWING_SIDE
                    or width * height > MAX_ORDER_PRODUCT_DRAWING_PIXELS or getattr(image, "n_frames", 1) != 1):
                raise ValueError("Изображение должно содержать один кадр до 8192 пикселей по стороне и до 16,7 Мп.")
            image.verify()
        with Image.open(BytesIO(data), formats=(image_format[0],)) as image:
            image.load()
    except (Image.DecompressionBombError, OSError, SyntaxError) as error:
        raise ValueError("Повреждённое или слишком большое изображение готового изделия.") from error
    return filename, content_type, width, height, data


def row_data(row):
    return {**json.loads(row["data"]), **{k: row[k] for k in row.keys() if k != "data"}}


def cut_with_statistics(row, *, released=True):
    cut = {"released": released, **row_data(row)}
    metrics = cut.pop("_metrics")
    cut["stats"] = cut_metrics(json.loads(metrics) if metrics else None, cut["status"],
                               cut.pop("_startedAt"), cut.pop("_finishedAt"))
    return cut


def check_composition(draft, cut):
    if not cut["partCount"]:
        raise ValueError("В составе раскроя нет доступных деталей.")
    excluded = set(draft["excluded"])
    actual = {path.get("partNumber") for index, path in enumerate(draft["paths"])
              if index not in excluded and path["closed"]}
    if actual != set(range(1, cut["partCount"] + 1)):
        raise ValueError("В раскладке должны быть все детали из состава пункта.")


def cut_data(cut, **changes):
    fields = ("name", "widthMm", "members", "prepared", "partCount", "released", "operatorAssignedWidth",
              "partRegistryIds", "partPairs", "operatorRevisionFloor")
    return {**{field: cut[field] for field in fields if field in cut}, **changes}


def new_workspace(paths, filename, width=None):
    return validate_workspace({
        "source": {"filename": filename, "warnings": []}, "paths": paths, "excluded": [],
        "view": {"zoom": 1, "focusX": 0, "focusY": 0, "grid": True, "cameraMode": "overview"},
        "optimization": {"route": True, "routeApplied": True, "join": False, **({"nesting": {
            "widthMm": width, "gapMm": 3, "marginMm": 0, "rotation": "quarter", "widthExplicit": True,
        }} if width is not None else {})},
    })


def paths_by_part(paths):
    groups = defaultdict(list)
    for path in paths:
        groups[path.get("partNumber")].append(path)
    return groups


def replace_placed_parts(draft, replacements):
    """Keep the original angle and lower corner of each copy, including its notches."""
    groups = paths_by_part(draft["paths"])
    placed = {}
    for number, paths in replacements.items():
        old = groups.get(number)
        if not old:
            raise ValueError("В раскладке не найдена изменённая деталь.")
        angle = old[0].get("partAngle", 0)
        rotation = paths[0].get("partRotation") or old[0].get("partRotation")
        cosine, sine = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        rotated = [{**path, "partNumber": number, "partAngle": angle,
                    **({"partRotation": rotation} if rotation else {}),
                    "points": [[x * cosine - y * sine, x * sine + y * cosine] for x, y in path["points"]]}
                   for path in paths]
        dx, dy = (min(point[axis] for path in old for point in path["points"])
                  - min(point[axis] for path in rotated for point in path["points"]) for axis in (0, 1))
        for path in rotated:
            path["points"] = [[x + dx, y + dy] for x, y in path["points"]]
        placed[number] = rotated
    paths, excluded = [], []
    skipped = set(draft["excluded"])
    for i, path in enumerate(draft["paths"]):
        number = path.get("partNumber")
        if number in replacements:
            if i in skipped:
                raise ValueError("В раскладке есть отключённые резы изменённой детали.")
            paths.extend(placed.pop(number, []))
        else:
            if i in skipped:
                excluded.append(len(paths))
            paths.append(path)
    return validate_workspace({**draft, "paths": paths, "excluded": excluded})


def same_part_geometry(originals, actual):
    if len(actual) != len(originals):
        return False
    angle = actual[0].get("partAngle", 0)
    cosine, sine = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    source_x, source_y = originals[0]["points"][0]
    placed_x, placed_y = actual[0]["points"][0]
    for before, after in zip(originals, actual):
        if (after.get("partAngle", 0) != angle or before["closed"] != after["closed"]
                or before["layer"] != after["layer"] or bool(before.get("notch")) != bool(after.get("notch"))
                or len(before["points"]) != len(after["points"])):
            return False
        for (x, y), (u, v) in zip(before["points"], after["points"]):
            x, y = x - source_x, y - source_y
            rotated = (x * cosine - y * sine, x * sine + y * cosine)
            if math.dist(rotated, (u - placed_x, v - placed_y)) > 10 * POINT_EPSILON_MM:
                return False
    return True


def prepare_part(entities, pattern):
    if pattern and pattern["direction"] != "free":
        if not any(item["layer"] == "Долевая" and item.get("reference") and item["type"] == "line"
                   for item in entities):
            raise ValueError("Для направленной ткани нужна линия долевой.")
    prepared = prepare_design(entities)
    if not any(path["closed"] for path in prepared["paths"]):
        raise ValueError("Для детали выделите замкнутую кромку и её внутренние контуры.")
    return prepared


def drawing_selection(part, by_id, children, selection=None):
    """Resolve saved contours, including a replacement still referenced by their notches."""
    saved = {item["id"]: item for item in part["entities"]}
    identifiers = selection or part["sourceEntityIds"]
    sources = set(identifiers)
    resolved = {}
    for identifier in identifiers:
        if identifier in by_id:
            resolved[identifier] = by_id[identifier]
            continue
        previous = saved.get(identifier, {})
        if not selection and previous.get("notch") and previous.get("parentId") in sources:
            continue  # Deleted notch. Current children will be collected below.
        parents = {by_id[item["id"]].get("parentId") for item in saved.values()
                   if item.get("parentId") == identifier and item["id"] in by_id}
        replacement = by_id.get(next(iter(parents))) if len(parents) == 1 else None
        if (selection or not replacement or replacement["id"] in sources
                or replacement.get("groupPath") != previous.get("groupPath")
                or replacement["id"] in resolved):
            raise ValueError("Не найден однозначный контур. Выделите деталь на чертеже для повторной привязки.")
        resolved[replacement["id"]] = replacement
    for identifier in list(resolved):
        for child in children.get(identifier, ()):
            resolved[child["id"]] = child
    entities = []
    for item in resolved.values():
        entity = item.copy()
        if entity.get("parentId") not in resolved:
            entity.pop("parentId", None)
        entities.append(entity)
    return entities


def drawing_part_change(part, by_id, children, selection=None):
    entities = drawing_selection(part, by_id, children, selection)
    prepared = prepare_part(entities, part.get("pattern"))
    identifiers = [entity["id"] for entity in entities]
    if (identifiers == part["sourceEntityIds"] and same_part_geometry(part["paths"], prepared["paths"])):
        return None
    entities, paths = center_part_geometry(entities, prepared)
    changes = {"entities": entities, "paths": paths, "warnings": prepared["warnings"][:32],
               "sourceEntityIds": identifiers}
    if "cadAnnotations" in part:
        changes["cadAnnotations"] = cad_annotations(part["cadAnnotations"], entities)
    if part.get("pattern", {}).get("seamSignature"):
        changes["pattern"] = {**part["pattern"], "checkSewing": True}
    return changes


def drawing_index(entities):
    children = defaultdict(list)
    for entity in entities:
        if entity.get("parentId"):
            children[entity["parentId"]].append(entity)
    return {entity["id"]: entity for entity in entities}, children


def legacy_part_selection_paths(part, entities_by_id):
    if not all(entity["id"] in entities_by_id for entity in part["entities"]):
        return []
    entities = []
    for saved in part["entities"]:
        source = entities_by_id[saved["id"]].copy()
        # The source may be a reference drawing, and a saved notch can lose its parent on selection.
        for field in ("reference", "parentId"):
            source.pop(field, None)
            if field in saved:
                source[field] = saved[field]
        entities.append(source)
    try:
        return prepare_design(entities)["paths"]
    except (ValueError, PlotterError):
        return []


def legacy_outline(path):
    if not path["closed"]:
        return None
    points = path["points"]
    if math.dist(points[0], points[-1]) <= POINT_EPSILON_MM:
        points = points[:-1]
    outline = []
    for index, (x, y) in enumerate(points):
        a, b = points[index - 1]
        c, d = points[(index + 1) % len(points)]
        cross = (x - a) * (d - y) - (y - b) * (c - x)
        if abs(cross) > POINT_EPSILON_MM * math.hypot(c - a, d - b) or (x - a) * (c - x) + (y - b) * (d - y) <= 0:
            outline.append((x, y))
    if len(outline) < 3:
        return None
    lengths = [math.dist(outline[index - 1], point) for index, point in enumerate(outline)]
    signature = tuple(sorted(round(length, 3) for length in lengths))
    return signature, outline


def congruent_legacy_outlines(first, second):
    tolerance = 0.001
    count = len(first)
    edge = max(range(count), key=lambda index: math.dist(first[index - 1], first[index]))
    x, y = first[edge - 1]
    relative = [(first[(edge - 1 + index) % count][0] - x, first[(edge - 1 + index) % count][1] - y)
                for index in range(count)]
    dx, dy = relative[1]
    length = math.hypot(dx, dy)
    if length <= tolerance:
        return False
    for step in (1, -1):
        for start, (a, b) in enumerate(second):
            c, d = second[(start + step) % count]
            qx, qy = c - a, d - b
            other_length = math.hypot(qx, qy)
            if other_length <= tolerance or abs(length - other_length) > tolerance:
                continue
            scale = length * other_length
            cosine, sine = (dx * qx + dy * qy) / scale, (dx * qy - dy * qx) / scale
            if all(math.dist((a + u * cosine - v * sine, b + u * sine + v * cosine),
                             second[(start + index * step) % count]) <= tolerance
                   for index, (u, v) in enumerate(relative)):
                return True
    return False


class LegacyDrawingOrigins:
    def __init__(self, db):
        self.db = db
        self.drawings = dict(db.execute(
            "SELECT id, parent FROM registry WHERE kind='drawing' "
            "AND json_type(data, '$.sourceDrawingKey') IS NULL"))
        folders = {row["id"]: (row["parent"], row["model"]) for row in db.execute(
            "SELECT id, parent, json_extract(data, '$.model') AS model FROM registry WHERE kind='folder'")}
        self.ancestors, self.models = {None: set()}, {None: None}
        for identifier in folders:
            ancestors, model = set(), None
            parent = identifier
            while parent in folders and parent not in ancestors:
                ancestors.add(parent)
                ancestor, is_model = folders[parent]
                if model is None and is_model == 1:
                    model = parent
                parent = ancestor
            self.ancestors[identifier] = ancestors
            self.models[identifier] = model
        self.entities = {}
        self.outlines = {}
        self.claimed_entities = {}

    def scope(self, first, second):
        if first == second:
            return 2
        if (first in self.ancestors.get(second, ()) or second in self.ancestors.get(first, ())
                or self.models.get(first) is not None and self.models.get(first) == self.models.get(second)):
            return 1
        return 0

    def drawing_entities(self, identifier):
        if identifier not in self.entities:
            data, = self.db.execute("SELECT data FROM registry WHERE id=?", (identifier,)).fetchone()
            self.entities[identifier] = {entity["id"]: entity for entity in json.loads(data)["entities"]}
        return self.entities[identifier]

    def scoped_parts(self, parent, *, active_only=False):
        parents = [other for other in self.ancestors if other and self.scope(parent, other)]
        query = REGISTRY_SUBTREE + """
            SELECT * FROM registry WHERE kind='part'
            AND (parent IS :parent OR parent IN (SELECT value FROM json_each(:parents)))
            AND json_type(data, '$.sourceDrawingKey') IS NULL
            AND (NOT :active_only OR id NOT IN (SELECT id FROM registry_subtree))
        """
        return map(row_data, self.db.execute(query, {"root": None, "include_archived": True, "parent": parent,
                                                     "parents": encode(parents), "active_only": active_only}))

    def drawing_claims(self, identifier):
        if identifier not in self.claimed_entities:
            claimed = {source for (entity_ids,) in self.db.execute(
                "SELECT json_extract(data, '$.sourceEntityIds') FROM registry WHERE kind='part' "
                "AND json_extract(data, '$.sourceDrawingKey')=?", (identifier,)) for source in json.loads(entity_ids)}
            entities = self.drawing_entities(identifier)
            for part in self.scoped_parts(self.drawings[identifier]):
                paths = legacy_part_selection_paths(part, entities)
                if paths and same_part_geometry(paths, part["paths"]):
                    claimed.update(entity["id"] for entity in part["entities"])
            self.claimed_entities[identifier] = claimed
        return self.claimed_entities[identifier]

    def drawing_outlines(self, identifier):
        if identifier not in self.outlines:
            by_signature = defaultdict(list)
            entities = [{field: value for field, value in entity.items() if field != "reference"}
                        for entity in self.drawing_entities(identifier).values()]
            try:
                prepared = prepare_design(entities)
            except (ValueError, PlotterError):
                prepared = {"paths": [], "sourceIds": []}
            for path, source_ids in zip(prepared["paths"], prepared["sourceIds"], strict=True):
                outline = legacy_outline(path)
                if outline:
                    signature, vertices = outline
                    by_signature[signature].append((vertices, source_ids))
            self.outlines[identifier] = by_signature
        return self.outlines[identifier]

    def outline_origin(self, part, candidates):
        closed = [path for path in part["paths"] if path["closed"]]
        outline = legacy_outline(closed[0]) if len(closed) == 1 else None
        if not outline:
            return {}
        signature, vertices = outline
        ids = {entity["id"] for entity in part["entities"]}
        matches = []
        for identifier, scope in candidates:
            if not scope:
                continue
            for source, source_ids in self.drawing_outlines(identifier).get(signature, ()):
                shared_ids = len(ids.intersection(source_ids))
                # Without matching IDs, require a distinctive single contour in the same folder.
                if not shared_ids and (scope != 2 or len(part["paths"]) != 1 or len(vertices) < 5):
                    continue
                if not congruent_legacy_outlines(vertices, source):
                    continue
                matches.append(((shared_ids > 0, scope, shared_ids), identifier, source_ids))
        if not matches:
            return {}
        best = max(rank for rank, _, _ in matches)
        leaders = [(identifier, ids) for rank, identifier, ids in matches if rank == best]
        if len(leaders) != 1:
            return {}
        identifier, source_ids = leaders[0]
        if not best[0] and set(source_ids) <= self.drawing_claims(identifier):
            return {}
        return {"sourceDrawingKey": identifier, "sourceEntityIds": list(dict.fromkeys(source_ids))}

    def origin(self, part):
        candidates = [(identifier, self.scope(part["parent"], parent)) for identifier, parent in self.drawings.items()]
        for scope in (2, 1):
            matches = []
            for identifier, rank in candidates:
                if rank != scope:
                    continue
                paths = legacy_part_selection_paths(part, self.drawing_entities(identifier))
                if paths and same_part_geometry(paths, part["paths"]):
                    matches.append(identifier)
            if len(matches) > 1:
                return {}
            if matches:
                return {"sourceDrawingKey": matches[0], "sourceEntityIds": [entity["id"] for entity in part["entities"]]}
        return self.outline_origin(part, candidates)


def restore_part_labels(workspace, source, *, check_geometry=False, refresh=False):
    if refresh:
        workspace = {**workspace, "paths": [
            {field: value for field, value in path.items() if field not in PART_LABEL_FIELDS}
            for path in workspace["paths"]
        ]}
    originals = paths_by_part(source)
    labels = {}
    for number, actual in paths_by_part(workspace["paths"]).items():
        if number is None:
            continue
        present = {field: path[field] for path in actual for field in PART_LABEL_FIELDS if field in path}
        original = originals.get(number)
        if (("partName" not in present or "partDisplayNumber" not in present) and original
                and (not check_geometry or same_part_geometry(original, actual))):
            present = {**{field: path[field] for path in original for field in PART_LABEL_FIELDS if field in path},
                       **present}
        labels[number] = present
    return {**workspace, "paths": [{**labels.get(path.get("partNumber"), {}), **path} for path in workspace["paths"]]}


def missing_part_labels(workspace):
    return any("partNumber" in path and ("partName" not in path or "partDisplayNumber" not in path)
               for path in workspace["paths"])


def check_kit_geometry(source, draft):
    expected, placed = paths_by_part(source), paths_by_part(draft["paths"])

    message = "Раскладка должна содержать все исходные резы комплекта. Меняйте только положение и угол деталей."
    nap_angle = 180 if draft["optimization"].get("napReversed") else 0
    if draft["excluded"] or placed.keys() != expected.keys():
        raise ValueError(message)
    for number, originals in expected.items():
        actual = placed[number]
        if len(actual) != len(originals):
            raise ValueError(message)
        angle = actual[0].get("partAngle", 0)
        if originals[0].get("partRotation") == "none" and abs(math.remainder(angle - nap_angle, 360)) > .001:
            raise ValueError("Кромка направленной ткани должна идти вдоль рулона.")
        if not same_part_geometry(originals, actual):
            raise ValueError(message)


class ProductionStore:
    def __init__(self, path):
        self.path = Path(path)
        self.layout_metrics = None

    def configure_metrics(self, callback):
        self.layout_metrics = callback

    @contextmanager
    def connect(self, *, write=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self.initialize(db)
            elif version != SCHEMA_VERSION:
                raise ValueError("Версия базы реестра не поддерживается этой версией Plotter.")
            # Additive tables leave version 1 registries readable by older releases.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kit_layouts'").fetchone() is None:
                db.execute(KIT_LAYOUT_SCHEMA)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cut_statistics'").fetchone() is None:
                db.execute(CUT_STATISTICS_SCHEMA)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='registry_settings'").fetchone() is None:
                db.execute(REGISTRY_SETTINGS_SCHEMA)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_product_drawings'").fetchone() is None:
                db.execute(ORDER_PRODUCT_DRAWINGS_SCHEMA)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='part_pairs'").fetchone() is None:
                db.execute(PART_PAIRS_SCHEMA)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def initialize(db):
        db.executescript(f"""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS registry (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, parent TEXT REFERENCES registry(id),
                name TEXT NOT NULL, revision INTEGER NOT NULL, data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS registry_parent ON registry(parent);
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY, revision INTEGER NOT NULL, published INTEGER NOT NULL, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cuts (
                id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id), position INTEGER NOT NULL,
                revision INTEGER NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL,
                UNIQUE (order_id, position)
            );
            CREATE TABLE IF NOT EXISTS workspaces (
                cut_id TEXT NOT NULL REFERENCES cuts(id), mode TEXT NOT NULL, revision INTEGER NOT NULL,
                cut_revision INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY (cut_id, mode)
            );
            PRAGMA user_version = {SCHEMA_VERSION};
            COMMIT;
        """)

    @staticmethod
    def registry_record(db, record_id):
        row = db.execute("SELECT * FROM registry WHERE id = ?", (key(record_id),)).fetchone()
        if row is None:
            raise RecordNotFound("Запись в реестре не найдена.")
        return {**dict.fromkeys(REGISTRY_TIMESTAMP_FIELDS), **row_data(row)}

    @staticmethod
    def read_cad_developers(db):
        row = db.execute("SELECT data FROM registry_settings WHERE key='cad-developers'").fetchone()
        return json.loads(row["data"]) if row else None

    def initialize_cad_developers(self, db):
        current = self.read_cad_developers(db)
        if current is not None:
            return current
        signatures = db.execute(REGISTRY_SUBTREE + """
            SELECT json_extract(data, '$.partLegend.developer') FROM registry
            WHERE kind='part' AND json_type(data, '$.partLegend.developer')='text'
            AND id NOT IN (SELECT id FROM registry_subtree)
            ORDER BY json_extract(data, '$.createdAt'), id
        """, {"root": None, "include_archived": True})
        names = {}
        for (signature,) in signatures:
            candidate = signature.strip()
            if candidate:
                names.setdefault(candidate.casefold(), candidate)
        initial = {"names": sorted(names.values(), key=str.casefold), "defaultName": ""}
        db.execute("INSERT INTO registry_settings VALUES ('cad-developers', ?)", (encode(initial),))
        return initial

    def cad_developers(self):
        with self.connect() as db:
            current = self.read_cad_developers(db)
            if current is not None:
                return current
        with self.connect(write=True) as db:
            return self.initialize_cad_developers(db)

    def update_cad_developers(self, payload):
        action = payload.get("action")
        if action not in ("remember", "set-default", "remove"):
            raise ValueError("Выберите действие со справочником разработчиков.")
        value = payload.get("name")
        candidate = value.strip() if isinstance(value, str) else value
        if candidate != "" or action != "set-default":
            candidate = name(candidate, "имя разработчика")
        key_name = candidate.casefold()
        with self.connect(write=True) as db:
            current = self.initialize_cad_developers(db)
            names = {stored.casefold(): stored for stored in current["names"]}
            default = current["defaultName"]
            if action == "remove":
                names.pop(key_name, None)
                if default.casefold() == key_name:
                    default = ""
            else:
                canonical = names.setdefault(key_name, candidate) if candidate else ""
                if action == "set-default":
                    default = canonical
            updated = {"names": sorted(names.values(), key=str.casefold), "defaultName": default}
            if updated != current:
                db.execute("UPDATE registry_settings SET data=? WHERE key='cad-developers'", (encode(updated),))
            return updated

    @staticmethod
    def model_attachment(db, drawing_id):
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='drawing_models'").fetchone() is None:
            return {}
        row = db.execute("SELECT model_id, markup FROM drawing_models WHERE drawing_id=?", (drawing_id,)).fetchone()
        return {"model3d": {"id": row["model_id"], "state": json.loads(row["markup"])}} if row else {}

    def stage_model(self, model):
        data = json.dumps(model, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        model_id = uid()
        with self.connect(write=True) as db:
            for statement in MODEL_SCHEMA:
                db.execute(statement)
            db.execute("DELETE FROM sketchup_models WHERE expires < unixepoch() AND NOT EXISTS "
                       "(SELECT 1 FROM drawing_models WHERE model_id=sketchup_models.id)")
            db.execute("INSERT INTO sketchup_models VALUES (?, unixepoch() + 86400, ?)",
                       (model_id, gzip.compress(data, compresslevel=3)))
        return model_id

    def model(self, model_id):
        model_id = key(model_id)
        with self.connect() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='sketchup_models'").fetchone():
                row = db.execute("SELECT data FROM sketchup_models WHERE id=? AND "
                                 "(expires >= unixepoch() OR EXISTS "
                                 "(SELECT 1 FROM drawing_models WHERE model_id=?))", (model_id, model_id)).fetchone()
                if row:
                    return bytes(row["data"])
        raise RecordNotFound("Модель не найдена. Импортируйте файл SketchUp ещё раз.")

    def export_registry(self):
        with self.connect() as db:
            entries = [{**dict(row), "data": json.loads(row["data"])}
                       for row in db.execute("SELECT * FROM registry ORDER BY id")]
            layouts = []
            bases = {}
            for slot in db.execute("SELECT * FROM kit_layouts ORDER BY kit_id, width_mm, quantity"):
                kit_id = slot["kit_id"]
                if kit_id not in bases:
                    bases[kit_id] = self.kit_layout_basis(db, self.layout_kit(db, kit_id, active_only=False))
                layouts.append({"kitId": kit_id, "widthMm": slot["width_mm"], "quantity": slot["quantity"],
                                "revision": slot["revision"], "basis": slot["basis"], "valid": slot["basis"] == bases[kit_id],
                                "workspace": json.loads(slot["data"])})
            models, links = [], []
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='drawing_models'").fetchone():
                links = [{"drawingId": row["drawing_id"], "modelId": row["model_id"], "markup": json.loads(row["markup"])}
                         for row in db.execute("SELECT * FROM drawing_models ORDER BY drawing_id")]
                models = [{"id": row["id"], "data": b64encode(row["data"]).decode("ascii")}
                          for row in db.execute("SELECT id, data FROM sketchup_models WHERE EXISTS "
                                                "(SELECT 1 FROM drawing_models WHERE model_id=sketchup_models.id) ORDER BY id")]
            pairs = [list(row) for row in db.execute("SELECT * FROM part_pairs ORDER BY first_id, second_id")]
            return {"version": REGISTRY_BACKUP_VERSION if pairs else 1, "entries": entries, "kitLayouts": layouts,
                    "models": models, "drawingModels": links, **({"partPairs": pairs} if pairs else {})}

    @staticmethod
    def check_registry_restore_references(db, records, revisions):
        for row in db.execute("SELECT data FROM orders"):
            model_id = json.loads(row["data"]).get("modelId")
            if model_id is None:
                continue
            entry = records.get(model_id)
            if not entry or entry["kind"] != "folder" or entry["data"].get("model") is not True:
                raise WorkspaceConflict("Резервная копия не содержит изделие из существующего наряда.")
        for row in db.execute("SELECT data FROM cuts"):
            for member in json.loads(row["data"]).get("members", []):
                identifier = member["id"]
                entry = records.get(identifier)
                previous = revisions.get(identifier)
                if not entry or entry["kind"] not in ("part", "kit") or (previous and entry["kind"] != previous["kind"]):
                    raise WorkspaceConflict("Резервная копия изменяет тип или удаляет деталь или комплект из существующего раскроя.")

    def restore_registry(self, snapshot):
        version = object_value(snapshot).get("version")
        if type(version) is not int or version not in (1, REGISTRY_BACKUP_VERSION):
            raise ValueError("Версия резервной копии реестра не поддерживается.")
        fields = {"version", "entries", "kitLayouts", "models", "drawingModels"}
        backup_object(snapshot, fields | ({"partPairs"} if version == REGISTRY_BACKUP_VERSION else set()))
        total_bytes = 0

        def account(size):
            nonlocal total_bytes
            total_bytes += size
            if total_bytes > MAX_REGISTRY_JSON:
                raise ValueError("Резервная копия реестра превышает допустимый размер.")

        records, contents = {}, {}
        for record in backup_list(snapshot["entries"]):
            backup_object(record, {"id", "kind", "parent", "name", "revision", "data"})
            identifier = key(record["id"])
            if identifier in records:
                raise ValueError("Резервная копия содержит повторяющийся идентификатор записи.")
            backup_revision(record["revision"])
            record = {**record, "name": name(record["name"])}
            validate_registry_entry(record)
            data = encode(record["data"])
            account(len(data.encode("utf-8")) + len(record["name"].encode("utf-8")) + 128)
            records[identifier], contents[identifier] = record, data
        ordered = tree_order(records)
        drawing_keys = set()
        for record in records.values():
            parent = record["parent"]
            if parent is not None and records[parent]["kind"] != "folder":
                raise ValueError("Родителем записи реестра должна быть папка.")
            if record["kind"] == "kit" and any(records.get(member["id"], {}).get("kind") != "part"
                                                for member in record["data"]["members"]):
                raise ValueError("Комплект ссылается на отсутствующую деталь резервной копии.")
            if record["kind"] == "drawing":
                source_key = record["data"].get("sourceDrawingKey", record["id"])
                if source_key in drawing_keys:
                    raise ValueError("В резервной копии повторяется идентификатор исходного чертежа.")
                drawing_keys.add(source_key)

        pairs = set()
        raw_pairs = snapshot.get("partPairs", [])
        if not isinstance(raw_pairs, list):
            raise ValueError("Некорректный список пар в резервной копии реестра.")
        for pair in raw_pairs:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("Некорректная пара деталей в резервной копии реестра.")
            endpoints = tuple(sorted(map(key, pair)))
            if (endpoints[0] == endpoints[1] or endpoints in pairs
                    or any(records.get(identifier, {}).get("kind") != "part" for identifier in endpoints)):
                raise ValueError("Некорректная пара деталей в резервной копии реестра.")
            account(sum(map(len, endpoints)) + 8)
            pairs.add(endpoints)

        slots = {}
        for slot in backup_list(snapshot["kitLayouts"]):
            backup_object(slot, {"kitId", "widthMm", "quantity", "revision", "basis", "valid", "workspace"})
            kit_id, amount = key(slot["kitId"]), quantity(slot["quantity"])
            width = slot["widthMm"]
            if type(width) not in (int, float) or not 1 <= width <= 1_000_000:
                raise ValueError("Некорректная ширина раскладки комплекта в резервной копии.")
            selector = kit_id, width, amount
            if (selector in slots or records.get(kit_id, {}).get("kind") != "kit" or type(slot["valid"]) is not bool
                    or not isinstance(slot["basis"], str) or not re.fullmatch(r"[0-9a-f]{64}", slot["basis"])):
                raise ValueError("Некорректная запись раскладки комплекта в резервной копии.")
            backup_revision(slot["revision"])
            draft = validate_workspace(slot["workspace"])
            filename = self.kit_layout_filename(records[kit_id], slot["basis"], amount)
            if (not draft or draft["source"]["filename"] != filename
                    or draft["optimization"].get("nesting", {}).get("widthMm") != width):
                raise ValueError("Некорректная раскладка комплекта в резервной копии.")
            account(len(encode(draft).encode("utf-8")) + 200)
            slots[selector] = {**slot, "workspace": draft}

        models, links = {}, {}
        for model in backup_list(snapshot["models"]):
            backup_object(model, {"id", "data"})
            identifier = key(model["id"])
            if identifier in models or not isinstance(model["data"], str):
                raise ValueError("Некорректная запись модели SketchUp в резервной копии.")
            account(len(model["data"]) + 64)
            models[identifier] = backup_model(model["data"])
        for link in backup_list(snapshot["drawingModels"]):
            backup_object(link, {"drawingId", "modelId", "markup"})
            drawing_id, model_id = key(link["drawingId"]), key(link["modelId"])
            if drawing_id in links or records.get(drawing_id, {}).get("kind") != "drawing" or model_id not in models:
                raise ValueError("Некорректная связь чертежа с моделью SketchUp в резервной копии.")
            state = markup(link["markup"])
            account(len(state.encode("utf-8")) + 120)
            links[drawing_id] = (model_id, state)
        if set(models) != {model_id for model_id, _ in links.values()}:
            raise ValueError("Резервная копия содержит модель SketchUp без чертежа.")

        with self.connect(write=True) as db:
            revisions = {row["id"]: row for row in db.execute(
                "SELECT id, kind, revision, json_extract(data, '$.createdAt') AS createdAt FROM registry")}
            self.check_registry_restore_references(db, records, revisions)
            slot_revisions = {(row["kit_id"], row["width_mm"], row["quantity"]): row["revision"]
                              for row in db.execute("SELECT kit_id, width_mm, quantity, revision FROM kit_layouts")}
            for statement in MODEL_SCHEMA:
                db.execute(statement)
            attached = {row["model_id"] for row in db.execute("SELECT DISTINCT model_id FROM drawing_models")}
            for identifier, blob in models.items():
                existing = db.execute("SELECT data FROM sketchup_models WHERE id=?", (identifier,)).fetchone()
                if existing and identifier not in attached and blob != existing["data"]:
                    raise WorkspaceConflict("Модель из копии совпадает по идентификатору с временной моделью в текущем реестре.")
            db.execute("DELETE FROM drawing_models")
            db.execute("DELETE FROM kit_layouts")
            db.execute("DELETE FROM part_pairs")
            for identifier in ordered:
                record = records[identifier]
                old = revisions.get(identifier)
                data = contents[identifier]
                if old and old["createdAt"] is not None and old["createdAt"] != record["data"].get("createdAt"):
                    data = encode({**record["data"], "createdAt": old["createdAt"]})
                db.execute("INSERT INTO registry VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                           "kind=excluded.kind, parent=excluded.parent, name=excluded.name, "
                           "revision=excluded.revision, data=excluded.data",
                           (identifier, record["kind"], record["parent"], record["name"],
                             backup_revision(record["revision"], old["revision"] if old else None), data))
            db.execute("PRAGMA defer_foreign_keys=ON")
            db.executemany("DELETE FROM registry WHERE id=?", ((identifier,) for identifier in revisions.keys() - records.keys()))
            db.executemany("INSERT INTO part_pairs VALUES (?, ?)", sorted(pairs))
            for selector, slot in slots.items():
                kit_id, width, amount = selector
                kit = self.layout_kit(db, kit_id, active_only=False)
                current_basis = self.kit_layout_basis(db, kit)
                draft, basis = slot["workspace"], slot["basis"]
                if slot["valid"]:
                    paths = self.expand_parts(db, [{"id": kit_id, "quantity": amount}])
                    check_kit_geometry(paths, draft)
                    verify_arrangement(draft, width)
                    basis = current_basis
                    draft["source"]["filename"] = self.kit_layout_filename(kit, basis, amount)
                elif basis == current_basis:
                    raise ValueError("Статус сохранённой раскладки комплекта в резервной копии некорректен.")
                db.execute("INSERT INTO kit_layouts VALUES (?, ?, ?, ?, ?, ?)",
                           (*selector, backup_revision(slot["revision"], slot_revisions.get(selector)), basis, encode(draft)))
            db.executemany("DELETE FROM sketchup_models WHERE id=?", ((identifier,) for identifier in attached - models.keys()))
            for identifier, blob in models.items():
                db.execute("INSERT INTO sketchup_models VALUES (?, 0, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                           (identifier, blob))
            db.executemany("INSERT INTO drawing_models VALUES (?, ?, ?)",
                           ((drawing_id, model_id, state) for drawing_id, (model_id, state) in links.items()))
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise WorkspaceConflict("Резервная копия оставляет несвязанные записи в текущем реестре.")
        return {"entries": len(records)}

    @staticmethod
    def active_part_pairs(db):
        pairs = defaultdict(list)
        rows = db.execute(REGISTRY_SUBTREE + """
            SELECT first_id, second_id FROM part_pairs
            WHERE first_id NOT IN (SELECT id FROM registry_subtree)
              AND second_id NOT IN (SELECT id FROM registry_subtree)
            ORDER BY first_id, second_id
        """, {"root": None, "include_archived": True})
        for first, second in rows:
            pairs[first].append(second)
            pairs[second].append(first)
        return pairs

    @classmethod
    def add_pair_summaries(cls, db, entries):
        pairs = cls.active_part_pairs(db)
        for entry in entries:
            if entry["id"] in pairs:
                entry["pairedPartIds"] = pairs[entry["id"]]

    def update_part_pairs(self, payload):
        anchor = key(payload.get("id"))
        values = [payload.get(field, []) for field in ("add", "remove")]
        if not all(isinstance(value, list) for value in values):
            raise ValueError("Передайте списки деталей для связи.")
        add, remove = (set(map(key, value)) for value in values)
        if anchor in add | remove or add & remove:
            raise ValueError("Выберите разные детали для связи.")
        with self.connect(write=True) as db:
            active = {row[0] for row in db.execute(REGISTRY_SUBTREE + """
                SELECT id FROM registry WHERE kind='part' AND id NOT IN (SELECT id FROM registry_subtree)
            """, {"root": None, "include_archived": True})}
            if not ({anchor} | add) <= active:
                raise ValueError("Связать можно только доступные детали реестра.")
            db.executemany("DELETE FROM part_pairs WHERE first_id=? AND second_id=?",
                           (sorted((anchor, partner)) for partner in remove))
            db.executemany("INSERT INTO part_pairs VALUES (?, ?) ON CONFLICT DO NOTHING",
                           (sorted((anchor, partner)) for partner in add))
            return {"id": anchor, "pairedPartIds": self.active_part_pairs(db).get(anchor, [])}

    def registry(self, record_id=None):
        with self.connect() as db:
            if record_id is not None:
                entry = self.registry_record(db, record_id)
                if entry["kind"] == "kit":
                    entry["members"] = self.active_kit_members(entry, self.registry_subtree(db, include_archived=True))
                    slots = db.execute("SELECT width_mm, quantity, revision, basis FROM kit_layouts "
                                       "WHERE kit_id=? ORDER BY width_mm, quantity", (entry["id"],)).fetchall()
                    basis = self.kit_layout_basis(db, entry) if slots else None
                    entry["layouts"] = [{"widthMm": slot["width_mm"], "quantity": slot["quantity"],
                                         "revision": slot["revision"], "valid": slot["basis"] == basis} for slot in slots]
                elif entry["kind"] == "drawing":
                    entry.update(self.model_attachment(db, entry["id"]))
                elif entry["kind"] == "part":
                    self.add_pair_summaries(db, [entry])
                return entry
            rows = db.execute(REGISTRY_SUBTREE + "SELECT " + REGISTRY_SUMMARY_COLUMNS +
                              "FROM registry WHERE id NOT IN (SELECT id FROM registry_subtree)",
                              {"root": None, "include_archived": True})
            entries = sorted(map(row_data, rows), key=lambda r: (r["name"].casefold(), r["id"]))
            self.add_pair_summaries(db, entries)
            return {"entries": entries}

    def legacy_drawing_parts(self, db, drawing, *, active_only=False, origins=None):
        origins = origins or LegacyDrawingOrigins(db)
        for part in origins.scoped_parts(drawing["parent"], active_only=active_only):
            origin = origins.origin(part)
            if origin.get("sourceDrawingKey") == drawing["id"]:
                yield {**part, **origin}

    def drawing_parts(self, record_id=None, source_key=None, *, resolve_contours=False):
        with self.connect() as db:
            drawing = None
            if record_id is not None:
                drawing = self.registry_record(db, record_id)
                if drawing["kind"] != "drawing":
                    raise ValueError("Выберите исходный чертёж.")
                if self.registry_entry_in_trash(db, drawing["id"]):
                    return {"entries": []}
                source_key = drawing.get("sourceDrawingKey", drawing["id"])
            source_key = key(source_key)
            rows = db.execute(REGISTRY_SUBTREE + """
                SELECT id, kind, parent, name, revision, json_extract(data, '$.sourceEntityIds') AS sourceEntityIds
                FROM registry WHERE kind='part' AND json_extract(data, '$.sourceDrawingKey')=:source_key
                AND id NOT IN (SELECT id FROM registry_subtree)
            """, {"root": None, "include_archived": True, "source_key": source_key})
            entries = [{**dict(row), "sourceEntityIds": json.loads(row["sourceEntityIds"])} for row in rows]
            if drawing and "sourceDrawingKey" not in drawing:
                entries.extend({field: part[field] for field in ("id", "kind", "parent", "name", "revision", "sourceEntityIds")}
                               for part in self.legacy_drawing_parts(db, drawing, active_only=True))
            if drawing and resolve_contours:
                index = drawing_index(drawing["entities"])
                for entry in entries:
                    if all(identifier in index[0] for identifier in entry["sourceEntityIds"]):
                        continue
                    part = self.registry_record(db, entry["id"])
                    try:
                        selection = drawing_selection({**part, **entry}, *index)
                    except ValueError:
                        continue
                    entry["sourceEntityIds"] = [entity["id"] for entity in selection]
            self.add_pair_summaries(db, entries)
            return {"entries": sorted(entries, key=lambda entry: (entry["name"].casefold(), entry["id"]))}

    def remember_registry_origin(self, db, entry, origins=None):
        if "sourceDrawingKey" in entry:
            return
        origins = origins or LegacyDrawingOrigins(db)
        if entry["kind"] == "drawing":
            parts = [(part["id"], part) for part in self.legacy_drawing_parts(db, entry, origins=origins)]
        elif entry["kind"] == "part":
            origin = origins.origin(entry)
            parts = [(entry["id"], origin)] if origin else ()
        elif entry["kind"] == "folder":
            for identifier, kind in self.registry_subtree(db, entry["id"]).items():
                if kind in ("drawing", "part"):
                    self.remember_registry_origin(db, self.registry_record(db, identifier), origins)
            return
        else:
            return
        for identifier, origin in parts:
            db.execute("UPDATE registry SET data=json_set(data, '$.sourceDrawingKey', ?, '$.sourceEntityIds', json(?)) "
                       "WHERE id=?", (origin["sourceDrawingKey"], encode(origin["sourceEntityIds"]), identifier))

    def registry_source(self, db, kind, payload, old):
        fields = "sourceDrawingKey", "sourceEntityIds"
        if kind == "part":
            if not any(field in payload for field in fields):
                if not old:
                    return {}
                if "sourceDrawingKey" in old:
                    return {field: old[field] for field in fields}
                return LegacyDrawingOrigins(db).origin(old)
            source = key(payload.get("sourceDrawingKey"))
            if old and old.get("sourceDrawingKey", source) != source:
                raise WorkspaceConflict("У детали уже есть другой исходный чертёж.")
            return {"sourceDrawingKey": source, "sourceEntityIds": registry_source_entity_ids(payload.get("sourceEntityIds"))}
        if old:
            if "sourceDrawingKey" in payload and key(payload["sourceDrawingKey"]) != old.get("sourceDrawingKey", old["id"]):
                raise WorkspaceConflict("Исходный идентификатор сохранённого чертежа изменился.")
            if "sourceDrawingKey" in old:
                return {"sourceDrawingKey": old["sourceDrawingKey"]}
            self.remember_registry_origin(db, old)
            return {"sourceDrawingKey": old["id"]} if "entities" in payload else {}
        if "sourceDrawingKey" in payload:
            source = key(payload["sourceDrawingKey"])
            if db.execute("SELECT 1 FROM registry WHERE kind='drawing' "
                          "AND COALESCE(json_extract(data, '$.sourceDrawingKey'), id)=?", (source,)).fetchone():
                raise WorkspaceConflict("Чертёж с этим исходным идентификатором уже сохранён.")
            return {"sourceDrawingKey": source}
        return {}

    def registry_trash(self):
        with self.connect() as db:
            rows = db.execute("""
                SELECT entry.id, entry.kind, entry.parent, entry.name, entry.revision, parent.name AS parentName,
                       json_extract(entry.data, '$.trashedAt') AS trashedAt,
                       json_extract(entry.data, '$.createdAt') AS createdAt,
                       json_extract(entry.data, '$.updatedAt') AS updatedAt,
                       json_extract(entry.data, '$.color') AS color
                FROM registry AS entry LEFT JOIN registry AS parent ON parent.id=entry.parent
                WHERE json_type(entry.data, '$.trashedAt')='text' ORDER BY trashedAt DESC, entry.id
            """)
            return {"entries": list(map(dict, rows))}

    @staticmethod
    def registry_entry_in_trash(db, identifier):
        return db.execute("""
            WITH RECURSIVE ancestry(id, parent, unavailable) AS (
                SELECT id, parent, json_type(data, '$.trashedAt')='text'
                    OR json_type(data, '$.archivedAt')='text' FROM registry WHERE id=?
                UNION
                SELECT registry.id, registry.parent, json_type(registry.data, '$.trashedAt')='text'
                    OR json_type(registry.data, '$.archivedAt')='text'
                FROM registry JOIN ancestry ON registry.id=ancestry.parent
            )
            SELECT 1 FROM ancestry WHERE unavailable LIMIT 1
        """, (identifier,)).fetchone() is not None

    def validate_registry_parent(self, db, parent, record_ids):
        ancestors = set(record_ids)
        while parent is not None:
            parent = key(parent)
            if parent in ancestors:
                raise ValueError("Нельзя переместить папку внутрь неё самой.")
            ancestors.add(parent)
            folder = self.registry_record(db, parent)
            if folder["kind"] != "folder":
                raise ValueError("Выберите папку реестра.")
            if folder.get("archivedAt"):
                raise WorkspaceConflict("Папка назначения удалена.")
            if folder.get("trashedAt"):
                raise WorkspaceConflict("Сначала восстановите папку назначения из корзины.")
            parent = folder["parent"]

    def drawing_updates(self, payload):
        links = self.drawing_parts(payload.get("id"), payload.get("sourceDrawingKey"))["entries"]
        index = drawing_index(validate_design(payload.get("entities")))
        updates = []
        with self.connect() as db:
            old = self.registry_record(db, payload["id"]) if payload.get("id") else None
            if old:
                check_revision(payload.get("revision"), old["revision"])
            before = {item["id"]: item for item in old["entities"]} if old else {}
            for link in links:
                part = self.registry_record(db, link["id"])
                check_revision(link["revision"], part["revision"])
                part["sourceEntityIds"] = link["sourceEntityIds"]
                item = {field: part[field] for field in ("id", "revision", "name", "parent")}
                try:
                    changes = drawing_part_change(part, *index)
                except ValueError as error:
                    updates.append({**item, "error": str(error)})
                    continue
                if changes:
                    matched = same_part_geometry(part["paths"], legacy_part_selection_paths(part, before))
                    updates.append({**item, "matched": matched,
                                    "relinked": changes["sourceEntityIds"] != part["sourceEntityIds"]})
        return {"entries": updates}

    def sync_drawing_parts(self, db, drawing, requests, nest):
        index = drawing_index(drawing["entities"])
        changed = {}
        for request in requests:
            part = self.registry_record(db, object_value(request).get("id"))
            check_revision(request.get("revision"), part["revision"])
            if (part["kind"] != "part" or part["id"] in changed or self.registry_entry_in_trash(db, part["id"])
                    or part.get("sourceDrawingKey") != drawing["sourceDrawingKey"]):
                raise WorkspaceConflict("Проверьте связь детали с главным чертежом.")
            selection = registry_source_entity_ids(request["selection"]) if "selection" in request else None
            changes = drawing_part_change(part, *index, selection)
            if changes:
                changed[part["id"]] = changes
        layouts = self.linked_kit_layouts(db, changed) if changed else []
        for identifier, changes in changed.items():
            db.execute("UPDATE registry SET revision=revision+1, data=json_patch(data, ?) WHERE id=?",
                       (encode({**changes, "updatedAt": drawing["updatedAt"]}), identifier))
        result = {"parts": len(changed), "layouts": 0, "repacked": 0, "review": []}
        if changed:
            self.update_linked_layouts(db, layouts, changed, nest, result)
        return result

    def save_registry(self, payload, *, allow_3d=False, nest=None):
        record_id = payload.get("id")
        parent = payload.get("parent")
        moving = payload.get("action") == "move"
        with self.connect(write=True) as db:
            old = None
            if record_id is not None:
                old = self.registry_record(db, record_id)
                check_revision(payload.get("revision"), old["revision"])
                if self.registry_entry_in_trash(db, record_id):
                    raise WorkspaceConflict("Сначала восстановите запись из корзины.")
            if moving:
                if old is None:
                    raise ValueError("Выберите запись для перемещения.")
                payload = {"kind": old["kind"], "name": old["name"], "model": old.get("model")}
            kind = payload.get("kind")
            if kind not in ("folder", "drawing", "part", "kit"):
                raise ValueError("Неверный тип записи реестра.")
            title = name(payload.get("name"))
            if old is not None:
                if old["kind"] != kind:
                    raise ValueError("Тип существующей записи изменить нельзя.")
            else:
                record_id = uid()
            self.validate_registry_parent(db, parent, (record_id,))
            annotation_offset = (0, 0)
            if kind == "folder":
                if old and (old["parent"] != parent or old.get("model") and payload.get("model") is not True):
                    self.remember_registry_origin(db, old)
                data = {"model": payload.get("model") is True}
                if "color" in payload:
                    data["color"] = registry_folder_color(payload["color"])
                elif old is not None and "color" in old:
                    data["color"] = old["color"]
            elif kind == "kit":
                data = {"members": self.save_kit_members(db, payload, old)}
            elif old is not None and "entities" not in payload:
                data = {field: old[field] for field in ("entities", "warnings", "paths", "pattern", "patterns") if field in old}
            else:
                entities = validate_design(payload.get("entities"))
                warnings = payload.get("warnings", [])
                if (not isinstance(warnings, list) or len(warnings) > 32
                        or any(not isinstance(w, str) or len(w) > 16_384 for w in warnings)):
                    raise ValueError("Неверные предупреждения чертежа.")
                data = {"entities": entities, "warnings": warnings}
                if kind == "drawing" and "patterns" in payload:
                    patterns = object_value(payload["patterns"])
                    groups = {item["groupPath"][1] for item in entities if len(item.get("groupPath", [])) >= 2
                              and item["groupPath"][0] == "Лекала 3D"}
                    data["patterns"] = {identifier: pattern_record(record) for identifier, record in patterns.items()
                                        if identifier in groups}
                if kind == "part":
                    pattern = payload.get("pattern", old.get("pattern") if old else None)
                    if pattern:
                        data["pattern"] = pattern_record(pattern)
                    prepared = prepare_part(entities, data.get("pattern"))
                    data.update(paths=prepared["paths"], warnings=prepared["warnings"][:32])
            if kind == "drawing":
                if "developer" in payload:
                    data["developer"] = developer_name(payload["developer"])
                elif old and "developer" in old:
                    data["developer"] = old["developer"]
            elif kind == "part":
                old_legend = old.get("partLegend") if old else None
                legend = old_legend if moving else part_legend(payload.get("partLegend", old_legend), old_legend)
                if legend is not None:
                    data["partLegend"] = legend
                if not moving:
                    if "entities" not in payload:
                        prepared = prepare_design(data["entities"])
                    data["entities"], data["paths"] = center_part_geometry(data["entities"], prepared)
                    if prepared["paths"] and ("cadAnnotations" in payload or "entities" not in payload):
                        # The first sampled point moves by the same translation as the part annotations.
                        before = prepared["paths"][0]["points"][0]
                        after = data["paths"][0]["points"][0]
                        annotation_offset = tuple(saved - raw for raw, saved in zip(before, after, strict=True))
            if kind in ("drawing", "part"):
                if "cadAnnotations" in payload or old and "cadAnnotations" in old:
                    values = payload["cadAnnotations"] if "cadAnnotations" in payload else old["cadAnnotations"]
                    data["cadAnnotations"] = cad_annotations(values, data["entities"], offset=annotation_offset)
                data.update(self.registry_source(db, kind, payload, old))
            data["updatedAt"] = utc_now()
            if old is None:
                data["createdAt"] = data["updatedAt"]
            elif old["createdAt"] is not None:
                data["createdAt"] = old["createdAt"]
            revision = 1 if old is None else old["revision"] + 1
            if old is None:
                db.execute("INSERT INTO registry VALUES (?, ?, ?, ?, ?, ?)",
                           (record_id, kind, parent, title, revision, encode(data)))
            else:
                db.execute("UPDATE registry SET name=?, parent=?, revision=?, data=? WHERE id=?",
                           (title, parent, revision, encode(data), record_id))
            if (kind == "part" and old and old["paths"] != data["paths"]
                    and same_part_geometry(old["paths"], data["paths"])):
                self.preserve_centered_kit_layouts(db, old)
            if kind == "kit" and old and old["members"] != data["members"]:
                self.refresh_draft_kit_cuts(db, record_id)
            if "model3d" in payload:
                if not allow_3d or kind != "drawing":
                    raise ValueError("Модель можно сохранить в локальном чертеже.")
                attachment = object_value(payload["model3d"])
                model_id = key(attachment.get("id"))
                state = markup(attachment.get("state"))
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='sketchup_models'").fetchone() is None:
                    raise RecordNotFound("Сначала импортируйте модель SketchUp.")
                row = db.execute("SELECT 1 FROM sketchup_models WHERE id=? AND "
                                 "(expires >= unixepoch() OR EXISTS "
                                 "(SELECT 1 FROM drawing_models WHERE model_id=?))", (model_id, model_id)).fetchone()
                if row is None:
                    raise RecordNotFound("Модель не найдена. Импортируйте файл SketchUp ещё раз.")
                db.execute("INSERT INTO drawing_models VALUES (?, ?, ?) ON CONFLICT(drawing_id) DO UPDATE "
                           "SET model_id=excluded.model_id, markup=excluded.markup", (record_id, model_id, state))
            entry = self.registry_record(db, record_id)
            if kind == "kit":
                entry["members"] = self.active_kit_members(entry, self.registry_subtree(db, include_archived=True))
            if "updateParts" in payload:
                requests = payload["updateParts"]
                if (kind != "drawing" or "entities" not in payload or "sourceDrawingKey" not in entry
                        or not isinstance(requests, list) or len(requests) > MAX_ENTITIES):
                    raise ValueError("Проверьте список деталей главного чертежа.")
                entry["sync"] = self.sync_drawing_parts(db, entry, requests,
                                                        nest if payload.get("repack") is True else None)
            return {**entry, **self.model_attachment(db, record_id)}

    def active_registry_selection_roots(self, db, selection):
        if not isinstance(selection, list) or not selection:
            raise ValueError("Выберите записи реестра.")
        records = {row["id"]: row for row in db.execute("SELECT id, kind, parent, revision FROM registry")}
        unavailable = self.registry_subtree(db, include_archived=True)
        selected = {}
        for item in selection:
            item = object_value(item)
            identifier = key(item.get("id"))
            record = records.get(identifier)
            if record is None:
                raise RecordNotFound("Запись в реестре не найдена.")
            check_revision(item.get("revision"), record["revision"])
            if identifier in unavailable:
                raise WorkspaceConflict("Сначала восстановите запись из корзины.")
            selected[identifier] = record
        roots = []
        for record in selected.values():
            ancestor = record["parent"]
            seen = set()
            while ancestor is not None and ancestor not in selected:
                if ancestor in seen:
                    raise ValueError("Циклическая иерархия папок реестра.")
                seen.add(ancestor)
                ancestor = records[ancestor]["parent"]
            if ancestor is None:
                roots.append(record)
        return roots

    def move_registry_selection(self, payload):
        parent = payload.get("parent")
        with self.connect(write=True) as db:
            roots = self.active_registry_selection_roots(db, payload.get("entries"))
            self.validate_registry_parent(db, parent, (record["id"] for record in roots))
            now = utc_now()
            result = []
            moving = [record for record in roots if record["parent"] != parent]
            origins = LegacyDrawingOrigins(db)
            for record in moving:
                if record["kind"] in ("drawing", "part", "folder"):
                    self.remember_registry_origin(db, self.registry_record(db, record["id"]), origins)
            for record in moving:
                row = db.execute("UPDATE registry SET parent=?, revision=revision+1, "
                                 "data=json_set(data, '$.updatedAt', ?) WHERE id=? RETURNING " + REGISTRY_SUMMARY_COLUMNS,
                                 (parent, now, record["id"])).fetchone()
                result.append(row_data(row))
            return {"entries": result}

    def copy_registry_selection(self, payload):
        parent = payload.get("parent")
        with self.connect(write=True) as db:
            roots = self.active_registry_selection_roots(db, payload.get("entries"))
            root_ids = [record["id"] for record in roots]
            self.validate_registry_parent(db, parent, root_ids)
            rows = db.execute(REGISTRY_SUBTREE + """
                , copy_sources(id, depth) AS (
                    SELECT value, 0 FROM json_each(:roots)
                    UNION ALL
                    SELECT registry.id, copy_sources.depth+1 FROM registry
                    JOIN copy_sources ON registry.parent=copy_sources.id
                    WHERE registry.id NOT IN (SELECT id FROM registry_subtree)
                )
                SELECT registry.id, registry.kind, registry.parent, registry.name, copy_sources.depth,
                       json_extract(registry.data, '$.sourceDrawingKey') AS sourceDrawingKey
                FROM registry JOIN copy_sources ON registry.id=copy_sources.id
                ORDER BY copy_sources.depth, registry.rowid
            """, {"root": None, "include_archived": True, "roots": encode(root_ids)}).fetchall()
            copied_ids = {row["id"]: uid() for row in rows}
            drawing_keys = {row["sourceDrawingKey"] or row["id"]: copied_ids[row["id"]]
                            for row in rows if row["kind"] == "drawing"}
            origins = LegacyDrawingOrigins(db)
            for row in rows:
                if row["kind"] in ("drawing", "part") and row["sourceDrawingKey"] is None:
                    self.remember_registry_origin(db, self.registry_record(db, row["id"]), origins)
            names = {row["name"].casefold() for row in db.execute(
                "SELECT name FROM registry WHERE parent IS ? "
                "AND json_type(data, '$.trashedAt') IS NULL AND json_type(data, '$.archivedAt') IS NULL", (parent,))}
            has_models = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='drawing_models'").fetchone()
            now = utc_now()
            kits = []
            for row in rows:
                old_id = row["id"]
                copied_id = copied_ids[old_id]
                title = row["name"]
                if row["depth"] == 0:
                    duplicate = 1
                    while title.casefold() in names:
                        suffix = " — копия" if duplicate == 1 else f" — копия {duplicate}"
                        title = row["name"][:255 - len(suffix)].rstrip() + suffix
                        duplicate += 1
                    names.add(title.casefold())
                db.execute("INSERT INTO registry SELECT ?, kind, ?, ?, 1, "
                           "json_set(json_remove(data, '$.trashedAt', '$.archivedAt'), '$.createdAt', ?, '$.updatedAt', ?) "
                           "FROM registry WHERE id=?",
                           (copied_id, copied_ids.get(row["parent"], parent), title, now, now, old_id))
                if row["kind"] == "kit":
                    kit = self.layout_kit(db, old_id)
                    members = [{**member, "id": copied_ids.get(member["id"], member["id"])} for member in kit["members"]]
                    db.execute("UPDATE registry SET data=json_set(data, '$.members', json(?)) WHERE id=?",
                               (encode(members), copied_id))
                    kits.append((kit, copied_id))
                if row["kind"] == "drawing":
                    db.execute("UPDATE registry SET data=json_set(data, '$.sourceDrawingKey', ?) WHERE id=?",
                               (copied_id, copied_id))
                    if has_models:
                        db.execute("INSERT INTO drawing_models SELECT ?, model_id, markup FROM drawing_models WHERE drawing_id=?",
                                   (copied_id, old_id))
                elif row["kind"] == "part" and drawing_keys:
                    source_key, = db.execute("SELECT json_extract(data, '$.sourceDrawingKey') FROM registry WHERE id=?",
                                             (old_id,)).fetchone()
                    if source_key in drawing_keys:
                        db.execute("UPDATE registry SET data=json_set(data, '$.sourceDrawingKey', ?) WHERE id=?",
                                   (drawing_keys[source_key], copied_id))
            for kit, copied_id in kits:
                self.copy_kit_layouts(db, kit, self.layout_kit(db, copied_id))
            pairs = db.execute("SELECT first_id, second_id FROM part_pairs").fetchall()
            db.executemany("INSERT INTO part_pairs VALUES (?, ?)",
                           (sorted((copied_ids[first], copied_ids[second])) for first, second in pairs
                            if first in copied_ids and second in copied_ids))
            result = [row_data(db.execute("SELECT " + REGISTRY_SUMMARY_COLUMNS + "FROM registry WHERE id=?",
                                          (copied_ids[identifier],)).fetchone()) for identifier in root_ids]
            return {"entries": result}

    def trash_registry_selection(self, payload):
        with self.connect(write=True) as db:
            roots = self.active_registry_selection_roots(db, payload.get("entries"))
            now = utc_now()
            result = []
            for record in roots:
                row = db.execute("UPDATE registry SET revision=revision+1, "
                                 "data=json_set(data, '$.trashedAt', ?, '$.updatedAt', ?) WHERE id=? RETURNING " +
                                 REGISTRY_SUMMARY_COLUMNS, (now, now, record["id"])).fetchone()
                result.append({**row_data(row), "trashedAt": now})
            return {"entries": result}

    def rename_registry(self, payload):
        record_id = key(payload.get("id"))
        with self.connect(write=True) as db:
            entry = self.registry_record(db, record_id)
            check_revision(payload.get("revision"), entry["revision"])
            if self.registry_entry_in_trash(db, record_id):
                raise WorkspaceConflict("Сначала восстановите запись из корзины.")
            title = name(payload.get("name"))
            if title != entry["name"]:
                db.execute("UPDATE registry SET name=?, revision=revision+1, "
                           "data=json_set(data, '$.updatedAt', ?) WHERE id=?", (title, utc_now(), record_id))
                entry = self.registry_record(db, record_id)
            return {**entry, **self.model_attachment(db, record_id)}

    def delete_registry(self, payload):
        record_id = key(payload.get("id"))
        with self.connect(write=True) as db:
            entry = self.registry_record(db, record_id)
            check_revision(payload.get("revision"), entry["revision"])
            if db.execute("SELECT 1 FROM registry WHERE parent=? LIMIT 1", (record_id,)).fetchone():
                raise WorkspaceConflict("Сначала переместите или удалите содержимое папки.")
            records = {record_id: entry["kind"]}
            models, members = self.registry_delete_references(db, records)
            if models:
                raise WorkspaceConflict("Изделие используется в нарядах.")
            if members:
                raise WorkspaceConflict("Запись используется в комплектах или нарядах.")
            self.delete_registry_records(db, records)
            return {"id": record_id, "deleted": True}

    def trash_registry(self, payload):
        record_id = key(payload.get("id"))
        with self.connect(write=True) as db:
            entry = self.registry_record(db, record_id)
            check_revision(payload.get("revision"), entry["revision"])
            if self.registry_entry_in_trash(db, record_id):
                raise WorkspaceConflict("Запись уже в корзине.")
            now = utc_now()
            db.execute("UPDATE registry SET revision=revision+1, "
                       "data=json_set(data, '$.trashedAt', ?, '$.updatedAt', ?) WHERE id=?", (now, now, record_id))
            return self.registry_record(db, record_id)

    def require_trashed_registry_entry(self, db, payload):
        entry = self.registry_record(db, payload.get("id"))
        check_revision(payload.get("revision"), entry["revision"])
        if not entry.get("trashedAt"):
            raise WorkspaceConflict("Выберите запись в корзине.")
        return entry

    def restore_trashed_registry(self, payload):
        with self.connect(write=True) as db:
            entry = self.require_trashed_registry_entry(db, payload)
            parent = entry["parent"]
            if parent is not None and self.registry_entry_in_trash(db, parent):
                self.remember_registry_origin(db, entry)
                parent = None
            db.execute("UPDATE registry SET parent=?, revision=revision+1, "
                       "data=json_remove(json_set(data, '$.updatedAt', ?), '$.trashedAt') WHERE id=?",
                       (parent, utc_now(), entry["id"]))
            return self.registry_record(db, entry["id"])

    def purge_registry_trash(self, payload):
        with self.connect(write=True) as db:
            entry = self.require_trashed_registry_entry(db, payload)
            self.purge_registry_records(db, self.registry_subtree(db, entry["id"]))
            return {"id": entry["id"], "deleted": True}

    def empty_registry_trash(self):
        with self.connect(write=True) as db:
            return self.purge_registry_records(db, self.registry_subtree(db))

    @staticmethod
    def registry_subtree(db, root=None, *, include_archived=False):
        rows = db.execute(REGISTRY_SUBTREE + "SELECT registry.id, registry.kind FROM registry "
                          "JOIN registry_subtree ON registry.id=registry_subtree.id",
                          {"root": root, "include_archived": include_archived})
        return {row["id"]: row["kind"] for row in rows}

    def purge_registry_records(self, db, records):
        models, members = self.registry_delete_references(db, records, history_only=True)
        retained = models | members
        if retained:
            parents = dict(db.execute("SELECT id, parent FROM registry"))
            # Preserve the path to the product folder for labels of existing cut pieces.
            for identifier in tuple(retained):
                parent = parents[identifier]
                while parent in records and parent not in retained:
                    retained.add(parent)
                    parent = parents[parent]
            now = utc_now()
            db.executemany(
                "UPDATE registry SET revision=revision+1, "
                "data=json_set(json_remove(data, '$.trashedAt'), '$.archivedAt', ?) WHERE id=? "
                "AND (json_type(data, '$.archivedAt') IS NULL OR json_type(data, '$.trashedAt')='text')",
                ((now, identifier) for identifier in retained),
            )
        deleted = {identifier: kind for identifier, kind in records.items() if identifier not in retained}
        db.executemany("DELETE FROM part_pairs WHERE first_id=? OR second_id=?",
                       ((identifier, identifier) for identifier in retained if records[identifier] == "part"))
        self.prune_deleted_kit_members(db, deleted)
        self.delete_registry_records(db, deleted)
        return {"deleted": len(deleted), **({"retained": len(retained)} if retained else {})}

    @staticmethod
    def registry_delete_references(db, records, *, history_only=False):
        kinds = set(records.values())
        models, members = set(), set()
        if "folder" in kinds:
            models = {json.loads(row["data"]).get("modelId") for row in db.execute("SELECT data FROM orders")}
        if kinds.intersection(("part", "kit")):
            for row in db.execute("SELECT data FROM cuts"):
                members.update(member["id"] for member in json.loads(row["data"]).get("members", ()))
            for row in db.execute("SELECT id, data FROM registry WHERE kind='kit'"):
                if row["id"] in members or (not history_only and row["id"] not in records):
                    members.update(member["id"] for member in json.loads(row["data"]).get("members", ()))
        return records.keys() & models, records.keys() & members

    @staticmethod
    def prune_deleted_kit_members(db, deleted):
        parts = {identifier for identifier, kind in deleted.items() if kind == "part"}
        if not parts:
            return
        now = utc_now()
        for row in db.execute("SELECT id, data FROM registry WHERE kind='kit'"):
            if row["id"] in deleted:
                continue
            data = json.loads(row["data"])
            members = [member for member in data["members"] if member["id"] not in parts]
            if members != data["members"]:
                db.execute("UPDATE registry SET revision=revision+1, data=? WHERE id=?",
                           (encode({**data, "members": members, "updatedAt": now}), row["id"]))

    @staticmethod
    def delete_registry_records(db, records):
        kinds = set(records.values())
        attached = set()
        if "drawing" in kinds and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='drawing_models'").fetchone():
            attached = {row["model_id"] for row in db.execute("SELECT drawing_id, model_id FROM drawing_models")
                        if row["drawing_id"] in records}
        db.execute("PRAGMA defer_foreign_keys=ON")
        db.executemany("DELETE FROM registry WHERE id=?", ((identifier,) for identifier in records))
        if attached:
            db.executemany("DELETE FROM sketchup_models WHERE id=? AND NOT EXISTS "
                           "(SELECT 1 FROM drawing_models WHERE model_id=sketchup_models.id)",
                           ((identifier,) for identifier in attached))

    def members(self, db, values, allowed, *, allow_empty=False):
        if not isinstance(values, list) or len(values) > MAX_ENTITIES or (not values and not allow_empty):
            raise ValueError("Выберите детали или комплекты и укажите количество.")
        members = {}
        for raw in values:
            member = object_value(raw)
            record_id = key(member.get("id"))
            row = db.execute("SELECT kind FROM registry WHERE id = ?", (record_id,)).fetchone()
            if row is None or row["kind"] not in allowed:
                raise ValueError("В составе есть запись неподходящего типа.")
            members[record_id] = quantity(members.get(record_id, 0) + quantity(member.get("quantity")))
        return [{"id": record_id, "quantity": amount} for record_id, amount in members.items()]

    @staticmethod
    def active_kit_members(kit, unavailable):
        if kit["id"] in unavailable:
            return kit["members"]
        return [member for member in kit["members"] if member["id"] not in unavailable]

    def save_kit_members(self, db, payload, old):
        if old and "members" not in payload:
            return old["members"]
        members = self.members(db, payload.get("members"), ("part",), allow_empty=old is not None)
        unavailable = self.registry_subtree(db, include_archived=True)
        old_members = old["members"] if old else []
        hidden = {member["id"] for member in old_members if member["id"] in unavailable}
        if any(member["id"] in unavailable and member["id"] not in hidden for member in members):
            raise WorkspaceConflict("Сначала восстановите деталь из корзины.")
        if not hidden:
            return members
        active = iter(member for member in members if member["id"] not in hidden)
        combined = [member if member["id"] in hidden else next(active, None) for member in old_members]
        result = [member for member in combined if member is not None]
        result.extend(active)
        if len(result) > MAX_ENTITIES:
            raise ValueError("Слишком много деталей в комплекте.")
        return result

    def expand_parts(self, db, members, multiplier=1, *, part_records=None, active_only=False):
        paths, part_number, point_count = [], 0, 0
        products = {None: None}
        numbers_by_part = defaultdict(list)
        unavailable = self.registry_subtree(db, include_archived=True) if active_only else {}

        def product_name(parent):
            ancestors = []
            while parent not in products:
                folder = self.registry_record(db, parent)
                if folder.get("model") is True:
                    products[parent] = folder["name"]
                    break
                ancestors.append(parent)
                parent = folder["parent"]
            title = products[parent]
            products.update(dict.fromkeys(ancestors, title))
            return title

        for member in members:
            entry = self.registry_record(db, member["id"])
            repeats = quantity(member["quantity"] * multiplier)
            details = (self.active_kit_members(entry, unavailable)
                       if entry["kind"] == "kit" else [{"id": entry["id"], "quantity": 1}])
            for detail in details:
                part = entry if entry["kind"] == "part" else self.registry_record(db, detail["id"])
                amount = quantity(detail["quantity"] * repeats)
                contours = part["paths"]
                point_count += amount * sum(len(path["points"]) for path in contours)
                if len(paths) + amount * len(contours) > MAX_ENTITIES or point_count > MAX_POINTS:
                    raise ValueError("Слишком много деталей в одном раскрое. Разделите раскладку.")
                directed = part.get("pattern", {}).get("direction", "free") != "free"
                if directed:
                    grain = next(item for item in part["entities"] if item["layer"] == "Долевая"
                                 and item.get("reference") and item["type"] == "line")
                    x1, y1 = grain["start"]
                    x2, y2 = grain["end"]
                    length = math.hypot(x2 - x1, y2 - y1)
                    if length <= POINT_EPSILON_MM:
                        raise ValueError("Линия долевой слишком короткая.")
                    cosine, sine = (x2 - x1) / length, (y2 - y1) / length
                    contours = [{**path, "points": [[x * cosine + y * sine, y * cosine - x * sine]
                                                    for x, y in path["points"]]} for path in contours]
                min_x = min(x for path in contours for x, _ in path["points"])
                min_y = min(y for path in contours for _, y in path["points"])
                labels = {"partName": part["name"]}
                product = product_name(part["parent"])
                if product:
                    labels["productName"] = product
                normalized = [{**path, "points": [[x - min_x, y - min_y] for x, y in path["points"]],
                               **labels, **({"partRotation": "none"} if directed else {})} for path in contours]
                for _ in range(amount):
                    part_number += 1
                    numbers_by_part[part["id"]].append(part_number)
                    if part_records is not None:
                        part_records[part_number] = part
                    paths.extend({**path, "partNumber": part_number} for path in normalized)
        display_numbers = {number: f"{numbers[-1]}/{copy}" if len(numbers) > 1 else str(number)
                           for numbers in numbers_by_part.values() for copy, number in enumerate(numbers, 1)}
        for path in paths:
            path["partDisplayNumber"] = display_numbers[path["partNumber"]]
        return paths

    def collect(self, values, *, include_part_pairs=False):
        with self.connect() as db:
            members = self.members(db, values, ("part", "kit"))
            records = {}
            paths = self.expand_parts(db, members, active_only=True, part_records=records)
            if not include_part_pairs:
                return {"paths": paths}
            return {"paths": [{**path, "registryPartId": records[path["partNumber"]]["id"]} for path in paths],
                    "partPairs": self.layout_part_pairs(db, records, paths)}

    @staticmethod
    def part_locations(part_ids, paths, fabric):
        locations = defaultdict(list)
        seen = set()
        for path in paths:
            number = path.get("partNumber")
            part_id = part_ids.get(number)
            if not part_id:
                continue
            position = str(path.get("partDisplayNumber") or number).split("/", 1)[0]
            if (part_id, position) not in seen:
                seen.add((part_id, position))
                locations[part_id].append({"fabric": fabric, "number": position})
        return locations

    def pair_details(self, db, part_ids, locations):
        pairs = self.active_part_pairs(db)
        if not pairs.keys() & part_ids:
            return {}
        names = dict(db.execute("SELECT id, name FROM registry WHERE kind='part'"))
        return {identifier: [{"id": partner, "name": names[partner],
                              "locations": locations.get(partner, []), "outside": partner not in locations}
                             for partner in sorted(pairs[identifier], key=lambda item: (names[item].casefold(), item))]
                for identifier in part_ids if identifier in pairs}

    def layout_part_pairs(self, db, part_records, paths, fabric=""):
        ids = {number: part["id"] for number, part in part_records.items()}
        pairs = self.pair_details(db, set(ids.values()), self.part_locations(ids, paths, fabric))
        return {number: pairs[identifier] for number, identifier in ids.items() if identifier in pairs}

    def standalone_part_pairs(self, db, paths):
        records, originals = {}, {}
        for number, contours in paths_by_part(paths).items():
            identifiers = {path.get("registryPartId") for path in contours}
            if number is None or len(identifiers) != 1 or None in identifiers:
                continue
            identifier = identifiers.pop()
            if identifier not in originals:
                try:
                    originals[identifier] = self.expand_parts(db, [{"id": identifier, "quantity": 1}], active_only=True)
                except (ValueError, RecordNotFound):
                    originals[identifier] = []
            source = originals[identifier]
            if source and same_part_geometry(source, contours):
                records[number] = {"id": identifier}
        return self.layout_part_pairs(db, records, paths)

    def standalone_workspace_part_pairs(self, workspace):
        paths = (workspace or {}).get("paths", ())
        if not any(path.get("registryPartId") for path in paths):
            return {}
        with self.connect() as db:
            return self.standalone_part_pairs(db, paths)

    def cut_registry_ids(self, db, cut, order, paths):
        if "partRegistryIds" in cut:
            return {int(number): identifier for number, identifier in cut["partRegistryIds"].items()}
        # Old layouts have no trusted part IDs. A shared name and contour are not enough
        # to distinguish different registry entries with identical shapes.
        records = {}
        try:
            source = self.expand_parts(db, cut["members"], order["quantity"], part_records=records)
        except (ValueError, RecordNotFound):
            return {}
        candidates = {}
        for number, contours in paths_by_part(source).items():
            part = records[number]
            candidates.setdefault(part["id"], (part["name"], contours))
        result = {}
        for number, contours in paths_by_part(paths).items():
            if number is None or number > cut["partCount"]:
                continue
            title = next((path["partName"] for path in contours if path.get("partName")), None)
            matches = [identifier for identifier, (name, original) in candidates.items()
                       if (title is None or name == title) and same_part_geometry(original, contours)]
            if len(matches) == 1:
                result[number] = matches[0]
        return result

    def live_order_part_pairs(self, db, order, cuts):
        locations, cut_ids = defaultdict(list), {}
        names = Counter(cut["name"] for cut in cuts)
        for cut in cuts:
            record = self.find_workspace(db, cut["id"], "design")
            if record is None:
                cut_ids[cut["id"]] = {}
                continue
            paths = record["workspace"]["paths"]
            ids = cut_ids[cut["id"]] = self.cut_registry_ids(db, cut, order, paths)
            fabric = cut["name"] if names[cut["name"]] == 1 else f'{cut["name"]} · пункт {cut["position"]}'
            for identifier, values in self.part_locations(ids, paths, fabric).items():
                locations[identifier].extend(values)
        detail = self.pair_details(db, {item for ids in cut_ids.values() for item in ids.values()}, locations)
        return {cut_id: (ids, {identifier: detail[identifier] for identifier in set(ids.values()) if identifier in detail})
                for cut_id, ids in cut_ids.items()}

    def cut_part_pairs(self, db, cut, order):
        if order["published"] and cut["released"]:
            ids, detail = cut.get("partRegistryIds", {}), cut.get("partPairs", {})
        else:
            if db.execute("SELECT 1 FROM part_pairs LIMIT 1").fetchone() is None:
                return {}
            ids, detail = self.live_order_part_pairs(db, order, self.cuts(db, order["id"]))[cut["id"]]
        return {int(number): detail[identifier] for number, identifier in ids.items() if identifier in detail}

    def kit_layout_basis(self, db, kit, previous_part=None):
        digest = hashlib.sha256(encode(kit["members"]).encode("utf-8"))
        for member in kit["members"]:
            part = previous_part if previous_part and previous_part["id"] == member["id"] else self.registry_record(db, member["id"])
            digest.update(encode(part["paths"]).encode("utf-8"))
        return digest.hexdigest()

    def copy_kit_layouts(self, db, source_kit, copied_kit):
        if db.execute("SELECT 1 FROM kit_layouts WHERE kit_id=? LIMIT 1", (source_kit["id"],)).fetchone() is None:
            return
        basis = self.kit_layout_basis(db, source_kit)
        slots = db.execute("SELECT width_mm, quantity, data FROM kit_layouts WHERE kit_id=? AND basis=?",
                           (source_kit["id"], basis)).fetchall()
        if not slots:
            return
        copied_basis = self.kit_layout_basis(db, copied_kit)
        for slot in slots:
            amount = slot["quantity"]
            draft = json.loads(slot["data"])
            paths = self.expand_parts(db, copied_kit["members"], amount)
            try:
                check_kit_geometry(paths, draft)
            except ValueError:
                continue
            draft["source"]["filename"] = self.kit_layout_filename(copied_kit, copied_basis, amount)
            draft = restore_part_labels(draft, paths, refresh=True)
            db.execute("INSERT INTO kit_layouts VALUES (?, ?, ?, 1, ?, ?)",
                       (copied_kit["id"], slot["width_mm"], amount, copied_basis, encode(draft)))

    def linked_kit_layouts(self, db, changed):
        rows = db.execute("""
            SELECT DISTINCT kit_id FROM kit_layouts JOIN registry ON registry.id=kit_id,
                json_each(registry.data, '$.members') AS member
            WHERE json_extract(member.value, '$.id') IN (SELECT value FROM json_each(?))
        """, (encode(list(changed)),)).fetchall()
        layouts = []
        for row in rows:
            if self.registry_entry_in_trash(db, row["kit_id"]):
                continue
            kit = self.layout_kit(db, row["kit_id"])
            if any(member["id"] in changed for member in kit["members"]):
                layouts.append((kit, self.kit_layout_basis(db, kit)))
        return layouts

    def verify_updated_layout(self, draft, width, nest, *, source=None):
        def verify(workspace):
            if source is not None:
                check_kit_geometry(source, workspace)
            settings = workspace["optimization"].get("nesting", {})
            length = settings.get("lengthMm")
            if length and any(x > length - settings["marginMm"] + 1e-7
                              for path in workspace["paths"] for x, _ in path["points"]):
                raise ValueError("Детали выходят за заданную длину полотна.")
            (self.layout_metrics or verify_arrangement)(workspace, width)

        try:
            verify(draft)
            return draft, False
        except ValueError:
            if not nest or not width or draft["excluded"]:
                raise
        settings = draft["optimization"].get("nesting", {})
        if settings.get("widthMm") != width:
            raise ValueError("Проверьте ширину полотна в раскладке.")
        packed = nest({**settings, "paths": draft["paths"]})
        candidate = validate_workspace({**draft, "paths": packed["paths"]})
        verify(candidate)
        return candidate, True

    def update_linked_layouts(self, db, layouts, changed, nest, result):
        for kit, old_basis in layouts:
            basis = self.kit_layout_basis(db, kit)
            slots = db.execute("SELECT * FROM kit_layouts WHERE kit_id=? AND basis=?",
                               (kit["id"], old_basis)).fetchall()
            for slot in slots:
                width, amount = slot["width_mm"], slot["quantity"]
                records = {}
                source = self.expand_parts(db, kit["members"], amount, part_records=records)
                replacements = {n: paths for n, paths in paths_by_part(source).items() if records[n]["id"] in changed}
                try:
                    draft = replace_placed_parts(json.loads(slot["data"]), replacements)
                    draft, repacked = self.verify_updated_layout(draft, width, nest, source=source)
                except ValueError as error:
                    # The old basis no longer matches. It cannot seed a cut or be exported.
                    result["review"].append(f'{kit["name"]} ({width:g} мм, ×{amount}): {error}')
                    continue
                draft["source"]["filename"] = self.kit_layout_filename(kit, basis, amount)
                db.execute("UPDATE kit_layouts SET basis=?, revision=revision+1, data=? "
                           "WHERE kit_id=? AND width_mm=? AND quantity=?",
                           (basis, encode(draft), kit["id"], width, amount))
                result["layouts"] += 1
                result["repacked"] += repacked
        self.update_linked_drafts(db, changed, nest, result)

    def update_linked_drafts(self, db, changed, nest, result):
        rows = db.execute("""
            SELECT cuts.* FROM cuts JOIN orders ON orders.id=cuts.order_id
            WHERE orders.published=0 AND cuts.status='pending'
              AND COALESCE(json_extract(orders.data, '$.deleted'), 0)=0
              AND EXISTS (SELECT 1 FROM json_each(cuts.data, '$.partRegistryIds') AS part
                          WHERE part.value IN (SELECT value FROM json_each(?)))
        """, (encode(list(changed)),)).fetchall()
        orders = set()
        for row in rows:
            cut = row_data(row)
            previous = self.find_workspace(db, cut["id"], "design")
            if not previous or cut.get("released"):
                continue
            draft = previous["workspace"]
            original = paths_by_part(draft["paths"])
            replacements = {}
            for number, identifier in cut["partRegistryIds"].items():
                if identifier not in changed:
                    continue
                number = int(number)
                paths = self.expand_parts(db, [{"id": identifier, "quantity": 1}])
                if original.get(number) and "partDisplayNumber" in original[number][0]:
                    for path in paths:
                        path["partDisplayNumber"] = original[number][0]["partDisplayNumber"]
                replacements[number] = paths
            try:
                draft = replace_placed_parts(draft, replacements)
            except ValueError as error:
                result["review"].append(f'{cut["name"]}: {error}')
                continue
            prepared = False
            try:
                if cut.get("prepared"):
                    check_composition(draft, cut)
                    draft, repacked = self.verify_updated_layout(draft, cut["widthMm"], nest)
                    result["repacked"] += repacked
                    prepared = True
                result["layouts"] += 1
            except ValueError as error:
                result["review"].append(f'{cut["name"]}: {error}')
            record = self.put_workspace(db, cut["id"], "design", draft, previous)
            data = cut_data(cut, prepared=prepared)
            db.execute("UPDATE cuts SET revision=revision+1, data=? WHERE id=?", (encode(data), cut["id"]))
            db.execute("DELETE FROM workspaces WHERE cut_id=? AND mode IN ('operator','demo')", (cut["id"],))
            self.refresh_cut_statistics(db, {**cut, **data}, "design", record)
            orders.add(cut["order_id"])
        db.executemany("UPDATE orders SET revision=revision+1 WHERE id=?", ((identifier,) for identifier in orders))

    def preserve_centered_kit_layouts(self, db, previous_part):
        kits = db.execute("SELECT DISTINCT registry.* FROM registry JOIN kit_layouts ON kit_layouts.kit_id=registry.id, "
                          "json_each(registry.data, '$.members') AS member "
                          "WHERE registry.kind='kit' AND json_extract(member.value, '$.id')=?", (previous_part["id"],)).fetchall()
        unavailable = self.registry_subtree(db, include_archived=True) if kits else {}
        for row in kits:
            kit = row_data(row)
            compositions = [kit]
            active_members = self.active_kit_members(kit, unavailable)
            if active_members != kit["members"]:
                compositions.append({**kit, "members": active_members})
            for composition in compositions:
                old_basis = self.kit_layout_basis(db, composition, previous_part)
                basis = self.kit_layout_basis(db, composition)
                slots = db.execute("SELECT width_mm, quantity, data FROM kit_layouts WHERE kit_id=? AND basis=?",
                                   (kit["id"], old_basis)).fetchall()
                for slot in slots:
                    amount = slot["quantity"]
                    try:
                        draft = validate_workspace(json.loads(slot["data"]))
                        if not draft:
                            continue
                        paths = self.expand_parts(db, composition["members"], amount)
                        check_kit_geometry(paths, draft)
                    except (ValueError, PlotterError):
                        continue
                    draft["source"]["filename"] = self.kit_layout_filename(kit, basis, amount)
                    db.execute("UPDATE kit_layouts SET basis=?, data=? WHERE kit_id=? AND width_mm=? AND quantity=?",
                               (basis, encode(draft), kit["id"], slot["width_mm"], amount))

    def layout_kit(self, db, record_id, *, active_only=True):
        kit = self.registry_record(db, record_id)
        if kit["kind"] != "kit":
            raise ValueError("Выберите комплект.")
        if active_only:
            kit["members"] = self.active_kit_members(kit, self.registry_subtree(db, include_archived=True))
        return kit

    @staticmethod
    def kit_layout_slot(db, record_id, width, amount):
        return db.execute("SELECT revision, basis, data FROM kit_layouts WHERE kit_id=? AND width_mm=? AND quantity=?",
                          (record_id, width, amount)).fetchone()

    @staticmethod
    def kit_layout_result(kit, width, amount, revision, workspace, valid):
        return {"id": kit["id"], "name": kit["name"], "widthMm": width, "quantity": amount,
                "revision": revision, "workspace": workspace, "saved": revision > 0, "valid": valid}

    @staticmethod
    def kit_layout_filename(kit, basis, amount):
        return f"kit-{kit['id']}-{basis}-{amount}.dxf"

    def kit_layout(self, record_id, width, amount):
        width, amount = width_mm(width), quantity(amount)
        with self.connect() as db:
            kit = self.layout_kit(db, record_id)
            basis = self.kit_layout_basis(db, kit)
            slot = self.kit_layout_slot(db, kit["id"], width, amount)
            valid = slot is not None and slot["basis"] == basis
            records = {}
            paths = self.expand_parts(db, kit["members"], amount, part_records=records)
            if valid:
                draft = restore_part_labels(json.loads(slot["data"]), paths, refresh=True)
            else:
                draft = new_workspace(paths, self.kit_layout_filename(kit, basis, amount), width)
            result = self.kit_layout_result(kit, width, amount, slot["revision"] if slot else 0, draft, valid)
            pairs = self.layout_part_pairs(db, records, paths)
            return {**result, **({"partPairs": pairs} if pairs else {})}

    def save_kit_layout(self, payload, verify_layout):
        width, amount = width_mm(payload.get("widthMm")), quantity(payload.get("quantity"))
        with self.connect(write=True) as db:
            kit = self.layout_kit(db, payload.get("id"))
            slot = self.kit_layout_slot(db, kit["id"], width, amount)
            revision = slot["revision"] if slot else 0
            check_revision(payload.get("revision"), revision)
            basis = self.kit_layout_basis(db, kit)
            draft = validate_workspace(payload.get("workspace"))
            if not draft or draft["source"]["filename"] != self.kit_layout_filename(kit, basis, amount):
                raise WorkspaceConflict("Состав комплекта изменился. Заново откройте раскладку.")
            records = {}
            paths = self.expand_parts(db, kit["members"], amount, part_records=records)
            check_kit_geometry(paths, draft)
            verify_layout(draft, width)
            draft = restore_part_labels(draft, paths, refresh=True)
            revision += 1
            db.execute("INSERT INTO kit_layouts VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(kit_id, width_mm, quantity) "
                       "DO UPDATE SET revision=excluded.revision, basis=excluded.basis, data=excluded.data",
                       (kit["id"], width, amount, revision, basis, encode(draft)))
            result = self.kit_layout_result(kit, width, amount, revision, draft, True)
            pairs = self.layout_part_pairs(db, records, paths)
            return {**result, **({"partPairs": pairs} if pairs else {})}

    def seed_kit_layout(self, db, members, multiplier, width, paths, filename, verify_layout):
        if len(members) != 1:
            return None
        member = members[0]
        kit = self.registry_record(db, member["id"])
        if kit["kind"] != "kit":
            return None
        kit["members"] = self.active_kit_members(kit, self.registry_subtree(db, include_archived=True))
        amount = quantity(member["quantity"] * multiplier)
        slots = db.execute("SELECT width_mm, basis, data FROM kit_layouts WHERE kit_id=? AND quantity=? "
                           "AND (? IS NULL OR width_mm=?) ORDER BY rowid DESC", (kit["id"], amount, width, width))
        basis = None
        for slot in slots:
            if basis is None:
                basis = self.kit_layout_basis(db, kit)
            if slot["basis"] != basis:
                continue
            try:
                draft = validate_workspace(json.loads(slot["data"]))
                if not draft or draft["optimization"].get("nesting", {}).get("widthMm") != slot["width_mm"]:
                    continue
                check_kit_geometry(paths, draft)
                verify_layout(draft, slot["width_mm"])
            except ValueError:
                continue
            draft = restore_part_labels(draft, paths, refresh=True)
            return {**draft, "source": {**draft["source"], "filename": filename}}
        return None

    @staticmethod
    def read_order_product_drawing(db, order_id, *, include_data=True):
        fields = "name, content_type AS contentType, width, height, length(data) AS sizeBytes"
        if include_data:
            fields += ", data"
        row = db.execute(f"SELECT {fields} FROM order_product_drawings WHERE order_id=?", (order_id,)).fetchone()
        return dict(row) if row is not None else None

    def order_product_drawing(self, order_id, *, published_only=False):
        with self.connect() as db:
            order = self.order_header(db, order_id)
            if published_only and not order["published"]:
                raise RecordNotFound("Наряд ещё не отправлен оператору.")
            return self.read_order_product_drawing(db, order["id"])

    @staticmethod
    def put_order_product_drawing(db, order_id, payload):
        if "productDrawing" not in payload:
            return False
        value = payload["productDrawing"]
        if value is None:
            cursor = db.execute("DELETE FROM order_product_drawings WHERE order_id=?", (order_id,))
        else:
            cursor = db.execute("""
                INSERT INTO order_product_drawings VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET name=excluded.name, content_type=excluded.content_type,
                    width=excluded.width, height=excluded.height, data=excluded.data
                WHERE (order_product_drawings.name, order_product_drawings.content_type, order_product_drawings.data)
                    IS NOT (excluded.name, excluded.content_type, excluded.data)
            """, (order_id, *validate_order_product_drawing(value)))
        return cursor.rowcount > 0

    @staticmethod
    def order_details(db, order):
        details = {"placedOn": None, "placedAt": None, "dueOn": None, "notes": "", "modelId": None, "modelName": None,
                   "quantity": 1, "designation": "", **order}
        if not details["modelName"] and isinstance(details["modelId"], str):
            model = db.execute("SELECT name FROM registry WHERE id=? AND kind='folder' AND json_extract(data, '$.model')=1",
                               (details["modelId"],)).fetchone()
            if model:
                details["modelName"] = model["name"]
        drawing = ProductionStore.read_order_product_drawing(db, details["id"], include_data=False)
        if drawing is not None:
            details["productDrawing"] = drawing
        return details

    @staticmethod
    def order_header(db, order_id):
        row = db.execute("SELECT * FROM orders WHERE id = ?", (key(order_id),)).fetchone()
        order = row_data(row) if row is not None else None
        if order is None or order.get("deleted"):
            raise RecordNotFound("Наряд не найден.")
        return ProductionStore.order_details(db, order)

    @staticmethod
    def cut_record(db, cut_id):
        row = db.execute("SELECT * FROM cuts WHERE id = ?", (key(cut_id),)).fetchone()
        if row is None:
            raise RecordNotFound("Раскладка не найдена.")
        ProductionStore.order_header(db, row["order_id"])
        return {"released": True, **row_data(row)}

    @staticmethod
    def cuts(db, order_id):
        return [cut_with_statistics(row) for row in db.execute(
            CUTS_WITH_STATISTICS + " WHERE cuts.order_id=? ORDER BY cuts.position", (order_id,))]

    def order_with_cuts(self, db, header):
        cuts = self.cuts(db, header["id"])
        private_fields = {"partRegistryIds", "partPairs", "operatorRevisionFloor"}
        return {**header, "cuts": [{key: value for key, value in cut.items() if key not in private_fields}
                                   for cut in cuts], "stats": summarize_cuts(cuts)}

    def orders(self, order_id=None, *, published_only=False):
        with self.connect() as db:
            if order_id is not None:
                header = self.order_header(db, order_id)
                if published_only and not header["published"]:
                    raise RecordNotFound("Наряд ещё не отправлен оператору.")
                return self.order_with_cuts(db, header)
            entries = (row_data(row) for row in db.execute(
                "SELECT * FROM orders WHERE published >= ? ORDER BY rowid DESC", (int(published_only),)))
            orders = {order["id"]: {**self.order_details(db, order),
                                   "materials": [], "total": 0, "done": 0, "active": 0}
                      for order in entries if not order.get("deleted")}
            for row in db.execute(CUTS_WITH_STATISTICS + " JOIN orders ON orders.id=cuts.order_id "
                                  "WHERE orders.published >= ? ORDER BY cuts.order_id, cuts.position", (int(published_only),)):
                order = orders.get(row["order_id"])
                if order is None:
                    continue
                cut = cut_with_statistics(row, released=bool(order["published"]))
                order["materials"].append({field: cut[field] for field in
                                           ("id", "name", "widthMm", "status", "prepared", "released", "stats")})
                order["total"] += 1
                order["done"] += cut["status"] == "done"
                order["active"] += cut["status"] == "active"
            for order in orders.values():
                order["stats"] = summarize_cuts(order["materials"])
            return {"orders": list(orders.values())}

    def rebuild_draft_cut(self, db, cut, amount, *, allow_empty=False):
        records = {}
        paths = self.expand_parts(db, cut["members"], amount, active_only=True, part_records=records)
        if not paths and not allow_empty:
            raise ValueError("В составе раскроя нет доступных деталей.")
        cut_id = cut["id"]
        workspace = new_workspace(paths, f"cut-{cut_id}.dxf", cut["widthMm"])
        record = self.put_workspace(db, cut_id, "design", workspace, self.find_workspace(db, cut_id, "design"))
        data = cut_data(cut, prepared=False, released=False, partCount=len(records),
                        partRegistryIds={number: part["id"] for number, part in records.items()}, partPairs={})
        db.execute("UPDATE cuts SET revision=revision+1, data=? WHERE id=?", (encode(data), cut_id))
        db.execute("DELETE FROM workspaces WHERE cut_id=? AND mode IN ('operator','demo')", (cut_id,))
        self.refresh_cut_statistics(db, {**cut, **data}, "design", record)

    def refresh_draft_kit_cuts(self, db, kit_id):
        rows = db.execute("""
            SELECT cuts.*, COALESCE(json_extract(orders.data, '$.quantity'), 1) AS order_quantity
            FROM cuts JOIN orders ON orders.id=cuts.order_id
            WHERE orders.published=0 AND cuts.status='pending'
              AND COALESCE(json_extract(orders.data, '$.deleted'), 0)=0
              AND EXISTS (SELECT 1 FROM json_each(cuts.data, '$.members') AS member
                          WHERE json_extract(member.value, '$.id')=?)
            """, (kit_id,)).fetchall()
        affected_orders = set()
        for row in rows:
            cut = row_data(row)
            self.rebuild_draft_cut(db, cut, cut["order_quantity"], allow_empty=True)
            affected_orders.add(cut["order_id"])
        db.executemany("UPDATE orders SET revision=revision+1 WHERE id=?",
                       ((order_id,) for order_id in affected_orders))

    def save_order(self, payload):
        with self.connect(write=True) as db:
            order_id = payload.get("id")
            old = self.order_header(db, order_id) if order_id is not None else None
            if old:
                check_revision(payload.get("revision"), old["revision"])
                if old["published"]:
                    raise WorkspaceConflict("Наряд уже отправлен.")
            previous = old or {}
            model_id = payload.get("modelId", previous.get("modelId"))
            model_name = previous.get("modelName") if "modelId" not in payload else None
            if "modelId" in payload and model_id is not None:
                model = self.registry_record(db, model_id)
                if model["kind"] != "folder" or not model.get("model"):
                    raise ValueError("Выберите папку, отмеченную как изделие.")
                model_name = model["name"]
            amount = quantity(payload.get("quantity", previous.get("quantity", 1)))
            if old and (old["quantity"] != amount or old["modelId"] != model_id):
                cuts = self.cuts(db, order_id)
                if cuts and old["modelId"] != model_id:
                    raise ValueError("Чтобы изменить изделие, сначала удалите пункты раскроя этого наряда.")
                for cut in cuts:
                    self.rebuild_draft_cut(db, cut, amount)
            data = {**order_metadata(payload, old), "modelId": model_id, "modelName": model_name, "quantity": amount}
            if old is None:
                order_id = uid()
                db.execute("INSERT INTO orders VALUES (?, 1, 0, ?)", (order_id, encode(data)))
            else:
                db.execute("UPDATE orders SET revision=revision+1, data=? WHERE id=?", (encode(data), order_id))
            self.put_order_product_drawing(db, order_id, payload)
            return self.order_with_cuts(db, self.order_header(db, order_id))

    def update_order_metadata(self, payload):
        order_id = key(payload.get("id"))
        with self.connect(write=True) as db:
            order = self.order_header(db, order_id)
            check_revision(payload.get("revision"), order["revision"])
            data = order_metadata(payload, order)
            drawing_changed = self.put_order_product_drawing(db, order_id, payload)
            if drawing_changed or data != {field: order[field] for field in data}:
                raw = db.execute("SELECT data FROM orders WHERE id=?", (order_id,)).fetchone()["data"]
                db.execute("UPDATE orders SET revision=revision+1, data=? WHERE id=?",
                           (encode({**json.loads(raw), **data}), order_id))
            return self.order_with_cuts(db, self.order_header(db, order_id))

    def delete_order(self, payload):
        order_id = key(payload.get("id"))
        with self.connect(write=True) as db:
            order = self.order_header(db, order_id)
            check_revision(payload.get("revision"), order["revision"])
            active = db.execute("SELECT 1 FROM cuts WHERE order_id=? AND status='active' LIMIT 1",
                                (order_id,)).fetchone()
            if active is not None:
                raise WorkspaceConflict("Завершите открытый раскрой перед удалением наряда.")
            raw = db.execute("SELECT data FROM orders WHERE id=?", (order_id,)).fetchone()["data"]
            data = json.loads(raw)
            data["deleted"] = True
            db.execute("UPDATE orders SET revision=revision+1, data=? WHERE id=?", (encode(data), order_id))
            return {"id": order_id, "deleted": True}

    def save_cut(self, payload, verify_layout=None):
        with self.connect(write=True) as db:
            order = self.order_header(db, payload.get("orderId"))
            check_revision(payload.get("orderRevision"), order["revision"])
            cut_id = payload.get("id")
            old = self.cut_record(db, cut_id) if cut_id is not None else None
            if old is not None and old["order_id"] != order["id"]:
                raise ValueError("Эта раскладка относится к другому наряду.")
            if old is not None and old["status"] != "pending":
                raise WorkspaceConflict("После начала раскроя нельзя изменять или удалять его пункт.")
            if payload.get("action") == "remove-cut":
                if old is None:
                    raise ValueError("Выберите пункт раскроя.")
                db.execute("DELETE FROM workspaces WHERE cut_id=?", (cut_id,))
                db.execute("DELETE FROM cuts WHERE id=?", (cut_id,))
            else:
                before = old or {}
                members = self.members(db, payload.get("members", before.get("members")), ("part", "kit"))
                requested = payload.get("widthMm")
                width = before.get("widthMm") if requested is None else width_mm(requested)
                operator_width = before.get("operatorAssignedWidth")
                if operator_width and requested is None and members != before["members"]:
                    width = None
                data = {"name": name(payload.get("name", before.get("name")), "название ткани"),
                        "widthMm": width, "members": members}
                previous = self.find_workspace(db, cut_id, "design") if old else None
                same_layout = (previous and not (operator_width and requested is not None)
                               and all(before[field] == data[field] for field in ("widthMm", "members")))
                if same_layout:
                    if old["name"] != data["name"]:
                        db.execute("UPDATE cuts SET revision=revision+1, data=? WHERE id=?",
                                   (encode(cut_data(old, name=data["name"])), cut_id))
                else:
                    records = {}
                    paths = self.expand_parts(db, members, order["quantity"], active_only=True, part_records=records)
                    if not paths:
                        raise ValueError("В составе раскроя нет доступных деталей.")
                    data.update(prepared=False, released=False, partCount=paths[-1]["partNumber"],
                                partRegistryIds={number: part["id"] for number, part in records.items()})
                    workspace = None
                    if old is None:
                        cut_id = uid()
                        workspace = self.seed_kit_layout(db, members, order["quantity"], data["widthMm"], paths,
                                                         f"cut-{cut_id}.dxf", verify_layout or verify_arrangement)
                        if workspace is not None:
                            data.update(widthMm=workspace["optimization"]["nesting"]["widthMm"], prepared=True)
                        position = db.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM cuts WHERE order_id=?",
                                              (order["id"],)).fetchone()[0]
                        db.execute("INSERT INTO cuts VALUES (?, ?, ?, 1, 'pending', ?)",
                                   (cut_id, order["id"], position, encode(data)))
                    else:
                        if "operatorRevisionFloor" in old:
                            data["operatorRevisionFloor"] = old["operatorRevisionFloor"]
                        db.execute("UPDATE cuts SET revision=revision+1, data=? WHERE id=?",
                                   (encode(data), cut_id))
                        db.execute("DELETE FROM workspaces WHERE cut_id=? AND mode IN ('operator','demo')", (cut_id,))
                    if workspace is None:
                        workspace = new_workspace(paths, f"cut-{cut_id}.dxf", data["widthMm"])
                    record = self.put_workspace(db, cut_id, "design", workspace, previous)
                    self.refresh_cut_statistics(db, {"id": cut_id, **data}, "design", record)
            db.execute("UPDATE orders SET revision=revision+1 WHERE id=?", (order["id"],))
            return {**self.order_with_cuts(db, self.order_header(db, order["id"])), "cutId": cut_id}

    @staticmethod
    def find_workspace(db, cut_id, mode):
        row = db.execute("SELECT revision, cut_revision, data FROM workspaces WHERE cut_id=? AND mode=?",
                         (cut_id, mode)).fetchone()
        if row is None:
            return None
        return {"revision": row["revision"], "cutRevision": row["cut_revision"],
                "workspace": json.loads(row["data"])}

    @staticmethod
    def statistics_key(db, cut_id):
        row = db.execute("SELECT workspace_mode, cut_revision, width_mm, prepared FROM cut_statistics WHERE cut_id=?",
                         (cut_id,)).fetchone()
        return tuple(row) if row is not None else None

    @staticmethod
    def current_statistics_key(db, cut):
        row = db.execute("SELECT mode, cut_revision FROM workspaces WHERE cut_id=? AND mode IN ('design','operator') "
                         "ORDER BY mode='operator' DESC LIMIT 1", (cut["id"],)).fetchone()
        return (*row, cut["widthMm"], row["mode"] != "design" or bool(cut.get("prepared"))) if row is not None else None

    @staticmethod
    def put_cut_statistics(db, cut_id, key, metrics):
        db.execute("INSERT INTO cut_statistics (cut_id,workspace_mode,cut_revision,width_mm,prepared,metrics) VALUES (?,?,?,?,?,?) "
                   "ON CONFLICT(cut_id) DO UPDATE SET workspace_mode=excluded.workspace_mode, "
                   "cut_revision=excluded.cut_revision, width_mm=excluded.width_mm, prepared=excluded.prepared, "
                   "metrics=excluded.metrics",
                   (cut_id, *key, encode(metrics) if metrics is not None else None))

    def calculate_cut_statistics(self, cut, mode, draft, source, verified=None):
        width = cut["widthMm"]
        if (width is None or (mode == "design" and not cut.get("prepared"))
                or draft["optimization"].get("nesting", {}).get("widthMm") != width):
            return None
        if not isinstance(verified, dict):
            try:
                check_composition(draft, cut)
                verified = self.layout_metrics(draft, width)
            except (ValueError, PlotterError):
                return None
        return plan_snapshot(verified, source)

    def refresh_cut_statistics(self, db, cut, mode, record, verified=None):
        key = (mode, record["cutRevision"], cut["widthMm"], mode != "design" or bool(cut.get("prepared")))
        previous = self.statistics_key(db, cut["id"])
        if previous == key:
            return
        if self.layout_metrics is None:
            if previous is not None:
                self.put_cut_statistics(db, cut["id"], (None, None, None, None), None)
            return
        metrics = self.calculate_cut_statistics(cut, mode, record["workspace"], mode, verified)
        self.put_cut_statistics(db, cut["id"], key, metrics)

    def backfill_metrics(self):
        if self.layout_metrics is None or not self.path.is_file():
            return
        with self.connect() as db:
            cut_ids = [row["id"] for row in db.execute("SELECT cuts.id FROM cuts JOIN orders ON orders.id=cuts.order_id "
                                                       "WHERE COALESCE(json_extract(orders.data,'$.deleted'),0)=0")]
        for cut_id in cut_ids:
            try:
                with self.connect() as db:
                    cut = self.cut_record(db, cut_id)
                    key = self.current_statistics_key(db, cut)
                    if key is None or self.statistics_key(db, cut_id) == key:
                        continue
                    draft = self.find_workspace(db, cut_id, key[0])["workspace"]
                metrics = self.calculate_cut_statistics(cut, key[0], draft, "saved")
                with self.connect(write=True) as db:
                    if (self.current_statistics_key(db, self.cut_record(db, cut_id)) == key
                            and self.statistics_key(db, cut_id) != key):
                        self.put_cut_statistics(db, cut_id, key, metrics)
            except RecordNotFound:
                continue

    @staticmethod
    def clear_operator_workspaces(db, order_id):
        db.execute("DELETE FROM workspaces WHERE mode IN ('operator','demo') AND cut_id IN "
                   "(SELECT id FROM cuts WHERE order_id=?)", (order_id,))

    def put_workspace(self, db, cut_id, mode, workspace, previous):
        content = encode(workspace)
        revision = previous["revision"] + 1 if previous else 1
        # View settings and labels do not change the cutting job.
        def geometry(draft):
            return {**{field: value for field, value in draft.items() if field not in ("view", "paths")},
                    "paths": [{field: value for field, value in path.items() if field not in PART_LABEL_FIELDS}
                              for path in draft["paths"]]}
        cut_revision = (previous["cutRevision"] + (geometry(previous["workspace"]) != geometry(workspace))
                        if previous else 1)
        db.execute("INSERT INTO workspaces VALUES (?, ?, ?, ?, ?) ON CONFLICT(cut_id, mode) DO UPDATE "
                   "SET revision=excluded.revision, cut_revision=excluded.cut_revision, data=excluded.data",
                   (cut_id, mode, revision, cut_revision, content))
        return self.find_workspace(db, cut_id, mode)

    def restore_workspace_part_labels(self, db, cut, order, record):
        draft = record["workspace"]
        if not missing_part_labels(draft):
            return record
        try:
            source = self.expand_parts(db, cut["members"], order["quantity"])
        except (ValueError, RecordNotFound):
            return record
        return {**record, "workspace": restore_part_labels(draft, source, check_geometry=True)}

    def matching_workspace(self, db, cut, mode):
        if mode not in ("design", "preview", "operator", "demo"):
            raise ValueError("Неизвестное рабочее место.")
        order = self.order_header(db, cut["order_id"])
        if mode == "design" and order["published"] and (cut["released"] or cut["status"] != "pending"):
            raise WorkspaceConflict("Наряд уже отправлен оператору.")
        if mode in ("operator", "demo"):
            if not order["published"]:
                raise WorkspaceConflict("Наряд ещё не отправлен оператору.")
            if not cut["released"]:
                raise WorkspaceConflict("Конструктор обновляет раскладку. Дождитесь её отправки.")
        base = self.find_workspace(db, cut["id"], "design")
        if mode in ("design", "preview"):
            record = base
        else:
            floor = cut.get("operatorRevisionFloor", 0)
            record = self.find_workspace(db, cut["id"], mode) or {
                "revision": floor, "cutRevision": max(floor, base["cutRevision"]), "workspace": base["workspace"],
            }
        record = self.restore_workspace_part_labels(db, cut, order, record)
        fields = ("id", "number", "designation", "modelName", "productDrawing", "placedAt")
        pairs = self.cut_part_pairs(db, cut, order)
        return {**record, "order": {field: order[field] for field in fields if field in order},
                **({"partPairs": pairs} if pairs else {})}

    def workspace(self, cut_id, mode):
        with self.connect() as db:
            cut = self.cut_record(db, cut_id)
            return {**self.matching_workspace(db, cut, mode), "status": cut["status"],
                    "name": cut["name"], "widthMm": cut["widthMm"]}

    def save_workspace(self, payload, mode, verify_layout):
        with self.connect(write=True) as db:
            cut = self.cut_record(db, payload.get("cutId"))
            current = self.matching_workspace(db, cut, mode)
            check_revision(payload.get("revision"), current["revision"], mismatch_code=WORKSPACE_REVISION_CONFLICT)
            if mode == "preview" or (mode == "operator" and cut["status"] == "done"):
                raise WorkspaceConflict("Этот раскрой открыт для просмотра.")
            draft = validate_workspace(payload.get("workspace"))
            if not draft or draft["source"]["filename"] != current["workspace"]["source"]["filename"]:
                raise ValueError("Сохраните раскладку для этого пункта наряда.")
            if missing_part_labels(draft):
                draft = restore_part_labels(draft, current["workspace"]["paths"])
            width = cut["widthMm"]
            layout_width = draft["optimization"].get("nesting", {}).get("widthMm")
            if mode == "design" and width is not None and layout_width != width:
                raise ValueError("Ширина должна совпадать с указанной в пункте наряда.")
            if mode == "operator" and cut["status"] == "pending":
                raise WorkspaceConflict("Сначала откройте раскрой из наряда.")
            prepared = cut.get("prepared")
            verified = None
            if mode == "design" or (mode == "operator" and width is None):
                prepared = False
                if layout_width is not None:
                    try:
                        check_composition(draft, cut)
                        verified = verify_layout(draft, layout_width)
                        prepared = True
                    except (ValueError, PlotterError):
                        pass
                if prepared and width is None:
                    width = layout_width
                if width != cut["widthMm"] or (mode == "design" and cut["prepared"] != prepared):
                    data = cut_data(cut, widthMm=width, prepared=prepared)
                    if mode == "operator":
                        data["operatorAssignedWidth"] = True
                    db.execute("UPDATE cuts SET data=? WHERE id=?", (encode(data), cut["id"]))
            if mode == "design":
                db.execute("DELETE FROM workspaces WHERE cut_id=? AND mode IN ('operator','demo')", (cut["id"],))
            previous = self.find_workspace(db, cut["id"], mode)
            if not previous:
                previous = current
            record = self.put_workspace(db, cut["id"], mode, draft, previous)
            if mode != "demo":
                self.refresh_cut_statistics(db, {**cut, "widthMm": width, "prepared": prepared}, mode, record, verified)
            return {**record, "widthMm": width}

    def verify_cut(self, db, cut, verify_layout, pairing):
        record = self.find_workspace(db, cut["id"], "design")
        draft = record["workspace"]
        width = cut["widthMm"]
        verified = None
        try:
            check_composition(draft, cut)
            if width is not None:
                verified = verify_layout(draft, width)
        except (ValueError, PlotterError) as error:
            raise ValueError(f'{cut["name"]}: {error}') from error
        ids, pairs = pairing
        data = cut_data(cut, prepared=width is not None, released=True, partRegistryIds=ids, partPairs=pairs)
        db.execute("UPDATE cuts SET data=? WHERE id=?", (encode(data), cut["id"]))
        self.refresh_cut_statistics(db, {**cut, **data}, "design", record, verified)

    def publish_order(self, payload, verify_layout):
        with self.connect(write=True) as db:
            order = self.order_header(db, payload.get("id"))
            if order["published"]:
                return self.order_with_cuts(db, order)
            check_revision(payload.get("revision"), order["revision"])
            cuts = self.cuts(db, order["id"])
            if not cuts:
                raise ValueError("Добавьте хотя бы один пункт раскроя.")
            pairing = self.live_order_part_pairs(db, order, cuts)
            for cut in cuts:
                self.verify_cut(db, cut, verify_layout, pairing[cut["id"]])
            db.execute("UPDATE orders SET published=1, revision=revision+1 WHERE id=?", (order["id"],))
            return self.order_with_cuts(db, self.order_header(db, order["id"]))

    def publish_cut(self, payload, verify_layout):
        with self.connect(write=True) as db:
            order = self.order_header(db, payload.get("orderId"))
            check_revision(payload.get("orderRevision"), order["revision"])
            cut = self.cut_record(db, payload.get("id"))
            if cut["order_id"] != order["id"]:
                raise ValueError("Эта раскладка относится к другому наряду.")
            if not order["published"] or cut["released"] or cut["status"] != "pending":
                raise WorkspaceConflict("Этот пункт не ожидает отправки оператору.")
            pairing = self.live_order_part_pairs(db, order, self.cuts(db, order["id"]))
            self.verify_cut(db, cut, verify_layout, pairing[cut["id"]])
            db.execute("UPDATE orders SET revision=revision+1 WHERE id=?", (order["id"],))
            return self.order_with_cuts(db, self.order_header(db, order["id"]))

    def reopen_cut(self, payload):
        with self.connect(write=True) as db:
            order = self.order_header(db, payload.get("orderId"))
            check_revision(payload.get("orderRevision"), order["revision"])
            cut = self.cut_record(db, payload.get("id"))
            if cut["order_id"] != order["id"]:
                raise ValueError("Эта раскладка относится к другому наряду.")
            if not order["published"] or not cut["released"] or cut["status"] != "pending":
                raise WorkspaceConflict("Вернуть на доработку можно только отправленный пункт, раскрой которого не начат.")
            cut_id = cut["id"]
            # A stale operator or demo tab must stay stale after the designer sends the cut again.
            maximum = db.execute("SELECT MAX(MAX(revision, cut_revision)) FROM workspaces WHERE cut_id=?",
                                 (cut_id,)).fetchone()[0]
            floor = max(maximum or 0, cut.get("operatorRevisionFloor", 0)) + 1
            data = cut_data(cut, released=False, operatorRevisionFloor=floor)
            if data.pop("operatorAssignedWidth", False):
                data.update(widthMm=None, prepared=False)
            db.execute("UPDATE cuts SET revision=revision+1, data=? WHERE id=?", (encode(data), cut_id))
            db.execute("DELETE FROM workspaces WHERE cut_id=? AND mode IN ('operator','demo')", (cut_id,))
            record = self.find_workspace(db, cut_id, "design")
            self.refresh_cut_statistics(db, {**cut, **data}, "design", record)
            db.execute("UPDATE orders SET revision=revision+1 WHERE id=?", (order["id"],))
            return self.order_with_cuts(db, self.order_header(db, order["id"]))

    def reopen_order(self, payload):
        order_id = key(payload.get("id"))
        with self.connect(write=True) as db:
            order = self.order_header(db, order_id)
            check_revision(payload.get("revision"), order["revision"])
            if not order["published"]:
                raise WorkspaceConflict("Наряд уже открыт для редактирования.")
            cuts = self.cuts(db, order_id)
            if any(cut["status"] != "pending" for cut in cuts):
                raise WorkspaceConflict("Наряд нельзя вернуть в черновики после начала раскроя.")
            for cut in cuts:
                if cut.get("operatorAssignedWidth"):
                    data = cut_data(cut, widthMm=None, prepared=False)
                    data.pop("operatorAssignedWidth")
                    db.execute("UPDATE cuts SET data=? WHERE id=?", (encode(data), cut["id"]))
            self.clear_operator_workspaces(db, order_id)
            for cut in self.cuts(db, order_id):
                record = self.find_workspace(db, cut["id"], "design")
                self.refresh_cut_statistics(db, cut, "design", record)
            db.execute("UPDATE orders SET published=0, revision=revision+1 WHERE id=?", (order_id,))
            return self.order_with_cuts(db, self.order_header(db, order_id))

    def progress(self, cut_id, action, mode, revision=None):
        with self.connect(write=True) as db:
            cut = self.cut_record(db, cut_id)
            current = self.matching_workspace(db, cut, mode)
            status = cut["status"]
            if mode == "operator":
                if action == "start" and status == "pending":
                    status = "active"
                if action == "finish" and status != "done":
                    if status != "active":
                        raise WorkspaceConflict("Сначала приступите к раскрою.")
                    check_revision(revision, current["revision"])
                    status = "done"
                if status != cut["status"]:
                    db.execute("UPDATE cuts SET status=? WHERE id=?", (status, cut_id))
                    if status == "active":
                        db.execute("INSERT INTO cut_statistics (cut_id,started_at) VALUES (?,?) "
                                   "ON CONFLICT(cut_id) DO UPDATE SET started_at=excluded.started_at, finished_at=NULL",
                                   (cut_id, utc_now()))
                    else:
                        db.execute("INSERT INTO cut_statistics (cut_id,finished_at) VALUES (?,?) "
                                   "ON CONFLICT(cut_id) DO UPDATE SET finished_at=excluded.finished_at", (cut_id, utc_now()))
            elif action != "start" or mode != "demo":
                raise WorkspaceConflict("В демо-режиме ход наряда не сохраняется.")
            return {**current, "status": status, "name": cut["name"], "widthMm": cut["widthMm"],
                    "opened": cut["status"] == "pending" and status == "active"}

    def release_cut(self, cut_id, revision):
        with self.connect(write=True) as db:
            cut = self.cut_record(db, cut_id)
            current = self.matching_workspace(db, cut, "operator")
            check_revision(revision, current["revision"])
            if cut["status"] != "active":
                raise WorkspaceConflict("Этот раскрой сейчас не открыт на плоттере.")
            current = self.put_workspace(db, cut_id, "operator", current["workspace"], current)
            self.refresh_cut_statistics(db, cut, "operator", current)
            db.execute("UPDATE cuts SET status='pending' WHERE id=?", (cut_id,))
            db.execute("UPDATE cut_statistics SET started_at=NULL, finished_at=NULL WHERE cut_id=?", (cut_id,))
            return {**current, "status": "pending", "name": cut["name"], "widthMm": cut["widthMm"]}

    def backup(self, destination):
        if not self.path.is_file():
            return
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(destination)) as target:
            source.backup(target)

    def check(self):
        with self.connect() as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("База реестра содержит повреждённые записи.")


def verify_arrangement(draft, width):
    excluded = set(draft["excluded"])
    paths = [path for index, path in enumerate(draft["paths"]) if index not in excluded]
    if not paths:
        raise ValueError("Добавьте детали в раскладку.")
    settings = draft["optimization"].get("nesting", {})
    if settings.get("widthMm") != width:
        raise ValueError("Установите рабочую ширину полотна.")
    validate_placed_parts(paths, width=width, margin=settings["marginMm"], gap=settings["gapMm"])
