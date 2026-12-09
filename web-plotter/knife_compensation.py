"""Offset the commanded path of a knife with a measured lateral cutting error."""

from collections import defaultdict
from collections.abc import Mapping
from itertools import pairwise
from math import dist, floor, isfinite

from shapely import STRtree, linestrings, polygonize
from shapely.errors import GEOSException
from shapely.geometry import LineString, Polygon
from shapely.geometry.polygon import orient

from cad import MANUAL_CLOSURE_TOLERANCE_MM, repair_closed_contours
from machine import MAX_PATHS, MAX_POINTS, PlotterError, number as bounded_number


DEFAULT_SP4_COMPENSATION_MM = 1.5
MAX_SP4_OUTLINE_DEVIATION_MM = 0.60
MAX_SP4_PERIMETER_CHANGE_MM = 0.5


def sp4_compensation_from_left(left_mm):
    return {"clockwiseMm": left_mm or 0.0, "counterclockwiseMm": -left_mm or 0.0}


def validate_sp4_compensation(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise PlotterError("Укажите автоматическую поправку SP4 или две поправки по направлению реза.")
    clockwise = bounded_number(value.get("clockwiseMm"), "Поправка SP4 по часовой, мм", -5, 5)
    counterclockwise = bounded_number(value.get("counterclockwiseMm"), "Поправка SP4 против часовой, мм", -5, 5)
    return {"clockwiseMm": clockwise or 0.0, "counterclockwiseMm": counterclockwise or 0.0}


def _perimeter_error(index):
    return PlotterError(f"Контур {index + 1}: периметр может состоять из открытых фрагментов. "
                        "Соедините фрагменты периметра и замкните контур в редакторе 2D.")


def _joint(point, buckets):
    # Use the same small gap the CAD repair tool recognizes. Snapping here
    # is only for detecting unresolved fragments. The job is never modified.
    tolerance = MANUAL_CLOSURE_TOLERANCE_MM
    x, y = (floor(axis / tolerance) for axis in point)
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for previous in buckets.get((x + dx, y + dy), ()):
                if dist(point, previous) <= tolerance:
                    return previous
    vertex = tuple(point)
    buckets[x, y].append(vertex)
    return vertex


def validate_perimeter_directions(paths):
    """Reject fragmented perimeters before route optimization or page splitting."""
    if all(path.get("closed") or path.get("notch") for path in paths):
        return
    # Nesting imports the cut planner, which also uses this module.
    from nesting import annotate_notches

    marked = annotate_notches(paths)
    candidates = [index for index, path in enumerate(marked) if not path.get("closed") and not path.get("notch")]
    if not candidates:
        return
    open_paths = [paths[index] for index in candidates]
    repaired = repair_closed_contours(open_paths, bridge_small_gaps=True)
    for path, sources in zip(repaired.paths, repaired.sources):
        if path.get("closed"):
            raise _perimeter_error(candidates[sources[0]])

    groups = defaultdict(list)
    outlines = defaultdict(list)
    for index in candidates:
        path = paths[index]
        number = path.get("partNumber")
        # A known part can have edges on different CAD layers. Anonymous
        # drawing strokes only provide evidence within their own layer.
        groups[number, None if number else path.get("layer", "0")].append(index)
    for path in paths:
        number = path.get("partNumber")
        if number and (number, None) in groups and path.get("closed") and not path.get("notch"):
            outline = Polygon(path["points"])
            if outline.is_valid:
                outlines[number].append(outline)

    for (number, _), indices in groups.items():
        if len(indices) < 2:
            continue
        containers = STRtree(outlines[number]) if outlines[number] else None
        buckets = defaultdict(list)
        exterior_ends = {}
        edges = {}
        for index in indices:
            points = paths[index]["points"]
            first, last = _joint(points[0], buckets), _joint(points[-1], buckets)
            vertices = [first, *map(tuple, points[1:-1]), last]
            for a, b in pairwise(vertices):
                if a != b:
                    edges.setdefault((min(a, b), max(a, b)), index)
            if number and (containers is None or not len(
                containers.query(LineString(vertices), predicate="covered_by")
            )):
                # Linked exterior fragments of a numbered part may be freely
                # reversed as open strokes. Keep this ambiguous job off the machine.
                for end in {first, last}:
                    if end in exterior_ends:
                        raise _perimeter_error(exterior_ends[end])
                    exterior_ends[end] = index
        # Duplicated or branching edges need not form an unambiguous CAD
        # repair. A polygonal face still proves the open paths contain a ring.
        if edges:
            faces = polygonize(linestrings(list(edges)))
            if not faces.is_empty:
                a, b = faces.geoms[0].exterior.coords[:2]
                raise _perimeter_error(edges[min(a, b), max(a, b)])


def _entry_vertices(boundary, vertices, left_mm):
    x, y = vertices[0]
    previous = next((a, b) for a, b in reversed(vertices) if (a, b) != (x, y))
    following = next((a, b) for a, b in vertices if (a, b) != (x, y))
    incoming, outgoing = dist(previous, (x, y)), dist(following, (x, y))
    nx1, ny1 = (previous[1] - y) / incoming, (x - previous[0]) / incoming
    nx2, ny2 = (y - following[1]) / outgoing, (following[0] - x) / outgoing
    # Intersection of the two directed, shifted edges at the original entry.
    denominator = 1 + nx1 * nx2 + ny1 * ny2
    target = ((x + left_mm * (nx1 + nx2) / denominator, y + left_mm * (ny1 + ny2) / denominator)
              if denominator > 1e-12 else (x, y))
    coords = list(boundary.coords)[:-1]
    start = min(range(len(coords)), key=lambda index: dist(coords[index], target))
    if dist(coords[start], target) > 1e-7:
        # GEOS may discard a collinear entry vertex. Put it back on its
        # shifted segment so moving the entry does not add another cut edge.
        for i, (ax, ay) in enumerate(coords):
            bx, by = coords[(i + 1) % len(coords)]
            dx, dy = bx - ax, by - ay
            tx, ty = target[0] - ax, target[1] - ay
            along = tx * dx + ty * dy
            if 0 < along < dx * dx + dy * dy and abs(tx * dy - ty * dx) <= 1e-7 * dist((ax, ay), (bx, by)):
                fraction = along / (dx * dx + dy * dy)
                start = i + 1
                coords.insert(start, (ax + fraction * dx, ay + fraction * dy))
                break
    return [list(point) for point in coords[start:] + coords[:start]]


def _has_small_outline_change(polygon, restored):
    if abs(polygon.length - restored.length) > MAX_SP4_PERIMETER_CHANGE_MM:
        return False
    before, after = polygon.exterior, restored.exterior
    return (before.buffer(MAX_SP4_OUTLINE_DEVIATION_MM).covers(after)
            and after.buffer(MAX_SP4_OUTLINE_DEVIATION_MM).covers(before))


def _offset_ring(vertices, clockwise_mm, counterclockwise_mm, number):
    if len(vertices) < 3 or any(
        not isinstance(point, (list, tuple)) or len(point) != 2
        or any(type(value) not in (int, float) or not isfinite(value) for value in point)
        for point in vertices
    ):
        raise PlotterError(f"Контур {number}: для поправки ножа нужны конечные координаты X и Y.")

    polygon = Polygon(vertices)
    if polygon.is_empty or not polygon.is_valid or polygon.area == 0:
        raise PlotterError(f"Контур {number}: для поправки ножа нужен простой замкнутый контур без наложений.")

    ccw = polygon.exterior.is_ccw
    distance = counterclockwise_mm if ccw else clockwise_mm
    if not distance:
        return vertices
    left_mm = -distance if ccw else distance
    shifted = polygon.buffer(distance, join_style="mitre")
    if shifted.is_empty or shifted.geom_type != "Polygon" or shifted.interiors or not shifted.is_valid:
        raise PlotterError(f"Контур {number}: поправка ножа убирает контур, делит его или создаёт отверстие.")

    # Round-trip the offset to bound the change to the part, including shallow
    # facets in sampled curves. A folded edge can disappear within the same
    # narrow band, so also bound changes in perimeter length.
    restored = shifted.buffer(-distance, join_style="mitre")
    if (restored.is_empty or restored.geom_type != "Polygon" or restored.interiors or not restored.is_valid
            or (polygon.symmetric_difference(restored).area > polygon.length * 1e-6
                and not _has_small_outline_change(polygon, restored))):
        raise PlotterError(f"Контур {number}: поправка ножа искажает узкий участок или острый угол.")

    boundary = orient(shifted, sign=1 if ccw else -1).exterior
    points = _entry_vertices(boundary, vertices, left_mm)
    if tuple(vertices[0]) == tuple(vertices[-1]):
        points.append(points[0].copy())
    return points


def compensate_closed_paths(paths, left_mm=0, *, sp4_compensation=None):
    """Compensate each ring using its authored traversal direction.

    A signed radial pair takes precedence over the legacy leftward distance.
    Positive radial values expand a ring. Open strokes retain design coordinates.
    """
    if sp4_compensation is None:
        if type(left_mm) not in (float, int) or not isfinite(left_mm):
            raise PlotterError("Поправка ножа должна быть конечным числом в миллиметрах.")
        sp4_compensation = sp4_compensation_from_left(left_mm)
    else:
        sp4_compensation = validate_sp4_compensation(sp4_compensation)
    clockwise = sp4_compensation["clockwiseMm"]
    counterclockwise = sp4_compensation["counterclockwiseMm"]
    if not (clockwise or counterclockwise):
        return paths if isinstance(paths, list) else list(paths)
    if len(paths) > MAX_PATHS:
        raise PlotterError(f"Для поправки ножа допустимо не более {MAX_PATHS} контуров.")

    result = []
    source_count = output_count = 0
    for number, path in enumerate(paths, 1):
        vertices = path.get("points") if isinstance(path, Mapping) else None
        if not isinstance(vertices, (list, tuple)):
            raise PlotterError(f"Контур {number}: ожидается список точек.")
        source_count += len(vertices)
        if source_count > MAX_POINTS:
            raise PlotterError(f"Контур {number}: исходное задание превышает предел {MAX_POINTS} точек.")
        if path.get("closed") and not path.get("notch"):
            try:
                shifted = _offset_ring(vertices, clockwise, counterclockwise, number)
            except GEOSException as error:
                raise PlotterError(f"Контур {number}: не удалось построить поправку ножа.") from error
            if shifted is not vertices:
                path = {**path, "points": shifted}
                vertices = shifted
        output_count += len(vertices)
        if output_count > MAX_POINTS:
            raise PlotterError(f"Контур {number}: поправка ножа превышает предел {MAX_POINTS} точек.")
        result.append(path)
    return result
