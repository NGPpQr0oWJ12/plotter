import { mountCadShortcuts } from "/designer-shortcuts.js";
import { mountCadDeveloperPicker } from "/cad-developers.js";
import { confirmAction } from "/confirm-action.js";
import { CAD_CLIPBOARD_PREFIX, CAD_PARTS_TYPE, copyCadSelection, readCadSelection, insertionOffsets } from "/designer-transfer.js";

const EPSILON = 1e-8;
const CAD_POINT_EPSILON = 0.001;
const CONTOUR_ENDPOINT_TOLERANCE_MM = 0.02;
const CONTOUR_EXACT_ENDPOINT_TOLERANCE_MM = 0.000001;
const MAX_COORDINATE = 1e9;
const MIN_VIEW_SCALE = 0.00001;
const MAX_VIEW_SCALE = 10_000_000;
const VIEW_ROUNDING_PX = .125;
const NATIVE_CANVAS_LIMIT_PX = 2 ** 18;
const CURVE_STROKE_TOLERANCE_PX = .2;
const SPLINE_TOLERANCE_MM = .01;
const SPLINE_TOLERANCE_PX = .35;
const MAX_SPLINE_REFINEMENT_POINTS = 16_384;
const MAX_GROUP_DEPTH = 32;
const MAX_CAD_ENTITIES = 50_000;
const MAX_CAD_POINTS = 250_000;
const MAX_ARRAY_COPIES = 1000;
const CAD_SELECTED_COLOR = "#1688de";
const CAD_SAVED_PART_COLOR = "#22613f";
const CAD_PAIR_COLORS = ["#155ca0", "#843894", "#a14d16", "#08736e", "#ad365c", "#545ac0"];
const CAD_PAIR_COLOR = "#7842a6";
const CAD_TRANSFORM_COLOR = "#6941b5";
const CAD_SNAP_COLOR = "#0869a7";
const CAD_NOTCH_COLOR = "#e45a08";
const CAD_REFERENCE_COLOR = "#777";
const CAD_REFERENCE_DASH = [6, 4];
const CANVAS_LAYERS = { guides: "Направляющие", cut: "Линии реза", notches: "Насечки", text: "Текст" };
const GEOMETRY_LAYERS = ["guides", "cut", "notches"];
const MAX_ANNOTATIONS = 2000;
export const PART_COMMENT_LIMIT = 4002;
const PART_STAMP = { width: 740, gap: 40, frameInset: 40 };
const REPAIR_DIAGNOSTICS = {
  branch: ["Развилка", "Снимите выделение с лишней ветви через Shift + щелчок и повторите восстановление."],
  gap: ["Разрыв контура", "Проверьте отмеченные концы и исправьте контур вручную."],
  intersection: ["Самопересечение", "Поправьте вершины у пересечения. Малую петлю можно убрать щелчком ластика по выступу."],
  overlap: ["Наложенные рёбра", "Проверьте рёбра через Alt + щелчок. Оставьте одно из совпадающих рёбер и повторите восстановление."],
};
const LEGACY_DEFAULT_UNITS_WARNING = "В чертеже не заданы единицы. Одна единица принята за 1 мм.";
const LEGACY_IMPORT_ISSUE = "Повреждение отмечено при импорте. Точная причина в этом чертеже не сохранена.";
const IMPORT_DOUBLED_LINE = "Замкнутый контур из двух совпадающих рёбер сохранён как открытый отрезок.";
const IMPORT_ANNOTATIONS = { DIMENSION: "Размеры", SOLID: "Заливки", TEXT: "Надписи", MTEXT: "Многострочные надписи",
  HATCH: "Штриховки", LEADER: "Выноски", MLEADER: "Мультивыноски", IMAGE: "Изображения" };
const DEG = Math.PI / 180;
const isArcMeasure = tool => tool === "measure-radius" || tool === "measure-arc";
const isMeasure = tool => tool === "measure" || isArcMeasure(tool);
const ROTATION_SNAP_STEP = 45;
const ARC_CONTOUR_SNAP_PX = 13;
const ARC_CUES = {
  symmetry: { color: "#a12679", label: "Симметрия от угла" },
  double: { color: "#a12679", label: "Касание двух сторон" },
  tangent: { color: "#087e83", label: "Касание контура" },
  semicircle: { color: "#6145a5", label: "Полукруг" },
};
const add = (a, b) => [a[0] + b[0], a[1] + b[1]];
const sub = (a, b) => [a[0] - b[0], a[1] - b[1]];
const mul = (p, k) => [p[0] * k, p[1] * k];
const dot = (a, b) => a[0] * b[0] + a[1] * b[1];
const cross = (a, b) => a[0] * b[1] - a[1] * b[0];
const norm = p => Math.hypot(...p);
const distance = (a, b) => norm(sub(a, b));

function isMicroSegment(a, b) {
  const precision = CONTOUR_EXACT_ENDPOINT_TOLERANCE_MM;
  const length = distance(a, b);
  if (length > 3 * precision) return false;
  const grid = value => Math.round(Number(value.toFixed(6)) / precision);
  const steps = Math.abs(grid(a[0]) - grid(b[0])) + Math.abs(grid(a[1]) - grid(b[1]));
  return length <= precision || steps <= 1;
}

function* microEdges(item) {
  if (item.type === "line") {
    if (isMicroSegment(item.start, item.end)) yield JSON.stringify([item.start, item.end]);
  } else if (item.type === "polyline") {
    const points = item.points;
    for (let i = 0; i < points.length - Number(!item.closed); i++) {
      const a = points[i], b = points[(i + 1) % points.length];
      if (!item.bulges?.[i] && isMicroSegment(a, b)) yield JSON.stringify([a, b]);
    }
  }
}

function createsMicroSegment(entities, originals) {
  for (const item of entities) {
    const original = originals.get(item.id);
    if (original === item || !["line", "polyline"].includes(item.type)) continue;
    let existing;
    for (const key of microEdges(item)) {
      existing ??= new Set(original ? microEdges(original) : []);
      if (!existing.has(key)) return true;
    }
  }
  return false;
}

// Match designer_cad._micro_segment_ids before hit testing, snapping and group selection.
function microSegmentIds(entities) {
  const parents = new Set(entities.map(item => item.parentId).filter(Boolean));
  const ignored = new Set();
  for (const item of entities) {
    if (item.notch || parents.has(item.id)) continue;
    let a, b;
    if (item.type === "line") {
      a = item.start;
      b = item.end;
    } else if (item.type === "polyline" && !item.closed && item.points.length === 2 && !item.bulges?.some(Boolean)) {
      [a, b] = item.points;
    } else continue;
    if (isMicroSegment(a, b)) ignored.add(item.id);
  }
  return ignored;
}

const mix = (a, b, t) => add(a, mul(sub(b, a), t));
const angle = p => Math.atan2(p[1], p[0]) / DEG;
const positiveAngle = degrees => ((degrees % 360) + 360) % 360;
const radial = (degrees, radius) => [radius * Math.cos(degrees * DEG), radius * Math.sin(degrees * DEG)];
const format = value => String(Number(value.toFixed(3)));
const formatLength = value => value === 0 || value >= .01 ? `${format(value)} мм`
  : value >= .0001 ? `${format(value * 1e3)} мкм` : `${format(value * 1e6)} нм`;
const numberFrom = input => input.value.trim() ? Number(input.value.trim().replace(",", ".")) : NaN;
const maxViewScaleAt = ([x, y]) => Math.min(MAX_VIEW_SCALE,
  VIEW_ROUNDING_PX / (Math.max(1, Math.abs(x), Math.abs(y)) * Number.EPSILON));
const clampViewScale = (value, point) => Math.min(maxViewScaleAt(point), Math.max(MIN_VIEW_SCALE, value));

function arcThrough(a, b, c) {
  const u = sub(b, a);
  const v = sub(c, a);
  const determinant = 2 * cross(u, v);
  if (Math.abs(determinant) < EPSILON) return null;
  const center = add(a, [
    (dot(u, u) * v[1] - dot(v, v) * u[1]) / determinant,
    (u[0] * dot(v, v) - v[0] * dot(u, u)) / determinant,
  ]);
  const startAngle = angle(sub(a, center));
  const span = positiveAngle(angle(sub(c, center)) - startAngle);
  const sweep = positiveAngle(angle(sub(b, center)) - startAngle) <= span ? span : span - 360;
  return { center, radius: distance(a, center), startAngle, sweep };
}

function arcPoint(entity, fraction) {
  if (entity.start && entity.end) {
    if (fraction === 0) return entity.start;
    if (fraction === 1) return entity.end;
    const reverse = fraction > .5;
    const start = reverse ? entity.end : entity.start;
    const end = reverse ? entity.start : entity.end;
    const portion = reverse ? 1 - fraction : fraction;
    const half = entity.sweep * DEG / (reverse ? -2 : 2);
    // Evaluate from the chord to avoid subtracting the distant center of a shallow arc.
    const factor = Math.sin(portion * half) / Math.sin(half);
    const turn = (portion - 1) * half;
    const [x, y] = sub(end, start);
    const cosine = factor * Math.cos(turn);
    const sine = factor * Math.sin(turn);
    return add(start, [x * cosine - y * sine, x * sine + y * cosine]);
  }
  return add(entity.center, radial(entity.startAngle + fraction * entity.sweep, entity.radius));
}

function ellipsePoint(entity, fraction) {
  const parameter = entity.startAngle + fraction * entity.sweep;
  const axis = entity.axis;
  const coefficients = radial(parameter, 1);
  return add(entity.center, add(mul(axis, coefficients[0]), mul([-axis[1], axis[0]], coefficients[1] * entity.ratio)));
}

function splinePoints(entity, tolerance = SPLINE_TOLERANCE_MM, limit = Infinity) {
  const depth = tolerance < SPLINE_TOLERANCE_MM ? 16 : 12;
  if (entity.fitPoints?.length) {
    const points = entity.fitPoints;
    const count = points.length;
    const at = i => points[entity.closed ? (i + count) % count : Math.max(0, Math.min(count - 1, i))];
    const result = [points[0]];
    for (let i = 0; i < count - Number(!entity.closed); i++) {
      const a = at(i - 1);
      const b = at(i);
      const c = at(i + 1);
      const d = at(i + 2);
      const chord = sub(c, b);
      let start = mul(sub(c, a), .5);
      let end = mul(sub(d, b), .5);
      if (entity.fitMethod === "centripetal") {
        const previous = Math.sqrt(distance(a, b));
        const middle = Math.sqrt(norm(chord));
        const following = Math.sqrt(distance(c, d));
        if (middle <= EPSILON) continue;
        start = previous ? add(sub(mul(sub(b, a), middle / previous), mul(sub(c, a), middle / (previous + middle))), chord) : chord;
        end = following ? add(sub(chord, mul(sub(d, b), middle / (middle + following))), mul(sub(d, c), middle / following)) : chord;
      }
      const quadratic = sub(mul(chord, 3), add(mul(start, 2), end));
      const cubic = sub(add(start, end), mul(chord, 2));
      const evaluate = t => add(b, mul(add(start, mul(add(quadratic, mul(cubic, t)), t)), t));
      if (!sampleSplineSpan(result, evaluate, 0, 1, b, c, tolerance, limit, depth)) return null;
    }
    return result;
  }
  const { controlPoints: points = [], knots = [], weights = [], degree } = entity;
  const count = points.length;
  if (!degree || count <= degree || knots.length !== count + degree + 1) return points;
  const evaluate = (span, at) => {
    const homogeneous = Array.from({ length: degree + 1 }, (_, k) => {
      const i = span - degree + k;
      const weight = weights[i] ?? 1;
      return [...mul(points[i], weight), weight];
    });
    for (let r = 1; r <= degree; r++) {
      for (let j = degree; j >= r; j--) {
        const i = span - degree + j;
        const interval = knots[i + degree + 1 - r] - knots[i];
        const alpha = interval ? (at - knots[i]) / interval : 0;
        homogeneous[j] = homogeneous[j].map((value, k) => value * alpha + homogeneous[j - 1][k] * (1 - alpha));
      }
    }
    const [x, y, weight] = homogeneous[degree];
    return [x / weight, y / weight];
  };
  const result = [];
  for (let span = degree; span < count; span++) {
    const left = knots[span];
    const right = knots[span + 1];
    if (right <= left) continue;
    const at = value => evaluate(span, value);
    const start = result.at(-1) || at(left);
    if (!result.length) result.push(start);
    if (!sampleSplineSpan(result, at, left, right, start, at(right), tolerance, limit, depth)) return null;
  }
  if (entity.closed && result.length && distance(result[0], result.at(-1)) > EPSILON) {
    if (result.length >= limit) return null;
    result.push(result[0]);
  }
  return result;
}

function sampleSplineSpan(result, evaluate, left, right, start, end, tolerance, limit, depth) {
  if (result.length >= limit) return false;
  const step = (right - left) / 4;
  const samples = [evaluate(left + step), evaluate(left + 2 * step), evaluate(right - step)];
  if (depth > 0 && samples.some(point => distance(point, projectToSegment(point, start, end)) > tolerance)) {
    const middle = (left + right) / 2;
    return sampleSplineSpan(result, evaluate, left, middle, start, samples[1], tolerance, limit, depth - 1)
      && sampleSplineSpan(result, evaluate, middle, right, samples[1], end, tolerance, limit, depth - 1);
  }
  result.push(end);
  return true;
}

function bulgeArc(start, end, bulge) {
  const chord = sub(end, start);
  if (norm(chord) < EPSILON || Math.abs(bulge) < EPSILON) return null;
  const center = add(mix(start, end, .5), mul([-chord[1], chord[0]], (1 - bulge ** 2) / (4 * bulge)));
  return { start, end, center, radius: distance(start, center), startAngle: angle(sub(start, center)), sweep: 4 * Math.atan(bulge) / DEG };
}

function sampleArc(entity, sample) {
  const steps = Math.max(8, Math.ceil(Math.abs(entity.sweep) / 5));
  return Array.from({ length: steps + 1 }, (_, i) => sample(entity, i / steps));
}

function arcMeasurement(arc, point) {
  const { center, radius, startAngle = 0, sweep = 360 } = arc;
  const curve = { type: "arc", center, radius, startAngle, sweep };
  return { arc: curve, length: radius * Math.abs(sweep) * DEG,
    points: [arcPoint(curve, 0), arcPoint(curve, 1)], labelPoint: point };
}

function samples(entity) {
  switch (entity.type) {
    case "point": return [entity.point];
    case "line": return [entity.start, entity.end];
    case "circle": return sampleArc({ ...entity, startAngle: 0, sweep: 360 }, arcPoint);
    case "arc": return sampleArc(entity, arcPoint);
    case "ellipse": return sampleArc(entity, ellipsePoint);
    case "spline": return splinePoints(entity);
    case "polyline": {
      const { points, bulges = [], closed } = entity;
      const result = [];
      for (let i = 0; i < points.length - Number(!closed); i++) {
        const arc = bulges[i] && bulgeArc(points[i], points[(i + 1) % points.length], bulges[i]);
        if (arc) result.push(...sampleArc(arc, arcPoint).slice(0, -1));
        else result.push(points[i]);
      }
      if (points.length) result.push(closed ? points[0] : points.at(-1));
      return result;
    }
    default: return [];
  }
}

function curveBounds(entity, path) {
  if (entity.type === "polyline" && entity.bulges) {
    const bounds = geometryBounds(path);
    for (let index = 0; index < entity.points.length - Number(!entity.closed); index++) {
      const { arc } = polylineEdge(entity, index);
      if (!arc) continue;
      const limits = curveBounds({ type: "arc", ...arc }, [arcPoint(arc, 0), arcPoint(arc, 1)]);
      bounds[0] = Math.min(bounds[0], limits[0]);
      bounds[1] = Math.min(bounds[1], limits[1]);
      bounds[2] = Math.max(bounds[2], limits[2]);
      bounds[3] = Math.max(bounds[3], limits[3]);
    }
    return bounds;
  }
  if (entity.type === "circle") {
    const [x, y] = entity.center;
    const r = entity.radius;
    return [x - r, y - r, x + r, y + r];
  }
  if (entity.type === "arc") {
    const span = Math.abs(entity.sweep);
    const extremes = [0, 90, 180, 270]
      .map(degrees => positiveAngle(Math.sign(entity.sweep) * (degrees - entity.startAngle)))
      .filter(progress => progress <= span)
      .map(progress => arcPoint(entity, progress / span));
    return geometryBounds([path[0], path.at(-1), ...extremes]);
  }
  if (entity.type === "ellipse") {
    const [a, b] = entity.axis;
    const xExtremum = angle([a, -b * entity.ratio]);
    const yExtremum = angle([b, a * entity.ratio]);
    const extremes = [xExtremum, xExtremum + 180, yExtremum, yExtremum + 180]
      .map(degrees => positiveAngle(Math.sign(entity.sweep) * (degrees - entity.startAngle)))
      .filter(progress => progress <= Math.abs(entity.sweep))
      .map(progress => ellipsePoint(entity, progress / Math.abs(entity.sweep)));
    return geometryBounds([path[0], path.at(-1), ...extremes]);
  }
  return geometryBounds(path);
}

function polylineEdge(entity, index) {
  const start = entity.points[index];
  const end = entity.points[(index + 1) % entity.points.length];
  const bulge = entity.bulges?.[index];
  return { start, end, arc: bulge ? bulgeArc(start, end, bulge) : null };
}

function contactEdge(contact) {
  if (!contact) return null;
  const { entity, edge } = contact;
  if (entity.type === "line") return entity;
  if (entity.type === "polyline" && Number.isInteger(edge) && edge >= 0 && edge < entity.points.length - Number(!entity.closed)) {
    return polylineEdge(entity, edge);
  }
  return null;
}

function symmetricArcEndpoint(startContact, candidateContact, tolerance) {
  const source = contactEdge(startContact);
  const target = contactEdge(candidateContact);
  if (!source || !target || source.arc || target.arc) return null;
  if (startContact.entity === candidateContact.entity) {
    if (startContact.entity.type !== "polyline") return null;
    const separation = Math.abs(startContact.edge - candidateContact.edge);
    if (separation !== 1 && !(startContact.entity.closed && separation === startContact.entity.points.length - 1)) return null;
  }
  const a = sub(source.end, source.start);
  const b = sub(target.end, target.start);
  const sourceLength = norm(a);
  const targetLength = norm(b);
  if (sourceLength <= EPSILON || targetLength <= EPSILON || Math.abs(cross(a, b)) <= EPSILON * sourceLength * targetLength) return null;
  for (const corner of [source.start, source.end]) {
    const fromStart = distance(corner, target.start) <= tolerance;
    if (!fromStart && distance(corner, target.end) > tolerance) continue;
    const along = distance(corner, startContact.point);
    if (along <= CAD_POINT_EPSILON || along > targetLength + EPSILON) continue;
    const from = fromStart ? target.start : target.end;
    const to = fromStart ? target.end : target.start;
    return { point: mix(from, to, Math.min(1, along / targetLength)), corner };
  }
  return null;
}

function arcFromBulge(start, end, height) {
  const chord = sub(end, start);
  const half = norm(chord) / 2;
  if (half <= EPSILON || !Number.isFinite(height) || Math.abs(height) <= EPSILON) return null;
  const offset = (height - half * (half / height)) / 2;
  const normal = mul([-chord[1], chord[0]], 1 / (2 * half));
  const center = add(mix(start, end, .5), mul(normal, offset));
  const radius = Math.hypot(half, offset);
  const startAngle = angle(sub(mul(chord, -.5), mul(normal, offset)));
  const sweep = -4 * Math.atan2(height, half) / DEG;
  if (!(radius <= MAX_COORDINATE) || !center.every(value => Math.abs(value) <= MAX_COORDINATE)
      || Math.abs(sweep) < 1e-9 || Math.abs(sweep) >= 360) return null;
  return { center, radius, startAngle, sweep };
}

function arcContactTangent(contact, point) {
  if (!contact || distance(contact.point, point) > CAD_POINT_EPSILON) return null;
  const { entity } = contact;
  const edge = contactEdge(contact);
  if (edge && !edge.arc) return sub(edge.end, edge.start);
  if (entity.type === "ellipse") {
    const [cosine, sine] = snapConic(entity).local(point);
    const [a, b] = entity.axis;
    return add(mul(entity.axis, -sine), mul([-b, a], cosine * entity.ratio));
  }
  if (edge?.arc || entity.type === "circle" || entity.type === "arc") {
    const [x, y] = sub(point, (edge?.arc || entity).center);
    return [-y, x];
  }
  return null;
}

function arcBulgeInferences(start, end, startContact, endContact) {
  const chord = sub(end, start);
  const length = norm(chord);
  if (length <= CAD_POINT_EPSILON) return [];
  const half = length / 2;
  const direction = mul(chord, 1 / length);
  // The center is on the chord bisector. Its radius to either contact is normal to the contour there.
  const centerOffset = (contact, point, side) => {
    const tangent = arcContactTangent(contact, point);
    if (!tangent) return null;
    const normal = cross(direction, tangent);
    return Math.abs(normal) > EPSILON * norm(tangent) ? side * half * dot(direction, tangent) / normal : null;
  };
  const a = centerOffset(startContact, start, -1);
  const b = centerOffset(endContact, end, 1);
  const candidates = [];
  const include = (height, kind) => {
    const tolerance = Math.min(CAD_POINT_EPSILON, EPSILON * Math.max(1, Math.abs(height)));
    if (!arcFromBulge(start, end, height) || candidates.some(candidate => Math.abs(candidate.height - height) <= tolerance)) return;
    candidates.push({ height, kind });
  };
  const includeTangents = (offset, kind) => {
    // Use the larger root first, and derive the other without subtracting nearly equal numbers.
    const major = offset + (offset < 0 ? -1 : 1) * Math.hypot(half, offset);
    include(major, kind);
    include(-half * (half / major), kind);
  };
  const centerTolerance = Math.min(CAD_POINT_EPSILON, EPSILON * Math.max(1, length));
  if (a != null && b != null && Math.abs(a - b) <= centerTolerance) {
    includeTangents((a + b) / 2, "double");
  } else {
    if (a != null) includeTangents(a, "tangent");
    if (b != null) includeTangents(b, "tangent");
  }
  include(half, "semicircle");
  include(-half, "semicircle");
  return candidates;
}

function geometryBounds(points) {
  const bounds = [Infinity, Infinity, -Infinity, -Infinity];
  for (const [x, y] of points) {
    bounds[0] = Math.min(bounds[0], x);
    bounds[1] = Math.min(bounds[1], y);
    bounds[2] = Math.max(bounds[2], x);
    bounds[3] = Math.max(bounds[3], y);
  }
  return bounds;
}

function controls(entity) {
  switch (entity.type) {
    case "point": return [entity.point];
    case "line": return [entity.start, entity.end];
    case "circle": return [entity.center, add(entity.center, [entity.radius, 0])];
    case "arc": return [arcPoint(entity, 0), arcPoint(entity, .5), arcPoint(entity, 1)];
    case "polyline": return entity.points;
    case "spline": return entity.fitPoints ?? entity.controlPoints ?? [];
    case "ellipse": {
      const [a, b] = entity.axis;
      return [entity.center, add(entity.center, entity.axis), add(entity.center, mul([-b, a], entity.ratio))];
    }
    default: return [];
  }
}

function pathMidpoint(points, start = 0, end = points.length - 1) {
  if (end <= start) return null;
  let length = 0;
  for (let index = start; index < end; index++) length += distance(points[index], points[index + 1]);
  if (length <= EPSILON) return null;
  let remaining = length / 2;
  for (let index = start; index < end; index++) {
    const segment = distance(points[index], points[index + 1]);
    if (segment > 0 && remaining <= segment) return mix(points[index], points[index + 1], remaining / segment);
    remaining -= segment;
  }
  return points[end];
}

function ellipseArcMidpoint(entity) {
  const range = Math.abs(entity.sweep);
  const start = entity.startAngle;
  const speed = degrees => Math.hypot(Math.sin(degrees * DEG), entity.ratio * Math.cos(degrees * DEG));
  const count = Math.max(32, Math.ceil(range * 4));
  const step = entity.sweep / count;
  const lengths = [0];
  for (let index = 0; index < count; index++) {
    const angle = start + index * step;
    const area = (speed(angle) + 4 * speed(angle + step / 2) + speed(angle + step)) / 6;
    lengths.push(lengths[index] + area);
  }
  const target = lengths.at(-1) / 2;
  const index = lengths.findIndex(length => length >= target);
  const fraction = (target - lengths[index - 1]) / (lengths[index] - lengths[index - 1]);
  return ellipsePoint(entity, (index - 1 + fraction) / count);
}

function snapPoints(entity, path) {
  const nodes = (points, type = "Узел") => points.filter(Boolean).map(point => ({ point, type }));
  const midpoints = points => nodes(points, "Середина");
  const quadrants = points => nodes(points, "Квадрант");
  switch (entity.type) {
    case "line": return [...nodes(controls(entity)), ...midpoints([mix(entity.start, entity.end, .5)])];
    case "circle": return [...quadrants([0, 90, 180, 270].map(a => add(entity.center, radial(a, entity.radius)))),
      ...nodes([entity.center])];
    case "arc": {
      const span = Math.abs(entity.sweep);
      const axial = [0, 90, 180, 270].map(degrees => positiveAngle(Math.sign(entity.sweep) * (degrees - entity.startAngle)))
        .filter(progress => progress > EPSILON && progress < span - EPSILON);
      return [...midpoints([arcPoint(entity, .5)]), ...quadrants(axial.map(progress => arcPoint(entity, progress / span))),
        ...nodes([arcPoint(entity, 0), arcPoint(entity, 1), entity.center])];
    }
    case "polyline": {
      const vertices = isUnifiedContour(entity)
        ? (entity.closed ? [] : [entity.points[0], entity.points.at(-1)]) : entity.points;
      const points = nodes(vertices);
      for (let i = 0; i < entity.points.length - Number(!entity.closed); i++) {
        const { start, end, arc } = polylineEdge(entity, i);
        if (distance(start, end) > EPSILON) points.push({ point: arc ? arcPoint(arc, .5) : mix(start, end, .5), type: "Середина" });
      }
      return points;
    }
    case "spline": {
      const middles = [pathMidpoint(path)];
      if (entity.fitPoints?.length) {
        let start = 0;
        // The adaptive sampler ends each fit span at the original fit-point object.
        for (const point of [...entity.fitPoints.slice(1), ...(entity.closed ? entity.fitPoints.slice(0, 1) : [])]) {
          const end = path.indexOf(point, start + 1);
          if (end === -1) continue;
          middles.push(pathMidpoint(path, start, end));
          start = end;
        }
      }
      return [...nodes(entity.fitPoints ?? [path[0], path.at(-1)]), ...midpoints(middles)];
    }
    case "ellipse": {
      const span = Math.abs(entity.sweep);
      const [a, b] = entity.axis;
      const xExtreme = angle([a, -b * entity.ratio]);
      const yExtreme = angle([b, a * entity.ratio]);
      const axes = [0, 90, 180, 270, xExtreme, xExtreme + 180, yExtreme, yExtreme + 180];
      const candidates = axes.map(degrees => positiveAngle(Math.sign(entity.sweep) * (degrees - entity.startAngle)))
        .filter(progress => progress <= span + EPSILON).map(progress => ellipsePoint(entity, progress / span));
      if (span < 360 - EPSILON) {
        return [...midpoints([ellipseArcMidpoint(entity), ellipsePoint(entity, .5)]), ...quadrants(candidates),
          ...nodes([ellipsePoint(entity, 0), ellipsePoint(entity, 1), entity.center])];
      }
      return [...midpoints(candidates), ...nodes([entity.center])];
    }
    default: return nodes(controls(entity));
  }
}

function setGrip(entity, index, point) {
  switch (entity.type) {
    case "point": return { ...entity, point };
    case "line": {
      const fixed = index ? entity.start : entity.end;
      return distance(point, fixed) < EPSILON ? entity : { ...entity, [index ? "end" : "start"]: point };
    }
    case "circle": {
      const radius = distance(entity.center, point);
      if (index && radius < EPSILON) return entity;
      return index ? { ...entity, radius } : { ...entity, center: point };
    }
    case "arc": {
      const points = controls(entity);
      points[index] = point;
      const arc = arcThrough(...points);
      return arc ? { ...entity, ...arc } : entity;
    }
    case "polyline":
    case "spline": {
      const key = entity.type === "polyline" ? "points" : entity.fitPoints ? "fitPoints" : "controlPoints";
      if (key !== "controlPoints") {
        const vertices = entity[key];
        const previous = index > 0 ? vertices[index - 1] : entity.closed ? vertices.at(-1) : null;
        const next = index < vertices.length - 1 ? vertices[index + 1] : entity.closed ? vertices[0] : null;
        if ((previous && distance(previous, point) < EPSILON) || (next && distance(next, point) < EPSILON)) return entity;
      }
      return { ...entity, [key]: entity[key].map((p, i) => i === index ? point : p) };
    }
    case "ellipse": {
      const axis = sub(point, entity.center);
      if (!index) return { ...entity, center: point };
      if (norm(axis) < EPSILON) return entity;
      if (index === 1) return { ...entity, axis };
      return { ...entity, ratio: Math.min(1, Math.max(EPSILON, Math.abs(cross(entity.axis, axis)) / dot(entity.axis, entity.axis))) };
    }
    default: return entity;
  }
}

function transform(entity, point, reflected) {
  const next = { ...entity };
  for (const field of ["start", "end", "center", "point"]) if (entity[field]) next[field] = point(entity[field]);
  for (const field of ["points", "fitPoints", "controlPoints"]) if (entity[field]) next[field] = entity[field].map(point);
  if (entity.type === "arc") next.startAngle = angle(sub(point(arcPoint(entity, 0)), next.center));
  if (entity.type === "ellipse") {
    next.axis = sub(point(add(entity.center, entity.axis)), next.center);
    if (reflected) next.startAngle = -entity.startAngle;
  }
  if (reflected && entity.sweep != null) next.sweep = -entity.sweep;
  if (reflected && entity.bulges) next.bulges = entity.bulges.map(bulge => -bulge);
  return next;
}

function linkedGroups(entities) {
  const index = new Map(entities.map(entity => [entity.id, entity]));
  const groups = new Map();
  for (const entity of entities) {
    const path = (index.get(entity.parentId) || entity).groupPath;
    if (path?.[0] !== "Лекала 3D" || !path[1]) continue;
    if (!groups.has(path[1])) groups.set(path[1], []);
    groups.get(path[1]).push(entity);
  }
  return groups;
}

function linkedFrame(group) {
  const points = group.find(entity => entity.layer === "Линия шва" && entity.reference && entity.closed)?.points;
  const first = points?.[0], next = first && points.find(p => norm(sub(p, first)) > EPSILON);
  return next ? [...first, Math.atan2(next[1] - first[1], next[0] - first[0])] : null;
}

function frameMap(source, target) {
  const delta = target[2] - source[2], c = Math.cos(delta), s = Math.sin(delta);
  return ([px, py]) => {
    const x = px - source[0], y = py - source[1];
    return [target[0] + x*c - y*s, target[1] + x*s + y*c];
  };
}

function linkedRoles(group) {
  const counts = new Map();
  return group.map(entity => {
    const role = JSON.stringify([entity.type, entity.layer, !!entity.notch, !!entity.reference]);
    const i = counts.get(role) || 0;
    counts.set(role, i + 1);
    return role + i;
  });
}

function canonicalCadValue(value) {
  if (typeof value === "number") return Math.round(value * 1e6) / 1e6;
  if (Array.isArray(value)) return value.map(canonicalCadValue);
  if (value && typeof value === "object") return Object.fromEntries(Object.keys(value).sort()
    .map(key => [key, canonicalCadValue(value[key])]));
  return value;
}

async function linkedHash(group, frame) {
  if (!frame) return null;
  const normalize = frameMap(frame, [0, 0, 0]);
  const roles = linkedRoles(group), lookup = new Map(group.map((entity, i) => [entity.id, roles[i]]));
  const records = group.map((entity, i) => {
    const record = transform(entity, normalize);
    record.id = roles[i];
    if (record.parentId) record.parentId = lookup.get(record.parentId) || record.parentId;
    return record;
  }).sort((a,b) => a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(canonicalCadValue(records))));
  return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, "0")).join("");
}

function projectToSegment(point, a, b) {
  const vector = sub(b, a);
  const squared = dot(vector, vector);
  return squared ? mix(a, b, Math.max(0, Math.min(1, dot(sub(point, a), vector) / squared))) : a;
}

function within(point, box) {
  return point[0] >= box[0] && point[1] >= box[1] && point[0] <= box[2] && point[1] <= box[3];
}

function intersection(a, b, c, d) {
  const along = sub(b, a);
  const across = sub(d, c);
  const delta = sub(c, a);
  const determinant = cross(along, across);
  if (Math.abs(determinant) < EPSILON) return null;
  const t = cross(delta, across) / determinant;
  const u = cross(delta, along) / determinant;
  return t >= 0 && t <= 1 && u >= 0 && u <= 1 ? mix(a, b, t) : null;
}

function snapConic(entity) {
  const ellipse = entity.type === "ellipse";
  const u = ellipse ? entity.axis : [entity.radius, 0];
  const v = mul([-u[1], u[0]], ellipse ? entity.ratio : 1);
  const local = point => {
    const offset = sub(point, entity.center);
    return [dot(offset, u) / dot(u, u), dot(offset, v) / dot(v, v)];
  };
  const includes = point => {
    if (entity.type === "circle") return true;
    const span = Math.abs(entity.sweep);
    const progress = positiveAngle(Math.sign(entity.sweep) * (angle(local(point)) - entity.startAngle));
    return progress <= span + EPSILON || progress >= 360 - EPSILON;
  };
  return { entity, local, includes, circle: !ellipse };
}

function snapCrossings(first, second) {
  if (!first.curve && !second.curve) {
    const point = intersection(first.a, first.b, second.a, second.b);
    return point ? [point] : [];
  }
  if (first.curve && second.curve) {
    if (!first.curve.circle || !second.curve.circle) return [];
    const { center: a, radius: r } = first.curve.entity;
    const { center: b, radius: q } = second.curve.entity;
    const between = sub(b, a);
    const span = norm(between);
    if (span < EPSILON || span > r + q + EPSILON || span < Math.abs(r - q) - EPSILON) return [];
    const along = (span ** 2 + r ** 2 - q ** 2) / (2 * span);
    const foot = add(a, mul(between, along / span));
    const offset = Math.sqrt(Math.max(0, r ** 2 - along ** 2));
    const normal = mul([-between[1], between[0]], offset / span);
    return [add(foot, normal), sub(foot, normal)].filter(point => first.curve.includes(point) && second.curve.includes(point));
  }
  const { a, b } = first.curve ? second : first;
  const curve = first.curve || second.curve;
  const start = curve.local(a);
  const vector = sub(curve.local(b), start);
  const squared = dot(vector, vector);
  if (!squared) return [];
  const fraction = -dot(start, vector) / squared;
  const closest = add(start, mul(vector, fraction));
  const difference = 1 - dot(closest, closest);
  if (difference < -EPSILON) return [];
  if (difference < 0 && (norm(closest) - 1) * distance(mix(a, b, fraction), curve.entity.center) > CAD_POINT_EPSILON) return [];
  const spread = Math.sqrt(Math.max(0, difference) / squared);
  return (spread ? [fraction - spread, fraction + spread] : [fraction]).filter(t => t >= -EPSILON && t <= 1 + EPSILON)
    .map(t => mix(a, b, Math.max(0, Math.min(1, t)))).filter(curve.includes);
}

function crossingSpans(entity, path, bounds) {
  const line = (a, b) => ({ a, b, bounds: geometryBounds([a, b]) });
  const curve = (shape, limits) => ({ curve: snapConic(shape), bounds: limits });
  if (["circle", "arc", "ellipse"].includes(entity.type)) return [curve(entity, bounds)];
  if (entity.type === "polyline") {
    return Array.from({ length: entity.points.length - Number(!entity.closed) }, (_, index) => {
      const { start, end, arc } = polylineEdge(entity, index);
      if (!arc) return line(start, end);
      const shape = { type: "arc", ...arc };
      return curve(shape, curveBounds(shape, [start, end]));
    });
  }
  return path.slice(1).map((point, index) => line(path[index], point));
}

function marqueeSides([left, bottom, right, top]) {
  const corners = [[left, bottom], [right, bottom], [right, top], [left, top]];
  return corners.map((a, i) => ({ a, b: corners[(i + 1) % corners.length] }));
}

function enclosed(path, box, sides) {
  if (!path.length) return false;
  if (!sides) return path.every(point => within(point, box));
  if (path.some(point => within(point, box))) return true;
  return path.some((point, i) => i && sides.some(({ a, b }) => intersection(path[i - 1], point, a, b)));
}

function boundsInside([left, bottom, right, top], box) {
  return left >= box[0] && bottom >= box[1] && right <= box[2] && top <= box[3];
}

function boundsOverlap([left, bottom, right, top], box) {
  return right >= box[0] && top >= box[1] && left <= box[2] && bottom <= box[3];
}

function edgeInMarquee(edge, box, sides) {
  if (boundsInside(edge.bounds, box)) return true;
  if (!sides || !boundsOverlap(edge.bounds, box)) return false;
  const start = edge.a ?? edge.curve.entity.start;
  const end = edge.b ?? edge.curve.entity.end;
  return within(start, box) || within(end, box) || sides.some(side => snapCrossings(side, edge).length > 0);
}

const CREATE = {
  point: { label: "Вспомогательная точка", points: ["Положение точки"] },
  line: { label: "Отрезок", points: ["Начальная точка", "Конечная точка"] },
  polyline: { label: "Полилиния", points: ["Начальная точка", "Следующая вершина"] },
  circle: { label: "Окружность", points: ["Центр окружности", "Точка на окружности"] },
  arc: { label: "Дуга", points: ["Начало дуги", "Конец дуги", "Изгиб"] },
  "arc-three": { label: "Дуга по трём точкам", points: ["Начало дуги", "Точка на дуге", "Конец дуги"] },
  spline: { label: "Сплайн по точкам", points: ["Начальная точка", "Следующая точка сплайна"] },
};
const FIGURES = {
  rectangle: { label: "Прямоугольник", points: ["Первый угол", "Противоположный угол"] },
  square: { label: "Квадрат", points: ["Первый угол", "Противоположный угол"] },
  triangle: { label: "Треугольник", points: ["Первая вершина", "Вторая вершина", "Третья вершина"] },
  polygon: { label: "Правильный многоугольник", points: ["Центр многоугольника", "Вершина"] },
  ellipse: { label: "Эллипс", points: ["Центр эллипса", "Конец первой оси", "Точка для второй полуоси"] },
};
const DRAW = { ...CREATE, ...FIGURES };
const hasDrawingMode = key => key !== "point" && Object.hasOwn(DRAW, key);
const DIRECT_DISTANCE_LABELS = {
  line: "Длина", polyline: "Длина сегмента", circle: "Радиус", spline: "Расстояние до точки",
  triangle: "Расстояние до вершины", polygon: "Радиус",
  move: "Смещение", measure: "Расстояние",
};
const RECTANGLE_SIDES = ["A", "B"];
const TOOL_PARAMETERS = {
  polygon: ["Правильный многоугольник", "Количество сторон", "Начать построение", "6"],
  notch: ["Надсечка", "Глубина, мм", "Выбрать кромку", "5"],
  "notch-series": ["Серия надсечек", "Глубина, мм", "Выбрать кромку", "5"],
  "notch-edit": ["Изменить надсечку", "Глубина, мм", "Изменить глубину"],
  "notch-depth-all": ["Глубина выделенных надсечек", "Глубина, мм", "Применить"],
  fillet: ["Сопряжение", "Радиус, мм", "Скруглить"],
  scale: ["Масштабирование", "", "Применить"],
  "insert-points": ["Добавить несколько точек", "Число точек на выбранном участке", "Добавить точки"],
};
const MAX_INSERT_POINTS = 100;
const EDIT = {
  move: { label: "Перенести", points: ["Базовая точка", "Новая точка"] },
  rotate: { label: "Повернуть", points: ["Центр поворота", "Исходное направление", "Новое направление"] },
  scale: { label: "Масштабировать" },
  mirror: { label: "Отразить", points: ["Начало оси", "Конец оси"] },
  notch: { label: "Надсечка", points: ["Точка на контуре"] },
  "notch-series": { label: "Серия надсечек", points: ["Точка на контуре"] },
  "notch-edit": { label: "Изменить надсечку", points: ["Точка на контуре"] },
};
const OBJECT_TRANSFORMS = new Set(["move", "rotate", "scale", "mirror"]);
const MIRROR_MODES = { points: "По двум точкам", edge: "По ребру", vertical: "Вертикаль", horizontal: "Горизонталь" };
const MIRROR_AXIS_WARNING = { points: "Укажите две разные точки оси.", edge: "Наведите на прямое ребро для отражения." };
const ENTITY_NAMES = { ...Object.fromEntries(Object.entries(DRAW).map(([key, value]) => [key, value.label])) };

const CAD_ICONS = {
  back: '<path d="m14 6-6 6 6 6M8 12h12"/>',
  select: '<use href="#i-cursor"/>',
  point: '<path d="M12 3v5m0 8v5M3 12h5m8 0h5"/><circle cx="12" cy="12" r="2"/>',
  rectangle: '<rect x="3" y="6" width="18" height="12"/>',
  square: '<rect x="5" y="5" width="14" height="14"/>',
  triangle: '<path d="m12 4 9 15H3Z"/>',
  polygon: '<path d="m12 3 8 5v8l-8 5-8-5V8Z"/>',
  ellipse: '<ellipse cx="12" cy="12" rx="9" ry="5" transform="rotate(-25 12 12)"/>',
  line: '<path d="M6 18 18 6"/><rect x="3" y="17" width="4" height="4"/><rect x="17" y="3" width="4" height="4"/>',
  polyline: '<path d="m4 17 5-9 5 5 6-7"/><circle cx="4" cy="17" r="1.5"/><circle cx="9" cy="8" r="1.5"/><circle cx="14" cy="13" r="1.5"/><circle cx="20" cy="6" r="1.5"/>',
  circle: '<circle cx="12" cy="12" r="8"/><path d="M10 12h4m-2-2v4"/>',
  arc: '<path d="M4 16a8 8 0 0 1 16 0"/><path d="M3 16h2m14 0h2M12 7v2"/>',
  "arc-three": '<path d="M4 17a8 8 0 0 1 16 0"/><circle cx="4" cy="17" r="1.5"/><circle cx="12" cy="9" r="1.5"/><circle cx="20" cy="17" r="1.5"/>',
  spline: '<path d="M3 16c5 0 3-9 8-9s3 9 10 9"/><circle cx="3" cy="16" r="1"/><circle cx="11" cy="7" r="1"/><circle cx="21" cy="16" r="1"/>',
  move: '<path d="M12 3v18M3 12h18M9 6l3-3 3 3M9 18l3 3 3-3M6 9l-3 3 3 3m12-6 3 3-3 3"/>',
  rotate: '<use href="#i-turn-cw"/>',
  pan: '<path d="M7 13V7a1.5 1.5 0 0 1 3 0v4-6a1.5 1.5 0 0 1 3 0v6-5a1.5 1.5 0 0 1 3 0v6-3a1.5 1.5 0 0 1 3 0v6a6 6 0 0 1-6 6h-1a4 4 0 0 1-3-1.3l-4.3-4.4a1.5 1.5 0 0 1 2.1-2.1l.2.2Z"/>',
  grain: '<path d="M12 3v18M8 7l4-4 4 4m-8 10 4 4 4-4"/>',
  fabric: '<path d="m3 6 5-2 8 2 5-2v14l-5 2-8-2-5 2V6Zm5-2v14m8-12v14M3 11l5-2 8 2 5-2M3 15l5-2 8 2 5-2"/>',
  rename: '<path d="m4 16 12-12 4 4L8 20H4v-4ZM13 7l4 4"/>',
  scale: '<path d="M13 4h7v7m0-7-8 8"/><rect x="4" y="12" width="8" height="8" rx="1"/>',
  mirror: '<path d="M12 3v18M9 5 3 18h6Zm6 0 6 13h-6Z"/>',
  join: '<path d="M12 9V5H5a2 2 0 0 0-2 2v4a2 2 0 0 0 2 2h7m0-2h7a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2h-7v-4M8 12h8"/>',
  "close-outline": '<path d="m4 18 5-7h6l5-5"/><circle cx="4" cy="18" r="1.5"/><circle cx="20" cy="6" r="1.5"/>',
  "split-outline": '<path d="m4 18 5-7h1m4 0h1l5-5"/><circle cx="4" cy="18" r="1.5"/><circle cx="20" cy="6" r="1.5"/>',
  ungroup: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/><path d="m10 14 4-4M12 7h3v3m-6 4v3h3"/>',
  offset: '<path d="M5 20V5h15M9 20V9h11m-5 6h5m-2-2 2 2-2 2"/>',
  fillet: '<path d="M4 20v-8a8 8 0 0 1 8-8h8"/><path d="m13 13-5-5m3 0H8v3"/>',
  notch: '<path d="M3 17h7l2-5 2 5h7m-9-9V4m-2 2 2 2 2-2"/>',
  slit: '<path d="M4 17h5m6 0h5m-8 0 4-12"/><circle cx="11" cy="19" r="2"/>',
  "notch-series": '<path d="M3 17h18M6 17v-6m6 6v-6m6 6v-6M3 6h18"/>',
  "notch-edit": '<path d="M3 18h18m-9 0V8M4 6h16m-3-3 3 3-3 3M7 3 4 6l3 3"/>',
  "notch-convert": '<path d="m3 11 5-5m1 8h6m-2-2 2 2-2 2m3 3h5m-2 0v-8"/>',
  "notch-depth-all": '<path d="M3 19h13m-11 0v-7m5 7v-7m5 7v-7m5 0v7m-2-5 2-2 2 2m-4 3 2 2 2-2M3 8h13"/>',
  erase: '<path d="m4 13 9-9a2 2 0 0 1 3 0l4 4a2 2 0 0 1 0 3l-9 9H8l-4-4a2 2 0 0 1 0-3Zm4-4 8 8m-5 3h10"/>',
  undo: '<use href="#i-undo"/>',
  redo: '<use href="#i-redo"/>',
  fit: '<use href="#i-fit"/>',
  measure: '<use href="#i-ruler"/>',
  "measure-radius": '<circle cx="12" cy="12" r="8"/><path d="m12 12 5.66-5.66m-4.42.65 4.42-.65-.65 4.42"/><circle cx="12" cy="12" r="1"/>',
  "measure-arc": '<path d="M3 17a9 9 0 0 1 18 0M3 11v6l5-3m8 0 5 3v-6M6 20h12"/>',
  "annotation-text": '<path d="M5 7V5h14v2M12 5v14m-3 0h6"/>',
  "annotation-leader": '<path d="m4 19 8-9h8M4 19l1-5m-1 5 5-1m4-12V4h6v2m-3-2v4"/>',
  "pair-parts": '<path d="M4 16c2-8 8-11 16-7M4 16l.5-4M4 16l4 1M20 9l-4 1m4-1-1-4"/>',
  tools: '<use href="#i-sliders"/>',
  "saved-parts": '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M14 5v14m3-10h1m-1 4h1"/>',
  repair: '<path d="m3 9 3-3 3 3m-3-3v6a5 5 0 0 0 5 5h2m8-2-3 3-3-3m3 3v-6a5 5 0 0 0-5-5h-2"/>',
  reference: '<path d="M4 5h6m4 0h6M20 9v6m0 4h-6m-4 0H4m0-4V9"/>',
  shortcuts: '<path d="m9 3-.5 2.2-2 .9-2-.8-1.5 2.6 1.6 1.5v2.3L3 13.2l1.5 2.6 2-.8 2 .9L9 18h3l.5-2.1 2-.9 2 .8 1.5-2.6-1.6-1.5V9.4L18 7.9l-1.5-2.6-2 .8-2-.9L12 3Z" transform="translate(1 1)"/><circle cx="11.5" cy="11.5" r="2.5"/>',
};

function cadIcon(key) {
  return `<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">${CAD_ICONS[key]}</svg>`;
}

function iconButton(key, label, mode = "action", title = label) {
  const pressed = mode === "tool" ? ` aria-pressed="${key === "select"}"` : "";
  return `<button type="button" class="button cad-icon-button" data-${mode}="${key}" aria-label="${label}" title="${title}"${pressed}>${cadIcon(key)}</button>`;
}

function toolButtons(tools) {
  return Object.entries(tools).map(([key, { label }]) => iconButton(key, label, "tool")).join("");
}

let cadEditorSequence = 0;

const markup = `
  <div class="cad-header">
    <div class="cad-document">
      <button type="button" class="button" data-action="back">${cadIcon("back")}К реестру</button>
      <label class="cad-name"><span class="visually-hidden">Название чертежа</span><input data-field="name" maxlength="120"></label>
      <div class="cad-main-developer" data-view="drawing-developer" hidden>
        <label data-view="drawing-developer-label">Разработчик</label>
        <input type="text" data-field="drawing-developer" maxlength="255" autocomplete="off">
      </div>
    </div>
    <div class="cad-actions" role="group" aria-label="Чертёж">
      <div class="cad-import">
        <button type="button" class="button" data-action="import">Импорт DXF / DWG</button>
        <select data-field="placement" aria-label="Расположение при импорте" title="Куда добавить объекты">
          <option value="right">Справа</option>
          <option value="left">Слева</option>
          <option value="above">Сверху</option>
          <option value="below">Снизу</option>
        </select>
        <input type="file" data-field="file" accept=".dxf,.dwg" multiple hidden>
      </div>
      <button type="button" class="button" data-action="save">Сохранить чертёж</button>
      <button type="button" class="button primary" data-action="part">Сохранить деталь</button>
    </div>
  </div>
  <div class="cad-work">
    <div class="cad-tools" role="group" aria-label="Инструменты чертежа">
      <div class="cad-tool-group" role="group" aria-label="Построение">
        <span class="cad-tool-caption" aria-hidden="true">Построение</span>
        ${iconButton("select", "Выбор", "tool")}
        ${toolButtons(CREATE)}
      </div>
      <div class="cad-tool-group" role="group" aria-label="Фигуры">
        <span class="cad-tool-caption">Фигуры</span>
        ${toolButtons(FIGURES)}
      </div>
      <div class="cad-tool-group" role="group" aria-label="Правка">
        <span class="cad-tool-caption" aria-hidden="true">Правка</span>
        ${toolButtons(Object.fromEntries(Object.entries(EDIT).filter(([key]) => !key.startsWith("notch"))))}
        ${iconButton("offset", "Припуск", "tool")}
        ${iconButton("fillet", "Сопряжение", "action", "Скруглить угол заданным радиусом")}
        ${iconButton("erase", "Ластик", "tool")}
        <div class="cad-group-actions">
          <button type="button" class="button cad-icon-button cad-group-button" data-action="join" aria-label="Соединить в группу" title="Создать группу из выделения. При выборе ребра в группу войдёт весь его объект.">${cadIcon("join")}</button>
          <button type="button" class="button cad-icon-button cad-group-button" data-action="ungroup" aria-label="Разъединить" title="Разъединить выбранные группы на текущем уровне" hidden>${cadIcon("ungroup")}</button>
        </div>
        ${iconButton("close-outline", "Соединить")}
      </div>
      <div class="cad-tool-group" role="group" aria-label="Надсечки">
        <span class="cad-tool-caption">Надсечки</span>
        ${toolButtons(Object.fromEntries(Object.entries(EDIT).filter(([key]) => key.startsWith("notch"))))}
        ${iconButton("notch-convert", "Преобразовать линии в надсечки", "action", "Преобразовать выделенные прямые отрезки в надсечки")}
        ${iconButton("notch-depth-all", "Изменить глубину надсечек", "action", "Задать глубину выделенным надсечкам")}
      </div>
      <div class="cad-tool-group" role="group" aria-label="История и вид">
        <span class="cad-tool-caption" aria-hidden="true">История и вид</span>
        ${iconButton("undo", "Отменить", "action", "Отменить (Ctrl+Z)")}
        ${iconButton("redo", "Повторить", "action", "Повторить (Ctrl+Y или Ctrl+Shift+Z)")}
        ${iconButton("fit", "Вписать", "action", "Показать чертёж целиком")}
        ${iconButton("measure", "Измерить расстояние", "tool")}
        ${iconButton("measure-radius", "Измерить радиус", "tool")}
        ${iconButton("measure-arc", "Измерить длину дуги", "tool")}
        ${iconButton("annotation-text", "Надпись", "tool", "Добавить текстовую надпись")}
        ${iconButton("annotation-leader", "Выноска", "tool", "Добавить выноску со стрелкой")}
        ${iconButton("pair-parts", "Связать детали", "tool")}
      </div>
    </div>
    <div class="cad-view">
      <canvas tabindex="0" aria-label="Графическое поле чертежа"></canvas>
      <div class="cad-context-menu" data-view="context-menu" role="menu" aria-label="Команды чертежа" hidden></div>
      <section class="cad-pair-tools" data-view="pair-tools" aria-label="Связать детали" hidden>
        <p data-view="pair-status" role="status"></p>
        <p class="cad-pair-target" data-view="pair-target" hidden></p>
        <div class="cad-pair-candidates" data-view="pair-candidates" hidden></div>
        <details data-view="pair-links" hidden>
          <summary></summary>
          <ul></ul>
        </details>
        <button type="button" class="button cad-remove-pair" data-action="remove-pair" hidden>Удалить связь</button>
        <button type="button" class="button" data-action="stop-pairing">Выйти из инструмента</button>
      </section>
      <div class="cad-canvas-toolbar">
        <div class="cad-group-status" data-view="group-status" hidden>
          <span data-view="group-label"></span>
          <button type="button" class="button" data-action="exit-group">Выйти из группы</button>
        </div>
        <div class="cad-canvas-controls">
          <div class="cad-canvas-panel">
            <div class="cad-canvas-filters" role="group" aria-label="Отображение чертежа">
              ${Object.entries(CANVAS_LAYERS).map(([key, label]) =>
                `<button type="button" data-canvas-filter="${key}" aria-pressed="true">${label}</button>`).join("")}
            </div>
            <div class="cad-grid-status" data-view="scale"></div>
          </div>
          <details class="cad-warnings" data-view="warnings" hidden>
            <summary></summary><ul></ul>
          </details>
        </div>
      </div>
      <output class="cad-distance" data-view="distance-entry" hidden><span data-view="distance-value"></span><kbd data-view="distance-key">Enter</kbd><span class="cad-distance-hint" data-view="distance-hint" hidden></span></output>
      <div class="cad-message" data-view="message" role="status" hidden></div>
      <aside class="cad-message cad-repair-diagnostics" data-view="repair-diagnostics" aria-label="Проверка контура" hidden>
        <div role="status">
          <strong data-view="repair-diagnostic-title"></strong>
          <p data-view="repair-diagnostic-help"></p>
          <p data-view="repair-diagnostic-result" hidden></p>
        </div>
        <div class="cad-warning-actions">
          <button class="button cad-warning-action" type="button" data-action="show-repair-location">Показать место</button>
          <button class="button cad-warning-action" type="button" data-action="fix-repair-location" disabled>Исправить</button>
          <button class="button cad-warning-action" type="button" data-action="fix-all-repair-locations" disabled>Исправить всё</button>
          <button class="button cad-warning-action" type="button" data-action="close-repair-diagnostics">Закрыть</button>
        </div>
      </aside>
      <div class="cad-preview-actions" data-view="notch-preview" hidden>
        <button class="button primary" type="button" data-action="apply-notches">Добавить надсечки</button>
        <button class="button" type="button" data-action="cancel-notches">Отмена</button>
      </div>
      <div class="cad-annotation-editor" data-view="annotation-editor" role="group" hidden>
        <h2 data-view="annotation-title"></h2>
        <form data-form="annotation">
          <label>Текст<textarea data-field="annotation" maxlength="2000" rows="3" required></textarea></label>
          <div class="cad-annotation-actions">
            <button type="button" class="button" data-action="cancel-annotation">Отмена</button>
            <button type="submit" class="button primary">Применить</button>
          </div>
        </form>
      </div>
      <div class="cad-stamp-viewport" data-view="part-stamp-viewport" hidden>
        <div class="cad-part-sheet" data-view="part-sheet" style="--cad-frame-inset:${PART_STAMP.frameInset}px">
          <aside class="cad-part-stamp" data-view="part-stamp" aria-label="Основная надпись детали"
            style="width:${PART_STAMP.width}px">
            <label class="cad-stamp-cell cad-stamp-wide">Комментарий<textarea data-field="part-comments" maxlength="${PART_COMMENT_LIMIT}" rows="2"></textarea></label>
            <label class="cad-stamp-cell cad-stamp-wide cad-stamp-private">Личный комментарий конструктора<textarea data-field="part-designer-comments" maxlength="2000" rows="2"></textarea></label>
            <div class="cad-stamp-cell cad-stamp-wide">Наименование детали<div class="cad-stamp-name" data-view="part-name"></div></div>
            <div class="cad-stamp-cell cad-stamp-wide" data-view="part-pairs" hidden>Парные детали<div class="cad-stamp-pairs" data-view="part-pairs-names"></div></div>
            <div class="cad-stamp-cell cad-stamp-developer">
              <label data-view="part-developer-label">Разработчик</label>
              <input type="text" data-field="part-developer" maxlength="255" autocomplete="off">
            </div>
            <div class="cad-stamp-cell">Дата<output data-view="part-date" aria-label="Дата составления"></output></div>
          </aside>
        </div>
      </div>
    </div>
  </div>
  <div class="cad-footer">
      <div class="cad-command" data-view="context" hidden>
        <div class="cad-command-fields cad-mirror-controls" data-view="mirror-controls" role="group" aria-label="Ось отражения" hidden>
          ${Object.entries(MIRROR_MODES).map(([mode, label]) => `<button type="button" class="button" data-action="mirror-${mode}" aria-pressed="false">${label}</button>`).join("")}
          <button type="button" class="button" data-action="mirror-cancel">Отмена</button>
        </div>
        <span class="cad-tool-step" data-view="tool-step" role="status" hidden></span>
        <div class="cad-command-fields" data-view="measurements" hidden>
          <button class="button" type="button" data-action="remove-measurement">Убрать последнее</button>
          <button class="button" type="button" data-action="clear-measurements">Очистить измерения</button>
        </div>
        <div class="cad-command-fields" data-view="annotation-actions" role="group" aria-label="Выбранная надпись" hidden>
          <button class="button" type="button" data-action="edit-annotation">Изменить текст</button>
          <button class="button" type="button" data-action="move-annotation">Переместить</button>
          <button class="button" type="button" data-action="delete-annotation">Удалить надпись</button>
        </div>
        <div class="cad-finish" data-view="erase" hidden>
          <button class="button primary" type="button" data-action="erase-selection">Удалить выбранное</button>
        </div>
        <div class="cad-finish" data-view="finish" hidden>
          <button class="button" type="button" data-action="finish">Завершить</button>
          <button class="button" type="button" data-action="close">Замкнуть</button>
        </div>
      </div>
    <div class="cad-selection-status" data-view="selection-summary" hidden><span class="cad-selection-description" data-view="selection"></span></div>
    <div class="cad-action-grid">
      <div class="cad-selection-actions" data-view="selection-tools" hidden>
        <button class="button cad-action-repair" type="button" data-action="repair-part" hidden>${cadIcon("repair")}<span>Восстановить деталь</span></button>
        <button class="button" type="button" data-action="simplify" title="Убрать лишние вершины с отклонением до 0,02 мм" hidden>${cadIcon("polyline")}<span>Упростить контур</span></button>
        <button class="button cad-action-reference" type="button" data-action="reference" hidden>${cadIcon("reference")}<span></span></button>
      </div>
      <div class="cad-settings">
        <button type="button" class="button" data-action="linked-pattern" hidden>Лекало 3D</button>
        <button type="button" class="button cad-action-tools" data-action="tools" aria-expanded="false">${cadIcon("tools")}<span>Привязки</span></button>
        <div class="cad-snaps" data-view="tools-panel" role="group" aria-label="Привязки" hidden>
          <strong>Привязки</strong>
          <label class="cad-checkbox" title="Привязка к узлам и серединам рёбер"><input type="checkbox" data-field="objects" checked> Узлы</label>
          <label class="cad-checkbox" title="Привязка к пересечениям"><input type="checkbox" data-field="crossings" checked> Пересечения</label>
          <label class="cad-checkbox" title="Привязка к ближайшей точке ребра. При удержании Shift ребро также может задать точку на оси."><input type="checkbox" data-field="edges" checked> Рёбра</label>
          <label class="cad-checkbox" title="Перпендикуляр к прямому ребру от последней точки"><input type="checkbox" data-field="perpendicular" checked> Перпендикуляр</label>
          <label class="cad-checkbox" title="Наведите на узел, ребро или кривую, чтобы продолжить построение по направляющей. От последней точки направляющая появляется автоматически."><input type="checkbox" data-field="tracking" checked> Направляющие</label>
          <label class="cad-checkbox" title="Округлять координаты до шага видимой сетки"><input type="checkbox" data-field="grid"> Сетка</label>
          <label class="cad-checkbox" title="Ограничить следующую точку горизонталью или вертикалью. Shift удерживает текущую ось до отпускания."><input type="checkbox" data-field="ortho"> Орто</label>
          <small>Метки при указании точки</small>
        </div>
        <button type="button" class="button cad-action-shortcuts" data-action="shortcuts">${cadIcon("shortcuts")}<span>Горячие клавиши</span></button>
      </div>
    </div>
  </div>
  <dialog class="plotter-dialog cad-parameter-dialog" data-view="linked-pattern" aria-label="Связь лекала с 3D">
    <header class="drawing-dialog-heading"><h2>Лекало 3D</h2></header>
    <form data-form="linked-pattern">
      <div class="drawing-dialog-body">
        <label>Лекало <select name="panel"></select></label>
        <p data-view="linked-status" role="status"></p>
        <label>Название <input name="panelName" maxlength="120" required></label>
        <label>Количество <input name="quantity" type="number" min="1" max="999" step="1" required></label>
        <label>Сторона <select name="side"><option value="">Общая</option><option value="left">Левая</option><option value="right">Правая</option></select></label>
        <label>Направление <select name="direction"><option value="free">Свободное</option><option value="grain">По долевой</option><option value="nap">По ворсу</option></select></label>
        <label>Припуск детали, мм <input name="allowance" type="number" min="0" max="1000" step="any" placeholder="Общий припуск"></label>
      </div>
      <footer class="drawing-dialog-actions">
        <button type="button" class="button" name="closeDialog">Закрыть</button>
        <button type="button" class="button" name="replace" hidden>Заменить правки 2D геометрией из 3D</button>
        <button type="submit" class="button primary">Сохранить свойства</button>
      </footer>
    </form>
  </dialog>
  <dialog class="plotter-dialog cad-parameter-dialog" data-view="parameters">
    <header class="drawing-dialog-heading"><h2 data-view="parameter-title"></h2></header>
    <form data-form="option" novalidate>
      <div class="drawing-dialog-body cad-parameter-fields">
        <label><span data-view="option-label"></span><input data-field="option" inputmode="decimal" required></label>
        <div class="cad-command-fields" data-view="notch-series" hidden>
          <label>Расположение<select data-field="notch-scope"><option value="edge">На выбранном ребре</option><option value="contour">По всему замкнутому контуру</option></select></label>
          <label>Количество<input data-field="notch-count" type="number" min="1" max="100" value="3" required></label>
        </div>
        <label class="cad-checkbox" data-view="scale-mode" hidden><input type="checkbox" data-field="proportional"> Сохранять пропорции</label>
        <p role="alert" data-view="parameter-error" hidden></p>
      </div>
      <footer class="dialog-actions">
        <button class="button" type="button" data-action="cancel-parameters">Отмена</button>
        <button class="button" type="button" data-action="relocate-notch" hidden>Перенести надсечку</button>
        <button class="button primary" type="submit" data-view="option-button"></button>
      </footer>
    </form>
  </dialog>
`;

function errorMessage(error) {
  return error?.message || String(error);
}

function isClosedContour(entity) {
  return entity.closed === true || entity.type === "circle" || entity.type === "ellipse" && Math.abs(entity.sweep) === 360;
}

function isUnifiedContour(entity) {
  return entity?.type === "polyline" && entity.joined && entity.points.length - Number(!entity.closed) >= 2;
}

function angleTransform(center, degrees) {
  const cos = Math.cos(degrees * DEG);
  const sin = Math.sin(degrees * DEG);
  return point => {
    const [x, y] = sub(point, center);
    return add(center, [x * cos - y * sin, x * sin + y * cos]);
  };
}

function nearestSegment(point, path) {
  let nearest = null;
  let traversed = 0;
  for (let i = 1; i < path.length; i++) {
    const start = path[i - 1];
    const pointOnLine = projectToSegment(point, start, path[i]);
    const miss = distance(point, pointOnLine);
    const direction = sub(path[i], start);
    if (!nearest || miss < nearest.miss) {
      nearest = { miss, point: pointOnLine, direction, progress: traversed + distance(start, pointOnLine) };
    }
    traversed += norm(direction);
  }
  if (nearest) nearest.total = traversed;
  return nearest;
}

function atProgress(path, fraction) {
  const lengths = path.slice(1).map((point, i) => distance(path[i], point));
  let progress = fraction * lengths.reduce((total, length) => total + length, 0);
  for (let i = 0; i < lengths.length; i++) {
    const length = lengths[i];
    if (length && (progress <= length || i === lengths.length - 1)) {
      return { point: mix(path[i], path[i + 1], Math.min(progress / length, 1)), direction: sub(path[i + 1], path[i]) };
    }
    progress -= length;
  }
  return null;
}

function followGrip(notch, previousEntity, nextEntity, previousPath, nextPath) {
  const points = notch.type === "line" ? [notch.start, notch.end]
    : notch.type === "polyline" && notch.points.length === 2 && !notch.closed && !notch.bulges?.[0] ? notch.points : null;
  if (!points) return notch;
  const transformNotch = transform => {
    const [start, end] = points.map(transform);
    return notch.type === "line" ? { ...notch, start, end } : { ...notch, points: [start, end] };
  };
  if (previousEntity.center && nextEntity.center !== previousEntity.center && nextEntity.radius === previousEntity.radius
      && nextEntity.startAngle === previousEntity.startAngle && nextEntity.sweep === previousEntity.sweep) {
    const translation = sub(nextEntity.center, previousEntity.center);
    return transformNotch(point => add(point, translation));
  }
  const [start, end] = points;
  const middle = mix(start, end, .5);
  let crossing = null;
  for (let i = 1; i < previousPath.length; i++) {
    const point = intersection(start, end, previousPath[i - 1], previousPath[i]);
    if (point && (!crossing || distance(point, middle) < distance(crossing, middle))) crossing = point;
  }
  let anchor = crossing;
  if (!anchor) {
    const startContact = nearestSegment(start, previousPath);
    const endContact = nearestSegment(end, previousPath);
    anchor = (endContact?.miss ?? Infinity) < (startContact?.miss ?? Infinity) ? end : start;
  }
  if (previousEntity.type === "circle") {
    const direction = angle(sub(anchor, previousEntity.center));
    const moved = add(nextEntity.center, radial(direction, nextEntity.radius));
    return transformNotch(point => add(moved, sub(point, anchor)));
  }
  const previous = nearestSegment(anchor, previousPath);
  const next = previous?.total && atProgress(nextPath, previous.progress / previous.total);
  if (!next) return notch;
  const turn = angle(next.direction) - angle(previous.direction);
  const rotate = angleTransform(anchor, turn);
  return transformNotch(point => add(next.point, sub(rotate(point), anchor)));
}

export function mountCadEditor(container, { document: draft, onBack, onSaveDocument, onSavePart, request, loadParts,
  layoutPart = false, sketchupDesign = false, savedParts, onOpenSavedPart, onEditSavedPart, onPairSavedParts,
  developerDirectory }) {
  container.classList.add("cad-editor");
  container.innerHTML = markup;
  const root = container.ownerDocument;
  const window = root.defaultView;
  const canvas = container.querySelector("canvas");
  const context = canvas.getContext("2d");
  const fields = Object.fromEntries(Array.from(container.querySelectorAll("[data-field]"), node => [node.dataset.field, node]));
  const actions = Object.fromEntries(Array.from(container.querySelectorAll("[data-action]"), node => [node.dataset.action, node]));
  const views = Object.fromEntries(Array.from(container.querySelectorAll("[data-view]"), node => [node.dataset.view, node]));
  const buttons = Object.fromEntries(Array.from(container.querySelectorAll("[data-tool]"), node => [node.dataset.tool, node]));
  const filterButtons = container.querySelectorAll("[data-canvas-filter]");
  const optionForm = container.querySelector('[data-form="option"]');
  const parameterDialog = views.parameters;
  const annotationEditor = views["annotation-editor"];
  const annotationForm = annotationEditor.querySelector("form");
  const contextMenu = views["context-menu"];
  const editorId = ++cadEditorSequence;
  views["parameter-title"].id = `cad-parameter-title-${editorId}`;
  parameterDialog.setAttribute("aria-labelledby", views["parameter-title"].id);
  views["annotation-title"].id = `cad-annotation-title-${editorId}`;
  annotationEditor.setAttribute("aria-labelledby", views["annotation-title"].id);
  const toolsPanel = views["tools-panel"];
  toolsPanel.id = `cad-tools-panel-${editorId}`;
  actions.tools.setAttribute("aria-controls", toolsPanel.id);
  const lifecycle = new AbortController();
  const listener = { signal: lifecycle.signal };
  let model3d = draft?.model3d;
  let savedModel3d = model3d;
  let patternWorkspace;
  let projectionVersion = 0, latestProjection = null, projectionRequest = null, projectionMerge = null;
  let reverseEdit = null;
  const acceptedContours = new Map();
  let linkConflicts = new Map(), linkIssues = new Map();
  const linkedDialog = views["linked-pattern"];
  const linkedForm = linkedDialog.querySelector("form");
  const previous = [];
  const future = [];
  const geometryCache = new WeakMap();
  const existingPart = !layoutPart && draft?.kind === "part";
  const mainDrawing = Array.isArray(savedParts) && !layoutPart && !existingPart;
  const annotationEnabled = !layoutPart;
  let savedLegend;
  let savedDrawingDeveloper = draft?.developer ?? "";
  let developerPicker;
  let defaultDeveloperReady;
  let followsDeveloperDefault = !(mainDrawing ? savedDrawingDeveloper : draft?.partLegend?.developer);
  const partStampFields = { developer: "part-developer", comments: "part-comments",
    designerComments: "part-designer-comments" };
  const partStamp = views["part-stamp"];
  const partSheet = views["part-sheet"];
  const stampComments = [fields["part-comments"], fields["part-designer-comments"]];
  const useStampSizingFallback = existingPart && !window.CSS.supports("field-sizing", "content");
  let sheetEntities;
  let sheet;
  const initial = { entities: draft?.entities || [], warnings: (draft?.warnings || []).filter(warning => warning !== LEGACY_DEFAULT_UNITS_WARNING),
    ...(annotationEnabled ? { cadAnnotations: draft?.cadAnnotations ?? [] } : {}),
    ...(draft?.patterns ? { patterns: draft.patterns } : {}) };
  let current = initial;
  let byId = new Map(current.entities.map(entity => [entity.id, entity]));
  let ignoredSegments = microSegmentIds(current.entities);
  let activeGroup = [];
  const canvasLayers = new Set(Object.keys(CANVAS_LAYERS));
  let saved = initial;
  let savedName = draft?.name || (mainDrawing ? "Главный чертёж" : "Новый чертёж");
  let selected = new Set();
  const selectedEdges = new Map();
  let gripLayout = null;
  let repairLocations = [];
  let repairSourceIds = [];
  let repairBulkChecked = false;
  let repairLocationIndex = 0;
  let repairLocationFocused = false;
  let insertPointsTarget = null;
  let tool = "select";
  let lastTool = null;
  let pending = [];
  let drawingReference = false;
  let copyMode = false;
  let pastePlacement = null;
  let copyArray = null;
  let arrayInput = "";
  let arcStartContact = null;
  let arcSymmetry = null;
  let arcBulges = [];
  let mirrorMode = "points";
  let mirrorEdge = null;
  let distanceInput = "";
  let rectangleAxis = 0;
  let rectangleSizes = ["", ""];
  let rectangleEditing = false;
  let rectangleDirection = null;
  let directionPoint = null;
  let directionStart = null;
  let offsetPreview = null;
  let notchPreview = null;
  let notchTarget = null;
  let parameterCommand = null;
  let optionBeforeBulkDepth = "";
  let filletRadius = "";
  let placingNotch = false;
  let scaleBox = null;
  let scaleSide = null;
  let scaleIds = new Set();
  let measurements = [];
  let selectedMeasurement = null;
  let selectedAnnotation = null;
  let hoverAnnotation = null;
  let annotationDraft = null;
  let leaderDraft = null;
  let leaderHover = null;
  let movingAnnotation = null;
  let printing = false;
  let measurementLabels = [];
  let cursor = null;
  let lastPointer = null;
  let pointerFrame = null;
  let pendingPointer = null;
  let snap = null;
  let snapType = "";
  let trackingSource = null;
  let anchorSource = null;
  let guideOrigin = null;
  let visibleGuide = null;
  let guideReference = null;
  let shiftGuide = null;
  let hover = null;
  let gesture = null;
  let spacePressed = false;
  let running = false;
  let fitOnSize = true;
  let center = [0, 0];
  let scale = 1;
  let width = 1;
  let height = 1;
  let pixelRatio = 1;
  let savedPartItems = [];
  let savedPartsById = new Map();
  let savedPartEntityIds = new Set();
  let savedPartSelection = new Set();
  let focusedSavedPart = null;
  let savedPartFrame = null;
  let pairing = false;
  let savingPairs = false;
  let pairAnchor = null;
  let pairArrows = null;
  const pairArrowStyles = new Map();
  let selectedPairArrow = null;
  let pairHover = null;
  let pairHitGeometry = null;
  const savedPartsId = `cad-saved-parts-${editorId}`;

  if (mainDrawing) {
    container.querySelector(".cad-work").insertAdjacentHTML("beforeend", `
      <aside class="cad-saved-parts" aria-label="Сохранённые детали">
        <div class="cad-saved-parts-heading">
          <h2 hidden>Сохранённые детали</h2>
          <button type="button" class="button cad-saved-parts-toggle" aria-controls="${savedPartsId}" aria-expanded="false" aria-label="Показать сохранённые детали" title="Показать сохранённые детали">${cadIcon("saved-parts")}</button>
        </div>
        <div class="cad-saved-parts-content" id="${savedPartsId}" hidden>
          <input class="cad-saved-parts-search" type="search" placeholder="Поиск деталей" aria-label="Поиск по сохранённым деталям">
          <p class="cad-multi-part-hint">Ctrl + щелчок — выбрать несколько деталей на чертеже</p>
          <div class="cad-saved-parts-results">
            <p class="cad-saved-parts-status" role="status" hidden></p>
            <p class="cad-saved-parts-no-matches" role="status" hidden>Детали не найдены.</p>
            <ul class="cad-saved-parts-list"></ul>
            <p class="cad-saved-part-status" role="status" hidden></p>
            <p class="cad-saved-part-pairs" hidden></p>
            <button type="button" class="button cad-saved-part-open" hidden>Открыть контур детали</button>
          </div>
        </div>
      </aside>`);
    actions.save.textContent = "Сохранить главный чертёж";
    fields.name.closest("label").querySelector("span").textContent = "Название главного чертежа";
    actions.fit.title = "Показать главный чертёж целиком";
  }
  const savedPartsPanel = container.querySelector(".cad-saved-parts");
  const savedPartsToggle = savedPartsPanel?.querySelector(".cad-saved-parts-toggle");
  const savedPartsContent = savedPartsPanel?.querySelector(".cad-saved-parts-content");
  const savedPartsSearch = savedPartsPanel?.querySelector(".cad-saved-parts-search");
  const savedPartsResults = savedPartsPanel?.querySelector(".cad-saved-parts-results");
  const savedPartsList = savedPartsPanel?.querySelector(".cad-saved-parts-list");
  const savedPartsStatus = savedPartsPanel?.querySelector(".cad-saved-parts-status");
  const savedPartsNoMatches = savedPartsPanel?.querySelector(".cad-saved-parts-no-matches");
  const savedPartStatus = savedPartsPanel?.querySelector(".cad-saved-part-status");
  const savedPartOpen = savedPartsPanel?.querySelector(".cad-saved-part-open");
  const savedPartPairs = savedPartsPanel?.querySelector(".cad-saved-part-pairs");
  const pairStart = buttons["pair-parts"];
  const pairStatus = views["pair-status"];
  const pairTargetLabel = views["pair-target"];
  const pairCandidates = views["pair-candidates"];
  const pairLinks = views["pair-links"];

  fields.name.value = savedName;
  buttons["annotation-text"].hidden = buttons["annotation-leader"].hidden = !annotationEnabled;
  pairStart.hidden = !onPairSavedParts;
  if (layoutPart) {
    fields.name.readOnly = true;
    actions.back.lastChild.textContent = "К раскладке";
    actions.import.hidden = actions.part.hidden = true;
    actions.save.textContent = "Сохранить в раскрой";
    actions.save.classList.add("primary");
  } else if (existingPart) {
    actions.save.textContent = "Сохранить изменения";
    actions.save.classList.add("primary");
    actions.part.textContent = "Сохранить как новую деталь";
    actions.part.classList.remove("primary");
    views["part-stamp-viewport"].hidden = false;
    fields.name.addEventListener("input", updatePartStampName, listener);
    if (useStampSizingFallback) {
      for (const field of stampComments) field.addEventListener("input", sizeStampComments, listener);
    }
    readPartLegend(draft.partLegend);
  }
  if (mainDrawing) {
    fields["drawing-developer"].value = savedDrawingDeveloper;
    views["drawing-developer"].hidden = false;
  }
  if (existingPart || mainDrawing) {
    const field = existingPart ? "part-developer" : "drawing-developer";
    const developer = fields[field];
    developer.id = `cad-developer-${editorId}`;
    views[`${field}-label`].htmlFor = developer.id;
    if (developerDirectory) {
      developer.addEventListener("input", () => { followsDeveloperDefault = false; }, listener);
      if (followsDeveloperDefault) {
        const applyDefault = ({ defaultName }) => {
          if (lifecycle.signal.aborted || !followsDeveloperDefault) return;
          developer.value = defaultName;
          if (existingPart) savedLegend.developer = defaultName;
          else savedDrawingDeveloper = defaultName;
        };
        lifecycle.signal.addEventListener("abort", developerDirectory.subscribe(applyDefault), { once: true });
        defaultDeveloperReady = developerDirectory.load().then(applyDefault, () => {});
      }
      developerPicker = mountCadDeveloperPicker(developer, { directory: developerDirectory, signal: lifecycle.signal });
    }
  }

  function sizeStampComments() {
    for (const field of stampComments) {
      field.style.height = "auto";
      field.style.height = `${field.scrollHeight}px`;
    }
  }

  function readPartLegend(legend) {
    const comments = Array.from(new Set([legend?.comments, legend?.employeeComments].filter(Boolean))).join("\n\n");
    const values = { ...legend, comments };
    for (const [name, field] of Object.entries(partStampFields)) fields[field].value = values[name] ?? "";
    if (useStampSizingFallback) sizeStampComments();
    savedLegend = partLegend();
    updatePartStampName();
    views["part-date"].textContent = legend?.date || new Intl.DateTimeFormat("ru-RU", {
      timeZone: "Europe/Moscow", month: "2-digit", year: "numeric",
    }).format(new Date());
  }

  function updatePartStampName() {
    views["part-name"].textContent = fields.name.value.trim();
  }

  function setPartPairs(parts) {
    if (!existingPart) return;
    views["part-pairs-names"].textContent = parts.map(part => part.name).join(", ");
    views["part-pairs"].hidden = !parts.length;
    draw();
  }

  function partLegend() {
    return Object.fromEntries(Object.entries(partStampFields).map(([name, field]) => [name,
      name === "developer" ? fields[field].value.trim() : fields[field].value]));
  }

  function legendChanged() {
    return existingPart && Object.entries(partLegend()).some(([name, value]) => value !== savedLegend[name]);
  }

  function hasDocumentChanges() {
    return saved !== current || savedName !== fields.name.value.trim() || model3d !== savedModel3d
      || (mainDrawing && savedDrawingDeveloper !== fields["drawing-developer"].value.trim()) || legendChanged();
  }

  function geometry(entity) {
    let cached = geometryCache.get(entity);
    if (!cached) {
      const path = samples(entity);
      cached = { path, bounds: curveBounds(entity, path) };
      geometryCache.set(entity, cached);
    }
    return cached;
  }

  function viewportGeometry(entity, cached) {
    if (entity.type !== "spline" || cached.path.length >= MAX_SPLINE_REFINEMENT_POINTS) return cached;
    const requested = Math.ceil(Math.log2(scale * SPLINE_TOLERANCE_MM / SPLINE_TOLERANCE_PX));
    const tier = Math.min(requested, cached.splineLimitTier ?? requested);
    if (tier <= 0) return cached;
    if (cached.splineTier !== tier) {
      const sample = detail => splinePoints(entity, SPLINE_TOLERANCE_MM / 2 ** detail, MAX_SPLINE_REFINEMENT_POINTS);
      let detail = tier;
      let path = sample(detail);
      if (!path) {
        // Keep the finest usable path when deep zoom exceeds the sampling budget.
        let lower = 0;
        let upper = tier;
        while (upper - lower > 1) {
          const middle = Math.floor((lower + upper) / 2);
          const candidate = sample(middle);
          if (candidate) { path = candidate; lower = middle; }
          else upper = middle;
        }
        detail = cached.splineLimitTier = lower;
      }
      cached.splineViewport = path ? { path, bounds: geometryBounds(path) } : cached;
      cached.splineTier = detail;
    }
    return cached.splineViewport;
  }

  function viewportPath(entity, cached) {
    return viewportGeometry(entity, cached).path;
  }

  function nearbyCrossings(raw, tolerance, ignoredId, consider) {
    const [x, y] = raw;
    const visible = (bounds, margin = 0) => bounds[0] <= x + tolerance + margin && bounds[2] >= x - tolerance - margin
      && bounds[1] <= y + tolerance + margin && bounds[3] >= y - tolerance - margin;
    const nearby = [];
    for (const entity of current.entities) {
      if (!canvasShows(entity) || entity.id === ignoredId || entity.type === "point") continue;
      const source = geometry(entity);
      if (!visible(source.bounds, entity.type === "spline" ? SPLINE_TOLERANCE_MM : 0)) continue;
      const cached = viewportGeometry(entity, source);
      if (!visible(cached.bounds)) continue;
      cached.crossings ??= crossingSpans(entity, cached.path, cached.bounds);
      const count = cached.crossings.length;
      const loop = entity.closed || entity.type === "circle" || Math.abs(entity.sweep) >= 360 - EPSILON;
      for (const [index, segment] of cached.crossings.entries()) {
        if (!visible(segment.bounds)) continue;
        if (!segment.curve && distance(raw, projectToSegment(raw, segment.a, segment.b)) > tolerance) continue;
        for (const other of nearby) {
          if (other.id === entity.id && (index - other.index <= 1 || loop && index - other.index === count - 1)) continue;
          if (segment.curve && other.segment.curve && (!segment.curve.circle || !other.segment.curve.circle)) {
            const first = segment.curve.circle ? other : { segment, path: cached.path };
            const second = first === other ? segment : other.segment;
            const points = first.path;
            for (let i = 1; i < points.length; i++) {
              const a = points[i - 1];
              const b = points[i];
              if (distance(raw, projectToSegment(raw, a, b)) > tolerance) continue;
              for (const point of snapCrossings({ a, b }, second)) consider(point, "Пересечение");
            }
          } else {
            for (const point of snapCrossings(segment, other.segment)) consider(point, "Пересечение");
          }
        }
        if (nearby.length < 128) nearby.push({ id: entity.id, index, segment, path: cached.path });
      }
    }
  }

  function snapAlongGuide(point, { direction }, tolerance, ignoredId, consider, type) {
    const span = mul(direction, tolerance);
    const guide = { a: sub(point, span), b: add(point, span) };
    const [left, bottom, right, top] = geometryBounds([guide.a, guide.b]);
    const overlaps = (bounds, margin = EPSILON) => bounds[0] <= right + margin && bounds[2] >= left - margin
      && bounds[1] <= top + margin && bounds[3] >= bottom - margin;
    for (const entity of current.entities) {
      if (!canvasShows(entity) || entity.id === ignoredId || entity.notch || entity.type === "point") continue;
      const source = geometry(entity);
      if (!overlaps(source.bounds, entity.type === "spline" ? SPLINE_TOLERANCE_MM : EPSILON)) continue;
      const cached = viewportGeometry(entity, source);
      if (!overlaps(cached.bounds)) continue;
      cached.crossings ??= crossingSpans(entity, cached.path, cached.bounds);
      for (const edge of cached.crossings) {
        if (!overlaps(edge.bounds)) continue;
        if (!edge.curve && Math.abs(cross(sub(edge.a, point), direction)) <= EPSILON
            && Math.abs(cross(sub(edge.b, point), direction)) <= EPSILON) {
          consider(projectToSegment(point, edge.a, edge.b), type);
        } else {
          for (const target of snapCrossings(guide, edge)) consider(target, type);
        }
      }
    }
  }

  function newId() {
    return root.defaultView.crypto.randomUUID?.() || "cad-" + Date.now() + "-" + Math.random().toString(36).slice(2);
  }

  function selectedEntities() {
    return current.entities.filter(entity => selected.has(entity.id));
  }

  function isCutNotch(entity) {
    return Boolean(entity?.notch && !entity.reference);
  }

  function canvasLayer(entity) {
    return entity.reference || entity.type === "point" ? "guides" : entity.notch ? "notches" : "cut";
  }

  function canvasShows(entity) {
    if (!entity || ignoredSegments.has(entity.id)) return false;
    return canvasLayers.has(canvasLayer(entity));
  }

  function showMeasurements() {
    return GEOMETRY_LAYERS.every(layer => canvasLayers.has(layer));
  }

  function toggleCanvasLayer(layer) {
    if (running || gesture || offsetPreview || notchPreview) return;
    if (!canvasLayers.delete(layer)) canvasLayers.add(layer);
    closeContextMenu();
    if (layer === "text") {
      if (!canvasLayers.has("text")) {
        selectedAnnotation = null;
        if (tool.startsWith("annotation-")) { choose("select"); return; }
      }
      update();
      return;
    }
    selected = new Set([...selected].filter(id => canvasShows(byId.get(id))));
    for (const id of selectedEdges.keys()) {
      if (!canvasShows(byId.get(id))) selectedEdges.delete(id);
    }
    selectedMeasurement = null;
    cursor = hover = trackingSource = shiftGuide = null;
    clearPairHover();
    clearSnapGuides();
    clearRepairDiagnostics();
    if (OBJECT_TRANSFORMS.has(tool) || tool === "notch-edit" && notchTarget) choose("select");
    else update();
  }

  function selectedOutlines() {
    return [...new Set([...selected, ...selectedEdges.keys()])].map(id => byId.get(id))
      .filter(entity => entity && !entity.notch && entity.type !== "point");
  }

  function selectedNotchLines(outlines = selectedOutlines()) {
    return outlines.filter(entity => editableInGroup(entity) && (entity.type === "line"
      || entity.type === "polyline" && !entity.closed && entity.points.length === 2 && !entity.bulges?.[0]));
  }

  function connectionCommand(outlines = selectedOutlines()) {
    if (!outlines.every(editableInGroup)) return null;
    const ids = [];
    const edges = [];
    for (const entity of outlines) {
      if (selected.has(entity.id)) ids.push(entity.id);
      else edges.push({ id: entity.id, indices: [...selectedEdges.get(entity.id)] });
    }
    if (ids.length === 1 && !edges.length) {
      const entity = byId.get(ids[0]);
      if (isUnifiedContour(entity)) return { operation: "split-outline", options: { id: entity.id } };
      if (entity.type !== "polyline" || entity.points.length - Number(!entity.closed) < 2) return null;
    } else if (ids.length + edges.reduce((count, entry) => count + entry.indices.length, 0) < 2) {
      return null;
    }
    return { operation: "join-outline", options: { ids, edges } };
  }

  function filletSelection(outlines = selectedOutlines()) {
    if (outlines.length === 2 && selectedNotchLines(outlines).length === 2) {
      return { ids: outlines.map(entity => entity.id), edges: [] };
    }
    if (outlines.length !== 1) return null;
    const [entity] = outlines;
    if (entity.type !== "polyline" || !editableInGroup(entity)) return null;
    if (selected.has(entity.id) && !entity.closed && entity.points.length === 3
      && !polylineEdge(entity, 0).arc && !polylineEdge(entity, 1).arc) {
      return { ids: [entity.id], edges: [] };
    }
    const edges = selectedEdges.get(entity.id);
    if (edges?.size !== 2) return null;
    const indices = [...edges];
    return indices.every(index => !polylineEdge(entity, index).arc)
      ? { ids: [], edges: [{ id: entity.id, indices }] } : null;
  }

  function groupPath(entity) {
    return (byId.get(entity.parentId) || entity).groupPath || [];
  }

  function groupAt(entity) {
    return groupPath(entity)[activeGroup.length];
  }

  function inActiveGroup(entity) {
    if (!activeGroup.length) return true;
    const path = groupPath(entity);
    return activeGroup.every((group, index) => group === path[index]);
  }

  function editableInGroup(entity) {
    return inActiveGroup(entity) && !groupAt(entity);
  }

  function selectionUnits(ids, includeParents = false) {
    const groups = new Set();
    const objects = new Set();
    for (const id of ids) {
      const item = byId.get(id);
      if (!item) continue;
      const group = groupAt(item);
      if (group) groups.add(group);
      else objects.add(includeParents && item.parentId || id);
    }
    return { groups, objects, count: groups.size + objects.size };
  }

  function groupMembers(group) {
    return current.entities.filter(entity => canvasShows(entity) && (!entity.parentId || !canvasShows(byId.get(entity.parentId)))
      && inActiveGroup(entity) && groupAt(entity) === group);
  }

  function canCreateGroup({ objects, groups }) {
    return objects.size > 0 || groups.size > 1;
  }

  function groupSelected() {
    const units = selectionUnits([...selected, ...selectedEdges.keys()], true);
    if (!canCreateGroup(units)) return;
    const members = current.entities.filter(entity => !entity.parentId && (units.objects.has(entity.id)
      || inActiveGroup(entity) && units.groups.has(groupAt(entity))));
    if (members.some(entity => groupPath(entity).length >= MAX_GROUP_DEPTH)) {
      log("Достигнута предельная глубина вложенности групп.", true);
      return;
    }
    const group = newId();
    const ids = new Set(members.map(entity => entity.id));
    commit(current.entities.map(entity => ids.has(entity.id) ? {
      ...entity, groupPath: [...activeGroup, group, ...groupPath(entity).slice(activeGroup.length)],
    } : entity), { ids });
    log("Группа создана. Дважды щёлкните по ней, чтобы изменить её содержимое.");
  }

  function ungroupSelected() {
    const { groups } = selectionUnits(selected);
    if (!groups.size) return;
    const level = activeGroup.length;
    const entities = current.entities.map(entity => {
      if (entity.parentId || !inActiveGroup(entity) || !groups.has(groupAt(entity))) return entity;
      const { groupPath: path, ...member } = entity;
      const remaining = [...path.slice(0, level), ...path.slice(level + 1)];
      return remaining.length ? { ...member, groupPath: remaining } : member;
    });
    commit(entities);
    log(groups.size === 1 ? "Группа разъединена." : `Разъединено групп: ${groups.size}.`);
  }

  function enterGroup(group) {
    activeGroup = [...activeGroup, group];
    selected.clear();
    selectedEdges.clear();
    choose("select");
  }

  function exitGroup() {
    if (!activeGroup.length || running || offsetPreview || notchPreview) return;
    const group = activeGroup.at(-1);
    activeGroup = activeGroup.slice(0, -1);
    selected = new Set(groupMembers(group).map(entity => entity.id));
    selectedEdges.clear();
    choose("select");
  }

  function setCurrent(state) {
    clearRepairDiagnostics();
    current = state;
    byId = new Map(current.entities.map(entity => [entity.id, entity]));
    ignoredSegments = microSegmentIds(current.entities);
    if (focusedSavedPart) updateSavedPartDetails(savedPartEntities());
    else if (savedPartSelection.size) updateSavedPartRows();
    while (activeGroup.length && !current.entities.some(inActiveGroup)) activeGroup = activeGroup.slice(0, -1);
  }

  function selectedGrips(entity) {
    const points = controls(entity);
    const edges = selectedEdges.get(entity.id);
    if (!edges && entity.type === "polyline" && points.length > 32) {
      if (gripLayout?.entity === entity && gripLayout.center === center && gripLayout.scale === scale
          && gripLayout.width === width && gripLayout.height === height) return gripLayout.visible;
      const spacing = 14;
      const visible = [];
      const cells = new Map();
      const addGrip = index => {
        const point = points[index];
        const [x, y] = screen(point);
        if (x < -7 || x > width + 7 || y < -7 || y > height + 7) return;
        const column = Math.floor(x / spacing);
        const row = Math.floor(y / spacing);
        for (let dx = -1; dx <= 1; dx++) {
          for (let dy = -1; dy <= 1; dy++) {
            const near = cells.get(`${column + dx},${row + dy}`);
            if (near?.some(([nx, ny]) => Math.hypot(x - nx, y - ny) < spacing)) return;
          }
        }
        const cell = `${column},${row}`;
        if (!cells.has(cell)) cells.set(cell, []);
        cells.get(cell).push([x, y]);
        visible.push([index, point]);
      };
      if (!entity.closed) {
        addGrip(0);
        addGrip(points.length - 1);
      }
      for (const [index, point] of points.entries()) {
        const incoming = sub(point, points[(index + points.length - 1) % points.length]);
        const outgoing = sub(points[(index + 1) % points.length], point);
        if (dot(incoming, outgoing) < .866 * norm(incoming) * norm(outgoing)) addGrip(index);
      }
      for (let index = 0; index < points.length; index++) addGrip(index);
      gripLayout = { entity, center, scale, width, height, visible };
      return visible;
    }
    if (!edges) return points.entries();
    const vertices = new Set();
    for (const index of edges) {
      vertices.add(index);
      vertices.add((index + 1) % points.length);
    }
    return Array.from(vertices, index => [index, points[index]]);
  }

  function gripOwner() {
    if (tool !== "select" || selected.size + selectedEdges.size !== 1) return null;
    const id = (selectedEdges.size ? selectedEdges.keys() : selected.values()).next().value;
    const entity = byId.get(id);
    return entity && !isUnifiedContour(entity) && !groupAt(entity) && !(entity.notch && entity.parentId) ? entity : null;
  }

  function familyIds(ids) {
    const bases = new Set(ids);
    return new Set(current.entities.filter(entity => bases.has(entity.id) || bases.has(entity.parentId)).map(entity => entity.id));
  }

  function log(message = "", error = false) {
    if (message) clearRepairDiagnostics();
    if (patternWorkspace?.isVisible()) patternWorkspace.notify(message, error);
    views.message.textContent = message;
    views.message.hidden = !message;
    views.message.classList.toggle("cad-error", error);
  }

  function clearRepairDiagnostics() {
    repairLocations = [];
    repairSourceIds = [];
    views["repair-diagnostics"].hidden = true;
  }

  function updateRepairDiagnostic() {
    const location = repairLocations[repairLocationIndex];
    const [name, help] = REPAIR_DIAGNOSTICS[location.kind];
    const gap = location.kind === "gap";
    const title = gap ? `${name}: ${formatLength(location.distance)}` : name;
    const fixHelp = gap ? "Команда соединит отмеченные концы и замкнёт контур."
      : "Исправление уберёт лишние рёбра и сохранит замкнутый внешний контур.";
    views["repair-diagnostic-title"].textContent = repairLocations.length > 1
      ? `${title} · ${repairLocationIndex + 1} из ${repairLocations.length}` : title;
    views["repair-diagnostic-help"].textContent = location.feedback || (location.fixable === true ? fixHelp : help);
    actions["show-repair-location"].textContent = repairLocationFocused && repairLocations.length > 1
      ? "Следующее место" : "Показать место";
    actions["fix-repair-location"].textContent = gap ? "Замкнуть разрыв" : "Исправить";
    actions["fix-all-repair-locations"].hidden = gap || location.sourceOperation === "close-outline";
  }

  function showRepairDiagnostics(locations, ids, bulkResult = null) {
    log();
    repairLocations = locations;
    repairSourceIds = [...ids];
    repairBulkChecked = bulkResult !== null;
    repairLocationIndex = Math.max(0, locations.findIndex(location => location.fixable === true));
    repairLocationFocused = false;
    updateRepairDiagnostic();
    views["repair-diagnostic-result"].textContent = bulkResult || "";
    views["repair-diagnostic-result"].hidden = !bulkResult;
    views["repair-diagnostics"].hidden = false;
  }

  function focusRepairLocation() {
    if (running || gesture || !repairLocations.length) return;
    if (repairLocationFocused) repairLocationIndex = (repairLocationIndex + 1) % repairLocations.length;
    repairLocationFocused = true;
    const location = repairLocations[repairLocationIndex];
    center = location.point;
    const targetScale = location.kind === "gap" && location.distance > 0
      ? Math.min(Math.max(scale, 48 / location.distance), Math.min(width, height) * .6 / location.distance)
      : Math.max(scale, 200);
    scale = clampViewScale(targetScale, center);
    updateRepairDiagnostic();
    update();
  }

  function updateWarnings(warnings) {
    const issues = new Map();
    for (const entity of current.entities) {
      if (!entity.importDamaged) continue;
      for (const issue of entity.importIssues?.length ? entity.importIssues : [LEGACY_IMPORT_ISSUE]) {
        if (!issues.has(issue)) issues.set(issue, []);
        issues.get(issue).push(entity);
      }
    }
    const entries = Array.from(issues, ([issue, entities]) => ({
      issue,
      title: issue,
      description: `Затронуто объектов: ${entities.length}. ${issue === IMPORT_DOUBLED_LINE
        ? "Нужный отрезок можно оставить на чертеже как метку, лишний — удалить."
        : "Красный контур отмечен для проверки."}`,
      entities,
    }));
    const messages = new Set(warnings.map(warning => warning?.message || String(warning)));
    for (const message of messages) {
      // Per-object issues are rebuilt from the drawing so resolved warnings disappear after repair.
      if (message.startsWith("Восстановлены повреждённые объекты:")) continue;
      if (message.startsWith("Особенности импорта: ")) {
        const annotations = [];
        const changes = [];
        for (const entry of message.slice("Особенности импорта: ".length).replace(/\.$/, "").split(", ")) {
          const match = /^([A-Z]+) (\(\d+\))$/.exec(entry);
          const label = match && IMPORT_ANNOTATIONS[match[1]];
          if (label) annotations.push(`${label} ${match[2]}`);
          else changes.push(entry);
        }
        if (annotations.length) entries.push({ title: "Пропущенные аннотации DXF",
          description: `${annotations.join(", ")}. Эти объекты отсутствуют на полотне.` });
        if (changes.length) entries.push({ title: "Обработка файла DXF", description: changes.join(", ") + "." });
      } else if (message === "Обрезанная кривая представлена полилинией.") {
        entries.push({ title: "Обрезанная кривая стала полилинией",
          description: "Её можно редактировать по вершинам. Для удаления лишних вершин выберите «Упростить контур»." });
      } else {
        entries.push({ title: message });
      }
    }
    views.warnings.hidden = !entries.length;
    const summary = views.warnings.querySelector("summary");
    summary.textContent = "Предупреждения · " + entries.length;
    const list = views.warnings.querySelector("ul");
    list.replaceChildren(...entries.map(({ issue, title, description, entities }) => {
      const item = root.createElement("li");
      const main = root.createElement("div");
      main.className = "cad-warning-main";
      const heading = root.createElement("strong");
      heading.textContent = title;
      main.append(heading);
      if (description) {
        const detail = root.createElement("p");
        detail.className = "cad-warning-description";
        detail.textContent = description;
        main.append(detail);
      }
      item.append(main);
      if (entities) {
        const commands = root.createElement("div");
        commands.className = "cad-warning-actions";
        const button = () => {
          const element = root.createElement("button");
          element.type = "button";
          element.className = "button cad-warning-action";
          commands.append(element);
          return element;
        };
        let index = -1;
        const show = button();
        const repair = button();
        const remove = issue === IMPORT_DOUBLED_LINE ? button() : null;
        if (remove) remove.textContent = "Удалить отрезок";
        function refreshActions() {
          const next = (index + 1) % entities.length;
          show.textContent = entities.length === 1 ? "Показать на чертеже" : `Показать ${next + 1} из ${entities.length}`;
          const target = entities[Math.max(0, index)];
          const segment = remove && isRecoveredSegment(target);
          repair.textContent = segment ? "Оставить отрезок" : "Исправить";
          repair.title = segment ? "Сохранить один отрезок и снять это предупреждение" : "Проверить и восстановить замыкание контура";
          repair.hidden = target.notch || target.type === "point";
          if (remove) remove.hidden = !segment;
        }
        show.addEventListener("click", () => {
          const next = (index + 1) % entities.length;
          if (!focusWarning(entities[next])) return;
          index = next;
          refreshActions();
          show.focus({ preventScroll: true });
        });
        repair.addEventListener("click", () => {
          const target = entities[Math.max(0, index)];
          if (!focusWarning(target)) return;
          summary.focus({ preventScroll: true });
          const ids = isRecoveredSegment(target) ? [target.id] : [...contourIds(target)];
          void editOnServer("repair-part", { ids });
        });
        remove?.addEventListener("click", () => {
          const target = entities[Math.max(0, index)];
          if (!isRecoveredSegment(target) || !focusWarning(target)) return;
          removeSelected();
          log("Отрезок удалён.");
        });
        refreshActions();
        item.append(commands);
      }
      return item;
    }));
  }

  function focusWarning(entity) {
    if (running || gesture || offsetPreview || notchPreview || parameterDialog.open) return false;
    if (!canvasShows(entity)) selectCanvasFilter("all");
    if (tool !== "select") choose("select");
    activeGroup = [...groupPath(entity)];
    selectContour(new Set([entity.id]));
    fit([entity]);
    return true;
  }

  function isRecoveredSegment(entity) {
    return !entity.notch && entity.importIssues?.includes(IMPORT_DOUBLED_LINE)
      && (entity.type === "line" || entity.type === "polyline" && !entity.closed && entity.points.length === 2
        && !entity.bulges?.some(Boolean) && distance(...entity.points) > CONTOUR_EXACT_ENDPOINT_TOLERANCE_MM);
  }

  function simplifiable(entity) {
    if (entity?.type !== "polyline" || !editableInGroup(entity) || entity.notch) return false;
    const { points, bulges, closed } = entity;
    if (points.length <= (closed ? 3 : 2)) return false;
    if (!bulges?.some(Boolean)) return true;
    return points.some((_, index) => (closed || index > 0 && index < points.length - 1)
      && !bulges[(index + points.length - 1) % points.length] && !bulges[index]);
  }

  function showTools(open, restoreFocus = false) {
    toolsPanel.hidden = !open;
    actions.tools.setAttribute("aria-expanded", String(open));
    if (restoreFocus) actions.tools.focus({ preventScroll: true });
  }

  function updateSnapButton() {
    const enabled = [...toolsPanel.querySelectorAll("input:checked")].map(input => input.parentElement.textContent.trim());
    actions.tools.title = enabled.length ? `Включено · ${enabled.join(", ")}` : "Привязки выключены";
  }

  function toolInstruction() {
    if (running || notchPreview) return "";
    if (pastePlacement) return "Вставка · Укажите положение копии.";
    if (copyArray) return arrayInput ? `Массив · ${arrayInput} · Enter` : "Массив · Введите x5 или /5 и нажмите Enter.";
    if (tool === "offset") return offsetPreview
      ? "Ведите курсор в нужную сторону. Щёлкните для применения или введите миллиметры и нажмите Enter."
      : "Щёлкните по контуру, от которого нужно построить припуск.";
    if (tool === "mirror") {
      if (mirrorMode === "edge") return "Отразить · Наведите на прямое ребро и щёлкните.";
      if (mirrorMode !== "points") return "Отразить · Наведите ось и щёлкните. Enter применяет показанное отражение.";
      return pending.length ? "Отразить · Укажите вторую точку оси. Shift фиксирует горизонталь или вертикаль."
        : "Отразить · Укажите первую точку оси или выберите готовое направление.";
    }
    if (tool === "scale") return "Масштаб · Потяните ручку рамки или щёлкните по ней для точного размера.";
    if (tool === "erase") return "Ластик · Щёлкните по участку или проведите по нему курсором.";
    if (tool === "measure-radius") return "Измерить радиус · Щёлкните по дуге или окружности.";
    if (tool === "measure-arc") return "Измерить длину дуги · Выберите дугу, дуговой участок полилинии или окружность.";
    if (tool === "annotation-text" || tool === "annotation-move") return "Укажите положение текста.";
    if (tool === "annotation-leader") return leaderDraft ? "Укажите положение полки с текстом." : "Укажите точку на контуре.";
    if (tool === "notch-edit") return placingNotch ? "Надсечка · Укажите новую точку на контуре." : "Надсечка · Выберите надсечку.";
    const definition = DRAW[tool] || EDIT[tool] || (tool === "measure"
      ? { label: "Измерить", points: ["Начало измерения", "Конец измерения"] } : null);
    if (!definition?.points) return "";
    const step = tool === "arc" && !pending.length ? "Укажите первый конец. Привязка к контуру включена."
      : definition.points[Math.min(pending.length, definition.points.length - 1)];
    const drawingMode = hasDrawingMode(tool) ? (drawingReference ? "Вспомогательный" : "Для реза") : "";
    const exact = tool === "rotate" && pending.length ? "Введите угол и нажмите Enter. Shift задаёт шаг 45°."
      : directDistance() ? tool === "rectangle" ? "Размеры можно ввести с клавиатуры. Tab переключает сторону, Enter применяет."
        : "Размер можно ввести с клавиатуры и подтвердить Enter." : "";
    const copyHint = tool === "move" || tool === "rotate" ? (copyMode ? "+ Копирование" : "Ctrl — копия") : "";
    return [definition.label, drawingMode, copyHint, step, exact].filter(Boolean).join(" · ");
  }

  function update({ selectionFromCanvas = false } = {}) {
    actions["linked-pattern"].hidden = !sketchupDesign || !model3d ||
      !(model3d.state?.panels?.length || Object.keys(model3d.state?.cadLinks || {}).length);
    actions["linked-pattern"].textContent = linkConflicts.size || linkIssues.size ? "Лекало 3D · проверить" : "Лекало 3D";
    const items = selectedEntities();
    const units = selectionUnits(selected);
    const count = units.count;
    const groupable = selectionUnits([...selected, ...selectedEdges.keys()], true);
    const settings = count > 0;
    const transformSelection = settings || selectedEdges.size > 0;
    const first = items[0];
    const active = Boolean(savingPairs || gesture?.type === "grip" || gesture?.type === "scale" || offsetPreview || notchPreview);
    for (const button of filterButtons) {
      button.setAttribute("aria-pressed", String(canvasLayers.has(button.dataset.canvasFilter)));
      button.disabled = running || active;
    }
    actions["fix-repair-location"].disabled = running || active || repairLocations[repairLocationIndex]?.fixable !== true;
    actions["fix-all-repair-locations"].disabled = running || active || repairBulkChecked || !repairSourceIds.length;
    for (const [key, button] of Object.entries(buttons)) {
      button.setAttribute("aria-pressed", String(key === "pair-parts" ? pairing : !pairing && key === tool));
      button.toggleAttribute("data-drawing-reference", key === tool && drawingReference);
      button.disabled = running || active || (key in EDIT && !key.startsWith("notch") && !(OBJECT_TRANSFORMS.has(key) ? transformSelection : settings))
        || (key === "scale" && !selectedEdges.size && !items.some(entity => entity.type !== "point"))
        || (key === "pair-parts" && (savingPairs || !savedPartItems.length));
    }
    actions["erase-selection"].disabled = running || active || !settings;
    const canGroup = canCreateGroup(groupable);
    actions.join.disabled = tool !== "select" || running || active || !canGroup;
    const outlines = selectedOutlines();
    const connection = connectionCommand(outlines);
    const connect = actions["close-outline"];
    const split = connection?.operation === "split-outline";
    const icon = split ? "split-outline" : "close-outline";
    const label = split ? "Разъединить" : "Соединить";
    connect.disabled = tool !== "select" || running || active || !connection;
    if (connect.dataset.icon !== icon) {
      connect.dataset.icon = icon;
      connect.setAttribute("aria-label", label);
      connect.title = label;
      connect.innerHTML = cadIcon(icon);
    }
    actions["notch-convert"].disabled = tool !== "select" || running || active || !selectedNotchLines(outlines).length;
    actions.fillet.disabled = tool !== "select" || running || active || !filletSelection(outlines);
    actions["notch-depth-all"].disabled = tool !== "select" || running || active || !items.some(isCutNotch);
    const canUngroup = tool === "select" && units.groups.size > 0;
    actions.join.hidden = canUngroup && !canGroup;
    actions.ungroup.hidden = !canUngroup;
    actions.ungroup.disabled = running || active || !canUngroup;
    views["group-status"].hidden = !activeGroup.length;
    views["group-label"].textContent = activeGroup.length > 1 ? `Редактирование группы · уровень ${activeGroup.length}` : "Редактирование группы";
    actions["exit-group"].disabled = running || active;
    actions.undo.disabled = running || active || !previous.length;
    actions.redo.disabled = running || active || !future.length;
    actions.import.disabled = running || active;
    fields.placement.hidden = !current.entities.length;
    fields.placement.disabled = actions.import.disabled;
    actions.save.disabled = running || active || Boolean(annotationDraft);
    actions.part.disabled = running || active || Boolean(annotationDraft) || !outlines.some(entity => !entity.reference);
    if (existingPart) for (const field of Object.values(partStampFields)) fields[field].readOnly = running;
    if (mainDrawing) fields["drawing-developer"].readOnly = running;
    views["notch-preview"].hidden = !notchPreview;
    views.measurements.hidden = !isMeasure(tool) || !measurements.length;
    views["annotation-actions"].hidden = !selectedAnnotation || tool !== "select" || Boolean(annotationDraft);
    for (const action of ["edit-annotation", "move-annotation", "delete-annotation"]) actions[action].disabled = running || active;
    views.erase.hidden = tool !== "erase" || !settings;
    canvas.dataset.tool = tool;
    const finishable = tool === "spline" || tool === "polyline";
    views.finish.hidden = !finishable || pending.length < 2;
    actions.finish.disabled = pending.length < 2;
    actions.close.disabled = pending.length < 3;
    views["mirror-controls"].hidden = tool !== "mirror";
    if (tool === "mirror") for (const mode of Object.keys(MIRROR_MODES)) {
      const button = actions[`mirror-${mode}`];
      button.setAttribute("aria-pressed", String(mode === mirrorMode));
      button.disabled = running;
    }
    actions["mirror-cancel"].disabled = running;
    const step = toolInstruction();
    views["tool-step"].hidden = !step;
    if (views["tool-step"].textContent !== step) views["tool-step"].textContent = step;
    views.context.hidden = [...views.context.children].every(child => child.hidden);
    const edgeCount = Array.from(selectedEdges.values()).reduce((total, edges) => total + edges.size, 0);
    const selection = [...new Map([...items, ...current.entities.filter(entity => selectedEdges.has(entity.id))]
      .map(entity => [entity.id, entity])).values()];
    updateSavedPartSelection(selection, selectionFromCanvas);
    const needsReview = selection.filter(entity => entity.importDamaged).length;
    const onlyGroup = count === 1 && !edgeCount && units.groups.size;
    if (selectedAnnotation) {
      views.selection.textContent = selectedAnnotation.kind === "text" ? "Надпись" : "Выноска";
    } else if (selectedMeasurement) {
      views.selection.textContent = `Измерение · ${measurementText(selectedMeasurement)}`;
    } else if (count + edgeCount === 1) {
      const [entity] = selection;
      const polyline = entity.type === "polyline" && !edgeCount;
      const entityLabel = isCutNotch(entity) ? "Надсечка" : ENTITY_NAMES[entity.type] || entity.type;
      views.selection.textContent = onlyGroup ? "" : [edgeCount ? "Ребро полилинии" : entityLabel, entity.layer,
        !edgeCount && isClosedContour(entity) ? "Замкнутый контур" : "",
        polyline ? entity.joined ? "Единая траектория" : `Сегменты: ${entity.points.length - Number(!entity.closed)}` : "",
        polyline && !entity.joined && entity.points.length > 32 ? "Alt+щелчок — выбрать ребро" : "",
        entity.reference ? "вспомогательный" : "", entity.importDamaged ? "Проверьте после импорта" : ""].filter(Boolean).join(" · ");
    } else {
      views.selection.textContent = [
        count || !edgeCount ? `Выбрано объектов: ${count}` : "",
        edgeCount ? `Выбрано рёбер: ${edgeCount}` : "",
        needsReview ? `Требуют проверки после импорта: ${needsReview}` : "",
      ].filter(Boolean).join(" · ");
    }
    views["selection-summary"].hidden = Boolean(onlyGroup || !count && !edgeCount && !selectedMeasurement && !selectedAnnotation || tool !== "select");
    actions["repair-part"].hidden = tool !== "select" || units.groups.size > 0 || !selection.length
      || !selection.every(entity => !entity.notch && entity.type !== "point");
    actions["repair-part"].disabled = running || active;
    actions["repair-part"].querySelector("span").textContent = selection.length === 1 && isRecoveredSegment(selection[0])
      ? "Оставить отрезок" : "Восстановить деталь";
    actions.simplify.hidden = tool !== "select" || !selection.some(simplifiable);
    actions.simplify.disabled = running || active;
    actions.reference.hidden = !first || tool !== "select" || items.every(entity => entity.type === "point");
    actions.reference.disabled = running || active;
    actions.reference.querySelector("span").textContent = items.every(entity => entity.reference) ? "Назначить для реза" : "Сделать вспомогательным";
    views["selection-tools"].hidden = actions["repair-part"].hidden && actions.simplify.hidden && actions.reference.hidden;
    draw();
  }

  function rememberEdit(restoreView = false) {
    previous.push({ drawing: current, measurements, model3d, view: restoreView ? { center, scale } : null });
    if (previous.length > 50) previous.shift();
    future.length = 0;
    patternWorkspace?.updateHistory();
  }

  function changeMeasurements(next) {
    rememberEdit();
    measurements = next;
    selectedMeasurement = null;
    update();
  }

  function commit(entities, { warnings = current.warnings, ids = selected, amend = false, nextMeasurements = measurements,
    patterns = current.patterns, nextAnnotations = current.cadAnnotations, importing = false } = {}) {
    if (!importing && createsMicroSegment(entities, byId)) {
      log("Правка создаёт отрезок меньше точности резки. Измените размер или положение точки.", true);
      update();
      return false;
    }
    if (!amend) rememberEdit(importing);
    copyArray = null;
    arrayInput = "";
    future.length = 0;
    measurements = nextMeasurements;
    selectedMeasurement = null;
    const oldEntities = current.entities;
    setCurrent({ entities, warnings, ...(patterns ? { patterns } : {}),
      ...(annotationEnabled ? { cadAnnotations: retainAnnotationAnchors(nextAnnotations, entities) } : {}) });
    if (ids !== selected) selectedEdges.clear();
    selected = new Set([...ids].filter(id => canvasShows(byId.get(id))));
    updateWarnings(warnings);
    update();
    if (model3d?.state?.cadLinks) trackLinkedEdits(oldEntities);
    return true;
  }

  function choose(next) {
    if (savingPairs) return;
    if (pairing) setPairing(false);
    closeContextMenu();
    clearPointerMove();
    cancelGesture();
    clearOffset();
    if (tool === next && isMeasure(tool)) next = "select";
    tool = next;
    selectedMeasurement = null;
    selectedAnnotation = hoverAnnotation = leaderDraft = leaderHover = movingAnnotation = null;
    canvas.classList.remove("is-annotation-hover");
    if (next.startsWith("annotation-")) canvasLayers.add("text");
    drawingReference = false;
    copyMode = false;
    pastePlacement = null;
    copyArray = null;
    arrayInput = "";
    if (OBJECT_TRANSFORMS.has(next)) for (const id of selectedEdges.keys()) selected.add(id);
    mirrorMode = "points";
    mirrorEdge = null;
    scaleSide = null;
    placingNotch = false;
    scaleIds = tool === "scale" ? familyIds(selected) : new Set();
    scaleBox = tool === "scale" ? selectionBounds() : null;
    if (next !== "select") selectedEdges.clear();
    pending = [];
    resetArcPlacement();
    resetDirectDistance();
    cursor = shiftGuide = null;
    clearSnapGuides();
    hover = notchTarget = trackingSource = null;
    lastPointer = null;
    log();
    update();
    canvas.focus({ preventScroll: true });
  }

  function clearSnapGuides() {
    snap = guideOrigin = guideReference = null;
    snapType = "";
    visibleGuide = null;
  }

  function openParameters(command = insertPointsTarget ? "insert-points" : tool) {
    if (running || root.querySelector("dialog[open]")) return;
    showTools(false);
    parameterCommand = command;
    if (command === "notch-depth-all") {
      optionBeforeBulkDepth = fields.option.value;
      fields.option.value = "";
    }
    if (command === "fillet") fields.option.value = filletRadius;
    const [title, label, submit] = TOOL_PARAMETERS[command];
    views["parameter-title"].textContent = title;
    const scaling = command === "scale";
    views["option-label"].textContent = scaling ? `${scaleSide.axis === 0 ? "Ширина" : "Высота"}, мм` : label;
    views["option-button"].textContent = submit;
    views["scale-mode"].hidden = !scaling;
    views["notch-series"].hidden = command !== "notch-series";
    actions["relocate-notch"].hidden = command !== "notch-edit";
    fields.option.inputMode = command === "insert-points" ? "numeric" : "decimal";
    parameterError();
    parameterDialog.showModal();
    fields.option.focus({ preventScroll: true });
    fields.option.select();
    if (scaling) draw();
  }

  function parameterError(message = "") {
    views["parameter-error"].textContent = message;
    views["parameter-error"].hidden = !message;
  }

  function closeParameters() {
    if (parameterCommand === "notch-depth-all") fields.option.value = optionBeforeBulkDepth;
    parameterCommand = null;
    parameterDialog.close();
    canvas.focus({ preventScroll: true });
  }

  function cancelParameters() {
    const command = parameterCommand;
    closeParameters();
    if (command === "notch-depth-all" || command === "fillet") return;
    if (insertPointsTarget) {
      insertPointsTarget = null;
      return;
    }
    if (tool === "scale") {
      scaleSide = null;
      update();
    } else choose("select");
  }

  function undo(from, to) {
    if (!from.length || historyBusy() || gesture?.type === "grip" || offsetPreview || notchPreview) return;
    cancelGesture();
    const snapshot = from.pop();
    to.push({ drawing: current, measurements, model3d, view: snapshot.view ? { center, scale } : null });
    if (snapshot.view) ({ center, scale } = snapshot.view);
    setCurrent(snapshot.drawing);
    measurements = snapshot.measurements;
    selected = new Set();
    selectedEdges.clear();
    choose(tool === "erase" ? "erase" : "select");
    updateWarnings(current.warnings);
    if (model3d && snapshot.model3d?.id === model3d.id) {
      const changed = snapshot.model3d !== model3d;
      if (changed) adoptAttachment(snapshot.model3d, true);
      else if (model3d.state?.cadLinks) trackLinkedEdits([]);
    }
    patternWorkspace?.updateHistory();
  }

  function historyBusy() {
    return Boolean(running || reverseEdit || projectionRequest || projectionMerge || patternWorkspace?.busy());
  }

  function screen([x, y]) {
    return [width / 2 + (x - center[0]) * scale, height / 2 - (y - center[1]) * scale];
  }

  function world([x, y]) {
    return [center[0] + (x - width / 2) / scale, center[1] - (y - height / 2) / scale];
  }

  function screenEvent(event) {
    const box = canvas.getBoundingClientRect();
    return [event.clientX - box.left, event.clientY - box.top];
  }

  function gridStep() {
    const target = 25 / scale;
    const unit = 10 ** Math.floor(Math.log10(target));
    return unit * ([1, 2, 5, 10].find(interval => interval * unit >= target) || 10);
  }

  function pathLine(points, stroke = () => context.stroke()) {
    if (!points.length) return;
    context.beginPath();
    traceEntityPath({ type: "line" }, points);
    stroke();
  }

  function selectionBounds(entities = selectedEntities()) {
    const points = entities.flatMap(entity => {
      const [left, bottom, right, top] = geometry(entity).bounds;
      return [[left, bottom], [right, top]];
    });
    const bounds = geometryBounds(points);
    return bounds.every(Number.isFinite) ? bounds : null;
  }

  function scaleHandles() {
    const [left, bottom, right, top] = scaleBox;
    const middleX = (left + right) / 2;
    const middleY = (bottom + top) / 2;
    return [
      { axis: 0, point: [left, middleY], origin: [right, middleY] },
      { axis: 0, point: [right, middleY], origin: [left, middleY] },
      { axis: 1, point: [middleX, bottom], origin: [middleX, top] },
      { axis: 1, point: [middleX, top], origin: [middleX, bottom] },
    ].filter(({ axis, point, origin }) => Math.abs(point[axis] - origin[axis]) > CAD_POINT_EPSILON);
  }

  function scaleHandleAt(at, handles = scaleHandles()) {
    let nearest = null;
    let distanceLimit = 10;
    for (const handle of handles) {
      const gap = distance(screen(handle.point), at);
      if (gap > distanceLimit || nearest && gap === distanceLimit) continue;
      nearest = handle;
      distanceLimit = gap;
    }
    return nearest;
  }

  function scaleParameters(side, size, proportional) {
    const { axis, point, origin } = side;
    const factor = size / Math.abs(point[axis] - origin[axis]);
    return { origin, sx: axis === 0 || proportional ? factor : 1, sy: axis === 1 || proportional ? factor : 1 };
  }

  function currentScalePreview() {
    if (gesture?.type === "scale") return gesture.parameters;
    if (!parameterDialog.open || !scaleSide) return null;
    const size = validSize(fields.option.value);
    if (!Number.isFinite(size)) return null;
    const parameters = scaleParameters(scaleSide, size, fields.proportional.checked);
    return parameters.sx !== 1 || parameters.sy !== 1 ? parameters : null;
  }

  function drawScaleFrame(preview) {
    const scaling = gesture?.type === "scale";
    const handles = scaleHandles();
    const hovered = !gesture && !running && !parameterDialog.open && lastPointer
      ? scaleHandleAt(lastPointer.at, handles) : null;
    const ready = scaling ? scaleSide : hovered;
    const axis = ready && (ready.axis === 0 ? "x" : "y");
    if (axis && canvas.dataset.scaleAxis !== axis) canvas.dataset.scaleAxis = axis;
    else if (!axis && canvas.dataset.scaleAxis) delete canvas.dataset.scaleAxis;
    const [left, bottom, right, top] = scaleBox;
    const [leftX, topY] = screen([left, top]);
    const [rightX, bottomY] = screen([right, bottom]);
    context.save();
    context.strokeStyle = CAD_SELECTED_COLOR;
    context.lineWidth = 1;
    context.setLineDash([5, 4]);
    context.strokeRect(leftX, topY, rightX - leftX, bottomY - topY);
    context.setLineDash([]);
    if (preview) {
      const { origin, sx, sy } = preview;
      const pointTransform = ([x, y]) => [origin[0] + (x - origin[0]) * sx, origin[1] + (y - origin[1]) * sy];
      drawSelectionPreview(pointTransform, Array.from(scaleIds, id => byId.get(id)));
      const target = pointTransform(scaleSide.point);
      drawTransformGuide(origin, target);
      const [x, y] = screen(origin);
      context.fillStyle = CAD_TRANSFORM_COLOR;
      context.fillRect(x - 3, y - 3, 6, 6);
      drawTransformLabel(target, `${format((right - left) * sx)} × ${format((top - bottom) * sy)} мм`);
    } else {
      for (const handle of handles) {
        const [x, y] = screen(handle.point);
        const active = handle === hovered || scaleSide?.axis === handle.axis && handle.point[handle.axis] === scaleSide.point[handle.axis];
        const radius = active ? 7 : 5;
        context.fillStyle = active ? CAD_SELECTED_COLOR : "#fff";
        context.fillRect(x - radius, y - radius, radius * 2, radius * 2);
        context.strokeRect(x - radius, y - radius, radius * 2, radius * 2);
      }
    }
    context.restore();
  }

  function guideTarget(point, accepted = () => true) {
    return hit(point, entity => !entity.notch && accepted(entity), 10 / scale, false);
  }

  function projectToGuide(point, origin, direction) {
    return add(origin, mul(direction, dot(sub(point, origin), direction)));
  }

  function projectedSnap(point, reference, label) {
    snap = point;
    guideReference = reference;
    snapType = label;
    return snap;
  }

  function updateScaleGesture(point, shift, bypass = false) {
    const { axis, point: handle, origin } = scaleSide;
    const direction = Math.sign(handle[axis] - origin[axis]);
    const hovered = shift && !bypass ? guideTarget(point, entity => !scaleIds.has(entity.id)) : null;
    const contact = hovered && direction * (hovered.point[axis] - origin[axis]) > CAD_POINT_EPSILON ? hovered : null;
    const moved = contact ? contact.point[axis] : handle[axis] + point[axis] - world(gesture.start)[axis];
    const size = Math.max(CAD_POINT_EPSILON, direction * (moved - origin[axis]));
    clearSnapGuides();
    if (!bypass) {
      visibleGuide = axisGuide(origin, 1 - axis);
      if (contact) projectedSnap(handle.map((value, index) => index === axis ? moved : value), contact.point, "По оси масштаба");
    }
    gesture.parameters = scaleParameters(scaleSide, size, shift || fields.proportional.checked);
  }

  function applyScale(parameters) {
    if (!parameters || parameters.sx === 1 && parameters.sy === 1) return;
    void editOnServer("scale", { ids: [...selected], ...parameters });
  }

  function drawGrid() {
    const step = gridStep();
    const topLeft = world([0, 0]);
    const bottomRight = world([width, height]);
    context.strokeStyle = fields.grid.checked ? "#d4e4ee" : "#e6e6e6";
    context.lineWidth = 1;
    context.beginPath();
    for (let x = Math.ceil(topLeft[0] / step); x <= bottomRight[0] / step; x++) {
      const pixel = Math.round(screen([x * step, 0])[0]) + .5;
      context.moveTo(pixel, 0);
      context.lineTo(pixel, height);
    }
    for (let y = Math.ceil(bottomRight[1] / step); y <= topLeft[1] / step; y++) {
      const pixel = Math.round(screen([0, y * step])[1]) + .5;
      context.moveTo(0, pixel);
      context.lineTo(width, pixel);
    }
    context.stroke();
    const [originX, originY] = screen([0, 0]).map(coordinate => Math.round(coordinate) + .5);
    context.strokeStyle = "#aaa";
    context.beginPath();
    if (originX >= 0 && originX <= width) {
      context.moveTo(originX, 0);
      context.lineTo(originX, height);
    }
    if (originY >= 0 && originY <= height) {
      context.moveTo(0, originY);
      context.lineTo(width, originY);
    }
    context.stroke();
    context.fillStyle = "#4b4b4b";
    context.font = "11px Inter, Segoe UI, sans-serif";
    if (originX >= 0 && originX <= width && originY >= 0 && originY <= height) {
      context.fillText("0", originX + 5, originY + 14);
    }
  }

  function traceArc({ center, radius, startAngle = 0, sweep = 360 }) {
    context.arc(...screen(center), radius * scale, -startAngle * DEG,
      -(startAngle + sweep) * DEG, sweep > 0);
  }

  function traceNativePath(entity, path) {
    if (entity.type === "circle" || entity.type === "arc") {
      traceArc(entity);
    } else if (entity.type === "ellipse") {
      const { center, axis, ratio, startAngle, sweep } = entity;
      const radius = norm(axis) * scale;
      context.ellipse(...screen(center), radius, radius * ratio, -angle(axis) * DEG,
        -startAngle * DEG, -(startAngle + sweep) * DEG, sweep > 0);
    } else if (entity.type === "polyline" && entity.bulges?.some(Boolean)) {
      const { points, closed } = entity;
      context.moveTo(...screen(points[0]));
      for (let index = 0; index < points.length - Number(!closed); index++) {
        const { end, arc } = polylineEdge(entity, index);
        if (arc) traceArc(arc);
        else context.lineTo(...screen(end));
      }
    } else if (path.length) {
      context.moveTo(...screen(path[0]));
      for (let index = 1; index < path.length; index++) context.lineTo(...screen(path[index]));
    }
  }

  function nativePathExtent(entity, path) {
    const extent = (point, radius = 0) => Math.max(...screen(point).map(Math.abs)) + radius * scale;
    if (entity.type === "circle" || entity.type === "arc") return extent(entity.center, entity.radius);
    if (entity.type === "ellipse") return extent(entity.center, norm(entity.axis));
    const limit = NATIVE_CANVAS_LIMIT_PX / pixelRatio;
    let maximum = 0;
    for (const point of path) {
      maximum = Math.max(maximum, extent(point));
      if (maximum > limit) return maximum;
    }
    if (entity.type === "polyline" && entity.bulges?.some(Boolean)) {
      for (let index = 0; index < entity.points.length - Number(!entity.closed); index++) {
        const { arc } = polylineEdge(entity, index);
        if (arc) maximum = Math.max(maximum, extent(arc.center, arc.radius));
        if (maximum > limit) break;
      }
    }
    return maximum;
  }

  function clippedStroke(bounds) {
    let previous = null;
    return (start, end) => {
      let first = 0;
      let last = 1;
      if (!within(start, bounds) || !within(end, bounds)) {
        const delta = sub(end, start);
        for (let axis = 0; axis < 2; axis++) {
          if (!delta[axis]) {
            if (start[axis] < bounds[axis] || start[axis] > bounds[axis + 2]) { previous = null; return; }
            continue;
          }
          const a = (bounds[axis] - start[axis]) / delta[axis];
          const b = (bounds[axis + 2] - start[axis]) / delta[axis];
          first = Math.max(first, Math.min(a, b));
          last = Math.min(last, Math.max(a, b));
        }
        if (first > last) { previous = null; return; }
      }
      const from = first === 0 ? start : mix(start, end, first);
      const to = last === 1 ? end : mix(start, end, last);
      if (!previous || previous[0] !== from[0] || previous[1] !== from[1]) context.moveTo(...from);
      context.lineTo(...to);
      previous = to;
    };
  }

  function tracePrecisePath(entity, path, project, stretch = 1) {
    const bounds = [-12, -12, width + 12, height + 12];
    const segment = clippedStroke(bounds);
    const tolerance = CURVE_STROKE_TOLERANCE_PX / pixelRatio;
    function curve(shape, pointAt, radius, sweep) {
      const sample = t => project(pointAt(shape, t));
      const radians = Math.abs(sweep) * DEG;
      const error = radius * scale * stretch * radians ** 2 / 8;
      // Chord error bounds both the subdivision tolerance and the offscreen rejection.
      function span(first, last, a, b, deviation) {
        if (Math.max(a[0], b[0]) + deviation < bounds[0] || Math.min(a[0], b[0]) - deviation > bounds[2]
            || Math.max(a[1], b[1]) + deviation < bounds[1] || Math.min(a[1], b[1]) - deviation > bounds[3]) return;
        if (deviation <= tolerance) {
          segment(a, b);
          return;
        }
        const middle = (first + last) / 2;
        const point = sample(middle);
        span(first, middle, a, point, deviation / 4);
        span(middle, last, point, b, deviation / 4);
      }
      span(0, 1, sample(0), sample(1), error);
    }
    if (entity.type === "arc" || entity.type === "circle") {
      const arc = entity.type === "circle" ? { ...entity, startAngle: 0, sweep: 360 } : entity;
      curve(arc, arcPoint, arc.radius, arc.sweep);
    } else if (entity.type === "ellipse") {
      curve(entity, ellipsePoint, norm(entity.axis), entity.sweep);
    } else if (entity.type === "polyline" && entity.bulges?.some(Boolean)) {
      for (let index = 0; index < entity.points.length - Number(!entity.closed); index++) {
        const { start, end, arc } = polylineEdge(entity, index);
        if (arc) curve(arc, arcPoint, arc.radius, arc.sweep);
        else segment(project(start), project(end));
      }
    } else if (path.length) {
      let start = project(path[0]);
      for (let index = 1; index < path.length; index++) {
        const end = project(path[index]);
        segment(start, end);
        start = end;
      }
    }
  }

  function traceEntityPath(entity, path) {
    if (nativePathExtent(entity, path) * pixelRatio <= NATIVE_CANVAS_LIMIT_PX) traceNativePath(entity, path);
    else tracePrecisePath(entity, path, screen);
  }

  function isSavedContour(entity) {
    return savedPartEntityIds.has(entity.id) && !entity.importDamaged && !entity.reference && !entity.notch;
  }

  function drawEntity(entity, highlighted = false, preview = false, focus = false, pair = false) {
    const cached = geometry(entity);
    const { bounds } = cached;
    const [minX, maxY] = world([-10, -10]);
    const [maxX, minY] = world([width + 10, height + 10]);
    const margin = entity.type === "spline" ? SPLINE_TOLERANCE_MM : 0;
    if (bounds[2] + margin < minX || bounds[0] - margin > maxX || bounds[3] + margin < minY || bounds[1] - margin > maxY) return;
    const saved = isSavedContour(entity);
    const notch = isCutNotch(entity);
    const baseColor = entity.importDamaged ? "#b00020" : notch ? CAD_NOTCH_COLOR : saved ? CAD_SAVED_PART_COLOR
      : entity.reference ? CAD_REFERENCE_COLOR : "#171717";
    const overlay = highlighted && (entity.importDamaged || notch || saved);
    context.strokeStyle = pair ? CAD_PAIR_COLOR : highlighted ? CAD_SELECTED_COLOR : baseColor;
    context.lineWidth = focus || overlay ? 5 : highlighted ? 3 : preview || notch || entity.importDamaged ? 2.25 : 1.5;
    context.setLineDash(entity.reference ? CAD_REFERENCE_DASH : []);
    context.beginPath();
    if (entity.type === "point") {
      const [x, y] = screen(entity.point);
      context.setLineDash([]);
      context.moveTo(x - 5, y);
      context.lineTo(x + 5, y);
      context.moveTo(x, y - 5);
      context.lineTo(x, y + 5);
    } else {
      traceEntityPath(entity, viewportPath(entity, cached));
    }
    context.stroke();
    if (overlay) {
      context.strokeStyle = baseColor;
      context.lineWidth = 2;
      context.stroke();
    }
    context.setLineDash([]);
  }

  function drawSelectionPreview(pointTransform, entities = Array.from(familyIds(selected), id => byId.get(id))) {
    const [minX, maxY] = world([-10, -10]);
    const [maxX, minY] = world([width + 10, height + 10]);
    const transformedCenter = pointTransform(center);
    // Measure the basis over a longer span to retain precision far from the drawing origin.
    const basisLength = 1024;
    const [xx, xy] = mul(sub(pointTransform(add(center, [basisLength, 0])), transformedCenter), 1 / basisLength);
    const [yx, yy] = mul(sub(pointTransform(add(center, [0, basisLength])), transformedCenter), 1 / basisLength);
    const [centerX, centerY] = screen(transformedCenter);
    const offsetX = centerX - (xx * width - yx * height) / 2;
    const offsetY = centerY - (-xy * width + yy * height) / 2;
    const stretch = Math.hypot(xx, xy, yx, yy);
    const project = point => screen(pointTransform(point));
    context.save();
    context.lineJoin = "round";
    for (const entity of entities) {
      if (!canvasShows(entity)) continue;
      const cached = geometry(entity);
      const [left, bottom, right, top] = cached.bounds;
      const margin = entity.type === "spline" ? SPLINE_TOLERANCE_MM : 0;
      const corners = [[left - margin, bottom - margin], [left - margin, top + margin],
        [right + margin, bottom - margin], [right + margin, top + margin]];
      const [x1, y1, x2, y2] = geometryBounds(corners.map(pointTransform));
      if (x2 < minX || x1 > maxX || y2 < minY || y1 > maxY) continue;
      context.strokeStyle = CAD_TRANSFORM_COLOR;
      const notch = isCutNotch(entity);
      context.lineWidth = notch ? 4 : 2.5;
      if (entity.type === "point") {
        const [x, y] = screen(pointTransform(entity.point));
        context.setLineDash([]);
        context.beginPath();
        context.moveTo(x - 5, y);
        context.lineTo(x + 5, y);
        context.moveTo(x, y - 5);
        context.lineTo(x, y + 5);
        context.stroke();
      } else {
        context.setLineDash(entity.reference ? CAD_REFERENCE_DASH : []);
        context.beginPath();
        const path = viewportPath(entity, cached);
        const extent = nativePathExtent(entity, path) * Math.max(1, stretch) + Math.max(Math.abs(offsetX), Math.abs(offsetY));
        if (extent * pixelRatio <= NATIVE_CANVAS_LIMIT_PX) {
          context.save();
          context.transform(xx, -xy, -yx, yy, offsetX, offsetY);
          traceNativePath(entity, path);
          context.restore();
        } else tracePrecisePath(entity, path, project, stretch);
        context.stroke();
        if (notch) {
          context.strokeStyle = CAD_NOTCH_COLOR;
          context.lineWidth = 1.75;
          context.stroke();
        }
      }
    }
    context.restore();
  }

  function drawTransformGuide(...points) {
    context.save();
    context.strokeStyle = CAD_TRANSFORM_COLOR;
    context.lineWidth = 1.25;
    context.setLineDash([6, 4]);
    pathLine(points);
    context.restore();
  }

  function drawTransformLabel(point, text, color = CAD_TRANSFORM_COLOR, verticalOffset = -26) {
    const [px, py] = screen(point);
    context.save();
    context.font = "600 12px system-ui, sans-serif";
    const labelWidth = context.measureText(text).width + 12;
    const x = Math.max(4, Math.min(width - labelWidth - 4, px + 10));
    const y = Math.max(4, Math.min(height - 25, py + verticalOffset));
    context.fillStyle = "#f8f4ff";
    context.fillRect(x, y, labelWidth, 21);
    context.fillStyle = color;
    context.textBaseline = "middle";
    context.fillText(text, x + 6, y + 10.5);
    context.restore();
  }

  function drawCopyBadge([pointerX, pointerY]) {
    const radius = 11;
    const inset = radius + 4;
    const x = Math.max(inset, pointerX - 25);
    const verticalOffset = pointerX - x < 18 && pointerY + 25 <= height - inset ? 25 : -18;
    const y = Math.max(inset, Math.min(height - inset, pointerY + verticalOffset));
    context.save();
    context.setLineDash([]);
    context.beginPath();
    context.arc(x, y, radius, 0, 2 * Math.PI);
    context.fillStyle = "#1857d6";
    context.fill();
    context.strokeStyle = "#fff";
    context.lineWidth = 2;
    context.stroke();

    context.beginPath();
    context.moveTo(x - 5, y);
    context.lineTo(x + 5, y);
    context.moveTo(x, y - 5);
    context.lineTo(x, y + 5);
    context.lineWidth = 3;
    context.lineCap = "round";
    context.stroke();
    context.restore();
  }

  function placementTransform(base, target) {
    const delta = sub(target, base);
    return norm(delta) < EPSILON ? null : point => add(point, delta);
  }

  function reflectionTransform(base, target) {
    const delta = sub(target, base);
    const axis = mul(delta, 1 / norm(delta));
    return point => {
      const vector = sub(point, base);
      return add(base, sub(mul(axis, 2 * dot(vector, axis)), vector));
    };
  }

  function drawPlacementPreview(base, target) {
    const pointTransform = placementTransform(base, target);
    if (!pointTransform) return;
    drawSelectionPreview(pointTransform);
    const delta = sub(target, base);
    if (Math.abs(delta[0] * scale) > 2 && Math.abs(delta[1] * scale) > 2) drawTransformGuide(base, [target[0], base[1]], target);
    drawTransformGuide(base, target);
    drawTransformLabel(mix(base, target, .5), `ΔX ${format(delta[0])} · ΔY ${format(delta[1])} мм`);
    const [x, y] = screen(base);
    context.fillStyle = CAD_TRANSFORM_COLOR;
    context.fillRect(x - 3, y - 3, 6, 6);
  }

  function currentMirrorAxis(point) {
    if (mirrorMode === "edge") return mirrorEdge && [mirrorEdge.start, mirrorEdge.end];
    if (mirrorMode === "points") {
      return pending.length && point && distance(pending[0], point) * scale > 2 ? [pending[0], point] : null;
    }
    const bounds = !point && selectionBounds();
    const base = point || (bounds && mix(bounds.slice(0, 2), bounds.slice(2), .5));
    if (!base) return null;
    const direction = mirrorMode === "vertical" ? [0, 1] : [1, 0];
    return [base, add(base, direction)];
  }

  function drawMirrorPreview(point) {
    const axis = currentMirrorAxis(point);
    if (axis) {
      if (views.message.textContent === MIRROR_AXIS_WARNING[mirrorMode]) log();
      const [base, target] = axis;
      drawSelectionPreview(reflectionTransform(base, target));
      const delta = sub(target, base);
      const direction = mul(delta, 1 / norm(delta));
      const nearCenter = add(base, mul(direction, dot(sub(center, base), direction)));
      const extent = mul(direction, Math.hypot(width, height) / scale);
      drawTransformGuide(sub(nearCenter, extent), add(nearCenter, extent));
      if (mirrorMode === "edge") {
        context.save();
        context.strokeStyle = CAD_SNAP_COLOR;
        context.lineWidth = 2.25;
        context.setLineDash([]);
        pathLine(axis);
        context.restore();
      }
      drawTransformLabel(point || base, "Ось отражения");
    }
    if (pending.length) {
      const [x, y] = screen(pending[0]);
      context.fillStyle = CAD_TRANSFORM_COLOR;
      context.fillRect(x - 3, y - 3, 6, 6);
    }
  }

  function styleDrawingPreview() {
    context.strokeStyle = drawingReference ? CAD_REFERENCE_COLOR : "#171717";
    context.setLineDash(drawingReference ? CAD_REFERENCE_DASH : []);
  }

  function drawArcPreview(point) {
    const [start, end] = pending;
    if (!start || (!end && !point)) return;
    const symmetric = arcSymmetry && snapType === ARC_CUES.symmetry.label;
    context.save();
    context.strokeStyle = symmetric ? ARC_CUES.symmetry.color : CAD_SNAP_COLOR;
    context.lineWidth = 1.25;
    context.setLineDash([5, 4]);
    pathLine([start, end || point]);
    if (!end && arcSymmetry) {
      context.strokeStyle = ARC_CUES.symmetry.color;
      pathLine([start, arcSymmetry.corner, arcSymmetry.point]);
      const [x, y] = screen(arcSymmetry.point);
      context.beginPath();
      context.arc(x, y, 4, 0, Math.PI * 2);
      context.stroke();
    }
    if (end) {
      const { middle, normal } = arcFrame();
      const extent = mul(normal, Math.hypot(width, height) / scale);
      const bulge = point ? dot(sub(point, middle), normal) : 0;
      const cue = nearestArcBulge(bulge, .25 / scale);
      const color = cue ? ARC_CUES[cue.kind].color : CAD_SNAP_COLOR;
      context.strokeStyle = color;
      pathLine([sub(middle, extent), add(middle, extent)]);
      const arc = point && creation([start, end, point]);
      if (arc) {
        styleDrawingPreview();
        context.lineWidth = 2.5;
        context.beginPath();
        traceEntityPath(arc);
        context.stroke();
        if (cue && !distanceInput) drawTransformLabel(point, `R ${format(arc.radius)} мм`, color, 11);
        else drawTransformLabel(mix(middle, point, .45), `R ${format(arc.radius)} мм`, color);
      }
    }
    context.restore();
  }

  function draw() {
    if (existingPart) positionPartSheet();
    context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
    context.clearRect(0, 0, width, height);
    context.miterLimit = 2;
    drawGrid();
    const scalePreview = tool === "scale" && scaleBox && currentScalePreview();
    const shown = offsetPreview ? previewEntities() : notchPreview?.entities || gesture?.entities || current.entities;
    const offsetResult = shown !== current.entities ? offsetPreview?.result : null;
    const isSelected = entity => selected.has(entity.id) || (groupAt(entity) && selected.has(entity.parentId));
    const hoveredGroup = hover && groupAt(hover);
    for (const entity of shown) {
      if (!canvasShows(entity) || scalePreview && scaleIds.has(entity.id)) continue;
      if (!offsetPreview && !notchPreview && isSelected(entity)) continue;
      if (!inActiveGroup(entity)) context.globalAlpha = .25;
      drawEntity(entity, offsetResult?.ids.has(entity.parentId || entity.id), Boolean(hover?.id === entity.id || hoveredGroup && inActiveGroup(entity) && groupAt(entity) === hoveredGroup
        || offsetPreview?.originals.has(entity.parentId || entity.id) || notchPreview?.ids.includes(entity.id)));
      context.globalAlpha = 1;
    }
    if (shown === current.entities && !scalePreview) {
      if (focusedSavedPart && !pairing) {
        for (const entity of savedPartEntities()) if (canvasShows(entity)) drawEntity(entity, false, false, true);
      }
      const linkedIds = pairing ? (pairAnchor ? [pairAnchor] : []) : focusedSavedPart?.pairedPartIds ?? [];
      const linkedEntities = new Set();
      for (const id of linkedIds) {
        for (const entity of savedPartEntities(savedPartsById.get(id) ?? null)) {
          if (canvasShows(entity) && !linkedEntities.has(entity.id)) drawEntity(entity, false, false, true, !pairing);
          linkedEntities.add(entity.id);
        }
      }
      if (pairing && pairHover) {
        for (const entity of savedPartEntities(pairHover.part)) {
          if (canvasShows(entity)) drawEntity(entity, false, false, true, true);
        }
      }
    }
    for (const entity of shown) {
      if (!canvasShows(entity) || offsetPreview || notchPreview) continue;
      if (isSelected(entity) && !scalePreview) drawEntity(entity, true);
      const edges = selectedEdges.get(entity.id);
      if (edges) {
        const saved = isSavedContour(entity);
        context.strokeStyle = CAD_SELECTED_COLOR;
        context.lineWidth = entity.importDamaged || saved ? 4.5 : 3;
        context.setLineDash(entity.reference ? CAD_REFERENCE_DASH : []);
        for (const index of edges) drawEdge(entity, index);
        if (entity.importDamaged || saved) {
          context.strokeStyle = saved ? CAD_SAVED_PART_COLOR : "#b00020";
          context.lineWidth = 1.5;
          for (const index of edges) drawEdge(entity, index);
        }
        context.setLineDash([]);
      }
    }
    if (tool === "select" && !gesture && !offsetPreview && !notchPreview && !selectedEdges.size) {
      const { groups, count } = selectionUnits(selected);
      const box = count === 1 && groups.size && selectionBounds();
      if (box) {
        const [left, top] = screen([box[0], box[3]]);
        const [right, bottom] = screen([box[2], box[1]]);
        context.strokeStyle = CAD_SELECTED_COLOR;
        context.lineWidth = 1;
        context.setLineDash([5, 4]);
        context.strokeRect(left - 4, top - 4, right - left + 8, bottom - top + 8);
        context.setLineDash([]);
      }
    }
    const owner = gripOwner();
    if (owner && !offsetPreview && !notchPreview) {
      const entity = shown.find(item => item.id === owner.id);
      for (const [index, grip] of selectedGrips(entity)) {
        const [x, y] = screen(grip);
        context.fillStyle = gesture?.type === "grip" && gesture.id === entity.id && gesture.index === index ? "#171717" : "#fff";
        context.strokeStyle = "#171717";
        context.lineWidth = 1.5;
        context.fillRect(x - 3, y - 3, 6, 6);
        context.strokeRect(x - 3, y - 3, 6, 6);
      }
    }
    const previewPoint = typedDistancePoint() || cursor;
    drawDirectDistance();
    if (tool === "offset") drawOffsetGuide();
    if (tool === "arc") drawArcPreview(previewPoint);
    else if (pending.length && previewPoint && DRAW[tool]) {
      const points = [...pending, previewPoint];
      const provisional = creation(points, false, true);
      styleDrawingPreview();
      context.lineWidth = 1.5;
      if (provisional) {
        context.beginPath();
        traceEntityPath(provisional, samples(provisional));
        context.stroke();
      } else pathLine(points);
      context.setLineDash([]);
    } else if (tool === "rotate") {
      drawRotationPreview(cursor);
    } else if (tool === "mirror") {
      drawMirrorPreview(cursor);
    } else if (pending.length && previewPoint && tool === "move") {
      drawPlacementPreview(pending[0], previewPoint);
    }
    if (pastePlacement && cursor) {
      const delta = sub(cursor, pastePlacement.anchor);
      drawSelectionPreview(point => add(point, delta), pastePlacement.entities);
    }
    if (pastePlacement) drawTransformLabel(previewPoint || pending.at(-1) || center, "+");
    if (tool === "scale" && scaleBox) drawScaleFrame(scalePreview);
    else if (canvas.dataset.scaleAxis) delete canvas.dataset.scaleAxis;
    const measurementPreview = tool === "measure" && pending.length && previewPoint
      ? { points: [pending[0], previewPoint] }
      : isArcMeasure(tool) && cursor ? arcMeasurementAt(cursor) : null;
    if (showMeasurements() || isMeasure(tool)) drawMeasurements(measurementPreview);
    else measurementLabels = [];
    if (mainDrawing && shown === current.entities && !printing) drawPairArrows();
    if (annotationEnabled && canvasLayers.has("text") && !printing) drawAnnotations();
    if (annotationDraft) positionAnnotationEditor();
    if (pending.length && DRAW[tool]) {
      context.fillStyle = "#171717";
      for (const p of pending) {
        const [x, y] = screen(p);
        context.fillRect(x - 2.5, y - 2.5, 5, 5);
      }
    }
    if (cursor && tool === "ellipse" && pending.length === 2) {
      const { normal } = arcFrame();
      const nearView = projectToGuide(center, pending[0], normal);
      const extent = mul(normal, Math.hypot(width, height) / scale);
      context.strokeStyle = CAD_SNAP_COLOR;
      context.lineWidth = 1;
      context.setLineDash([6, 4]);
      pathLine([sub(nearView, extent), add(nearView, extent)]);
      context.setLineDash([]);
    }
    if (cursor && visibleGuide) {
      const { origin, direction, axis } = visibleGuide;
      const [x, y] = screen(origin);
      context.strokeStyle = CAD_SNAP_COLOR;
      context.lineWidth = 1;
      context.setLineDash([6, 4]);
      if (axis == null) {
        const middle = projectToGuide(center, origin, direction);
        const extent = mul(direction, Math.hypot(width, height) / scale);
        pathLine([sub(middle, extent), add(middle, extent)]);
      } else {
        context.beginPath();
        if (axis === 0) { context.moveTo(x, 0); context.lineTo(x, height); }
        else { context.moveTo(0, y); context.lineTo(width, y); }
        context.stroke();
      }
      context.setLineDash([]);
    }
    if (cursor && snap && guideReference && distance(snap, guideReference) * scale > 1) {
      context.strokeStyle = "#76869a";
      context.lineWidth = 1;
      context.setLineDash([3, 4]);
      pathLine([guideReference, snap]);
      context.setLineDash([]);
      context.beginPath();
      context.arc(...screen(guideReference), 4, 0, Math.PI * 2);
      context.stroke();
    }
    if (cursor && (tool !== "select" || gesture?.type === "grip")) {
      if (snap) {
        const cue = tool === "arc" && Object.values(ARC_CUES).find(item => item.label === snapType);
        drawSnapMarker(snap, snapType, cue?.color);
      }
      else if (guideOrigin && !visibleGuide) drawSnapMarker(guideOrigin, "Опорная точка");
    }
    if (gesture?.type === "marquee" && gesture.phase !== "first-click") {
      const [startX, startY] = screen(gesture.start);
      const [endX, endY] = gesture.end;
      const crossing = endX < startX;
      context.fillStyle = crossing ? "#0000001c" : "#0000000e";
      context.strokeStyle = "#171717";
      context.lineWidth = 1;
      context.fillRect(startX, startY, endX - startX, endY - startY);
      context.setLineDash(crossing ? [5, 4] : []);
      context.strokeRect(startX, startY, endX - startX, endY - startY);
      context.setLineDash([]);
    }
    if (tool === "erase" && cursor && (!gesture || gesture.type === "erase")) {
      context.strokeStyle = "#555";
      context.lineWidth = 1.5;
      if (gesture?.type === "erase") {
        context.setLineDash([4, 3]);
        pathLine([...gesture.points, cursor]);
        context.setLineDash([]);
      }
      context.beginPath();
      context.arc(...screen(cursor), 8, 0, 2 * Math.PI);
      context.stroke();
    }
    for (const [index, location] of repairLocations.entries()) {
      if (location.kind === "gap") {
        context.save();
        context.strokeStyle = "#fff";
        context.lineWidth = 5;
        pathLine(location.endpoints);
        context.strokeStyle = "#b00020";
        context.lineWidth = 2;
        context.setLineDash([4, 3]);
        pathLine(location.endpoints);
        context.setLineDash([]);
        context.beginPath();
        const radius = index === repairLocationIndex ? 6 : 4;
        for (const point of location.endpoints) {
          const [x, y] = screen(point);
          context.moveTo(x + radius, y);
          context.arc(x, y, radius, 0, Math.PI * 2);
        }
        context.fillStyle = "#fff";
        context.fill();
        context.stroke();
        context.restore();
        continue;
      }
      const [x, y] = screen(location.point);
      if (x < -10 || y < -10 || x > width + 10 || y > height + 10) continue;
      context.beginPath();
      context.arc(x, y, index === repairLocationIndex ? 8 : 5, 0, Math.PI * 2);
      context.strokeStyle = "#fff";
      context.lineWidth = 5;
      context.stroke();
      context.strokeStyle = "#b00020";
      context.lineWidth = 2;
      context.stroke();
    }
    if (copyMode && lastPointer) drawCopyBadge(lastPointer.at);
    const gridLabel = `${fields.grid.checked ? "Привязка к сетке" : "Сетка"} ${formatLength(gridStep())}`;
    if (views.scale.textContent !== gridLabel) views.scale.textContent = gridLabel;
  }

  function drawSnapMarker(point, label, color = CAD_SNAP_COLOR) {
    const [x, y] = screen(point);
    context.beginPath();
    if (label === "Середина") {
      context.moveTo(x, y - 7); context.lineTo(x + 6, y + 5); context.lineTo(x - 6, y + 5); context.closePath();
    } else if (label === "Пересечение" || label === "Сетка") {
      context.moveTo(x - 6, y); context.lineTo(x + 6, y); context.moveTo(x, y - 6); context.lineTo(x, y + 6);
    } else if (label.startsWith("Ребро") || label.startsWith("Контур") || label === "Перпендикуляр" || label === "Квадрант") {
      context.moveTo(x, y - 6); context.lineTo(x + 6, y); context.lineTo(x, y + 6); context.lineTo(x - 6, y); context.closePath();
    } else if (label === "Опорная точка") {
      context.arc(x, y, 6, 0, 2 * Math.PI);
    } else context.rect(x - 5, y - 5, 10, 10);
    context.strokeStyle = "#fff";
    context.lineWidth = 4;
    context.stroke();
    context.strokeStyle = color;
    context.lineWidth = 2;
    context.stroke();
    context.font = "600 13px Inter, Segoe UI, sans-serif";
    const length = context.measureText(label).width + 12;
    const left = Math.max(3, Math.min(width - length - 3, x + 11));
    const top = Math.max(3, Math.min(height - 23, y - 24));
    context.fillStyle = "#fff";
    context.fillRect(left, top, length, 20);
    context.fillStyle = color;
    context.fillText(label, left + 6, top + 14);
  }

  function measurementText(measurement) {
    if (measurement.arc) return `L ${formatLength(measurement.length)}`;
    return measurement.radius == null ? formatLength(distance(...measurement.points)) : `R ${formatLength(measurement.radius)}`;
  }

  function drawMeasurements(preview) {
    const lines = preview ? [...measurements, preview] : measurements;
    const labelRows = [];
    context.font = "500 14px Inter, Segoe UI, sans-serif";
    for (const measurement of lines) {
      const provisional = measurement === preview;
      const [start, end] = measurement.points.map(screen);
      const labelPoint = measurement.arc ? screen(measurement.labelPoint) : mix(start, end, .5);
      if (measurement.arc ? !within(labelPoint, [0, 0, width, height])
          : Math.min(start[0], end[0]) > width || Math.min(start[1], end[1]) > height
          || Math.max(start[0], end[0]) < 0 || Math.max(start[1], end[1]) < 0) continue;
      const highlighted = measurement === selectedMeasurement;
      const color = highlighted ? CAD_SELECTED_COLOR : provisional ? "#555" : "#171717";
      context.strokeStyle = color;
      context.lineWidth = highlighted ? 2.5 : 1.5;
      context.setLineDash(provisional ? [3, 4] : [6, 4]);
      if (measurement.arc) {
        context.beginPath();
        traceEntityPath(measurement.arc, measurement.points);
        context.stroke();
      } else pathLine(measurement.points);
      context.setLineDash([]);
      context.fillStyle = color;
      for (const [x, y] of [start, end]) {
        context.beginPath();
        context.arc(x, y, 2.5, 0, Math.PI * 2);
        context.fill();
      }
      const [middleX, middleY] = labelPoint;
      const label = measurementText(measurement);
      const length = context.measureText(label).width + 12;
      const x = Math.max(3, Math.min(width - length - 3, middleX - length / 2));
      const initialY = Math.max(3, Math.min(height - 23, middleY - 27));
      let y = initialY;
      for (let offset = 0; offset < height; offset += 22) {
        const available = [initialY - offset, initialY + offset].find(position => position >= 3 && position + 23 <= height
          && !labelRows.some(row => x < row.x + row.length && x + length > row.x && Math.abs(position - row.y) < 22));
        if (available === undefined) continue;
        y = available;
        break;
      }
      labelRows.push({ x, y, length, label, color, measurement });
    }
    for (const { x, y, length, label, color } of labelRows) {
      context.fillStyle = "#fff";
      context.fillRect(x, y, length, 20);
      context.fillStyle = color;
      context.fillText(label, x + 6, y + 15);
    }
    measurementLabels = labelRows.filter(row => row.measurement !== preview);
  }

  function measurementAt(point) {
    if (!showMeasurements()) return null;
    for (let index = measurementLabels.length - 1; index >= 0; index--) {
      const { x, y, length, measurement } = measurementLabels[index];
      if (within(point, [x, y, x + length, y + 20])) return measurement;
    }
    let nearest = null;
    let tolerance = 6;
    for (const measurement of measurements) {
      const gap = measurement.arc ? distance(point, screen(closestOnArc(world(point), measurement.arc)))
        : distance(point, projectToSegment(point, ...measurement.points.map(screen)));
      if (gap > tolerance) continue;
      nearest = measurement;
      tolerance = gap;
    }
    return nearest;
  }

  function leaderContact(point) {
    const contact = hit(point, entity => inActiveGroup(entity) && !entity.notch && entity.type !== "point",
      ARC_CONTOUR_SNAP_PX / scale, false);
    if (!contact) return null;
    const path = geometry(contact.entity).path;
    const nearest = nearestSegment(contact.point, path);
    return nearest?.total ? { anchor: contact.point, attachment: {
      entityId: contact.entity.id, fraction: Math.max(0, Math.min(1, nearest.progress / nearest.total)),
    } } : null;
  }

  function annotationAnchor(annotation) {
    const { attachment } = annotation;
    const entity = attachment && byId.get(attachment.entityId);
    if (!entity) return annotation.anchor;
    const cached = geometry(entity);
    cached.annotationAnchors ??= new Map();
    const { fraction } = attachment;
    if (!cached.annotationAnchors.has(fraction)) {
      let point = atProgress(cached.path, fraction)?.point;
      if (point) {
        if (entity.type === "circle") point = add(entity.center, radial(angle(sub(point, entity.center)), entity.radius));
        else if (entity.type === "arc") point = closestOnArc(point, entity);
        else if (entity.type === "ellipse") point = closestOnEllipse(point, entity, cached.path)?.point ?? point;
        else if (entity.type === "polyline" && entity.bulges?.some(Boolean)) {
          point = closestPolylineEdge(entity, point, Infinity)?.point ?? point;
        }
      }
      cached.annotationAnchors.set(fraction, point);
    }
    return cached.annotationAnchors.get(fraction) ?? annotation.anchor;
  }

  function retainAnnotationAnchors(annotations, entities) {
    if (!annotations.some(annotation => annotation.attachment)) return annotations;
    const ids = new Set(entities.map(entity => entity.id));
    return annotations.map(annotation => {
      if (!annotation.attachment || ids.has(annotation.attachment.entityId)) return annotation;
      const { attachment, ...detached } = annotation;
      return { ...detached, anchor: annotationAnchor(annotation) };
    });
  }

  function annotationFont() {
    const size = Math.max(19, Math.min(54, 4.5 * scale));
    context.font = `600 ${size}px "OpenGost Type B", sans-serif`;
    return size;
  }

  function annotationOnScreen(annotation, fontSize) {
    const [x, y] = screen(annotation.position);
    const lines = annotation.text.split(/\r?\n/);
    const lineHeight = fontSize * 1.2;
    const right = x + Math.max(18, ...lines.map(line => context.measureText(line).width)) + 4;
    const top = y - lines.length * lineHeight - 3;
    const tip = annotation.kind === "leader" ? screen(annotationAnchor(annotation)) : null;
    return { lines, x, y, right, top, lineHeight, tip, elbow: tip && [tip[0] > (x + right) / 2 ? right : x, y] };
  }

  function drawLeader(tip, elbow, fontSize) {
    context.beginPath();
    context.moveTo(...tip);
    context.lineTo(...elbow);
    context.stroke();
    const head = sub(elbow, tip);
    const length = norm(head);
    if (length < 5) return;
    const axis = mul(head, 1 / length);
    const size = Math.min(length * .45, 22, Math.max(11, fontSize * .75));
    const base = add(tip, mul(axis, size));
    const wing = mul([-axis[1], axis[0]], size * .25);
    context.beginPath();
    context.moveTo(...tip);
    context.lineTo(...add(base, wing));
    context.lineTo(...sub(base, wing));
    context.closePath();
    context.fill();
  }

  function drawAnnotations() {
    if (!current.cadAnnotations.length && !leaderDraft && !leaderHover) return;
    context.save();
    const fontSize = annotationFont();
    context.textBaseline = "alphabetic";
    context.textAlign = "left";
    context.setLineDash([]);
    for (const annotation of current.cadAnnotations) {
      const dragging = gesture?.type === "annotation" && gesture.annotation === annotation;
      const placing = annotation === movingAnnotation;
      const position = dragging ? gesture.position : placing ? cursor : null;
      const displayed = position ? { ...annotation, position } : annotation;
      const { lines, x, y, right, top, lineHeight, tip, elbow } = annotationOnScreen(displayed, fontSize);
      const selected = dragging || placing || annotation === selectedAnnotation || annotation.id === annotationDraft?.id;
      const active = selected || annotation === hoverAnnotation;
      if (selected) {
        context.strokeStyle = CAD_SNAP_COLOR;
        context.lineWidth = 1.5;
        context.setLineDash([5, 4]);
        context.strokeRect(x - 4, top - 3, right - x + 8, y - top + 7);
        context.setLineDash([]);
      }
      context.fillStyle = context.strokeStyle = active ? CAD_SNAP_COLOR : "#171717";
      context.lineWidth = active ? 2.5 : 1.8;
      if (tip) {
        drawLeader(tip, elbow, fontSize);
        context.beginPath();
        context.moveTo(x, y);
        context.lineTo(right, y);
        context.stroke();
      }
      lines.forEach((line, index) => context.fillText(line, x + (tip ? 2 : 0), y - 3 - (lines.length - 1 - index) * lineHeight));
    }
    const shelf = annotationDraft?.position ?? cursor;
    if (leaderDraft && shelf && tool === "annotation-leader") {
      context.fillStyle = context.strokeStyle = CAD_SNAP_COLOR;
      context.lineWidth = 1.8;
      drawLeader(screen(leaderDraft.anchor), screen(shelf), fontSize);
    }
    context.restore();
    if (leaderHover && !leaderDraft) drawSnapMarker(leaderHover.anchor, "Контур", CAD_SNAP_COLOR);
  }

  function hitsAnnotation(point, { x, y, right, top, tip, elbow }) {
    return point[0] >= x - 8 && point[0] <= right + 8 && point[1] >= top - 8 && point[1] <= y + 8
      || tip && distance(point, projectToSegment(point, tip, elbow)) <= 8;
  }

  function annotationAt(point) {
    if (!annotationEnabled || !canvasLayers.has("text")) return null;
    context.save();
    const fontSize = annotationFont();
    const found = current.cadAnnotations.findLast(annotation => hitsAnnotation(point, annotationOnScreen(annotation, fontSize)));
    context.restore();
    return found ?? null;
  }

  function positionAnnotationEditor() {
    const [x, y] = screen(annotationDraft.position);
    const editorWidth = annotationEditor.offsetWidth;
    const editorHeight = annotationEditor.offsetHeight;
    const left = Math.max(8, Math.min(x, width - editorWidth - 8));
    const top = Math.max(8, Math.min(y - editorHeight - 8 >= 8 ? y - editorHeight - 8 : y + 8, height - editorHeight - 8));
    if (annotationEditor.style.left !== `${left}px`) annotationEditor.style.left = `${left}px`;
    if (annotationEditor.style.top !== `${top}px`) annotationEditor.style.top = `${top}px`;
  }

  function editAnnotation(annotation) {
    if (!annotation || annotationDraft || root.querySelector("dialog[open]")) return;
    const exists = Boolean(annotation.text);
    if (!exists && current.cadAnnotations.length >= MAX_ANNOTATIONS) {
      log("Достигнут предел количества надписей и выносок.", true);
      return;
    }
    annotationDraft = annotation;
    views["annotation-title"].textContent = annotation.kind === "leader" ? "Выноска" : "Надпись";
    fields.annotation.value = annotation.text;
    fields.annotation.setCustomValidity("");
    annotationEditor.hidden = false;
    update();
    fields.annotation.focus({ preventScroll: true });
  }

  function closeAnnotationEditor() {
    annotationDraft = null;
    annotationEditor.hidden = true;
    if (tool.startsWith("annotation-")) choose("select");
    else update();
    canvas.focus({ preventScroll: true });
  }

  function selectAnnotation(annotation) {
    selectedAnnotation = annotation;
    selectedMeasurement = null;
    selected.clear();
    selectedEdges.clear();
    update({ selectionFromCanvas: true });
  }

  function changeAnnotation(annotation, remove = false) {
    const items = current.cadAnnotations;
    const exists = items.some(item => item.id === annotation.id);
    rememberEdit();
    const cadAnnotations = remove ? items.filter(item => item.id !== annotation.id)
      : exists ? items.map(item => item.id === annotation.id ? annotation : item) : [...items, annotation];
    current = { ...current, cadAnnotations };
    choose("select");
    selectAnnotation(remove ? null : annotation);
  }

  function placeAnnotation(point, event) {
    const position = toolPosition(point, event.altKey, event.shiftKey);
    if (position.some(value => !Number.isFinite(value) || Math.abs(value) > MAX_COORDINATE)) {
      log("Положение надписи выходит за пределы чертежа.", true);
      return;
    }
    if (movingAnnotation) { changeAnnotation({ ...movingAnnotation, position }); return; }
    if (tool === "annotation-leader" && !leaderDraft) {
      leaderDraft = leaderContact(point);
      if (!leaderDraft) log("Щёлкните рядом с линией контура, чтобы привязать стрелку.", true);
      else log();
      update();
      return;
    }
    const leader = tool === "annotation-leader";
    if (leader && distance(position, leaderDraft.anchor) * scale < 5) {
      log("Укажите положение полки в стороне от стрелки.", true);
      return;
    }
    editAnnotation({ id: newId(), kind: leader ? "leader" : "text", text: "", position, ...(leader ? leaderDraft : {}) });
  }

  function eraseAnnotations(points) {
    if (!annotationEnabled || !canvasLayers.has("text") || !current.cadAnnotations.length) return false;
    const stroke = points.map(screen);
    context.save();
    const fontSize = annotationFont();
    const cadAnnotations = current.cadAnnotations.filter(annotation => {
      const shape = annotationOnScreen(annotation, fontSize);
      if (stroke.some(point => hitsAnnotation(point, shape))) return false;
      if (stroke.length < 2) return true;
      const { x, y, right, top, tip, elbow } = shape;
      const a = [x - 8, top - 8], b = [right + 8, top - 8], c = [right + 8, y + 8], d = [x - 8, y + 8];
      const segments = [[a, b], [b, c], [c, d], [d, a]];
      if (tip) segments.push([tip, elbow]);
      return !stroke.some((point, index) => index && segments.some(([start, end]) => intersection(stroke[index - 1], point, start, end)));
    });
    context.restore();
    if (cadAnnotations.length === current.cadAnnotations.length) return false;
    rememberEdit();
    current = { ...current, cadAnnotations };
    hoverAnnotation = null;
    selectAnnotation(null);
    return true;
  }

  function eraseMeasurements(points) {
    const stroke = points.map(screen);
    const erased = new Set(stroke.map(measurementAt).filter(Boolean));
    if (stroke.length > 1) {
      for (const measurement of measurements) {
        const path = (measurement.arc ? sampleArc(measurement.arc, arcPoint) : measurement.points).map(screen);
        if (path.some((b, i) => i && stroke.some((point, j) => j && intersection(stroke[j - 1], point, path[i - 1], b)))) {
          erased.add(measurement);
        }
      }
    }
    if (!erased.size) return false;
    changeMeasurements(measurements.filter(measurement => !erased.has(measurement)));
    return true;
  }

  function drawEdge(entity, index) {
    const { start, end, arc } = polylineEdge(entity, index);
    if (!arc) return pathLine([start, end]);
    context.beginPath();
    traceEntityPath({ type: "arc", ...arc });
    context.stroke();
  }

  function fittedView(entities, points = []) {
    if (!entities.length && !points.length) return { center: [0, 0], scale: 1 };
    const box = geometryBounds(points);
    for (const entity of entities) {
      const bounds = geometry(entity).bounds;
      box[0] = Math.min(box[0], bounds[0]);
      box[1] = Math.min(box[1], bounds[1]);
      box[2] = Math.max(box[2], bounds[2]);
      box[3] = Math.max(box[3], bounds[3]);
    }
    if (!box.every(Number.isFinite)) return null;
    const targetCenter = mix(box.slice(0, 2), box.slice(2), .5);
    const availableWidth = Math.max(1, width - 56);
    const availableHeight = Math.max(1, height - 56);
    const contentWidth = box[2] - box[0];
    const contentHeight = box[3] - box[1];
    const fitted = contentWidth || contentHeight
      ? Math.min(availableWidth / contentWidth, availableHeight / contentHeight)
      : Math.min(availableWidth, availableHeight);
    return { center: targetCenter, scale: clampViewScale(fitted, targetCenter) };
  }

  function partSheetGeometry() {
    if (sheetEntities === current.entities) return sheet;
    sheetEntities = current.entities;
    const [left, bottom, right, top] = selectionBounds(sheetEntities) ?? [0, 0, 0, 0];
    const { width: stampWidth, gap, frameInset } = PART_STAMP;
    const drawingWidth = right - left;
    const drawingHeight = top - bottom;
    const unitsPerPixel = Math.max(drawingWidth / (2 * stampWidth), drawingHeight / stampWidth) || 1;
    const contentWidth = Math.max(stampWidth, drawingWidth / unitsPerPixel);
    const sheetWidth = contentWidth + 2 * frameInset;
    const stampTop = drawingHeight / unitsPerPixel + gap + frameInset;
    const origin = [right - (contentWidth + frameInset) * unitsPerPixel, top + frameInset * unitsPerPixel];
    sheet = { origin, unitsPerPixel, sheetWidth, stampTop };
    return sheet;
  }

  function positionPartSheet() {
    const { origin, unitsPerPixel, sheetWidth, stampTop } = partSheetGeometry();
    const [x, y] = screen(origin);
    partSheet.style.width = `${sheetWidth}px`;
    partSheet.style.paddingBlockStart = `${stampTop}px`;
    partSheet.style.transform = `translate(${x}px, ${y}px) scale(${unitsPerPixel * scale})`;
  }

  function fit(entities = current.entities, includeSheet = entities === current.entities, includeNotes = true) {
    stopSavedPartFocus();
    const points = includeNotes && annotationEnabled && canvasLayers.has("text") ? current.cadAnnotations.flatMap(annotation =>
      annotation.kind === "leader" ? [annotation.position, annotationAnchor(annotation)] : [annotation.position]) : [];
    if (existingPart && includeSheet) {
      const { origin, unitsPerPixel, sheetWidth, stampTop } = partSheetGeometry();
      const sheetHeight = stampTop + partStamp.offsetHeight + PART_STAMP.frameInset;
      const lowerRight = add(origin, mul([sheetWidth, -sheetHeight], unitsPerPixel));
      points.push(origin, lowerRight);
    }
    const target = fittedView(entities.filter(canvasShows), points);
    if (!target) return;
    ({ center, scale } = target);
    draw();
  }

  function stopSavedPartFocus() {
    if (savedPartFrame === null) return;
    window.cancelAnimationFrame(savedPartFrame);
    savedPartFrame = null;
  }

  function savedPartEntities(part = focusedSavedPart) {
    return (part?.sourceEntityIds ?? []).map(id => byId.get(id)).filter(Boolean);
  }

  function partPairAnchor(part, toward = null, visibleOnly = false) {
    const contours = savedPartEntities(part).filter(entity => !entity.notch && entity.type !== "point"
      && (!visibleOnly || canvasShows(entity)));
    if (!toward) {
      const bounds = selectionBounds(contours);
      return bounds && mix(bounds.slice(0, 2), bounds.slice(2), .5);
    }
    let nearest = null;
    for (const entity of contours) {
      const hit = nearestSegment(toward, geometry(entity).path);
      if (hit && (!nearest || hit.miss < nearest.miss)) nearest = hit;
    }
    return nearest?.point ?? null;
  }

  function savedPairArrows() {
    if (pairArrows?.entities === current.entities) return pairArrows.links;
    const centers = new Map(), links = [];
    function partCenter(part) {
      if (!centers.has(part.id)) centers.set(part.id, partPairAnchor(part));
      return centers.get(part.id);
    }
    for (const part of [...savedPartItems].sort((a, b) => a.id.localeCompare(b.id))) {
      for (const id of (part.pairedPartIds ?? []).filter(id => part.id < id).sort()) {
        const partner = savedPartsById.get(id);
        if (!partner) continue;
        const a = partCenter(part), b = partCenter(partner);
        if (!a || !b) continue;
        let from = partPairAnchor(part, b), to = partPairAnchor(partner, a);
        if (!from || !to) continue;
        if (distance(from, to) < EPSILON) {
          from = partPairAnchor(part, add(a, [-MAX_COORDINATE, 0]));
          to = partPairAnchor(partner, add(b, [MAX_COORDINATE, 0]));
        }
        const key = `${part.id}:${id}`;
        if (!pairArrowStyles.has(key)) pairArrowStyles.set(key, pairArrowStyles.size);
        const style = pairArrowStyles.get(key);
        links.push({ key, partId: part.id, partnerId: id, from, to,
          color: CAD_PAIR_COLORS[style % CAD_PAIR_COLORS.length], bend: style % 2 ? -1 : 1 });
      }
    }
    pairArrows = { entities: current.entities, links };
    return links;
  }

  function pairCurve(from, to, bendSide) {
    const [dx, dy] = sub(to, from);
    const length = Math.hypot(dx, dy);
    if (length < 5) return null;
    const bend = Math.min(84, Math.max(12, length * .24)) * bendSide / length;
    const normal = [-dy * bend, dx * bend];
    return { from, to, length, first: add(mix(from, to, .25), normal), last: add(mix(from, to, .75), normal) };
  }

  function pairArrowsAt(point) {
    const matches = [];
    const tolerance = 8;
    for (const link of savedPairArrows()) {
      const curve = pairCurve(screen(link.from), screen(link.to), link.bend);
      if (!curve) continue;
      const { from, to, first, last, length } = curve;
      const margin = Math.min(12, length / 5);
      if (distance(point, from) < margin || distance(point, to) < margin) continue;
      const [left, top, right, bottom] = geometryBounds([from, first, last, to]);
      if (!within(point, [left - tolerance, top - tolerance, right + tolerance, bottom + tolerance])) continue;
      let gap = Infinity, previous = from;
      for (let step = 1; step <= 16; step++) {
        const t = step / 16;
        const middle = mix(first, last, t);
        const next = mix(mix(mix(from, first, t), middle, t), mix(middle, mix(last, to, t), t), t);
        gap = Math.min(gap, distance(point, projectToSegment(point, previous, next)));
        previous = next;
      }
      if (gap <= tolerance) matches.push({ link, gap });
    }
    const best = matches.reduce((nearest, { gap }) => Math.min(nearest, gap), Infinity);
    return matches.filter(({ gap }) => gap <= best + 2).map(({ link }) => link);
  }

  function drawPairArrow(curve, color, bothEnds = true, selected = false) {
    if (!curve) return;
    const { from, to, first, last, length } = curve;
    function head(tip, handle) {
      const along = sub(tip, handle);
      const [x, y] = mul(along, Math.min(10, length * .4) / norm(along));
      const base = sub(tip, [x, y]);
      context.moveTo(base[0] - y * .48, base[1] + x * .48);
      context.lineTo(...tip);
      context.lineTo(base[0] + y * .48, base[1] - x * .48);
    }
    context.save();
    context.lineCap = context.lineJoin = "round";
    context.strokeStyle = color;
    context.lineWidth = selected ? 4.5 : 2.6;
    context.setLineDash([4, 5]);
    context.beginPath();
    context.moveTo(...from);
    context.bezierCurveTo(...first, ...last, ...to);
    context.stroke();
    context.setLineDash([]);
    context.beginPath();
    head(to, last);
    if (bothEnds) head(from, first);
    context.stroke();
    context.restore();
  }

  function drawPairArrows() {
    for (const { key, from, to, bend, color } of savedPairArrows()) {
      drawPairArrow(pairCurve(screen(from), screen(to), bend), color, true, selectedPairArrow?.key === key);
    }
    if (!pairing || savingPairs) return;
    const drag = gesture?.type === "pair-parts" ? gesture : null;
    const point = drag ? world(drag.end) : cursor;
    const anchor = drag?.anchor ?? savedPartsById.get(pairAnchor);
    if (!point || (!anchor && !drag?.parts.length)) return;
    const target = pairHover?.point ?? point;
    const source = anchor ?? (drag.parts.length === 1 ? drag.parts[0] : null);
    const start = source && partPairAnchor(source, target, true);
    const from = start ? screen(start) : drag?.start;
    if (from) drawPairArrow(pairCurve(from, screen(target), 1), CAD_PAIR_COLOR, false);
  }

  function updateSavedPartDetails(entities) {
    const total = focusedSavedPart?.sourceEntityIds?.length ?? 0;
    const message = !focusedSavedPart || entities.length && entities.length === total ? ""
      : entities.length ? "На главном чертеже найдена часть контуров детали."
      : "Контуры детали не найдены на главном чертеже.";
    savedPartStatus.hidden = !message;
    if (savedPartStatus.textContent !== message) savedPartStatus.textContent = message;
    savedPartOpen.hidden = pairing || !message || !onOpenSavedPart;
    const names = focusedSavedPart?.pairedParts?.map(part => part.name) ?? [];
    savedPartPairs.hidden = pairing || !names.length;
    savedPartPairs.textContent = names.length ? `Парные детали: ${names.join(", ")}` : "";
  }

  function updateSavedPartSelection(selection, selectionFromCanvas) {
    if (!savedPartsPanel) return;
    const families = new Set(selection.map(entity => entity.parentId || entity.id));
    if (!selectionFromCanvas && families.size === savedPartSelection.size
        && selection.every(entity => savedPartSelection.has(entity.parentId || entity.id))) return;
    savedPartSelection = families;
    if (focusedSavedPart) {
      focusedSavedPart = null;
      stopSavedPartFocus();
      updateSavedPartDetails([]);
    }
    updateSavedPartRows(true);
  }

  function updateSavedPartRows(reveal = false) {
    if (savedPartsContent.hidden) return;
    let firstMatch, firstNewMatch;
    for (const [index, part] of savedPartItems.entries()) {
      const item = savedPartsList.children[index];
      const row = item.firstElementChild;
      const matches = pairing ? part.id === pairAnchor : focusedSavedPart ? part.id === focusedSavedPart.id : part.sourceEntityIds?.some(id => {
        const entity = byId.get(id);
        return entity && savedPartSelection.has(entity.parentId || id);
      });
      const pressed = String(Boolean(matches));
      const linkedTo = pairing ? savedPartsById.get(pairAnchor) : focusedSavedPart;
      row.dataset.pairRole = pairing && matches ? "anchor" : linkedTo?.pairedPartIds?.includes(part.id) ? "linked" : "";
      if (row.getAttribute("aria-pressed") !== pressed) {
        row.setAttribute("aria-pressed", pressed);
        if (matches && !item.hidden) firstNewMatch ??= row;
      }
      if (matches && !item.hidden) firstMatch ??= row;
    }
    const row = firstNewMatch ?? firstMatch;
    if (!reveal || !row) return;
    const viewport = savedPartsResults.getBoundingClientRect();
    const bounds = row.getBoundingClientRect();
    if (bounds.top < viewport.top) savedPartsResults.scrollTop -= viewport.top - bounds.top + 4;
    else if (bounds.bottom > viewport.bottom) savedPartsResults.scrollTop += bounds.bottom - viewport.bottom + 4;
  }

  function focusSavedPart(part) {
    if (running || gesture || offsetPreview || notchPreview) return;
    stopSavedPartFocus();
    focusedSavedPart = part;
    updateSavedPartRows();
    const entities = savedPartEntities();
    updateSavedPartDetails(entities);
    const linked = (part.pairedPartIds ?? []).flatMap(id => savedPartEntities(savedPartsById.get(id) ?? null));
    const target = (entities.length || linked.length) && fittedView([...entities, ...linked]);
    if (!target || window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      if (target) ({ center, scale } = target);
      draw();
      return;
    }
    const startCenter = center;
    const startScale = scale;
    const started = window.performance.now();
    function step(now) {
      const progress = Math.max(0, Math.min(1, (now - started) / 300));
      const eased = 1 - (1 - progress) ** 3;
      center = mix(startCenter, target.center, eased);
      scale = clampViewScale(startScale * (target.scale / startScale) ** eased, center);
      draw();
      savedPartFrame = progress < 1 ? window.requestAnimationFrame(step) : null;
    }
    savedPartFrame = window.requestAnimationFrame(step);
  }

  function updatePairing(message = "") {
    const anchor = savedPartsById.get(pairAnchor);
    const selectedPair = pairArrowParts(selectedPairArrow);
    if (!selectedPair) selectedPairArrow = null;
    views["pair-tools"].hidden = !pairing;
    actions["stop-pairing"].disabled = savingPairs;
    actions["remove-pair"].hidden = !pairing || !selectedPair;
    actions["remove-pair"].disabled = savingPairs;
    pairStatus.textContent = message || (selectedPair ? pairArrowLabel(selectedPair) : anchor
      ? `Укажите вторую деталь для «${anchor.name}». Щёлкните по стрелке, чтобы удалить связь.`
      : "Протяните стрелку между деталями или выберите существующую связь щелчком по стрелке.");
    pairCandidates.hidden = true;
    pairCandidates.replaceChildren();
    updatePairLinks(anchor);
    canvas.classList.toggle("is-pairing", pairing);
    updateSavedPartDetails(savedPartEntities());
    updateSavedPartRows();
    update();
  }

  function pairArrowParts(link) {
    if (!link) return null;
    const part = savedPartsById.get(link.partId);
    const partner = savedPartsById.get(link.partnerId);
    return part?.pairedPartIds?.includes(partner?.id) ? [part, partner] : null;
  }

  function pairArrowLabel([part, partner]) {
    return `«${part.name}» ↔ «${partner.name}»`;
  }

  function selectPairArrow(link) {
    if (savingPairs) return;
    if (!pairing) setPairing(true);
    if (!pairing) return;
    pairAnchor = null;
    selectedPairArrow = link;
    cursor = null;
    clearPairHover();
    updatePairing();
  }

  function removeSelectedPair() {
    const parts = pairing && pairArrowParts(selectedPairArrow);
    if (!parts || savingPairs) return;
    canvas.focus({ preventScroll: true });
    void savePair(...parts, true);
  }

  function updatePairLinks(anchor) {
    const links = anchor?.pairedParts ?? [];
    pairLinks.hidden = !pairing || !links.length;
    if (pairLinks.dataset.anchor !== (anchor?.id ?? "")) {
      pairLinks.open = false;
      pairLinks.dataset.anchor = anchor?.id ?? "";
    }
    const [summary, list] = pairLinks.children;
    summary.textContent = `Связей: ${links.length}`;
    list.replaceChildren(...links.map(part => {
      const item = root.createElement("li");
      const name = root.createElement("span");
      name.textContent = part.name;
      const remove = root.createElement("button");
      remove.type = "button";
      remove.className = "button";
      remove.textContent = "Убрать";
      remove.setAttribute("aria-label", `Убрать связь с деталью «${part.name}»`);
      remove.disabled = savingPairs;
      remove.addEventListener("click", () => void savePair(anchor, part, true));
      item.append(name, remove);
      return item;
    }));
  }

  function setPairing(enabled, anchor = null) {
    if (savingPairs) return;
    if (enabled && (!savedPartItems.length || running || gesture || annotationDraft || offsetPreview || notchPreview)) return;
    if (enabled && tool !== "select") choose("select");
    if (gesture?.type === "pair-parts") cancelGesture();
    pairing = enabled;
    pairAnchor = anchor?.id ?? null;
    selectedPairArrow = null;
    cursor = hover = null;
    clearPairHover();
    stopSavedPartFocus();
    updatePairing();
    if (enabled) canvas.focus({ preventScroll: true });
  }

  function pickPairPart(part) {
    if (savingPairs) return;
    selectedPairArrow = null;
    const anchor = savedPartsById.get(pairAnchor);
    if (anchor && anchor.id !== part.id) void savePair(anchor, part);
    else {
      pairAnchor = part.id;
      cursor = null;
      updatePairing();
    }
  }

  async function savePair(anchor, partner, remove = false) {
    if (savingPairs) return;
    pairAnchor = anchor.id;
    cursor = null;
    clearPairHover();
    if (anchor.id === partner.id) {
      updatePairing("Выберите другую деталь.");
      return;
    }
    if (!remove && anchor.pairedPartIds?.includes(partner.id)) {
      updatePairing(`«${anchor.name}» и «${partner.name}» уже связаны.`);
      return;
    }
    savingPairs = true;
    updatePairing(remove ? "Удаляем связь…" : "Сохраняем связь…");
    let message;
    try {
      await onPairSavedParts(anchor.id, remove ? [] : [partner.id], remove ? [partner.id] : []);
      message = remove ? `Связь с деталью «${partner.name}» убрана.` : `«${anchor.name}» и «${partner.name}» связаны.`;
    } catch (error) {
      message = error.message;
    } finally {
      savingPairs = false;
      if (!lifecycle.signal.aborted) updatePairing(message);
    }
  }

  function closedPairPaths(contours) {
    const closed = [], open = [], nodes = new Map();
    const tolerance = CONTOUR_ENDPOINT_TOLERANCE_MM;
    function endpoint(point) {
      const [x, y] = point.map(value => Math.floor(value / tolerance));
      for (let dx = -1; dx <= 1; dx++) {
        for (let dy = -1; dy <= 1; dy++) {
          const match = nodes.get(`${x + dx},${y + dy}`)?.find(node => distance(node.point, point) <= tolerance);
          if (match) return match;
        }
      }
      const node = { point, edges: [] };
      const key = `${x},${y}`;
      if (!nodes.has(key)) nodes.set(key, []);
      nodes.get(key).push(node);
      return node;
    }
    for (const entity of contours) {
      const { path } = geometry(entity);
      if (path.length < 2) continue;
      if (entity.closed || distance(path[0], path.at(-1)) <= tolerance) {
        closed.push(distance(path[0], path.at(-1)) > EPSILON ? [...path, path[0]] : path);
      } else {
        const edge = { path, ends: [endpoint(path[0]), endpoint(path.at(-1))] };
        for (const node of edge.ends) node.edges.push(edge);
        open.push(edge);
      }
    }
    // Imported outlines may be separate segments. Only use components that form an unbranched loop.
    const visited = new Set();
    for (const edge of open) {
      if (visited.has(edge)) continue;
      const component = [edge];
      visited.add(edge);
      let loop = true;
      for (const item of component) {
        for (const node of item.ends) {
          if (node.edges.length !== 2) loop = false;
          for (const other of node.edges) {
            if (visited.has(other)) continue;
            visited.add(other);
            component.push(other);
          }
        }
      }
      if (loop) for (const item of component) closed.push([item.ends[0].point, ...item.path, item.ends[1].point]);
    }
    return closed;
  }

  function pairGeometryIndex() {
    const layers = [...canvasLayers].join(",");
    if (pairHitGeometry?.entities === current.entities && pairHitGeometry.items === savedPartItems
        && pairHitGeometry.layers === layers) return pairHitGeometry;
    const exact = new Map(), families = new Map();
    const shapes = savedPartItems.flatMap(part => {
      const contours = savedPartEntities(part).filter(entity => canvasShows(entity) && !entity.notch && entity.type !== "point");
      const bounds = selectionBounds(contours);
      if (!bounds) return [];
      for (const entity of contours) {
        for (const [index, id] of [[exact, entity.id], [families, entity.parentId || entity.id]]) {
          if (!index.has(id)) index.set(id, new Set());
          index.get(id).add(part);
        }
      }
      return [{ part, bounds, contours }];
    });
    pairHitGeometry = { entities: current.entities, items: savedPartItems, layers, exact, families, shapes };
    return pairHitGeometry;
  }

  function pairCandidatesAt(point, sourceId = null) {
    const { exact, families, shapes } = pairGeometryIndex();
    const matches = [];
    const source = savedPartsById.get(sourceId);
    const partsFor = entity => exact.get(entity.id) ?? families.get(entity.parentId || entity.id);
    const eligible = entity => {
      if (entity.notch || entity.type === "point") return false;
      const parts = partsFor(entity);
      return Boolean(parts && (parts.size > 1 || !parts.has(source)));
    };
    hit(point, eligible, 14 / scale, false, null, (entity, gap) => { matches.push({ entity, gap }); });
    const closest = matches.reduce((best, match) => Math.min(best, match.gap), Infinity);
    const candidates = new Set();
    for (const { entity, gap } of matches) {
      if (gap > closest + 1 / scale) continue;
      for (const part of partsFor(entity)) if (part.id !== sourceId) candidates.add(part);
    }
    if (candidates.size) return [...candidates];
    const [x, y] = point;
    return shapes.filter(shape => {
      if (shape.part.id === sourceId || !within(point, shape.bounds)) return false;
      let inside = false;
      for (const path of (shape.paths ??= closedPairPaths(shape.contours))) {
        for (let i = 1; i < path.length; i++) {
          const [ax, ay] = path[i - 1], [bx, by] = path[i];
          if ((ay > y) !== (by > y) && x < ax + (bx - ax) * (y - ay) / (by - ay)) inside = !inside;
        }
      }
      return inside;
    }).map(shape => shape.part);
  }

  function clearPairHover() {
    pairHover = null;
    pairTargetLabel.hidden = true;
  }

  function updatePairHover(point, sourceId) {
    const candidates = pairCandidatesAt(point, sourceId);
    const part = candidates.length === 1 ? candidates[0] : null;
    const contact = part && partPairAnchor(part, point, true);
    pairHover = contact ? { part, point: contact } : null;
    const text = part ? `Цель: ${part.name}` : candidates.length ? "Под указателем несколько деталей" : "";
    if (pairTargetLabel.textContent !== text) pairTargetLabel.textContent = text;
    pairTargetLabel.hidden = !text;
  }

  function choosePairCandidate(candidates, prompt, action) {
    if (candidates.length === 1) { action(candidates[0]); return; }
    if (!candidates.length) { updatePairing("Сохранённая деталь не найдена. Выберите её в списке или на чертеже."); return; }
    updatePairing(prompt);
    for (const part of candidates) {
      const choice = root.createElement("button");
      choice.type = "button";
      choice.className = "button";
      choice.textContent = [part.name, part.folderPath || part.folder].filter(Boolean).join(" · ");
      choice.addEventListener("click", () => {
        canvas.focus({ preventScroll: true });
        action(part);
      });
      pairCandidates.append(choice);
    }
    pairCandidates.hidden = false;
    pairCandidates.firstElementChild.focus({ preventScroll: true });
  }

  function filterSavedParts() {
    const normalize = value => value.toLocaleLowerCase("ru-RU").replaceAll("ё", "е");
    const words = normalize(savedPartsSearch.value).split(/\s+/).filter(Boolean);
    let count = 0;
    for (const [index, part] of savedPartItems.entries()) {
      const text = normalize(`${part.name} ${part.folder ?? ""}`);
      const matches = words.every(word => text.includes(word));
      savedPartsList.children[index].hidden = !matches;
      if (matches) count++;
    }
    savedPartsList.hidden = count === 0;
    savedPartsNoMatches.hidden = !savedPartItems.length || count > 0;
  }

  function setSavedParts(items, { loading = false, error = "" } = {}) {
    if (!savedPartsPanel || lifecycle.signal.aborted) return;
    const focusedRow = savedPartsList.contains(root.activeElement) ? root.activeElement.dataset.savedPart : null;
    const previousPart = focusedSavedPart;
    savedPartItems = items;
    savedPartsById = new Map(items.map(part => [part.id, part]));
    if (!savedPartsById.has(pairAnchor)) pairAnchor = null;
    pairArrows = null;
    const nextEntityIds = new Set(items.flatMap(part => part.sourceEntityIds ?? []));
    savedPartEntityIds = nextEntityIds;
    focusedSavedPart = items.find(part => part.id === previousPart?.id) ?? null;
    if (!focusedSavedPart) stopSavedPartFocus();
    const rows = items.map(part => {
      const item = root.createElement("li");
      const button = root.createElement("button");
      button.type = "button";
      button.className = "button cad-saved-part";
      button.dataset.savedPart = part.id;
      if (onEditSavedPart) button.title = "Ctrl + щелчок — добавить к выделению на чертеже. Двойной щелчок — открыть отдельно";
      button.setAttribute("aria-pressed", "false");
      const name = root.createElement("span");
      name.textContent = part.name;
      button.append(name);
      if (part.folder) {
        const folder = root.createElement("small");
        folder.textContent = part.folder;
        button.append(folder);
      }
      if (part.pairedPartIds?.length) {
        const badge = root.createElement("small");
        badge.className = "cad-saved-part-pair-badge";
        badge.textContent = `Парные детали: ${part.pairedPartIds.length}`;
        if (part.pairedParts?.length) badge.title = part.pairedParts.map(other => other.name).join(", ");
        button.append(badge);
      }
      item.append(button);
      return item;
    });
    savedPartsList.replaceChildren(...rows);
    filterSavedParts();
    if (focusedRow) {
      const button = rows.find(item => !item.hidden && item.firstChild.dataset.savedPart === focusedRow)?.firstChild ?? savedPartsSearch;
      button.focus({ preventScroll: true });
    }
    const message = error || (loading ? "Загружаем сохранённые детали…" : rows.length ? ""
      : "Выделите контуры и нажмите «Сохранить деталь», чтобы добавить её в список.");
    savedPartsStatus.hidden = !message;
    if (savedPartsStatus.textContent !== message) savedPartsStatus.textContent = message;
    updateSavedPartDetails(savedPartEntities());
    updateSavedPartRows(!focusedSavedPart);
    if (pairing) updatePairing();
    else update();
  }

  function showSavedParts(open) {
    savedPartsContent.hidden = !open;
    savedPartsPanel.querySelector("h2").hidden = !open;
    const label = open ? "Свернуть сохранённые детали" : "Показать сохранённые детали";
    savedPartsToggle.setAttribute("aria-expanded", String(open));
    savedPartsToggle.setAttribute("aria-label", label);
    savedPartsToggle.title = label;
    if (open) updateSavedPartRows(true);
  }

  function closestOnArc(point, arc) {
    if (arc.start && arc.end) {
      const startRay = sub(arc.start, arc.center);
      const turn = Math.atan2(cross(startRay, sub(point, arc.start)), dot(startRay, sub(point, arc.center))) / DEG;
      const progress = positiveAngle(Math.sign(arc.sweep) * turn);
      if (progress <= Math.abs(arc.sweep)) return arcPoint(arc, progress / Math.abs(arc.sweep));
      return distance(point, arc.start) <= distance(point, arc.end) ? arc.start : arc.end;
    }
    const direction = angle(sub(point, arc.center));
    const progress = positiveAngle(Math.sign(arc.sweep) * (direction - arc.startAngle));
    if (progress <= Math.abs(arc.sweep)) return add(arc.center, radial(direction, arc.radius));
    const start = arcPoint(arc, 0);
    const end = arcPoint(arc, 1);
    return distance(point, start) <= distance(point, end) ? start : end;
  }

  function closestOnEllipse(point, entity, path) {
    const nearby = nearestSegment(point, path);
    if (!nearby) return null;
    const conic = snapConic(entity);
    const span = Math.abs(entity.sweep);
    const progress = positiveAngle(Math.sign(entity.sweep) * (angle(conic.local(nearby.point)) - entity.startAngle));
    const step = 6 / span;
    const guess = Math.min(1, progress / span);
    const full = span >= 360 - EPSILON;
    let left = full ? guess - step : Math.max(0, guess - step);
    let right = full ? guess + step : Math.min(1, guess + step);
    const tolerance = .05 / (norm(entity.axis) * span * DEG * scale);
    for (let i = 0; i < 80 && right - left > tolerance; i++) {
      const a = (2 * left + right) / 3;
      const b = (left + 2 * right) / 3;
      if (distance(point, ellipsePoint(entity, a)) <= distance(point, ellipsePoint(entity, b))) right = b;
      else left = a;
    }
    const candidates = [ellipsePoint(entity, (left + right) / 2), path[0], path.at(-1)];
    return candidates.map(pointOnEdge => ({ point: pointOnEdge, miss: distance(point, pointOnEdge) }))
      .reduce((first, second) => first.miss <= second.miss ? first : second);
  }

  function closestPolylineEdge(entity, point, maximum, edgeKind) {
    let found = null;
    let miss = maximum;
    const count = entity.points.length - Number(!entity.closed);
    for (let index = 0; index < count; index++) {
      const { start, end, arc } = polylineEdge(entity, index);
      if (edgeKind === "straight" && (arc || distance(start, end) <= EPSILON) || edgeKind === "arc" && !arc) continue;
      const nearest = arc ? closestOnArc(point, arc) : projectToSegment(point, start, end);
      const gap = distance(point, nearest);
      if (gap <= miss && (!found || gap < miss)) {
        found = { index, point: nearest, miss: gap };
        miss = gap;
      }
    }
    return found;
  }

  function hit(point, accepted = () => true, tolerance = 8 / scale, preferNotch = true, edgeKind = null, onMatch = null) {
    let miss = tolerance;
    let found = null;
    for (const entity of current.entities) {
      if (!canvasShows(entity) || !accepted(entity)) continue;
      const cached = geometry(entity);
      const { path, bounds } = cached;
      const [x, y] = point;
      const threshold = onMatch ? tolerance : miss;
      const margin = threshold + (entity.type === "spline" ? SPLINE_TOLERANCE_MM : 0);
      if (x < bounds[0] - margin || x > bounds[2] + margin || y < bounds[1] - margin || y > bounds[3] + margin) continue;
      let candidate;
      if (entity.type === "point") {
        candidate = { miss: distance(point, entity.point), point: entity.point };
      } else if (entity.type === "circle") {
        const nearest = add(entity.center, radial(angle(sub(point, entity.center)), entity.radius));
        candidate = { miss: distance(point, nearest), point: nearest };
      } else if (entity.type === "arc") {
        const nearest = closestOnArc(point, entity);
        candidate = { miss: distance(point, nearest), point: nearest };
      } else if (entity.type === "polyline") {
        candidate = closestPolylineEdge(entity, point, threshold, edgeKind);
      } else if (entity.type === "ellipse") {
        candidate = closestOnEllipse(point, entity, path);
      } else {
        candidate = nearestSegment(point, viewportPath(entity, cached));
      }
      if (candidate?.miss <= tolerance) onMatch?.(entity, candidate.miss);
      if (candidate && candidate.miss <= miss && !(preferNotch && isCutNotch(found?.entity) && !isCutNotch(entity) && candidate.miss === miss)) {
        miss = candidate.miss;
        found = { entity, point: candidate.point, edge: candidate.index, direction: candidate.direction };
      }
    }
    return found;
  }

  function arcMeasurementAt(point) {
    const contact = hit(point, entity => inActiveGroup(entity) && !entity.notch
      && (entity.type === "circle" || entity.type === "arc" || entity.type === "polyline" && entity.bulges?.some(Boolean)),
    8 / scale, false, "arc");
    if (!contact) return null;
    const arc = contact.entity.type === "polyline" ? polylineEdge(contact.entity, contact.edge).arc : contact.entity;
    if (tool === "measure-arc") return arcMeasurement(arc, contact.point);
    return { points: [arc.center, contact.point], radius: arc.radius };
  }

  function pickAt(point) {
    if (tool === "notch-edit") {
      const parentId = current.entities.find(entity => entity.id === notchTarget)?.parentId;
      return hit(point, entity => editableInGroup(entity) && (editableNotch(entity) || notchTarget && (parentId ? entity.id === parentId : cuttingEdge(entity))));
    }
    if (tool.startsWith("notch")) return hit(point, entity => editableInGroup(entity) && cuttingEdge(entity));
    return hit(point, inActiveGroup);
  }

  const editableNotch = entity => isCutNotch(entity) && ["line", "polyline"].includes(entity.type) && !entity.closed;
  const cuttingEdge = entity => !entity.notch && entity.type !== "point";

  function axisGuide(origin, axis) {
    return { origin, axis, direction: axis ? [1, 0] : [0, 1] };
  }

  function pointOnGuide(point, { origin, direction }) {
    return projectToGuide(point, origin, direction);
  }

  function guideGap(point, { origin, direction }) {
    return Math.abs(cross(sub(point, origin), direction));
  }

  function guideSource(origin, ignoredId, contact = hit(origin, entity => entity.id !== ignoredId && cuttingEdge(entity),
    Math.min(CAD_POINT_EPSILON, .25 / scale), false)) {
    const options = [axisGuide(origin, 0), axisGuide(origin, 1)];
    const contacts = contact ? [contact] : [];
    if (contact?.entity.type === "polyline" && contact.edge != null && !isUnifiedContour(contact.entity)) {
      const { entity, edge: index, point } = contact;
      const { start, end } = polylineEdge(entity, index);
      const count = entity.points.length - Number(!entity.closed);
      const atStart = distance(point, start) <= CAD_POINT_EPSILON;
      const atEnd = distance(point, end) <= CAD_POINT_EPSILON;
      const adjacent = atStart ? index - 1 : atEnd ? index + 1 : index;
      if (adjacent !== index && (entity.closed || adjacent >= 0 && adjacent < count)) {
        contacts.push({ ...contact, point: atStart ? start : end, edge: (adjacent + count) % count });
      }
    }
    function addOption(direction, label) {
      if (!options.some(guide => Math.abs(cross(direction, guide.direction)) <= EPSILON)) options.push({ origin, direction, label });
    }
    for (const match of contacts) {
      const edge = contactEdge(match);
      const tangent = arcContactTangent(match, match.point) || match.direction;
      const length = tangent ? norm(tangent) : 0;
      if (length <= EPSILON) continue;
      const [x, y] = mul(tangent, 1 / length);
      const straight = edge && !edge.arc;
      const round = edge?.arc || ["arc", "circle"].includes(match.entity.type);
      addOption([x, y], straight ? "Вдоль ребра" : "Касательная");
      addOption([-y, x], straight ? "Перпендикуляр к ребру" : round ? "По радиусу" : "Нормаль к кривой");
    }
    return { origin, options };
  }

  function guidesAtAnchor(anchor, ignoredId) {
    if (!anchor) return null;
    if (anchorSource?.entities !== current.entities || anchorSource.ignoredId !== ignoredId
        || anchorSource.scale !== scale || distance(anchor, anchorSource.origin) > EPSILON) {
      anchorSource = { ...guideSource(anchor, ignoredId), entities: current.entities, ignoredId, scale };
    }
    return anchorSource;
  }

  function nearbyGuide(raw, source, tolerance, axesOnly = false) {
    if (!source) return null;
    const delta = sub(raw, source.origin);
    let best = null;
    for (const guide of source.options) {
      if (axesOnly && guide.axis == null) continue;
      const gap = Math.abs(cross(delta, guide.direction));
      if (gap < (best?.gap ?? tolerance) && Math.abs(dot(delta, guide.direction)) >= tolerance) best = { ...guide, gap };
    }
    return best;
  }

  function position(raw, ignoredId, bypass = false, shift = false, anchor = tool === "rotate" ? null : pending.at(-1)) {
    const ortho = fields.ortho.checked;
    const previousGuide = cursor && visibleGuide && (!ortho || visibleGuide.axis != null) ? visibleGuide : null;
    clearSnapGuides();
    if (!shift || !anchor || shiftGuide && (distance(anchor, shiftGuide.anchor) > EPSILON || ortho && shiftGuide.axis == null)) shiftGuide = null;
    if (bypass) return raw;
    const contourSnapping = tool === "arc";
    const rotationReference = tool === "rotate" && shift && pending.length;
    const snapToEdges = contourSnapping || rotationReference || fields.edges.checked;
    const edgeLabel = contourSnapping || rotationReference ? "Контур" : "Ребро";
    const tolerance = (contourSnapping ? ARC_CONTOUR_SNAP_PX : 10) / scale;
    const guideContactTolerance = Math.min(CAD_POINT_EPSILON, .25 / scale);
    const twoAxis = Boolean(anchor && (tool === "rectangle" || tool === "square"));
    const axisFromAnchor = anchor && axisGuide(anchor, Number(Math.abs(raw[0] - anchor[0]) > Math.abs(raw[1] - anchor[1])));
    const anchorGuide = !ortho && nearbyGuide(raw, guidesAtAnchor(anchor, ignoredId), tolerance);
    if (shift && anchor && !shiftGuide && (previousGuide || distance(raw, anchor) * scale > 2)) {
      shiftGuide = { ...(previousGuide || anchorGuide || axisFromAnchor), anchor };
    }
    const pinned = shiftGuide || (ortho && !twoAxis ? axisFromAnchor : null);
    const usablePoint = point => !twoAxis || point.every((value, index) => Math.abs(value - anchor[index]) > CAD_POINT_EPSILON);
    const usableGuide = guide => usablePoint(pointOnGuide(raw, guide));
    const locked = pinned && usableGuide(pinned) ? pinned : null;
    if (pinned) visibleGuide = pinned;
    if (!fields.tracking.checked) trackingSource = null;
    let best = tolerance;
    let reference = null;
    let guideCandidate = null;
    let guideDistance = tolerance;
    const consider = (candidate, type) => {
      if (!usablePoint(candidate)) return;
      const gap = distance(raw, candidate);
      if (locked && guideGap(candidate, locked) > guideContactTolerance) {
        if (shiftGuide && gap < (reference?.gap ?? tolerance)) reference = { point: candidate, type, gap };
        return;
      }
      if (gap < best || snap && Math.abs(gap - best) <= EPSILON && type === "Середина" && snapType !== type) {
        best = gap;
        snap = locked ? pointOnGuide(candidate, locked) : candidate;
        snapType = type;
      }
    };
    if (fields.objects.checked || fields.tracking.checked) {
      const considerNode = (point, type = "Узел") => {
        if (fields.objects.checked) consider(point, type);
        if (fields.tracking.checked) {
          const miss = distance(raw, point);
          if (miss < guideDistance) {
            guideDistance = miss;
            guideCandidate = point;
          }
        }
      };
      for (const entity of current.entities) {
        if (!canvasShows(entity) || entity.id === ignoredId) continue;
        const source = geometry(entity);
        if (entity.type === "spline") {
          const [left, bottom, right, top] = source.bounds;
          const margin = tolerance + SPLINE_TOLERANCE_MM;
          if (!within(raw, [left - margin, bottom - margin, right + margin, top + margin])) continue;
        }
        const cached = viewportGeometry(entity, source);
        cached.snaps ??= snapPoints(entity, cached.path);
        for (const { point, type } of cached.snaps) considerNode(point, type);
      }
      for (const candidate of [...pending, [0, 0]]) considerNode(candidate);
    }
    if (fields.crossings.checked) nearbyCrossings(raw, tolerance, ignoredId, consider);
    const acceptedEdge = entity => entity.id !== ignoredId && cuttingEdge(entity);
    const trackingGuide = ortho && anchor ? null : nearbyGuide(raw, trackingSource, tolerance, ortho);
    if (fields.tracking.checked && !trackingGuide && !locked) {
      if (guideCandidate) trackingSource = guideSource(guideCandidate, ignoredId);
      else {
        const contact = hit(raw, acceptedEdge, tolerance, false);
        if (contact) trackingSource = guideSource(contact.point, ignoredId, contact);
      }
    }
    const automatic = pinned || (trackingGuide && (!anchorGuide || trackingGuide.gap < anchorGuide.gap) ? trackingGuide : anchorGuide);
    const returnSnap = () => {
      if (!pinned && automatic && guideGap(snap, automatic) <= guideContactTolerance) visibleGuide = automatic;
      return snap;
    };
    if (snap) {
      if (fields.tracking.checked && !trackingGuide && (!trackingSource || distance(trackingSource.origin, snap) > EPSILON)) {
        trackingSource = guideSource(snap, ignoredId);
      }
      return returnSnap();
    }
    if (anchor && fields.perpendicular.checked) {
      for (const entity of current.entities) {
        if (!canvasShows(entity) || entity.id === ignoredId || entity.notch) continue;
        const points = entity.type === "line" ? [entity.start, entity.end] : entity.type === "polyline" ? entity.points : null;
        if (!points) continue;
        for (let index = 0; index < points.length - Number(!entity.closed); index++) {
          if (entity.bulges?.[index]) continue;
          const a = points[index];
          const b = points[(index + 1) % points.length];
          const vector = sub(b, a);
          const fraction = dot(sub(anchor, a), vector) / dot(vector, vector);
          if (fraction >= 0 && fraction <= 1) consider(mix(a, b, fraction), "Перпендикуляр");
        }
      }
      if (snap) return returnSnap();
    }
    if (locked && (shiftGuide || snapToEdges)) {
      if (shiftGuide) {
        const edge = hit(raw, acceptedEdge, tolerance, false);
        if (edge && (!reference || guideGap(edge.point, locked) <= guideContactTolerance)) {
          consider(edge.point, snapToEdges ? edgeLabel : "Контур");
        }
        if (snap) return snap;
      }
      const projected = pointOnGuide(raw, locked);
      const referenceProjection = reference && pointOnGuide(reference.point, locked);
      const projectedReference = referenceProjection && usablePoint(referenceProjection) ? referenceProjection : null;
      let intersection = null;
      let matchingReference = null;
      let nearest = tolerance;
      snapAlongGuide(projected, locked, tolerance, ignoredId, candidate => {
        if (!usablePoint(candidate)) return;
        if (projectedReference && distance(candidate, projectedReference) <= guideContactTolerance) matchingReference = candidate;
        const gap = Math.abs(dot(sub(candidate, projected), locked.direction));
        if (gap < nearest) {
          intersection = candidate;
          nearest = gap;
        }
      });
      const directIntersection = intersection && distance(raw, intersection) < tolerance;
      if (projectedReference && !matchingReference && !directIntersection) {
        guideReference = reference.point;
        snap = projectedReference;
        snapType = `${reference.type} · проекция`;
        return snap;
      }
      if (matchingReference || intersection) {
        snap = pointOnGuide(matchingReference || intersection, locked);
        snapType = `${snapToEdges ? edgeLabel : "Контур"} · направляющая`;
        return snap;
      }
    }
    const guidePoint = !locked && automatic && usableGuide(automatic) ? pointOnGuide(raw, automatic) : null;
    if (!locked && snapToEdges) {
      if (guidePoint) {
        snapAlongGuide(guidePoint, automatic, tolerance, ignoredId, consider, `${edgeLabel} · направляющая`);
        if (snap) return returnSnap();
      }
      const edge = hit(raw, acceptedEdge, tolerance, false);
      if (edge) consider(edge.point, edgeLabel);
      if (snap) return returnSnap();
    }
    if (automatic) visibleGuide = automatic;
    else if (!trackingGuide && fields.tracking.checked && trackingSource && distance(raw, trackingSource.origin) < tolerance) {
      guideOrigin = trackingSource.origin;
    }
    if (guidePoint) {
      snap = guidePoint;
      snapType = automatic.label || "Направляющая";
      return snap;
    }
    let point = raw;
    if (fields.grid.checked) {
      const step = gridStep();
      point = point.map((value, index) => {
        const rounded = Math.round(value / step) * step;
        return twoAxis && Math.abs(rounded - anchor[index]) <= CAD_POINT_EPSILON ? value : rounded;
      });
    }
    if (locked) {
      snap = pointOnGuide(point, locked);
      const label = locked.label || `Орто · ${locked.axis ? "горизонталь" : "вертикаль"}`;
      snapType = label + (fields.grid.checked ? " · сетка" : "");
      return snap;
    }
    if (fields.grid.checked) {
      snap = point;
      snapType = "Сетка";
    }
    return point;
  }

  function resetArcPlacement() {
    arcStartContact = arcSymmetry = null;
    arcBulges = [];
  }

  function arcFrame(start = pending[0], end = pending[1]) {
    const chord = sub(end, start);
    return { middle: mix(start, end, .5), normal: mul([-chord[1], chord[0]], 1 / norm(chord)) };
  }

  function nearestArcBulge(height, tolerance) {
    let nearest = null;
    let gap = tolerance;
    for (const candidate of arcBulges) {
      const miss = Math.abs(candidate.height - height);
      if (candidate.height * height > 0 && miss < Math.min(gap, Math.abs(candidate.height) * .35)) {
        nearest = candidate;
        gap = miss;
      }
    }
    return nearest;
  }

  function toolPosition(raw, bypass, shift) {
    if (tool === "mirror" && mirrorMode === "edge") {
      clearSnapGuides();
      const contact = hit(raw, entity => !entity.notch && (entity.type === "line" || entity.type === "polyline"), 10 / scale, false, "straight");
      mirrorEdge = contactEdge(contact);
      return raw;
    }
    if (tool === "ellipse" && pending.length === 2) {
      const picked = position(raw, null, bypass, false, null);
      const contact = shift && !bypass && guideTarget(raw);
      const reference = contact ? contact.point : picked;
      const label = contact ? "По оси эллипса" : snapType;
      const projected = projectToGuide(reference, pending[0], arcFrame().normal);
      clearSnapGuides();
      return label ? projectedSnap(projected, reference, label) : projected;
    }
    if (tool !== "arc") return position(raw, null, bypass, shift);
    arcSymmetry = null;
    if (pending.length < 2) {
      const point = position(raw, null, bypass, shift);
      if (bypass || shift || fields.ortho.checked || !arcStartContact) return point;
      const contact = hit(raw, cuttingEdge, ARC_CONTOUR_SNAP_PX / scale, false);
      arcSymmetry = symmetricArcEndpoint(arcStartContact, contact, Math.min(CAD_POINT_EPSILON, .25 / scale));
      if (!arcSymmetry || distance(raw, arcSymmetry.point) > ARC_CONTOUR_SNAP_PX / scale) return point;
      clearSnapGuides();
      snap = arcSymmetry.point;
      snapType = ARC_CUES.symmetry.label;
      return snap;
    }
    clearSnapGuides();
    const { middle, normal } = arcFrame();
    const contact = shift && !bypass && guideTarget(raw);
    const picked = contact ? contact.point : raw;
    const height = dot(sub(picked, middle), normal);
    const inference = !bypass && nearestArcBulge(height, (contact ? .25 : ARC_CONTOUR_SNAP_PX) / scale);
    const point = add(middle, mul(normal, inference ? inference.height : height));
    const label = inference ? ARC_CUES[inference.kind].label : contact ? "По оси дуги" : "";
    return label ? projectedSnap(point, contact ? contact.point : null, label) : point;
  }

  function directDistance() {
    if (!pending.length || gesture || running || offsetPreview || notchPreview) return null;
    const anchor = pending.at(-1);
    if (tool === "rectangle") return { anchor };
    if (tool === "arc") return pending.length === 1 ? { anchor, label: "Хорда" } : { anchor: arcFrame().middle, label: "Изгиб" };
    const label = DIRECT_DISTANCE_LABELS[tool];
    if (label) return { anchor, label };
    if (tool === "square") return { anchor, label: "Сторона" };
    if (tool === "ellipse") return pending.length === 1
      ? { anchor, label: "Первая полуось" } : { anchor: pending[0], label: "Вторая полуось" };
    return null;
  }

  function resetDirectDistance() {
    distanceInput = "";
    rectangleAxis = 0;
    rectangleSizes = ["", ""];
    rectangleEditing = false;
    rectangleDirection = null;
    directionPoint = null;
    directionStart = null;
  }

  function typedDistancePoint() {
    const entry = directDistance();
    if (!entry) return null;
    const { anchor } = entry;
    if (tool === "rectangle") {
      if (!rectangleSizes.some(Boolean)) return null;
      const delta = sub(directionPoint || anchor, anchor);
      const sides = rectangleSizes.map((value, index) => value
        ? ((delta[index] || rectangleDirection?.[index] || 1) < 0 ? -1 : 1) * validSize(value) : delta[index]);
      return sides.every(Number.isFinite) ? add(anchor, sides) : null;
    }
    const size = validSize(distanceInput);
    if (!Number.isFinite(size)) return null;
    const vector = directionPoint ? sub(directionPoint, anchor) : [1, 0];
    const length = norm(vector);
    if (tool === "arc" && pending.length === 2) {
      const { normal } = arcFrame();
      return add(anchor, mul(normal, directionPoint && dot(vector, normal) < 0 ? -size : size));
    }
    if (tool === "square") return add(anchor, vector.map(value => value < 0 ? -size : size));
    if (tool === "ellipse" && pending.length === 2) {
      const axis = sub(pending[1], anchor);
      const axisLength = norm(axis);
      if (axisLength <= CAD_POINT_EPSILON) return null;
      const side = cross(axis, vector) < 0 ? -1 : 1;
      return add(anchor, mul([-axis[1], axis[0]], side * size / axisLength));
    }
    return add(anchor, length > EPSILON ? mul(vector, size / length) : [size, 0]);
  }

  function validSize(value) {
    const size = Number(value.replace(",", "."));
    return size > CAD_POINT_EPSILON && size <= MAX_COORDINATE ? size : NaN;
  }

  function drawDirectDistance() {
    const offset = offsetPreview;
    const entry = directDistance();
    const output = views["distance-entry"];
    const rectangle = tool === "rectangle";
    const hidden = !offset && (!entry || !(rectangle ? directionPoint || rectangleEditing : distanceInput));
    if (output.hidden !== hidden) output.hidden = hidden;
    if (output.hidden) return;
    let value;
    let hint = "";
    if (offset) {
      const size = distanceInput || (offset.pointerDistance ? format(offset.pointerDistance) : "…");
      value = `Припуск ${size} мм${offset.side ? " · " + offsetSide(offset) : ""}`;
      const warnings = offset.result?.distance === offset.target
        ? offset.result.warnings.map(warning => warning?.message || String(warning)).join(" ") : "";
      hint = offset.findingAnchor ? "Проверяем стыки контура…" : offset.applying ? "Строим припуск…"
        : offset.error || warnings;
    } else if (rectangle) {
      const live = sub(directionPoint || entry.anchor, entry.anchor).map(Math.abs);
      value = RECTANGLE_SIDES.map((name, index) => {
        const value = rectangleSizes[index] || (rectangleEditing && rectangleAxis === index ? "…" : format(live[index]));
        return `${name}${rectangleEditing && rectangleAxis === index ? ` [${value}]` : ` ${value}`}`;
      }).join(" × ") + " мм";
    } else {
      value = `${entry.label} ${distanceInput} мм`;
    }
    if (views["distance-value"].textContent !== value) views["distance-value"].textContent = value;
    const feedback = views["distance-hint"];
    if (feedback.textContent !== hint) feedback.textContent = hint;
    feedback.hidden = !hint;
    const keys = offset ? "Enter · Esc" : rectangle ? "Tab · Enter" : "Enter";
    if (views["distance-key"].textContent !== keys) views["distance-key"].textContent = keys;
    const [x, y] = lastPointer?.at || screen(offset?.anchor || entry.anchor);
    output.style.setProperty("--pointer-x", `${x}px`);
    output.style.setProperty("--pointer-y", `${y}px`);
    output.toggleAttribute("data-flip-x", x > width / 2);
    output.toggleAttribute("data-offset", Boolean(offset));
    output.toggleAttribute("data-offset-error", Boolean(offset?.error));
    output.toggleAttribute("data-flip-y", Boolean(offset && y > height - 96));
  }

  function handleDirectDistance(event, key) {
    if (!directDistance() || event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return false;
    if (tool === "rectangle") return handleRectangleDistance(event, key);
    if (/^\d$/.test(key) || key === "." || key === ",") {
      if (distanceInput.length < 16 && (/^\d$/.test(key) || !/[.,]/.test(distanceInput))) distanceInput += key;
      log();
      draw();
      return true;
    }
    if (!distanceInput) return false;
    if (key === "backspace") {
      distanceInput = distanceInput.slice(0, -1);
      draw();
    } else if (key === "escape") {
      distanceInput = "";
      log();
      draw();
    } else if (key === "enter") {
      if (event.repeat) return true;
      const point = typedDistancePoint();
      if (!point) {
        log("Укажите направление курсором и введите положительный размер в миллиметрах.", true);
      } else {
        resetDirectDistance();
        operate(point);
      }
    } else return false;
    return true;
  }

  function handleRectangleDistance(event, key) {
    const isDigit = /^\d$/.test(key);
    const isSeparator = key === "." || key === ",";
    if (isDigit || isSeparator) {
      rectangleEditing = true;
      const input = rectangleSizes[rectangleAxis];
      if (input.length < 16 && (isDigit || !/[.,]/.test(input))) rectangleSizes[rectangleAxis] += key;
      log();
    } else if (key === "tab" && rectangleEditing) {
      rectangleAxis = 1 - rectangleAxis;
    } else if (key === "backspace" && rectangleEditing) {
      rectangleSizes[rectangleAxis] = rectangleSizes[rectangleAxis].slice(0, -1);
    } else if (key === "escape" && rectangleEditing) {
      rectangleAxis = 0;
      rectangleSizes = ["", ""];
      rectangleEditing = false;
      log();
    } else if (key === "enter" && rectangleEditing) {
      if (event.repeat) return true;
      if (rectangleAxis === 0 && rectangleSizes[0] && !rectangleSizes[1]) {
        if (!Number.isFinite(validSize(rectangleSizes[0]))) log("Введите положительный размер стороны A.", true);
        else rectangleAxis = 1;
      } else {
        const point = typedDistancePoint();
        if (point && sub(point, pending[0]).every(side => Math.abs(side) >= CAD_POINT_EPSILON)) operate(point);
        else log("Задайте положительные размеры сторон A и B.", true);
      }
    } else return false;
    draw();
    return true;
  }

  function creation(points, closed, provisional = false) {
    const [start, middle, end] = points;
    const common = { type: tool, layer: "0", ...(drawingReference ? { reference: true } : {}) };
    const polygon = corners => ({ ...common, type: "polyline", points: corners, closed: true });
    switch (tool) {
      case "point": return start && { ...common, point: start, reference: true };
      case "line":
        return middle && distance(start, middle) > EPSILON ? { ...common, start, end: middle } : null;
      case "circle":
        return middle && distance(start, middle) > EPSILON ? { ...common, center: start, radius: distance(start, middle) } : null;
      case "arc": {
        if (!end || !middle) return null;
        const { middle: chordMiddle, normal } = arcFrame(start, middle);
        const arc = arcFromBulge(start, middle, dot(sub(end, chordMiddle), normal));
        return arc && { ...common, ...arc };
      }
      case "arc-three": {
        if (!end || distance(start, end) <= CAD_POINT_EPSILON) return null;
        const arc = arcThrough(start, middle, end);
        if (!arc || arc.radius > MAX_COORDINATE || arc.center.some(value => Math.abs(value) > MAX_COORDINATE)) return null;
        return { ...common, ...arc, type: "arc" };
      }
      case "rectangle":
      case "square": {
        if (!middle) return null;
        let [dx, dy] = sub(middle, start);
        if (tool === "square") {
          const side = Math.max(Math.abs(dx), Math.abs(dy));
          dx = (dx < 0 ? -1 : 1) * side;
          dy = (dy < 0 ? -1 : 1) * side;
        }
        if (Math.min(Math.abs(dx), Math.abs(dy)) < CAD_POINT_EPSILON) return null;
        const [x, y] = start;
        return polygon([start, [x + dx, y], [x + dx, y + dy], [x, y + dy]]);
      }
      case "triangle": {
        if (!end || Math.abs(cross(sub(middle, start), sub(end, start))) <= CAD_POINT_EPSILON ** 2) return null;
        return polygon([start, middle, end]);
      }
      case "polygon": {
        const sides = numberFrom(fields.option);
        if (!middle || !Number.isInteger(sides) || sides < 3 || sides > 100) return null;
        const vector = sub(middle, start);
        const radius = norm(vector);
        if (radius < CAD_POINT_EPSILON) return null;
        const firstAngle = angle(vector);
        return polygon(Array.from({ length: sides }, (_, index) => add(start, radial(firstAngle + 360 * index / sides, radius))));
      }
      case "ellipse": {
        if (!end) return null;
        const axis = sub(middle, start);
        const radius = norm(axis);
        if (radius < CAD_POINT_EPSILON) return null;
        const minor = cross(axis, sub(end, start)) / radius;
        if (Math.abs(minor) < CAD_POINT_EPSILON) return null;
        const other = mul([-axis[1], axis[0]], minor / radius);
        const swapped = Math.abs(minor) > radius;
        return { ...common, center: start, axis: swapped ? other : axis, ratio: swapped ? radius / Math.abs(minor) : Math.abs(minor) / radius, startAngle: 0, sweep: 360 };
      }
      case "polyline":
        if (points.length < (closed ? 3 : 2)) return null;
        return { ...common, points, closed };
      case "spline":
        if (points.length < (closed ? 3 : 2)) return null;
        return { ...common, fitPoints: points, fitMethod: "centripetal", closed };
      default:
        if (provisional) return null;
        throw new Error("Неизвестный инструмент построения.");
    }
  }

  function build(points, closed = false) {
    const entity = creation(points, closed);
    if (!entity) {
      log(({ arc: "Задайте изгиб дуги на расстоянии от хорды.", "arc-three": "Укажите три разные точки вне одной прямой.",
        triangle: "Вершины треугольника должны лежать вне одной прямой.",
        polygon: "Укажите разные точки и целое число сторон от 3 до 100.", ellipse: "Укажите две ненулевые полуоси эллипса.",
      })[tool] || "Укажите разные точки.", true);
      return;
    }
    entity.id = newId();
    if (activeGroup.length) entity.groupPath = activeGroup;
    pending = [];
    shiftGuide = null;
    resetArcPlacement();
    resetDirectDistance();
    snap = cursor = null;
    commit([...current.entities, entity], { ids: [entity.id] });
  }

  function rotationAngle(point, shift = false, free = false) {
    const [pivot, reference] = pending;
    if (distance(point, pivot) * scale <= 2) return null;
    const from = sub(reference, pivot);
    const to = sub(point, pivot);
    const degrees = Math.atan2(cross(from, to), dot(from, to)) / DEG;
    const nearest = Math.round(degrees / ROTATION_SNAP_STEP) * ROTATION_SNAP_STEP;
    return !free && (shift || Math.abs(degrees - nearest) <= 4) ? nearest : degrees;
  }

  function typedRotationAngle() {
    return distanceInput ? Number(distanceInput.replace(",", ".")) : NaN;
  }

  function applyRotation(degrees) {
    const sweep = degrees % 360;
    const [pivot] = pending;
    if (!sweep) choose("select");
    else if (copyMode) startTransformCopy(factor => angleTransform(pivot, sweep * factor));
    else applySelectionTransform(angleTransform(pivot, sweep));
  }

  function advanceRotation(point, event) {
    const [pivot, reference] = pending;
    if (pivot && distanceInput) {
      const typedAngle = typedRotationAngle();
      if (Number.isFinite(typedAngle)) applyRotation(typedAngle);
      else log("Введите угол поворота в градусах.", true);
      return;
    }
    if (pivot && distance(point, pivot) * scale <= 2) {
      log("Укажите направление от центра поворота.", true);
      return;
    }
    if (reference) {
      applyRotation(rotationAngle(point, event?.shiftKey, event?.altKey));
      return;
    }
    pending = [...pending, point];
    cursor = snap = null;
    update();
  }

  function handleRotationInput(event, key) {
    if (tool !== "rotate" || !pending.length || event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return false;
    if (/^\d$/.test(key) && distanceInput.length < 24) distanceInput += key;
    else if ((key === "-" || key === "+") && !distanceInput) distanceInput = key;
    else if ((key === "." || key === ",") && !/[.,]/.test(distanceInput)) distanceInput += key;
    else if (key === "backspace" && distanceInput) distanceInput = distanceInput.slice(0, -1);
    else if (key === "enter" && distanceInput) {
      if (!event.repeat) {
        const degrees = typedRotationAngle();
        if (Number.isFinite(degrees)) applyRotation(degrees);
        else log("Введите угол поворота в градусах.", true);
      }
      return true;
    } else return false;
    log();
    draw();
    return true;
  }

  function drawRotationPreview(point) {
    const [pivot, reference] = pending;
    if (!pivot) return;
    const typedAngle = typedRotationAngle();
    const pointerAngle = point && reference ? rotationAngle(point, lastPointer?.shift, lastPointer?.alt) : null;
    const degrees = Number.isFinite(typedAngle) ? typedAngle : pointerAngle;
    const sweep = (degrees ?? 0) % 360;
    if (sweep) drawSelectionPreview(angleTransform(pivot, sweep));

    const [x, y] = screen(pivot);
    const radius = Math.min(94, width / 5, height / 5);
    if (radius < 16) return;
    const start = reference ? angle(sub(reference, pivot)) : 0;
    const ray = (degrees, length) => radial(-degrees, length);
    context.save();
    context.translate(x, y);
    context.strokeStyle = CAD_TRANSFORM_COLOR;
    context.fillStyle = CAD_TRANSFORM_COLOR;
    context.lineWidth = 1.4;
    context.beginPath();
    context.arc(0, 0, radius, 0, 2 * Math.PI);
    context.stroke();

    context.font = "600 11px Inter, Segoe UI, sans-serif";
    context.textAlign = "center";
    context.textBaseline = "middle";
    context.beginPath();
    for (let mark = 0; mark < 360; mark += 15) {
      const major = mark % ROTATION_SNAP_STEP === 0;
      context.moveTo(...ray(start + mark, radius - (major ? 11 : 5)));
      context.lineTo(...ray(start + mark, radius));
      if (major && (radius >= 75 || mark % 90 === 0)) {
        context.fillText(`${mark > 180 ? mark - 360 : mark}°`, ...ray(start + mark, radius - 24));
      }
    }
    context.stroke();

    context.setLineDash([6, 4]);
    context.beginPath();
    if (reference || degrees != null) {
      context.moveTo(0, 0);
      context.lineTo(...ray(start, Math.hypot(width, height)));
    } else if (point) {
      context.moveTo(0, 0);
      context.lineTo(...ray(angle(sub(point, pivot)), Math.max(radius, distance(point, pivot) * scale)));
    }
    if (sweep) {
      context.moveTo(0, 0);
      context.lineTo(...ray(start + sweep, Math.hypot(width, height)));
    }
    context.stroke();
    context.setLineDash([]);
    if (sweep) {
      context.lineWidth = 2;
      context.beginPath();
      context.arc(0, 0, radius / 2, -start * DEG, -(start + sweep) * DEG, sweep > 0);
      context.stroke();
    }
    context.beginPath();
    context.arc(0, 0, 4, 0, 2 * Math.PI);
    context.fill();
    if (degrees != null) {
      context.beginPath();
      context.arc(...ray(start + sweep, radius), 4, 0, 2 * Math.PI);
      context.fill();
    }
    context.restore();

    if (distanceInput || degrees != null) {
      const label = `${distanceInput || format(degrees)}°`;
      const labelPoint = add(pivot, radial(start + sweep, (radius + 18) / scale));
      drawTransformLabel(labelPoint, label);
    }
  }

  function operate(point, event) {
    if (running || offsetPreview || notchPreview || !point.every(Number.isFinite)) return;
    log();
    if (point.some(value => Math.abs(value) > MAX_COORDINATE)) {
      log("Координаты должны быть в пределах ±1 000 000 000 мм.", true);
      return;
    }
    if (pastePlacement) {
      pasteAt(point);
      return;
    }
    if (tool === "rotate") {
      advanceRotation(point, event);
      return;
    }
    if (tool === "arc") {
      advanceArc(point, event?.altKey);
      return;
    }
    if (tool === "mirror") {
      if (mirrorMode === "points" && !pending.length) {
        pending = [point];
        cursor = snap = null;
        update();
      } else applyMirror(point);
      return;
    }
    resetDirectDistance();
    cursor = null;
    if (isArcMeasure(tool)) {
      const measurement = arcMeasurementAt(point);
      if (measurement) changeMeasurements([...measurements, measurement]);
      else log("Щёлкните по дуге или окружности.", true);
      return;
    }
    if (tool === "measure") {
      if (pending.length) {
        if (distance(pending[0], point) <= CAD_POINT_EPSILON) {
          log("Укажите две разные точки.", true);
          return;
        }
        const measurement = { points: [pending[0], point] };
        pending = [];
        changeMeasurements([...measurements, measurement]);
      } else {
        pending = [point];
        update();
      }
      return;
    }
    if (tool in DRAW) {
      if (pending.length && distance(point, pending.at(-1)) <= CAD_POINT_EPSILON) {
        log("Эта точка совпадает с предыдущей.", true);
        return;
      }
      const multiPoint = tool === "polyline" || tool === "spline";
      if (multiPoint && pending.length >= 3 && distance(point, pending[0]) < CAD_POINT_EPSILON) {
        build(pending, true);
        return;
      }
      const next = [...pending, point];
      if (!multiPoint && next.length === DRAW[tool].points.length) build(next);
      else {
        pending = next;
        update();
      }
      return;
    }
    if (tool === "notch-edit") {
      const mark = hit(point, entity => editableInGroup(entity) && editableNotch(entity))?.entity;
      if (mark && mark.id !== notchTarget) {
        notchTarget = mark.id;
        placingNotch = false;
        selected = new Set([mark.id]);
        const path = geometry(mark).path;
        fields.option.value = format(distance(path[0], path.at(-1)));
        update();
        openParameters();
      } else if (notchTarget && placingNotch) {
        const parentId = current.entities.find(entity => entity.id === notchTarget)?.parentId;
        const target = hit(point, entity => editableInGroup(entity) && (parentId ? entity.id === parentId : cuttingEdge(entity)));
        if (target) updateNotch(target.point, parentId ? null : target.entity.id);
        else log(parentId ? "Укажите новое место на том же контуре." : "Укажите кромку для привязки надсечки.", true);
      } else log("Выберите надсечку.", true);
      return;
    }
    if (tool === "notch" || tool === "notch-series") {
      const target = hit(point, entity => editableInGroup(entity) && cuttingEdge(entity));
      if (!target) {
        log("Укажите точку на кромке детали.", true);
        return;
      }
      const depth = numberFrom(fields.option);
      if (!(depth > 0) || !Number.isFinite(depth)) {
        log("Введите положительную глубину надсечки.", true);
        return;
      }
      const options = { id: target.entity.id, point: target.point, depth };
      if (tool === "notch-series") {
        const count = fields["notch-count"].valueAsNumber;
        if (!Number.isInteger(count) || count < 1 || count > 100) {
          log("Введите целое количество надсечек от 1 до 100.", true);
          return;
        }
        Object.assign(options, { count, scope: fields["notch-scope"].value });
      }
      void editOnServer(tool, options);
      return;
    }
    if (!(tool in EDIT)) return;
    if (!pending.length) {
      pending = [point];
      update();
      return;
    }
    const pointTransform = placementTransform(pending[0], point);
    if (!pointTransform) log("Точки должны различаться.", true);
    else if (copyMode) {
      const delta = sub(point, pending[0]);
      startTransformCopy(factor => position => add(position, mul(delta, factor)));
    } else applySelectionTransform(pointTransform);
  }

  function advanceArc(point, bypass) {
    const [start, end] = pending;
    if (end) {
      build([start, end, point]);
      return;
    }
    if (start && distance(start, point) <= CAD_POINT_EPSILON) {
      log("Укажите второй конец дуги на расстоянии от первого.", true);
      return;
    }
    const contact = bypass ? null : hit(point, cuttingEdge, .25 / scale, false);
    if (start) arcBulges = arcBulgeInferences(start, point, arcStartContact, contact);
    else arcStartContact = contact;
    pending = [...pending, point];
    arcSymmetry = cursor = snap = null;
    resetDirectDistance();
    update();
  }

  function chooseMirrorMode(mode) {
    if (tool !== "mirror" || running) return;
    clearPointerMove();
    mirrorMode = mode;
    mirrorEdge = null;
    pending = [];
    cursor = trackingSource = shiftGuide = null;
    clearSnapGuides();
    lastPointer = null;
    log();
    update();
    canvas.focus({ preventScroll: true });
  }

  function applyMirror(point) {
    if (running) return;
    const axis = currentMirrorAxis(point);
    if (!axis) {
      log(MIRROR_AXIS_WARNING[mirrorMode] || "Укажите положение оси.", true);
      return;
    }
    applySelectionTransform(reflectionTransform(...axis));
  }

  function applySelectionTransform(pointTransform) {
    const ids = familyIds(selected);
    const entities = current.entities.map(entity => {
      if (!ids.has(entity.id)) return entity;
      const result = transform(entity, pointTransform, tool === "mirror");
      if (result.parentId && !ids.has(result.parentId)) {
        delete result.parentId;
        if (activeGroup.length) result.groupPath = activeGroup;
      }
      return result;
    });
    choose("select");
    commit(entities);
  }

  function copySource(ids) {
    return { ids: new Set(ids), depth: activeGroup.length,
      entities: Array.from(familyIds(ids), id => byId.get(id)) };
  }

  function storedPointCount(entities) {
    return entities.reduce((count, entity) => count + (entity.points?.length ?? entity.fitPoints?.length
      ?? entity.controlPoints?.length ?? (entity.type === "line" ? 2 : 1)), 0);
  }

  function buildCopies(source, count, transformAt, baseEntities = current.entities) {
    if (!source.entities.length) return null;
    if (baseEntities.length + count * source.entities.length > MAX_CAD_ENTITIES
        || storedPointCount(baseEntities) + count * storedPointCount(source.entities) > MAX_CAD_POINTS) {
      log("Столько копий не помещается в чертёж. Уменьшите количество.", true);
      return null;
    }
    const entities = [];
    const ids = [];
    for (let index = 1; index <= count; index++) {
      const pointTransform = transformAt(index);
      const newIds = new Map(source.entities.map(entity => [entity.id, newId()]));
      const groups = new Map();
      const partGroup = source.part && source.ids.size > 1 ? newId() : null;
      for (const entity of source.entities) {
        const result = transform(entity, pointTransform, false);
        result.id = newIds.get(entity.id);
        delete result.groupPath;
        const parent = newIds.get(entity.parentId);
        if (parent) result.parentId = parent;
        else {
          delete result.parentId;
          const descendants = (entity.groupPath || []).slice(source.depth).map(group => {
            if (!groups.has(group)) groups.set(group, newId());
            return groups.get(group);
          });
          const groupPath = partGroup ? [...activeGroup, partGroup, ...descendants] : [...activeGroup, ...descendants];
          if (groupPath.length > MAX_GROUP_DEPTH) {
            log("Слишком много вложенных групп для вставки сюда.", true);
            return null;
          }
          if (groupPath.length) result.groupPath = groupPath;
        }
        if (controls(result).some(point => point.some(value => !Number.isFinite(value) || Math.abs(value) > MAX_COORDINATE))) {
          log("Часть копий выходит за пределы допустимых координат.", true);
          return null;
        }
        entities.push(result);
        if (source.ids.has(entity.id)) ids.push(result.id);
      }
    }
    return { entities, ids };
  }

  function copyClipboard(transfer) {
    if (running || gesture || offsetPreview || notchPreview) return false;
    const source = copySource(new Set([...selected, ...selectedEdges.keys()]));
    const bounds = selectionBounds(source.entities);
    if (!bounds) return false;
    const token = copyCadSelection({ ...source, anchor: bounds.slice(0, 2) }, newId());
    if (transfer) transfer.setData("text/plain", token);
    else void window.navigator.clipboard?.writeText(token).catch(() => {});
    log("Выделение скопировано.");
    return true;
  }

  function beginPaste(source = readCadSelection()) {
    if (!source || running || gesture || offsetPreview || notchPreview) return false;
    const target = cursor || center;
    choose("paste");
    pastePlacement = source;
    for (const entity of source.entities) canvasLayers.add(canvasLayer(entity));
    cursor = target;
    update();
    return true;
  }

  function pasteAt(target) {
    const delta = sub(target, pastePlacement.anchor);
    const copies = buildCopies(pastePlacement, 1, () => point => add(point, delta));
    if (!copies) return;
    choose("select");
    commit([...current.entities, ...copies.entities], { ids: copies.ids });
  }

  function startTransformCopy(transformAt) {
    const source = copySource(selected);
    const base = current;
    const copies = buildCopies(source, 1, transformAt);
    if (!copies) return;
    choose("select");
    if (!commit([...base.entities, ...copies.entities], { ids: copies.ids })) return;
    copyArray = { source, base, transformAt };
    update();
  }

  function handleCopyArrayInput(event, key) {
    if (!copyArray || running || event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return false;
    const input = event.code === "KeyX" || key === "х" ? "x" : key;
    if (/^[0-9x*/]$/.test(input)) {
      if (arrayInput.length < 8) arrayInput += input;
      log();
    } else if (key === "backspace" && arrayInput) {
      arrayInput = arrayInput.slice(0, -1);
    } else if (key === "escape") {
      copyArray = null;
      arrayInput = "";
      log();
    } else if (key === "enter" && arrayInput) {
      if (event.repeat) return true;
      const command = /^([x*/])(\d+)$|^(\d+)([x*/])$/.exec(arrayInput);
      const count = command ? Number(command[2] || command[3]) : 0;
      if (count < 1 || count > MAX_ARRAY_COPIES) {
        log(`Введите xN или /N, где N от 1 до ${MAX_ARRAY_COPIES}.`, true);
      } else {
        const { source, base, transformAt } = copyArray;
        const divide = (command[1] || command[4]) === "/";
        const copies = buildCopies(source, count, index => transformAt(divide ? index / count : index), base.entities);
        if (copies && commit([...base.entities, ...copies.entities], { amend: true, ids: copies.ids, warnings: base.warnings })) {
          copyArray = { source, base, transformAt };
          log(`Создано копий: ${count}.`);
        }
      }
    } else return false;
    update();
    return true;
  }

  async function perform(task) {
    if (running || lifecycle.signal.aborted) return;
    running = true;
    log();
    update();
    try {
      await task();
    } catch (error) {
      if (!lifecycle.signal.aborted) log(errorMessage(error), true);
    } finally {
      running = false;
      if (!lifecycle.signal.aborted) update();
    }
  }

  function editOnServer(operation, options, extendSelection = false) {
    return perform(async () => {
      const result = await request("/api/cad/edit", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ entities: current.entities, operation, options }),
        signal: lifecycle.signal,
      });
      if (lifecycle.signal.aborted) return;
      const { entities, warnings = [], selectedIds = [], changed, diagnostics = [], diagnosticIds } = result;
      if (operation === "split-intersections") {
        if (options.removeIds || options.removeSpan) {
          if (changed) {
            choose(tool === "erase" ? "erase" : "select");
            commit(entities, { ids: [] });
          }
          return;
        }
        const id = selectedIds[0];
        const edge = result.selectedEdgeIndex ?? undefined;
        if (changed) {
          const source = byId.get(options.id);
          const picked = entities.find(entity => entity.id === id);
          const edges = selectedEdges.get(source.id);
          if (extendSelection && edges && picked?.type === "polyline") {
            const extra = picked.points.length - source.points.length;
            const shifted = new Set();
            for (const index of edges) {
              if (index === options.edgeIndex) {
                for (let i = index; i <= index + extra; i++) shifted.add(i);
              } else shifted.add(index > options.edgeIndex ? index + extra : index);
            }
            selectedEdges.set(source.id, shifted);
          }
          commit(entities);
        }
        const entity = byId.get(id);
        if (entity) selectHit({ entity, edge }, extendSelection, true);
      } else if (operation === "notch-series") {
        notchPreview = { entities, ids: selectedIds, warnings };
      } else if (["join-outline", "split-outline", "notch-convert", "fillet"].includes(operation)) {
        if (changed) commit(entities, { ids: selectedIds });
        const message = {
          "join-outline": "Сегменты соединены в одну траекторию.",
          "split-outline": "Траектория разделена на сегменты.",
          "notch-convert": `Преобразовано линий в надсечки: ${selectedIds.length}.`,
          fillet: "Угол скруглён.",
        }[operation];
        log([message, ...warnings].join(" "));
      } else if (operation === "notch-depth-all") {
        if (changed) commit(entities);
        const message = changed ? "Глубина выделенных надсечек изменена." : "У выделенных надсечек уже задана эта глубина.";
        log(!changed && warnings.length ? warnings.join(" ") : [message, ...warnings].join(" "));
      } else if (operation === "trim-quick") {
        if (changed) commit(entities, { warnings: [...current.warnings, ...warnings], ids: [] });
        else if (warnings.length) log(warnings[0]?.message || String(warnings[0]));
      } else if (operation === "repair-conflicts") {
        if (changed) commit(entities, { ids: selectedIds });
        const feedback = warnings.map(warning => warning?.message || String(warning)).join(" ");
        if (diagnostics.length) showRepairDiagnostics(diagnostics, diagnosticIds ?? selectedIds, feedback);
        else if (!changed && repairLocations.length) showRepairDiagnostics(repairLocations, repairSourceIds, feedback);
        else log(feedback || "Проверка завершена.");
        canvas.focus({ preventScroll: true });
      } else if (["repair-part", "repair-conflict", "close-outline", "simplify"].includes(operation)) {
        if (changed) commit(entities, { ids: selectedIds });
        const feedback = warnings.map(warning => warning?.message || String(warning)).join(" ");
        if (!changed && diagnostics.length) showRepairDiagnostics(diagnostics, options.ids);
        else if (operation === "repair-conflict" && !changed && repairLocations.length) {
          repairLocations[repairLocationIndex] = { ...repairLocations[repairLocationIndex], fixable: false,
            feedback: feedback || "Здесь требуется ручная правка." };
          updateRepairDiagnostic();
        } else {
          log(feedback || (operation === "simplify" ? "Контур упрощён." : "Контур проверен."));
          if (operation === "repair-conflict") canvas.focus({ preventScroll: true });
        }
      } else {
        choose("select");
        commit(entities, { warnings: [...current.warnings, ...warnings], ids: selectedIds });
      }
    });
  }

  function updateNotch(point, parentId) {
    const depth = numberFrom(fields.option);
    if (notchTarget && depth > 0) void editOnServer("notch-edit", { id: notchTarget, depth, ...(point ? { point } : {}), ...(parentId ? { parentId } : {}) });
    else log("Введите положительную глубину надсечки.", true);
  }

  function offsetContact(point) {
    const contours = selectedOutlines().filter(editableInGroup);
    const ids = new Set(contours.map(entity => entity.id));
    return hit(point, entity => editableInGroup(entity) && cuttingEdge(entity) && (!ids.size || ids.has(entity.id)));
  }

  function startOffset(point) {
    const contact = offsetContact(point);
    if (!contact) {
      log("Щёлкните по линии контура.", true);
      return;
    }
    const { entity, point: anchor } = contact;
    const path = geometry(entity).path;
    const edge = contactEdge(contact);
    const tangent = arcContactTangent(contact, anchor);
    const direction = tangent ? mul(tangent, Math.sign(edge?.arc?.sweep ?? entity.sweep ?? 1))
      : contact.direction || nearestSegment(anchor, path)?.direction;
    const length = direction ? norm(direction) : 0;
    if (length <= EPSILON) return;
    const contours = selectedOutlines().filter(editableInGroup);
    const originals = new Set(contours.length ? contours.map(item => item.id) : [entity.id]);
    const family = familyIds(originals);
    const scope = item => JSON.stringify([groupPath(item), Boolean(item.reference)]);
    const selectedScopes = new Set([...originals].map(id => scope(byId.get(id))));
    // Only loose marks need neighboring contours to establish ownership.
    const witnessScopes = new Set(current.entities.filter(item => item.notch && !item.parentId
      && selectedScopes.has(scope(item))).map(scope));
    const source = current.entities.filter(item => family.has(item.id)
      || !item.parentId && item.type !== "point" && witnessScopes.has(scope(item)));
    const closed = isClosedContour(entity);
    const winding = closed ? path.reduce((sum, item, index) =>
      sum + cross(sub(item, anchor), sub(path[(index + 1) % path.length], anchor)), 0) : 0;
    const normalSign = closed && winding >= 0 ? -1 : 1;
    const state = {
      originals, source, sourceIds: new Set(source.map(item => item.id)),
      anchor, left: [-direction[1] / length, direction[0] / length],
      options: originals.size === 1 ? { id: entity.id } : { ids: [...originals] },
      normalSign, closed, side: 0, pointerDistance: 0, target: 0, result: null, requested: null,
      timer: null, controller: new AbortController(), error: "", applying: false, findingAnchor: originals.size > 1,
    };
    offsetPreview = state;
    distanceInput = "";
    cursor = point;
    hover = null;
    log();
    update();
    if (state.findingAnchor) void readOffsetAnchor(state, entity.id);
  }

  function offsetRequest(state, operation, options) {
    return request("/api/cad/edit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ entities: state.source, operation, options }),
      signal: AbortSignal.any([state.controller.signal, AbortSignal.timeout(15_000)]),
    });
  }

  async function readOffsetAnchor(state, anchorId) {
    try {
      const { normalSign, closed } = await offsetRequest(state, "offset-anchor", { ...state.options, anchorId });
      if (offsetPreview !== state) return;
      state.normalSign = normalSign;
      state.closed = closed;
      state.findingAnchor = false;
      updateOffsetDistance(cursor);
    } catch (error) {
      if (offsetPreview !== state) return;
      clearOffset();
      log(errorMessage(error), true);
      update();
    }
  }

  function clearOffset() {
    if (!offsetPreview) return;
    clearTimeout(offsetPreview.timer);
    offsetPreview.controller.abort();
    offsetPreview = null;
  }

  function offsetSide(state) {
    return state.closed ? state.side > 0 ? "Наружу" : "Внутрь" : state.side > 0 ? "Слева" : "Справа";
  }

  function drawOffsetGuide() {
    const state = offsetPreview;
    const anchor = state?.anchor || cursor;
    if (!anchor) return;
    const [x, y] = screen(anchor);
    context.save();
    context.strokeStyle = CAD_SNAP_COLOR;
    context.lineWidth = 1.5;
    context.strokeRect(x - 4, y - 4, 8, 8);
    context.restore();
    if (!state?.target) return;
    const end = add(anchor, mul(state.left, state.target * state.normalSign));
    drawTransformGuide(anchor, end);
  }

  function setOffsetTarget(apply = false) {
    const state = offsetPreview;
    if (!state || state.applying) return;
    if (state.findingAnchor) { draw(); return; }
    const distance = distanceInput ? validSize(distanceInput) : state.pointerDistance;
    const target = distance > CAD_POINT_EPSILON && distance <= MAX_COORDINATE ? state.side * distance : 0;
    if (target !== state.target) state.error = "";
    state.target = target;
    if (apply && !target) {
      state.error = state.side ? "Введите положительный размер припуска в миллиметрах." : "Укажите сторону припуска курсором.";
    } else if (target) {
      state.applying = apply;
      if (apply && state.result?.distance === target) {
        commitOffset(state.result);
        return;
      }
      if (state.requested === null && state.result?.distance !== target && (apply || !state.error && state.timer === null)) {
        if (apply) clearTimeout(state.timer);
        state.timer = setTimeout(() => void calculateOffset(state), apply ? 0 : 45);
      }
    }
    draw();
  }

  function updateOffsetDistance(point) {
    const state = offsetPreview;
    if (!state || state.findingAnchor || state.applying) return;
    if (point) {
      const signed = dot(sub(point, state.anchor), state.left) * state.normalSign;
      if (Math.abs(signed) * scale > 2) state.side = Math.sign(signed);
      state.pointerDistance = Math.abs(signed) * scale > 2 ? Number(Math.abs(signed).toFixed(3)) : 0;
    }
    setOffsetTarget();
  }

  async function calculateOffset(state) {
    state.timer = null;
    const distance = state.target;
    if (offsetPreview !== state || !distance || state.result?.distance === distance) return;
    state.requested = distance;
    try {
      const { entities, selectedIds, warnings = [] } = await offsetRequest(state, "offset",
        { ...state.options, distance, keepOriginal: true });
      if (offsetPreview !== state) return;
      const updated = new Map(entities.map(entity => [entity.id, entity]));
      state.result = { distance, ids: new Set(selectedIds), warnings,
        entities: [...current.entities.flatMap(entity => !state.sourceIds.has(entity.id) ? [entity]
          : updated.has(entity.id) ? [updated.get(entity.id)] : []), ...entities.filter(entity => !state.sourceIds.has(entity.id))] };
      if (state.applying && state.target === distance) {
        commitOffset(state.result);
        return;
      }
    } catch (error) {
      if (offsetPreview !== state) return;
      if (state.target === distance) {
        state.applying = false;
        state.error = errorMessage(error);
        state.result = null;
      }
    } finally {
      if (offsetPreview === state) {
        state.requested = null;
        if (state.target && state.target !== distance) void calculateOffset(state);
        draw();
      }
    }
  }

  function previewEntities() {
    const { result, target } = offsetPreview;
    return !offsetPreview.error && result?.distance === target
      ? result.entities : current.entities;
  }

  function commitOffset({ entities, warnings, ids }) {
    choose("select");
    commit(entities, { warnings: [...current.warnings, ...warnings], ids });
  }

  function setReference() {
    const items = selectedEntities();
    if (!items.length) return;
    const reference = !items.every(entity => entity.reference);
    const ids = familyIds(selected);
    commit(current.entities.map(entity => ids.has(entity.id) && entity.type !== "point" ? { ...entity, reference } : entity));
  }

  function removeSelected() {
    if (running || gesture || offsetPreview || notchPreview) return;
    if (selectedAnnotation) { changeAnnotation(selectedAnnotation, true); return; }
    if (selectedMeasurement) {
      changeMeasurements(measurements.filter(measurement => measurement !== selectedMeasurement));
      return;
    }
    const ids = familyIds(selected);
    if (!ids.size) {
      if (selectedEdges.size === 1) {
        const [[id, edges]] = selectedEdges;
        const [edgeIndex] = edges;
        if (edges.size === 1 && straightEditableSpan(byId.get(id), edgeIndex)) {
          void editOnServer("split-intersections", { id, edgeIndex, removeSpan: true });
          return;
        }
      }
      if (selectedEdges.size) {
        log("Выбрано ребро. Для правки стыка откройте «Восстановить деталь». Чтобы удалить весь контур, выделите его двойным щелчком.");
      }
      return;
    }
    if (current.entities.some(entity => ids.has(entity.id) && !entity.notch && ["line", "polyline"].includes(entity.type))) {
      void editOnServer("split-intersections", { removeIds: [...ids] });
      return;
    }
    choose(tool === "erase" ? "erase" : "select");
    commit(current.entities.filter(entity => !ids.has(entity.id)), { ids: [] });
  }

  function changeGrip({ id, index }, point) {
    const entity = current.entities.find(item => item.id === id);
    const updated = setGrip(entity, index, point);
    if (updated === entity || point.some(value => Math.abs(value) > MAX_COORDINATE)) return null;
    const oldPath = geometry(entity).path;
    const newPath = geometry(updated).path;
    return current.entities.map(item => {
      if (item.id === id) return updated;
      if (item.parentId === id) return followGrip(item, entity, updated, oldPath, newPath);
      return item;
    });
  }

  function updateGrip(raw, bypass = false, shift = false) {
    const origin = controls(current.entities.find(entity => entity.id === gesture.id))[gesture.index];
    gesture.entities = changeGrip(gesture, position(raw, gesture.id, bypass, shift, origin));
  }

  function onPointerDown(event) {
    if (!event.isPrimary && event.pointerType !== "mouse") return;
    if (gesture?.type === "marquee" && gesture.phase === "awaiting-corner" && event.pointerId === gesture.pointerId) {
      if (event.button !== 0 && event.button !== 1) return;
      flushPointerMove();
      canvas.focus({ preventScroll: true });
      canvas.setPointerCapture(event.pointerId);
      if (event.button === 1) {
        event.preventDefault();
        gesture.panAt = screenEvent(event);
        canvas.dataset.gesture = "pan";
      } else {
        gesture.phase = "second-click";
      }
      return;
    }
    if (gesture || ![0, 1, 2].includes(event.button)) return;
    const pan = event.button === 1 || pairing && spacePressed;
    if (annotationDraft && !pan) {
      event.preventDefault();
      return;
    }
    stopSavedPartFocus();
    if (event.button === 0 && copyArray) {
      copyArray = null;
      arrayInput = "";
    }
    flushPointerMove();
    canvas.focus({ preventScroll: true });
    const start = screenEvent(event);
    if (pan) {
      event.preventDefault();
      gesture = { type: "pan", start, center, pointerId: event.pointerId };
    } else if (event.button === 0 && !running && !notchPreview) {
      const point = world(start);
      if (pairing) {
        event.preventDefault();
        if (savingPairs) return;
        const anchor = savedPartsById.get(pairAnchor);
        const parts = anchor ? [anchor] : pairCandidatesAt(point);
        gesture = { type: "pair-parts", start, end: start, anchor, parts, pointerId: event.pointerId };
        if (anchor) updatePairHover(point, anchor.id);
      } else if (tool.startsWith("annotation-")) {
        event.preventDefault();
        placeAnnotation(point, event);
        return;
      } else if (tool === "offset") {
        if (!offsetPreview) startOffset(point);
        else {
          updateOffsetDistance(point);
          setOffsetTarget(true);
        }
        return;
      } else if (tool === "scale") {
        const handle = scaleBox && scaleHandleAt(start);
        if (!handle) return;
        scaleSide = handle;
        fields.option.value = format(Math.abs(handle.point[handle.axis] - handle.origin[handle.axis]));
        gesture = { type: "scale", start, pointerId: event.pointerId };
        update();
      } else if (tool !== "select" && tool !== "erase") {
        const pickedPoint = tool.startsWith("notch") || isArcMeasure(tool)
          ? point : toolPosition(point, event.altKey, event.shiftKey);
        if (tool === "rectangle" && pending.length && rectangleEditing) {
          cursor = pickedPoint;
          updateDistanceDirection(point, event.shiftKey);
          const exact = typedDistancePoint();
          if (exact) operate(exact);
          else if (!rectangleSizes.some(Boolean)) operate(pickedPoint);
          else log("Задайте положительные размеры сторон A и B.", true);
        } else if ((tool in EDIT || tool === "arc") && pending.length && distanceInput) {
          cursor = pickedPoint;
          updateDistanceDirection(point, event.shiftKey);
          const exact = typedDistancePoint();
          if (exact) operate(exact, event);
          else log("Введите положительный размер в миллиметрах.", true);
        } else operate(pickedPoint, event);
        if (directDistance()) directionStart = point;
        return;
      } else if (tool === "erase" && !event.shiftKey) {
        gesture = { type: "erase", start, points: [point], pointerId: event.pointerId };
        cursor = point;
        log();
        draw();
      } else {
        const selection = gripOwner();
        const annotation = tool === "select" && !event.shiftKey && !event.altKey ? annotationAt(start) : null;
        const grip = selection && !(tool === "select" && measurementAt(start))
          && Array.from(selectedGrips(selection)).find(([, p]) => distance(screen(p), start) <= 7);
        if (annotation) {
          gesture = { type: "annotation", annotation, start, pointerId: event.pointerId };
        } else if (!event.shiftKey && !event.altKey && grip) {
          gesture = { type: "grip", id: selection.id, index: grip[0], start, pointerId: event.pointerId };
        } else {
          const phase = tool === "select" && event.pointerType === "mouse" ? "first-click" : null;
          gesture = { type: "marquee", phase, start: point, end: start, pressAt: phase ? start : null,
            shift: event.shiftKey, pointerId: event.pointerId };
        }
      }
    }
    if (gesture) {
      canvas.setPointerCapture(event.pointerId);
      canvas.dataset.gesture = gesture.type;
    }
  }

  function addErasePoint(points, point) {
    if (distance(points.at(-1), point) < 3 / scale) return;
    if (points.length === 256) points.splice(0, points.length, ...points.filter((_, index) => index % 2 === 0));
    points.push(point);
  }

  function onPointerMove(event) {
    if (gesture && gesture.pointerId !== event.pointerId) return;
    if (gesture?.type === "marquee" && event.pointerType === "mouse") {
      // A chord emits a move when one button changes while another stays pressed.
      if (!(event.buttons & 1) && (!gesture.phase || gesture.phase === "first-click" || gesture.phase === "first-drag")) {
        completeGesture(event);
        return;
      }
      if (!gesture.phase && Boolean(event.buttons & 4) !== Boolean(gesture.panAt)) {
        flushPointerMove();
        movePointer(event);
        return;
      }
    }
    if (gesture?.type === "erase") {
      movePointer(event);
      return;
    }
    pendingPointer = event;
    if (pointerFrame === null) pointerFrame = window.requestAnimationFrame(flushPointerMove);
  }

  function clearPointerMove() {
    if (pointerFrame !== null) window.cancelAnimationFrame(pointerFrame);
    pointerFrame = pendingPointer = null;
  }

  function flushPointerMove() {
    const event = pendingPointer;
    clearPointerMove();
    if (event) movePointer(event);
  }

  function draggedAnnotationPosition(gesture, point) {
    const position = add(gesture.annotation.position, sub(world(point), world(gesture.start)));
    return position.every(value => Number.isFinite(value) && Math.abs(value) <= MAX_COORDINATE) ? position : null;
  }

  function movePointer(event) {
    if (gesture && gesture.pointerId !== event.pointerId) return;
    const at = screenEvent(event);
    const point = world(at);
    lastPointer = { at, alt: event.altKey, shift: event.shiftKey };
    if (gesture?.type === "pair-parts") {
      gesture.end = at;
      if (gesture.parts.length) updatePairHover(point, gesture.anchor?.id ?? (gesture.parts.length === 1 ? gesture.parts[0].id : null));
      draw();
      return;
    }
    if (pairing && !gesture) {
      cursor = point;
      if (pairAnchor && !savingPairs) updatePairHover(point, pairAnchor);
      draw();
      return;
    }
    if (gesture?.type === "pan") {
      const [x, y] = sub(at, gesture.start);
      center = add(gesture.center, [-x / scale, y / scale]);
    } else if (gesture?.type === "marquee") {
      if (gesture.phase === "first-click" && (event.buttons & 1) && distance(gesture.pressAt, at) > 3) {
        gesture.phase = "first-drag";
      }
      const panning = event.pointerType === "mouse" && Boolean(event.buttons & 4)
        && (!gesture.phase || gesture.phase === "awaiting-corner");
      if (panning && gesture.panAt) {
        const [x, y] = sub(at, gesture.panAt);
        center = add(center, [-x / scale, y / scale]);
      }
      if (panning !== Boolean(gesture.panAt)) canvas.dataset.gesture = panning ? "pan" : "marquee";
      gesture.panAt = panning ? at : null;
      gesture.end = at;
    } else if (gesture?.type === "erase") {
      addErasePoint(gesture.points, point);
    } else if (gesture?.type === "annotation") {
      gesture.position = draggedAnnotationPosition(gesture, at);
      draw();
      return;
    } else if (gesture?.type === "scale") {
      if (distance(gesture.start, at) > 3) updateScaleGesture(point, event.shiftKey, event.altKey);
      else gesture.parameters = null;
    } else if (gesture?.type === "grip") {
      updateGrip(point, event.altKey, event.shiftKey);
    }
    const location = world(at);
    if (tool === "offset") {
      if (gesture) draw();
      else if (offsetPreview) {
        cursor = location;
        updateOffsetDistance(location);
      } else {
        const contact = offsetContact(location);
        hover = contact?.entity || null;
        cursor = contact?.point || null;
        draw();
      }
      return;
    }
    const picking = tool === "select" || tool.startsWith("notch") || tool === "erase" && event.shiftKey;
    hoverAnnotation = !gesture && tool === "select" && !annotationDraft ? annotationAt(at) : null;
    canvas.classList.toggle("is-annotation-hover", Boolean(hoverAnnotation));
    hover = !hoverAnnotation && !gesture && !offsetPreview && !notchPreview && picking ? pickAt(location)?.entity : null;
    if (tool === "annotation-leader" && !leaderDraft && !gesture) leaderHover = leaderContact(location);
    if (gesture?.type === "scale" && gesture.parameters) {
      cursor = snap || location;
    } else if ((picking || tool === "erase" || tool === "scale" || isArcMeasure(tool)) && gesture?.type !== "grip") {
      cursor = location;
      clearSnapGuides();
    } else if (gesture?.type !== "grip") cursor = toolPosition(location, event.altKey, event.shiftKey);
    else cursor = snap || location;
    updateDistanceDirection(location, event.shiftKey);
    draw();
  }

  function updateDistanceDirection(raw, shift) {
    const entry = directDistance();
    if (!entry || !cursor) return;
    const base = directionStart || entry.anchor;
    if (distance(raw, base) * scale <= 2) return;
    const { anchor } = entry;
    directionPoint = cursor;
    if (tool === "rectangle") {
      rectangleDirection = sub(raw, anchor);
      return;
    }
    if (distance(cursor, anchor) <= EPSILON && distance(raw, anchor) > EPSILON) {
      const [dx, dy] = sub(raw, anchor);
      if (shift && shiftGuide) {
        const { direction } = shiftGuide;
        directionPoint = add(anchor, mul(direction, Math.sign(dot(sub(raw, anchor), direction)) || 1));
      } else if (shift || fields.ortho.checked) directionPoint = Math.abs(dx) >= Math.abs(dy)
        ? [raw[0], anchor[1]] : [anchor[0], raw[1]];
      else directionPoint = raw;
    }
  }

  function cancelGesture() {
    if (!gesture) return;
    const { pointerId, type } = gesture;
    gesture = null;
    if (type === "grip" || type === "scale") {
      shiftGuide = null;
      clearSnapGuides();
    }
    delete canvas.dataset.gesture;
    if (canvas.hasPointerCapture(pointerId)) canvas.releasePointerCapture(pointerId);
  }

  function straightEditableSpan(entity, edge) {
    if (!entity || entity.notch || !editableInGroup(entity)) return null;
    if (entity.type === "line") return { a: entity.start, b: entity.end };
    if (entity.type !== "polyline" || edge == null || isUnifiedContour(entity)) return null;
    const { start, end, arc } = polylineEdge(entity, edge);
    return arc ? null : { a: start, b: end };
  }

  function selectCrossedSpan(item, shift) {
    const span = straightEditableSpan(item?.entity, item?.edge);
    if (!span) return false;
    const { entity, edge, point } = item;
    const box = geometryBounds([span.a, span.b]);
    const crossed = current.entities.some(other => {
      if (other.id === entity.id || other.notch || !editableInGroup(other)
          || Boolean(other.reference) !== Boolean(entity.reference)
          || !["line", "polyline", "arc", "circle"].includes(other.type)) return false;
      const cached = geometry(other);
      if (!boundsOverlap(cached.bounds, box)) return false;
      cached.crossings ??= crossingSpans(other, cached.path, cached.bounds);
      return cached.crossings.some(cutter => boundsOverlap(cutter.bounds, box) && snapCrossings(span, cutter)
        .some(crossing => Math.min(distance(span.a, crossing), distance(span.b, crossing)) > CAD_POINT_EPSILON));
    });
    if (crossed) {
      void editOnServer("split-intersections", { id: entity.id, edgeIndex: edge, point }, shift);
    }
    return crossed;
  }

  function selectHit(item, shift, pickSegment) {
    selectedMeasurement = null;
    const id = item?.entity.id;
    const segment = pickSegment && !isUnifiedContour(item?.entity);
    const group = item && groupAt(item.entity);
    const wasWhole = selected.has(id);
    const edges = selectedEdges.get(id);
    const repeated = edges?.has(item.edge);
    const members = group ? groupMembers(group) : [];
    const wasGroupSelected = shift && members.some(entity => selected.has(entity.id));
    if (!shift) {
      selected.clear();
      selectedEdges.clear();
    }
    if (!item) return;
    if (group) {
      for (const entity of members) {
        if (wasGroupSelected) selected.delete(entity.id);
        else selected.add(entity.id);
      }
    } else if (shift && wasWhole && !segment) {
      selected.delete(id);
    } else if (tool !== "select" || item.edge == null || item.entity.notch
        || !segment && (item.entity.joined || wasWhole || repeated)) {
      selectedEdges.delete(id);
      selected.add(id);
    } else {
      selected.delete(id);
      const next = shift && edges || new Set();
      next.add(item.edge);
      selectedEdges.set(id, next);
    }
  }

  function contourIds(seed) {
    const ids = new Set([seed.id]);
    const endpoints = entity => {
      if (entity.closed || entity.type === "point" || entity.type === "circle" || Math.abs(entity.sweep) >= 360 - EPSILON) return null;
      const path = geometry(entity).path;
      return path.length >= 2 && distance(path[0], path.at(-1)) > EPSILON ? [path[0], path.at(-1)] : null;
    };
    if (!editableInGroup(seed) || seed.notch || !endpoints(seed)) return ids;

    const tolerance = CONTOUR_ENDPOINT_TOLERANCE_MM;
    const buckets = new Map();
    const ends = new Map();
    for (const entity of current.entities) {
      if (!canvasShows(entity) || !editableInGroup(entity) || entity.notch || Boolean(entity.reference) !== Boolean(seed.reference)
          || (entity.layer || "") !== (seed.layer || "")) continue;
      const pair = endpoints(entity);
      if (!pair) continue;
      ends.set(entity.id, pair.map(point => {
        const [x, y] = point.map(value => Math.floor(value / tolerance));
        const end = { id: entity.id, point, x, y };
        const key = `${x},${y}`;
        if (!buckets.has(key)) buckets.set(key, []);
        buckets.get(key).push(end);
        return end;
      }));
    }
    function nextEnd(end) {
      let exact = null;
      let nearby = null;
      let ambiguous = false;
      for (let x = end.x - 1; x <= end.x + 1; x++) {
        for (let y = end.y - 1; y <= end.y + 1; y++) {
          for (const candidate of buckets.get(`${x},${y}`) || []) {
            if (candidate.id === end.id) continue;
            const gap = distance(end.point, candidate.point);
            if (gap <= CONTOUR_EXACT_ENDPOINT_TOLERANCE_MM) {
              if (exact) return null;
              exact = candidate;
            } else if (gap <= tolerance) {
              ambiguous ||= Boolean(nearby);
              nearby = candidate;
            }
          }
        }
      }
      return exact || (ambiguous ? null : nearby);
    }
    for (const id of ids) {
      for (const end of ends.get(id)) {
        const match = nextEnd(end);
        // Both ends must agree so a near-coincident branch cannot pull in another contour.
        if (match && !ids.has(match.id) && nextEnd(match) === end) ids.add(match.id);
      }
    }
    return ids;
  }

  function selectContour(ids) {
    selected = ids;
    selectedEdges.clear();
    update();
  }

  function closeContextMenu(restoreFocus = false) {
    if (contextMenu.hidden) return;
    contextMenu.hidden = true;
    contextMenu.replaceChildren();
    if (restoreFocus) canvas.focus({ preventScroll: true });
  }

  function menuControl(control, icon, label = control.getAttribute("aria-label")) {
    return { label, icon, disabled: control.disabled, run: () => control.click() };
  }

  function selectionMenu(item) {
    const { entity, point, edge } = item;
    const groupCommands = [];
    if (editableInGroup(entity) && !entity.notch && entity.type !== "point") {
      const ids = contourIds(entity);
      if (ids.size > 1 || selectedEdges.has(entity.id)) {
        groupCommands.push({ label: "Выбрать контур", icon: "select", run: () => selectContour(ids) });
      }
      const segment = isRecoveredSegment(entity);
      groupCommands.push({ label: segment ? "Оставить отрезок" : "Восстановить деталь", icon: "repair",
        run: () => editOnServer("repair-part", { ids: segment ? [entity.id] : [...ids] }) });
      const pickedIds = [...new Set([...selected, ...selectedEdges.keys()])];
      if (!actions["repair-part"].hidden && (pickedIds.length > 1 || entity.closed)) {
        groupCommands.push({ label: "Исправить всё", icon: "repair",
          run: () => editOnServer("repair-conflicts", { ids: pickedIds }) });
      }
    }
    if (!actions.join.hidden) groupCommands.push(menuControl(actions.join, "join"));
    const connect = actions["close-outline"];
    if (!connect.disabled) groupCommands.push(menuControl(connect, connect.dataset.icon));
    if (!actions.fillet.disabled) groupCommands.push(menuControl(actions.fillet, "fillet"));
    if (!actions.ungroup.hidden) groupCommands.push(menuControl(actions.ungroup, "ungroup"));
    const pointCommands = [];
    if (editableInGroup(entity) && !entity.notch && ["line", "polyline", "spline"].includes(entity.type)) {
      const canEditSegments = !isUnifiedContour(entity);
      if (canEditSegments && edge != null && !selectedEdges.get(entity.id)?.has(edge)) {
        pointCommands.push({ label: "Выбрать сегмент", icon: "select", run: () => {
          selectHit(item, false, true);
          update();
        } });
      }
      if (simplifiable(entity)) {
        pointCommands.push({ label: "Упростить контур", icon: "polyline", run: () => editOnServer("simplify", { ids: [entity.id] }) });
      }
      if (canEditSegments) {
        const target = { id: entity.id, point, ...(entity.type === "polyline" ? { edge } : {}) };
        pointCommands.push({ label: "Добавить точку", icon: "point", run: () => editOnServer("insert-points", target) });
        pointCommands.push({ label: entity.type === "polyline" ? "Разбить сегмент…" : "Добавить несколько точек", icon: "polyline", run: () => {
          insertPointsTarget = target;
          fields.option.value = "3";
          openParameters();
        } });
      }
    }
    return [groupCommands, pointCommands, [menuControl(buttons.move, "move")]];
  }

  function drawingMenu() {
    const currentCommand = [];
    if (!views.finish.hidden) {
      currentCommand.push(menuControl(actions.finish, "polyline", "Завершить"), menuControl(actions.close, "rectangle", "Замкнуть"));
    }
    if (tool !== "select" || pairing) currentCommand.push({ label: "Отменить команду", icon: "select", run: () => choose("select") });
    const drawCommands = Object.entries(DRAW).map(([key, { label }]) => menuControl(buttons[key], key, label));
    const viewCommands = [menuControl(actions.fit, "fit", "Вписать чертёж"), menuControl(actions.undo, "undo"), menuControl(actions.redo, "redo")];
    return [currentCommand, drawCommands, viewCommands];
  }

  function openContextMenu(at) {
    if (running || gesture || offsetPreview || notchPreview || parameterDialog.open) return;
    closeContextMenu();
    flushPointerMove();
    showTools(false);
    const links = onPairSavedParts ? pairArrowsAt(at) : [];
    const item = !links.length && tool === "select" ? hit(world(at), inActiveGroup) : null;
    if (item && !selected.has(item.entity.id) && !selected.has(item.entity.parentId) && !selectedEdges.has(item.entity.id)) {
      selectHit(item, false, false);
      update();
    }
    const groups = links.length ? [links.map(link => ({
      label: links.length === 1 ? "Удалить связь" : `Выбрать связь ${pairArrowLabel(pairArrowParts(link))}`,
      icon: links.length === 1 ? "erase" : "pair-parts",
      run: () => {
        selectPairArrow(link);
        if (links.length === 1) removeSelectedPair();
      },
    }))] : item ? selectionMenu(item) : drawingMenu();
    const candidates = !links.length && onPairSavedParts && savedPartItems.length ? pairCandidatesAt(world(at)) : [];
    if (candidates.length) {
      groups.unshift([{ label: "Связать детали", icon: "pair-parts", run: () => {
        setPairing(true);
        if (pairing) choosePairCandidate(candidates, "Выберите исходную деталь.", part => setPairing(true, part));
      } }]);
    }
    contextMenu.setAttribute("aria-label", links.length ? "Связи деталей" : item ? "Команды выделения" : "Инструменты чертежа");
    for (const group of groups.filter(commands => commands.length)) {
      if (contextMenu.childElementCount) {
        const separator = root.createElement("hr");
        separator.setAttribute("role", "separator");
        contextMenu.append(separator);
      }
      for (const command of group) {
        const button = root.createElement("button");
        button.type = "button";
        button.setAttribute("role", "menuitem");
        button.tabIndex = -1;
        button.disabled = Boolean(command.disabled);
        button.innerHTML = cadIcon(command.icon);
        button.append(root.createTextNode(command.label));
        button.addEventListener("click", () => {
          closeContextMenu(true);
          command.run();
        }, { once: true });
        contextMenu.append(button);
      }
    }
    contextMenu.hidden = false;
    const bx = Math.max(6, Math.min(at[0], canvas.clientWidth - contextMenu.offsetWidth - 6));
    const by = Math.max(6, Math.min(at[1], canvas.clientHeight - contextMenu.offsetHeight - 6));
    contextMenu.style.left = `${bx}px`;
    contextMenu.style.top = `${by}px`;
    contextMenu.querySelector("button:not(:disabled)")?.focus({ preventScroll: true });
  }

  function completeGesture(event, cancelled = false) {
    if (!gesture || gesture.pointerId !== event.pointerId) return;
    const completed = gesture;
    if (!cancelled && completed.phase === "second-click" && event.button !== 0) {
      completed.phase = "awaiting-corner";
    }
    if (completed.phase === "awaiting-corner") {
      // Releasing capture after the initial drag or middle-button pan keeps the frame.
      if (event.type === "lostpointercapture" && !completed.panAt) return;
      if (!cancelled) {
        flushPointerMove();
        movePointer(event);
        return;
      }
    }
    if (cancelled) clearPointerMove();
    else flushPointerMove();
    const end = screenEvent(event);
    const start = completed.type === "marquee" ? screen(completed.start) : completed.start;
    const dragged = distance(completed.pressAt ?? start, end) > 3;
    if (!cancelled && (completed.phase === "first-click" || completed.phase === "first-drag")) {
      if (event.button !== 0) {
        cancelGesture();
        draw();
        return;
      }
      if (dragged || completed.phase === "first-drag") {
        completed.phase = "awaiting-corner";
        movePointer(event);
        return;
      }
    }
    if (!cancelled && completed.type === "grip" && dragged) updateGrip(world(end), event.altKey, event.shiftKey);
    if (!cancelled && completed.type === "scale" && dragged) updateScaleGesture(world(end), event.shiftKey, event.altKey);
    cancelGesture();
    if (completed.type === "pair-parts") {
      cursor = null;
      clearPairHover();
      if (cancelled || !within(end, [0, 0, width, height])) { draw(); return; }
      const links = dragged ? [] : pairArrowsAt(end);
      if (links.length) {
        const choices = links.map(link => ({ link, name: pairArrowLabel(pairArrowParts(link)) }));
        choosePairCandidate(choices, "Выберите связь.", ({ link }) => selectPairArrow(link));
        return;
      }
      selectedPairArrow = null;
      const connect = anchor => choosePairCandidate(pairCandidatesAt(world(end), anchor.id),
        "Выберите вторую деталь.", partner => void savePair(anchor, partner));
      if (completed.anchor) connect(completed.anchor);
      else {
        choosePairCandidate(completed.parts, "Выберите исходную деталь.", dragged ? connect : pickPairPart);
      }
      return;
    }
    if (completed.type === "annotation") {
      if (cancelled) { draw(); return; }
      const position = dragged && draggedAnnotationPosition(completed, end);
      if (position) changeAnnotation({ ...completed.annotation, position });
      else selectAnnotation(completed.annotation);
      return;
    }
    if (completed.type === "scale") {
      if (cancelled || dragged) scaleSide = null;
      update();
      if (cancelled) return;
      if (dragged) applyScale(completed.parameters);
      else openParameters();
      return;
    }
    if (!cancelled && completed.type === "erase") {
      addErasePoint(completed.points, world(end));
      if (eraseAnnotations(completed.points)) return;
      if (showMeasurements() && measurements.length && eraseMeasurements(completed.points)) return;
      void editOnServer("trim-quick", {
        stroke: completed.points, tolerance: 8 / scale, groupPath: activeGroup, preserveIntersections: true,
        canvasLayers: GEOMETRY_LAYERS.filter(layer => canvasLayers.has(layer)),
      });
      return;
    }
    if (!cancelled && completed.type === "grip" && dragged && completed.entities) {
      commit(completed.entities);
      return;
    }
    if (!cancelled && completed.type === "marquee") {
      const pointPick = !dragged && completed.phase !== "second-click";
      selectedAnnotation = pointPick && tool === "select" ? annotationAt(end) : null;
      if (selectedAnnotation) {
        selectAnnotation(selectedAnnotation);
        return;
      }
      selectedMeasurement = pointPick && tool === "select" ? measurementAt(end) : null;
      if (selectedMeasurement) {
        selected.clear();
        selectedEdges.clear();
        update({ selectionFromCanvas: true });
        return;
      }
      if (!pointPick) {
        if (!completed.shift) {
          selected.clear();
          selectedEdges.clear();
        }
        const box = geometryBounds([completed.start, world(end)]);
        const crossing = end[0] < start[0];
        const sides = crossing ? marqueeSides(box) : null;
        const groups = new Map();
        const include = id => { selectedEdges.delete(id); selected.add(id); };
        for (const entity of current.entities) {
          if (!canvasShows(entity) || !inActiveGroup(entity)) continue;
          const group = groupAt(entity);
          const cached = geometry(entity);
          if (tool === "select" && !group && entity.type === "polyline" && !entity.notch && !isUnifiedContour(entity)) {
            if (selected.has(entity.id) || !boundsOverlap(cached.bounds, box)) continue;
            if (boundsInside(cached.bounds, box)) {
              include(entity.id);
              continue;
            }
            cached.crossings ??= crossingSpans(entity, cached.path, cached.bounds);
            const edges = selectedEdges.get(entity.id) ?? new Set();
            for (const [index, edge] of cached.crossings.entries()) {
              if (edgeInMarquee(edge, box, sides)) edges.add(index);
            }
            if (edges.size === cached.crossings.length) include(entity.id);
            else if (edges.size) selectedEdges.set(entity.id, edges);
            continue;
          }
          const matches = enclosed(cached.path, box, sides);
          if (group) {
            if (!groups.has(group)) groups.set(group, { ids: [], matches: [] });
            const entry = groups.get(group);
            if (!entity.parentId || !canvasShows(byId.get(entity.parentId))) entry.ids.push(entity.id);
            entry.matches.push(matches);
          } else if (matches) include(entity.id);
        }
        for (const { ids, matches } of groups.values()) {
          if (crossing ? matches.some(Boolean) : matches.every(Boolean)) ids.forEach(include);
        }
      } else {
        const item = hit(world(end), inActiveGroup);
        if (tool === "select" && selectCrossedSpan(item, completed.shift)) return;
        selectHit(item, completed.shift, event.altKey);
      }
    }
    update({ selectionFromCanvas: !cancelled && completed.type === "marquee" });
  }

  async function seamSignature(entities) {
    const geometry = entities.filter(item => item.reference &&
      (item.layer === "Линия шва" || item.layer === "Линия отверстия")).map(item => {
      const points = item.points || controls(item);
      return points.map((point, i) => {
        const previous = i ? points[i - 1] : item.closed ? points.at(-1) : point;
        return Math.round(Math.hypot(point[0] - previous[0], point[1] - previous[1]) * 100);
      });
    });
    const bytes = new TextEncoder().encode(JSON.stringify(geometry));
    const digest = await crypto.subtle.digest("SHA-256", bytes);
    return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, "0")).join("");
  }

  function sameProjectionSource(attachment) {
    if (!attachment || attachment.id !== model3d?.id) return false;
    const a = attachment.state || {}, b = model3d.state || {};
    return ["panels", "seams", "pairs", "joins", "material", "fabricLayers", "autoNotches", "fit", "transferSettings", "modelEdges"]
      .every(key => a[key] === b[key]);
  }

  function adoptAttachment(attachment, recalculate, calculated) {
    model3d = attachment;
    if (patternWorkspace?.applyCadState) {
      Promise.resolve(patternWorkspace.applyCadState(attachment, { recalculate, calculated })).catch(error => log(errorMessage(error), true));
    } else if (recalculate && !calculated) requestCadProjection();
  }

  function requestCadProjection() {
    const attachment = model3d;
    if (!attachment || !sketchupDesign) return;
    const task = request("/api/cad/3d/calculate", { method: "POST", signal: lifecycle.signal,
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...attachment, sync2d: true }) })
      .then(result => onSyncPatterns(result.cadSync, attachment)).catch(error => {
        if (sameProjectionSource(attachment) && !lifecycle.signal.aborted) log(errorMessage(error), true);
      }).finally(() => { if (projectionRequest === task) projectionRequest = null; });
    projectionRequest = task;
    return task;
  }

  const localChangeMessage = "Форма отредактирована в 2D. Эти правки сохранены в чертеже и требуют согласования с 3D.";

  function trackLinkedEdits(before) {
    const task = checkLinkedEdits(before, current).catch(error => {
      if (!lifecycle.signal.aborted) log(errorMessage(error), true);
    }).finally(() => {
      if (reverseEdit === task) reverseEdit = null;
      patternWorkspace?.updateHistory();
    });
    reverseEdit = task;
  }

  async function checkLinkedEdits(oldEntities, drawing) {
    const source = model3d;
    const before = linkedGroups(oldEntities), now = linkedGroups(drawing.entities);
    let changed = false;
    for (const [id, link] of Object.entries(source?.state?.cadLinks || {})) {
      const group = now.get(id) || [], old = before.get(id) || [];
      if (oldEntities.length && group.length === old.length && group.every((entity, i) => entity === old[i])) continue;
      const hash = await linkedHash(group, linkedFrame(group));
      if (lifecycle.signal.aborted || current !== drawing || model3d !== source) return;
      if (hash === link.hash) { linkConflicts.delete(id); continue; }
      changed = true;
      linkConflicts.set(id, localChangeMessage);
      const seam = old.find(entity => entity.reference && entity.closed && entity.layer === "Линия шва");
      const after = seam && group.find(entity => entity.id === seam.id);
      const members = new Map(group.map(entity => [entity.id, entity]));
      const same = (a, b) => a === b || JSON.stringify(canonicalCadValue(a)) === JSON.stringify(canonicalCadValue(b));
      const canProject = seam && after && after.closed && after.type === "polyline" && !after.bulges?.some(Boolean)
        && old.length === group.length && old.every(entity => entity === seam || same(entity, members.get(entity.id)))
        && same({ ...seam, points: after.points }, after)
        && source.state.seams?.some(s => s.placementFor === id);
      if (!canProject || await linkedHash(old, linkedFrame(old)) !== link.hash) continue;
      try {
        const projected = await request("/api/cad/3d/project-contour", { method: "POST", signal: lifecycle.signal,
          headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...source, panelId: id,
            previous: seam.points, points: after.points }) });
        if (current !== drawing || !sameProjectionSource(source) || lifecycle.signal.aborted) return;
        const state = model3d.state, seed = projected.seed;
        const panel = { ...state.panels.find(p => p.id === id), seed: seed.triangle, seedBarycentric: seed.barycentric };
        const next = { ...model3d, state: { ...state, panels: state.panels.map(p => p.id === id ? panel : p),
          seams: state.seams.map(s => s.placementFor === id ? { ...s, anchors: projected.anchors } : s) } };
        acceptedContours.set(id, { hash, panel, frame: projected.frame });
        adoptAttachment(next, true, projected.calculated);
        await onSyncPatterns(projected.calculated.cadSync, next);
        log("Линия шва обновлена на ткани в 3D.");
        return;
      } catch (error) {
        if (current !== drawing || !sameProjectionSource(source) || lifecycle.signal.aborted) return;
        linkConflicts.set(id, errorMessage(error) + " Правка сохранена в чертеже 2D.");
      }
    }
    if (changed) log(localChangeMessage + " Откройте «Лекало 3D».", true);
    update();
  }

  async function mergeProjection(payload, attachment, forceId, version, partial) {
    const response = () => ({ updated: 0, conflicts: [], issues: [] });
    if (!payload || lifecycle.signal.aborted || !sameProjectionSource(attachment)) return response();
    const source = current;
    const stored = linkedGroups(source.entities), incoming = linkedGroups(payload.entities || []);
    const links = new Map(Object.entries(model3d.state?.cadLinks || {}));
    const manifest = new Map(Object.entries(source.patterns || {}));
    const panelIds = new Set((attachment.state?.panels || []).map(panel => panel.id));
    const replacements = new Map(), conflicts = partial ? new Map(linkConflicts) : new Map();
    let changedMetadata = false, linksChanged = false;
    let right = selectionBounds(source.entities)?.[2] ?? -30;

    for (const [id, meta] of Object.entries(payload.patterns || {})) {
      const raw = incoming.get(id);
      if (!raw?.length || !panelIds.has(id)) continue;
      conflicts.delete(id);
      const old = stored.get(id) || [], link = links.get(id);
      const seam = raw.find(entity => entity.layer === "Линия шва" && entity.reference);
      const base = seam && selectionBounds([seam]);
      if (!base) continue;
      const local = raw.map(entity => transform(entity, p => [p[0] - base[0], p[1] - base[1]]));
      const srcFrame = linkedFrame(local), oldFrame = linkedFrame(old);
      const hash = await linkedHash(local, srcFrame), oldHash = await linkedHash(old, oldFrame);
      if (!hash) continue;
      const approval = acceptedContours.get(id);
      const projected = approval && approval.hash === oldHash && attachment.state.panels.includes(approval.panel);
      const edited = !projected && (link || old.length) && oldHash !== hash && (!link || oldHash !== link.hash);
      if (edited && id !== forceId) {
        conflicts.set(id, linkConflicts.get(id) || localChangeMessage);
        continue;
      }
      if (hash !== oldHash) {
        const bounds = selectionBounds(local);
        const oldBounds = old.length && selectionBounds(old);
        const place = projected ? frameMap(srcFrame, approval.frame) : link && oldFrame ? frameMap(link.frame, oldFrame) :
          (oldFrame ? frameMap(srcFrame, oldFrame) : p => [p[0] + (oldBounds ? oldBounds[0] : right + 30) - bounds[0],
            p[1] + (oldBounds ? oldBounds[1] : 0) - bounds[1]]);
        const oldRoles = linkedRoles(old), incomingRoles = linkedRoles(local);
        const previousIds = new Map(old.map((entity, i) => [oldRoles[i], entity.id]));
        const ids = new Map(local.map((entity, i) => [entity.id, previousIds.get(incomingRoles[i]) ||
          (byId.has(entity.id) ? crypto.randomUUID() : entity.id)]));
        const placed = local.map(entity => ({ ...transform(entity, place), id: ids.get(entity.id),
          ...(entity.parentId ? { parentId: ids.get(entity.parentId) } : {}) }));
        replacements.set(id, placed);
        right = Math.max(right, selectionBounds(placed)[2]);
      }
      const nextLink = { hash, frame: srcFrame.map(canonicalCadValue) };
      if (!link || link.hash !== hash || JSON.stringify(link.frame) !== JSON.stringify(nextLink.frame)) {
        links.set(id, nextLink); linksChanged = true;
      }
      const nextMeta = { fabricName: "", side: "", quantity: 1, direction: "free", ...meta,
        seamSignature: await seamSignature(replacements.get(id) || old) };
      if (JSON.stringify(canonicalCadValue(nextMeta)) !== JSON.stringify(canonicalCadValue(manifest.get(id)))) {
        manifest.set(id, nextMeta); changedMetadata = true;
      }
    }
    for (const [id, link] of links) {
      if (panelIds.has(id)) continue;
      const old = stored.get(id) || [];
      if (old.length && id !== forceId && await linkedHash(old, linkedFrame(old)) !== link.hash) {
        conflicts.set(id, "Деталь удалена в 3D. Её локальные правки остаются в чертеже 2D.");
        continue;
      }
      replacements.set(id, []);
      links.delete(id); manifest.delete(id); linksChanged = changedMetadata = true;
    }
    if (lifecycle.signal.aborted || version !== projectionVersion || !sameProjectionSource(attachment)) return response();
    if (current !== source) return mergeProjection(payload, attachment, forceId, version, partial);
    if (replacements.size || changedMetadata) {
      const removed = new Set([...replacements.keys()].flatMap(id => (stored.get(id) || []).map(entity => entity.id)));
      const added = [...replacements.values()].flat();
      const entities = source.entities.filter(entity => !removed.has(entity.id)).concat(added);
      if (entities.length > MAX_CAD_ENTITIES || storedPointCount(entities) > MAX_CAD_POINTS) {
        throw new Error("Лекала вместе с текущими объектами превышают предел размера чертежа.");
      }
      setCurrent({ ...source, entities, patterns: Object.fromEntries(manifest) });
      selected = new Set([...selected].filter(id => byId.has(id)));
      if (selectedEdges.size) for (const id of removed) selectedEdges.delete(id);
    }
    for (const id of Object.keys(payload.patterns || {})) acceptedContours.delete(id);
    linkConflicts = conflicts;
    if (!partial) linkIssues = new Map();
    for (const id of Object.keys(payload.patterns || {})) linkIssues.delete(id);
    for (const item of payload.issues || []) linkIssues.set(item.id, item.message);
    if (linksChanged) adoptAttachment({ ...model3d, state: { ...model3d.state, cadLinks: Object.fromEntries(links) } }, false);
    if (linkConflicts.size) log("В чертеже сохранены ручные правки. Откройте «Лекало 3D» для согласования.", true);
    else if (linkIssues.size) log("Часть лекал ожидает исправления в 3D. Подробности в «Лекало 3D».", true);
    update();
    return { updated: replacements.size, conflicts: [...conflicts].map(([id, message]) => ({ id, message })),
      issues: payload.issues || [] };
  }

  function onSyncPatterns(payload, attachment, forceId = null, partial = false) {
    if (!payload || !sameProjectionSource(attachment)) return Promise.resolve({ updated: 0, conflicts: [], issues: [] });
    if (!partial || !latestProjection) latestProjection = { payload, attachment };
    const task = mergeProjection(payload, attachment, forceId, ++projectionVersion, partial)
      .finally(() => {
        if (projectionMerge === task) projectionMerge = null;
        patternWorkspace?.updateHistory();
      });
    projectionMerge = task;
    return task;
  }

  function linkedFields() {
    const f = linkedForm.elements, id = f.panel.value;
    const panel = model3d?.state?.panels?.find(item => item.id === id);
    const issue = linkConflicts.get(id) || linkIssues.get(id);
    views["linked-status"].textContent = issue ||
      "Свойства применяются к детали в 3D. Перемещение и поворот всей группы задают её положение на чертеже.";
    for (const key of ["panelName", "quantity", "side", "direction", "allowance"]) f[key].disabled = !panel;
    f.panelName.value = panel?.name || "";
    f.quantity.value = panel?.quantity || 1;
    f.side.value = panel?.side || "";
    f.direction.value = panel?.direction || "free";
    f.allowance.value = model3d?.state?.transferSettings?.panels?.[id]?.allowanceMm ?? "";
    f.replace.hidden = !linkConflicts.has(id) || !latestProjection || !sameProjectionSource(latestProjection.attachment);
    f.replace.textContent = panel ? "Заменить правки 2D геометрией из 3D" : "Удалить оставшуюся копию 2D";
    linkedForm.querySelector('[type="submit"]').disabled = !panel;
  }

  function openLinkedPattern() {
    if (!model3d) return;
    const options = new Map((model3d.state?.panels || []).map(panel => [panel.id, [panel.number, panel.name || panel.id].filter(Boolean).join(" · ")]));
    for (const id of Object.keys(model3d.state?.cadLinks || {})) if (!options.has(id)) {
      options.set(id, (current.patterns?.[id]?.name || id) + " · удалена в 3D");
    }
    const select = linkedForm.elements.panel;
    select.replaceChildren(...[...options].map(([id, name]) => {
      const option = root.createElement("option"); option.value = id; option.textContent = name; return option;
    }));
    const chosen = selectedEntities().map(groupPath).find(path => path[0] === "Лекала 3D" && options.has(path[1]))?.[1];
    select.value = chosen || [...linkConflicts.keys(), ...linkIssues.keys()].find(id => options.has(id)) || options.keys().next().value || "";
    linkedFields();
    linkedDialog.showModal();
  }

  linkedForm.elements.panel.onchange = linkedFields;
  linkedForm.elements.closeDialog.onclick = () => linkedDialog.close();
  linkedForm.elements.replace.onclick = async () => {
    const id = linkedForm.elements.panel.value, snapshot = latestProjection;
    if (!snapshot || !sameProjectionSource(snapshot.attachment) || !linkConflicts.has(id)) return;
    rememberEdit();
    try { await onSyncPatterns(snapshot.payload, snapshot.attachment, id); linkedDialog.close(); }
    catch (error) { views["linked-status"].textContent = errorMessage(error); }
  };
  linkedForm.onsubmit = event => {
    event.preventDefault();
    const f = linkedForm.elements, id = f.panel.value, state = model3d?.state;
    const record = state?.panels?.find(panel => panel.id === id);
    const name = f.panelName.value.trim();
    if (!record || !name || !linkedForm.reportValidity()) return;
    const panel = { ...record, name, quantity: f.quantity.valueAsNumber, side: f.side.value, direction: f.direction.value };
    const settings = state.transferSettings || {};
    const preset = { ...settings.panels?.[id] };
    if (f.allowance.value === "") delete preset.allowanceMm;
    else preset.allowanceMm = f.allowance.valueAsNumber;
    const presets = { ...settings.panels, [id]: preset };
    if (!Object.keys(preset).length) delete presets[id];
    rememberEdit();
    adoptAttachment({ ...model3d, state: { ...state, panels: state.panels.map(p => p.id === id ? panel : p),
      transferSettings: { ...settings, panels: presets } } }, true);
    linkedDialog.close();
    log("Свойства лекала переданы в 3D.");
    update();
  };

  function adoptSavedPart(drawing, result) {
    const first = drawing.entities[0];
    const savedEntity = first && result.entities.find(entity => entity.id === first.id);
    const offset = savedEntity ? sub(controls(savedEntity)[0], controls(first)[0]) : [0, 0];
    if (offset.some(value => Math.abs(value) > 1e-8)) {
      const translate = point => add(point, offset);
      const moved = new WeakMap();
      const moveEntity = entity => {
        if (!moved.has(entity)) moved.set(entity, transform(entity, translate));
        return moved.get(entity);
      };
      const moveMeasurements = items => items.map(item => item.arc
        ? arcMeasurement({ ...item.arc, center: translate(item.arc.center) }, translate(item.labelPoint))
        : { ...item, points: item.points.map(translate) });
      for (const snapshot of [...previous, ...future]) {
        const notes = snapshot.drawing.cadAnnotations?.map(annotation => ({ ...annotation, position: translate(annotation.position),
          ...(annotation.anchor ? { anchor: translate(annotation.anchor) } : {}) }));
        snapshot.drawing = { ...snapshot.drawing, entities: snapshot.drawing.entities.map(moveEntity),
          ...(notes ? { cadAnnotations: notes } : {}) };
        snapshot.measurements = moveMeasurements(snapshot.measurements);
        if (snapshot.view) snapshot.view.center = translate(snapshot.view.center);
      }
      measurements = moveMeasurements(measurements);
      center = translate(center);
    }
    setCurrent({ ...drawing, entities: result.entities, warnings: result.warnings ?? drawing.warnings,
      ...(annotationEnabled ? { cadAnnotations: result.cadAnnotations ?? drawing.cadAnnotations } : {}) });
    selectedAnnotation = null;
    if (offset.some(value => Math.abs(value) > 1e-8)) choose("select");
    updateWarnings(current.warnings);
  }

  function saveDocument(automatic = false) {
    return perform(async () => {
      await reverseEdit;
      if (patternWorkspace?.busy()) throw new Error("Дождитесь окончания операции в 3D.");
      await projectionRequest;
      await projectionMerge;
      const name = fields.name.value.trim();
      if (!name) throw new Error(mainDrawing ? "Введите название главного чертежа." : "Введите название чертежа.");
      const savedAttachment = model3d;
      const savedDrawing = current;
      const pattern = draft?.pattern;
      const checkSewing = pattern?.seamSignature &&
        await seamSignature(current.entities) !== pattern.seamSignature;
      await defaultDeveloperReady;
      await developerPicker?.commit();
      const legend = existingPart ? partLegend() : null;
      const developer = fields["drawing-developer"].value.trim();
      const result = await onSaveDocument({ name, ...savedDrawing,
        ...(annotationEnabled ? { cadAnnotations: savedDrawing.cadAnnotations.map(annotation => annotation.kind === "leader"
          ? { ...annotation, anchor: annotationAnchor(annotation) } : annotation) } : {}),
        ...(checkSewing ? { pattern: { ...pattern, checkSewing: true } } : {}),
        ...(legend ? { partLegend: { ...legend, employeeComments: "" } } : {}),
        ...(mainDrawing ? { developer } : {}),
        ...(sketchupDesign && savedAttachment ? { model3d: savedAttachment } : {}) },
      { automatic, selection: [...familyIds([...selected, ...selectedEdges.keys()])] });
      if (lifecycle.signal.aborted || result === false) return;
      if (existingPart && Array.isArray(result?.entities)) {
        adoptSavedPart(savedDrawing, result);
        if (result.partLegend?.developer) followsDeveloperDefault = false;
        readPartLegend(result.partLegend);
      }
      if (mainDrawing) {
        savedDrawingDeveloper = result?.developer ?? developer;
        fields["drawing-developer"].value = savedDrawingDeveloper;
        if (savedDrawingDeveloper) followsDeveloperDefault = false;
      }
      saved = existingPart ? current : savedDrawing;
      savedName = name;
      savedModel3d = savedAttachment;
      if (fields.name.value.trim() === name) fields.name.value = name;
      const sync = result?.sync;
      if (sync) {
        log(`Чертёж сохранён. Обновлено деталей — ${sync.parts}, раскладок — ${sync.layouts}.`
          + (sync.repacked ? ` Автораскладка — ${sync.repacked}.` : "")
          + (sync.review.length ? ` Проверьте раскладки — ${sync.review.join(" · ")}` : ""), Boolean(sync.review.length));
      } else log(automatic && mainDrawing ? "Чертёж сохранён автоматически. Для обновления деталей нажмите «Сохранить главный чертёж»."
        : automatic ? "Изменения сохранены автоматически."
        : layoutPart ? "Деталь обновлена в раскладке." : existingPart ? "Изменения детали сохранены в реестре."
        : mainDrawing ? "Главный чертёж сохранён." : "Чертёж сохранён.");
      if (result?.closeEditor) await onBack();
    });
  }

  const actionHandlers = {
    "linked-pattern": openLinkedPattern,
    back: () => { if (!running && !patternWorkspace?.busy()) onBack(); },
    tools: () => showTools(toolsPanel.hidden),
    ...Object.fromEntries(Object.keys(MIRROR_MODES).map(mode => [`mirror-${mode}`, () => chooseMirrorMode(mode)])),
    "mirror-cancel": () => choose("select"),
    "cancel-parameters": cancelParameters,
    "relocate-notch": () => submitParameters(true),
    import: () => fields.file.click(),
    save: () => saveDocument(),
    part: () => perform(async () => {
      const included = familyIds([...selected, ...selectedEdges.keys()]);
      const patternIds = new Set(current.entities.filter(entity => included.has(entity.id) &&
        groupPath(entity)[0] === "Лекала 3D").map(entity => groupPath(entity)[1]));
      const pattern = patternIds.size === 1 ? current.patterns?.[[...patternIds][0]] : null;
      if (patternIds.size > 1) throw new Error("Для сохранения выберите одно лекало.");
      const entities = current.entities.filter(entity => included.has(entity.id) ||
        pattern && groupPath(entity)[0] === "Лекала 3D" && groupPath(entity)[1] === pattern.id).map(entity => {
        if (!entity.parentId || included.has(entity.parentId)) return entity;
        const { parentId, ...unbound } = entity;
        return unbound;
      });
      const changedSeam = pattern?.seamSignature && await seamSignature(entities) !== pattern.seamSignature;
      await defaultDeveloperReady;
      await developerPicker?.commit();
      const developer = fields["drawing-developer"].value.trim();
      const legend = existingPart ? partLegend() : mainDrawing && developer ? { developer } : null;
      const result = await onSavePart({ entities, pattern: changedSeam ? { ...pattern, checkSewing: true } : pattern,
        ...(mainDrawing ? { sourceEntityIds: entities.map(entity => entity.id) } : {}),
        ...(legend ? { partLegend: legend } : {}) });
      if (lifecycle.signal.aborted || result === false) return;
      const warnings = result?.warnings || [];
      updateWarnings([...current.warnings, ...warnings]);
      log("Деталь сохранена в реестре.");
    }),
    fit: () => fit(offsetPreview ? previewEntities() : current.entities, true),
    "erase-selection": removeSelected,
    "repair-part": () => editOnServer("repair-part", { ids: [...new Set([...selected, ...selectedEdges.keys()])] }),
    "close-outline": () => {
      const command = connectionCommand();
      if (command) return editOnServer(command.operation, command.options);
    },
    "notch-convert": () => {
      const ids = selectedNotchLines().map(entity => entity.id);
      if (ids.length) return editOnServer("notch-convert", { ids });
    },
    "notch-depth-all": () => openParameters("notch-depth-all"),
    fillet: () => openParameters("fillet"),
    "show-repair-location": focusRepairLocation,
    "fix-repair-location": () => {
      const location = repairLocations[repairLocationIndex];
      if (gesture || location?.fixable !== true) return;
      const { point, kind, sourceOperation } = location;
      void editOnServer("repair-conflict", { ids: location.ids ?? repairSourceIds, point, kind, sourceOperation });
    },
    "fix-all-repair-locations": () => {
      if (!gesture && !repairBulkChecked && repairSourceIds.length) {
        void editOnServer("repair-conflicts", { ids: repairSourceIds });
      }
    },
    "close-repair-diagnostics": () => {
      clearRepairDiagnostics();
      draw();
      canvas.focus({ preventScroll: true });
    },
    simplify: () => editOnServer("simplify", { ids: [...new Set([...selected, ...selectedEdges.keys()])]
      .filter(id => simplifiable(byId.get(id))) }),
    "remove-measurement": () => changeMeasurements(measurements.slice(0, -1)),
    "clear-measurements": () => { pending = []; changeMeasurements([]); },
    "edit-annotation": () => editAnnotation(selectedAnnotation),
    "move-annotation": () => {
      const annotation = selectedAnnotation;
      if (!annotation) return;
      choose("annotation-move");
      movingAnnotation = annotation;
    },
    "delete-annotation": () => { if (selectedAnnotation) changeAnnotation(selectedAnnotation, true); },
    "cancel-annotation": closeAnnotationEditor,
    "apply-notches": () => {
      if (!notchPreview) return;
      const { entities, warnings, ids } = notchPreview;
      notchPreview = null;
      choose("select");
      commit(entities, { warnings: [...current.warnings, ...warnings], ids });
    },
    "cancel-notches": () => { notchPreview = null; update(); },
    undo: () => undo(previous, future),
    redo: () => undo(future, previous),
    join: groupSelected,
    ungroup: ungroupSelected,
    "exit-group": exitGroup,
    finish: () => build(pending),
    close: () => build(pending, true),
    reference: setReference,
  };

  for (const [key, button] of Object.entries(actions)) {
    if (actionHandlers[key]) button.addEventListener("click", actionHandlers[key], listener);
  }
  for (const button of filterButtons) {
    button.addEventListener("click", () => toggleCanvasLayer(button.dataset.canvasFilter), listener);
  }
  for (const [key, button] of Object.entries(buttons)) {
    button.addEventListener("click", () => {
      if (key === "pair-parts") { setPairing(!pairing); return; }
      if (key !== "select") lastTool = key;
      if (key === tool && hasDrawingMode(key)) {
        drawingReference = !drawingReference;
        update();
        canvas.focus({ preventScroll: true });
        return;
      }
      choose(key);
      if (Object.hasOwn(TOOL_PARAMETERS, key) && TOOL_PARAMETERS[key][3] !== undefined) {
        fields.option.value = TOOL_PARAMETERS[key][3];
        openParameters();
      }
    }, listener);
  }
  root.addEventListener("pointerdown", event => {
    if (!toolsPanel.hidden && !toolsPanel.contains(event.target) && !actions.tools.contains(event.target)) showTools(false);
    if (!contextMenu.contains(event.target)) closeContextMenu();
  }, listener);
  savedPartsToggle?.addEventListener("click", () => showSavedParts(savedPartsContent.hidden), listener);
  actions["stop-pairing"].addEventListener("click", () => {
    setPairing(false);
    pairStart.focus();
  }, listener);
  actions["remove-pair"].addEventListener("click", removeSelectedPair, listener);
  savedPartsSearch?.addEventListener("input", () => {
    filterSavedParts();
    savedPartsResults.scrollTop = 0;
    updateSavedPartRows(true);
  }, listener);
  savedPartsPanel?.addEventListener("keydown", event => {
    if (event.key !== "Escape" || savedPartsContent.hidden) return;
    event.preventDefault();
    event.stopPropagation();
    if (pairing) {
      setPairing(false);
      pairStart.focus();
      return;
    }
    if (event.target === savedPartsSearch && savedPartsSearch.value) {
      savedPartsSearch.value = "";
      filterSavedParts();
      updateSavedPartRows(true);
      return;
    }
    showSavedParts(false);
    savedPartsToggle.focus({ preventScroll: true });
  }, listener);
  function handleSavedPartClick(event) {
    const row = event.target.closest("[data-saved-part]");
    const part = row && savedPartsById.get(row.dataset.savedPart);
    if (!part) return;
    if (pairing) {
      if (event.type === "click" && event.detail <= 1) pickPairPart(part);
      return;
    }
    if (event.ctrlKey || event.metaKey) {
      if (event.type !== "click" || running || gesture || offsetPreview || notchPreview) return;
      const items = savedPartEntities(part).filter(canvasShows);
      if (!items.length) return;
      const ids = new Set(focusedSavedPart ? savedPartEntities().filter(canvasShows).map(item => item.id) : selected);
      const remove = items.every(item => ids.has(item.id));
      for (const item of items) {
        if (remove) ids.delete(item.id);
        else ids.add(item.id);
      }
      stopSavedPartFocus();
      choose("select");
      selectContour(ids);
      if (ids.size) fit(selectedEntities());
      canvas.focus({ preventScroll: true });
    } else if (event.type === "dblclick") void onEditSavedPart?.(part);
    else if (event.detail <= 1) focusSavedPart(part);
  }
  savedPartsList?.addEventListener("click", handleSavedPartClick, listener);
  savedPartsList?.addEventListener("dblclick", handleSavedPartClick, listener);
  savedPartOpen?.addEventListener("click", () => {
    if (focusedSavedPart) void onOpenSavedPart?.(focusedSavedPart);
  }, listener);
  const shortcutControls = { ...Object.fromEntries(Object.entries(buttons).filter(([, button]) => !button.hidden)),
    ...Object.fromEntries(["import", "save", "part", "join", "close-outline", "fillet",
    "notch-convert", "notch-depth-all", "undo", "redo", "fit", "reference"]
    .filter(key => !actions[key].hidden).map(key => [key, actions[key]])) };
  const defaultKeys = { select: "V", line: "L", polyline: "P", circle: "C", arc: "A", "arc-three": "Shift+A", spline: "S", point: "Q",
    rectangle: "R", square: "Shift+R", triangle: "T", polygon: "G", ellipse: "O", move: "M",
    rotate: "Shift+T", scale: "K", mirror: "Shift+M", notch: "N", "notch-series": "Shift+N", "notch-edit": "Alt+N",
    join: "J", offset: "F", erase: "E", fit: "Z", measure: "D", "measure-radius": "Shift+D" };
  mountCadShortcuts(container, {
    signal: lifecycle.signal,
    commands: [...Object.entries(shortcutControls).map(([id, control]) => ({
      id, label: id === "close-outline" ? "Соединить / Разъединить"
        : control.getAttribute("aria-label") || control.textContent.trim() || "Режущий / вспомогательный контур",
      defaultKey: defaultKeys[id],
      builtInKeys: { save: ["Ctrl+S"], undo: ["Ctrl+Z"], redo: ["Ctrl+Y", "Ctrl+Shift+Z"] }[id],
    })), { id: "copy", label: "Копировать в буфер", builtInKeys: ["Ctrl+C"] },
    { id: "paste", label: "Вставить из буфера", builtInKeys: ["Ctrl+V"] },
    { id: "last-tool", label: "Выбор последнего инструмента", defaultKey: "Space" }],
    activate(id) {
      if (patternWorkspace?.isVisible()) return false;
      if (id === "copy") return copyClipboard();
      if (id === "paste") return beginPaste();
      if (id === "last-tool" && pairing) return false;
      const control = shortcutControls[id === "last-tool" ? lastTool : id];
      if (!control || control.disabled || control.hidden || offsetPreview || notchPreview || running) return false;
      if (id !== "last-tool" || tool !== lastTool) control.click();
      return true;
    },
  });
  function insertDrawings(drawings, target = null) {
    if (lifecycle.signal.aborted) return;
    let size = current.entities.length, points = storedPointCount(current.entities);
    const batches = drawings.map(drawing => {
      const { entities, quantity = 1 } = drawing;
      if (!entities?.length) throw new Error("Нет объектов для вставки.");
      size += entities.length * quantity;
      points += storedPointCount(entities) * quantity;
      if (size > MAX_CAD_ENTITIES || points > MAX_CAD_POINTS) {
        throw new Error("Столько объектов или точек не помещается в чертёж. Выберите меньше деталей.");
      }
      return { ...drawing, quantity, bounds: selectionBounds(entities) };
    });
    const offsets = insertionOffsets(batches, selectionBounds(current.entities), fields.placement.value, target);
    const added = [], ids = [], diagnostics = [], diagnosticIds = [];
    let start = 0;
    for (const batch of batches) {
      const source = { ...batch, depth: 0, ids: new Set(batch.entities.filter(item => !item.parentId).map(item => item.id)) };
      const copies = buildCopies(source, batch.quantity, i => point => add(point, offsets[start + i - 1]), []);
      if (!copies) return;
      added.push(...copies.entities);
      ids.push(...copies.ids);
      if (batch.diagnostics?.length) {
        const map = new Map(batch.entities.map((entity, i) => [entity.id, copies.entities[i].id]));
        const translate = point => add(point, offsets[start]);
        for (const issue of batch.diagnostics) {
          diagnostics.push({ ...issue, point: translate(issue.point), endpoints: issue.endpoints?.map(translate),
            ids: (issue.ids ?? batch.diagnosticIds ?? []).map(id => map.get(id)) });
        }
        diagnosticIds.push(...(batch.diagnosticIds ?? []).map(id => map.get(id)));
      }
      start += batch.quantity;
    }
    if (!added.length) throw new Error("Нет объектов для вставки.");
    const warnings = [...new Set([...current.warnings, ...batches.flatMap(batch => batch.warnings ?? [])])].slice(-32);
    choose("select");
    for (const entity of added) canvasLayers.add(canvasLayer(entity));
    commit([...current.entities, ...added], { warnings, ids, importing: true });
    fit(added, false, false);
    views.warnings.open = !views.warnings.hidden;
    const summary = [`Добавлено объектов: ${added.length}`, ...batches.map(batch => batch.repairSummary)].filter(Boolean).join(". ");
    if (diagnostics.length) showRepairDiagnostics(diagnostics, diagnosticIds, summary);
    else log(summary);
  }

  function importFiles(files, target) {
    if (!files.length) return;
    void perform(async () => {
      if (files.some(file => !/\.(dxf|dwg)$/i.test(file.name))) throw new Error("Выберите файлы DXF или DWG.");
      const drawings = [];
      for (const file of files) {
        const result = await request("/api/cad/import?filename=" + encodeURIComponent(file.name), {
          method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file, signal: lifecycle.signal,
        });
        drawings.push(result.document || result);
      }
      insertDrawings(drawings, target);
    });
  }

  fields.file.addEventListener("change", () => {
    const files = Array.from(fields.file.files);
    fields.file.value = "";
    importFiles(files);
  }, listener);

  function acceptsTransfer() {
    return !patternWorkspace?.isVisible() && !running && !pairing && !gesture && !offsetPreview && !notchPreview
      && !root.querySelector("dialog[open]");
  }

  if (!layoutPart) {
    const acceptDrop = event => {
      const types = event.dataTransfer.types;
      const accepted = acceptsTransfer() && (types.includes("Files") || loadParts && types.includes(CAD_PARTS_TYPE));
      event.preventDefault();
      event.stopPropagation();
      event.dataTransfer.dropEffect = accepted ? "copy" : "none";
      canvas.classList.toggle("is-drop-target", accepted && event.type !== "drop");
      return accepted;
    };
    canvas.addEventListener("dragenter", acceptDrop, listener);
    canvas.addEventListener("dragover", acceptDrop, listener);
    canvas.addEventListener("dragleave", () => canvas.classList.remove("is-drop-target"), listener);
    canvas.addEventListener("drop", event => {
      if (!acceptDrop(event)) return;
      const target = world(screenEvent(event));
      canvas.focus({ preventScroll: true });
      const parts = event.dataTransfer.getData(CAD_PARTS_TYPE);
      if (parts) {
        void perform(async () => insertDrawings(await loadParts(JSON.parse(parts), lifecycle.signal), target));
      } else importFiles(Array.from(event.dataTransfer.files), target);
    }, listener);
  }

  function clipboardTarget(event) {
    return !event.defaultPrevented && acceptsTransfer() && !event.target.isContentEditable
      && !event.target.closest?.("input, textarea, select, [role=textbox]");
  }

  container.addEventListener("copy", event => {
    if (!clipboardTarget(event) || !copyClipboard(event.clipboardData)) return;
    event.preventDefault();
    event.stopPropagation();
  }, listener);

  function pasteAutoCad() {
    if (layoutPart || !acceptsTransfer()) return;
    void perform(async () => {
      const imported = await request("/api/cad/clipboard", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}", signal: lifecycle.signal,
      });
      insertDrawings([imported]);
    });
  }

  let pasteTimer;
  lifecycle.signal.addEventListener("abort", () => window.clearTimeout(pasteTimer), { once: true });
  container.addEventListener("paste", async event => {
    window.clearTimeout(pasteTimer);
    if (!clipboardTarget(event)) return;
    event.preventDefault();
    event.stopPropagation();
    const text = event.clipboardData?.getData("text/plain")?.trim() || "";
    if (text.startsWith(CAD_CLIPBOARD_PREFIX)) {
      const source = await readCadSelection(text);
      if (lifecycle.signal.aborted || !container.contains(root.activeElement)) return;
      if (!source) log("Скопируйте выделение в открытом окне LaroccaCAD ещё раз.", true);
      else beginPaste(source);
      return;
    }
    if (layoutPart) return;
    const files = Array.from(event.clipboardData?.files ?? []).filter(file => /\.(dxf|dwg)$/i.test(file.name));
    if (files.length) importFiles(files);
    else if (/^0\s+SECTION\s+2\s+/i.test(text)) importFiles([new File([text + "\n"], "clipboard.dxf")]);
    else if (event.isTrusted) pasteAutoCad();
  }, listener);
  for (const field of [fields.option, fields.proportional]) {
    field.addEventListener("input", () => { if (tool === "scale" && parameterDialog.open) draw(); }, listener);
  }
  toolsPanel.addEventListener("change", () => {
    updateSnapButton();
    if (!fields.tracking.checked) trackingSource = null;
    clearSnapGuides();
    draw();
  }, listener);
  function submitParameters(relocate = false) {
    const value = numberFrom(fields.option);
    if (parameterCommand === "fillet") {
      const selection = filletSelection();
      if (!selection || !(value > CAD_POINT_EPSILON && value <= MAX_COORDINATE)) {
        parameterError(selection ? "Введите положительный радиус в миллиметрах." : "Выделите две стороны угла.");
        return;
      }
      filletRadius = fields.option.value;
      closeParameters();
      void editOnServer("fillet", { ...selection, radius: value });
      return;
    }
    if (parameterCommand === "notch-depth-all") {
      if (!(value > 0 && value <= MAX_COORDINATE)) {
        parameterError("Введите положительную глубину надсечки.");
        return;
      }
      const ids = selectedEntities().filter(isCutNotch).map(entity => entity.id);
      if (!ids.length) {
        parameterError("Выделите одну или несколько надсечек.");
        return;
      }
      closeParameters();
      void editOnServer("notch-depth-all", { depth: value, ids });
      return;
    }
    if (insertPointsTarget) {
      if (!Number.isInteger(value) || value < 2 || value > MAX_INSERT_POINTS) {
        parameterError(`Введите целое число от 2 до ${MAX_INSERT_POINTS}.`);
        return;
      }
      const target = insertPointsTarget;
      insertPointsTarget = null;
      closeParameters();
      void editOnServer("insert-points", { ...target, count: value });
      return;
    }
    if (tool === "scale" && !(value > CAD_POINT_EPSILON && value <= MAX_COORDINATE)) {
      parameterError("Введите положительный размер в миллиметрах.");
    } else if (tool === "polygon" && !(Number.isInteger(value) && value >= 3 && value <= 100)) {
      parameterError("Введите целое число сторон от 3 до 100.");
    } else if (tool.startsWith("notch") && !(value > 0 && value <= MAX_COORDINATE)) {
      parameterError("Введите положительную глубину надсечки.");
    } else if (tool === "notch-series" && !fields["notch-count"].checkValidity()) {
      parameterError("Введите целое количество надсечек от 1 до 100.");
    } else {
      closeParameters();
      if (tool === "scale" && scaleSide) {
        applyScale(scaleParameters(scaleSide, value, fields.proportional.checked));
        scaleSide = null;
        update();
      } else if (tool === "notch-edit" && !relocate) updateNotch();
      else {
        placingNotch = tool === "notch-edit" && relocate;
        if (tool.startsWith("notch")) log(placingNotch ? "Щёлкните по новой точке на кромке." : "Щёлкните по кромке детали.");
      }
    }
  }
  parameterDialog.addEventListener("keydown", event => event.stopPropagation(), listener);
  parameterDialog.addEventListener("cancel", event => {
    event.preventDefault();
    cancelParameters();
  }, listener);
  optionForm.addEventListener("submit", event => {
    event.preventDefault();
    submitParameters();
  }, listener);
  for (const type of ["pointerdown", "pointermove", "pointerup", "pointercancel", "lostpointercapture"]) {
    const action = {
      pointerdown: onPointerDown,
      pointermove: onPointerMove,
      pointerup: event => completeGesture(event),
      pointercancel: event => completeGesture(event, true),
      lostpointercapture: event => completeGesture(event, true),
    }[type];
    canvas.addEventListener(type, action, listener);
  }
  canvas.addEventListener("dblclick", event => {
    if (pairing || tool !== "select" || running || gesture || offsetPreview || notchPreview || event.shiftKey || event.altKey) return;
    const point = screenEvent(event);
    const annotation = annotationAt(point);
    if (annotation) { editAnnotation(annotation); return; }
    if (measurementAt(point)) return;
    const item = hit(world(point), inActiveGroup);
    const group = item && groupAt(item.entity);
    if (group) enterGroup(group);
    else if (item && !item.entity.notch && item.entity.type !== "point") selectContour(contourIds(item.entity));
    else if (!item) exitGroup();
  }, listener);
  canvas.addEventListener("pointerleave", () => {
    flushPointerMove();
    cursor = null;
    clearPairHover();
    lastPointer = null;
    hover = null;
    hoverAnnotation = null;
    canvas.classList.remove("is-annotation-hover");
    leaderHover = null;
    mirrorEdge = null;
    clearSnapGuides();
    draw();
  }, listener);
  canvas.addEventListener("contextmenu", event => {
    event.preventDefault();
    if (!savingPairs && !annotationDraft) openContextMenu(screenEvent(event));
  }, listener);
  contextMenu.addEventListener("contextmenu", event => event.preventDefault(), listener);
  contextMenu.addEventListener("focusout", event => {
    if (!contextMenu.contains(event.relatedTarget)) closeContextMenu();
  }, listener);
  contextMenu.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closeContextMenu(true);
      return;
    }
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
    const items = [...contextMenu.querySelectorAll("button:not(:disabled)")];
    if (!items.length) return;
    const currentIndex = items.indexOf(root.activeElement);
    const next = event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
      : (currentIndex + (event.key === "ArrowDown" ? 1 : items.length - 1)) % items.length;
    event.preventDefault();
    event.stopPropagation();
    items[next].focus();
  }, listener);
  canvas.addEventListener("mousedown", event => {
    if (event.button === 1 && gesture?.type === "marquee") event.preventDefault();
  }, listener);
  canvas.addEventListener("wheel", event => {
    event.preventDefault();
    if (gesture && gesture.type !== "marquee") return;
    stopSavedPartFocus();
    closeContextMenu();
    flushPointerMove();
    const at = screenEvent(event);
    const anchor = world(at);
    const delta = event.deltaY * (event.deltaMode === 1 ? 15 : 1);
    const next = clampViewScale(scale * Math.exp(-delta * .0015), anchor);
    if (next !== scale) {
      scale = next;
      center = [anchor[0] - (at[0] - width / 2) / scale, anchor[1] + (at[1] - height / 2) / scale];
    }
    if (gesture?.type === "marquee") {
      if (gesture.panAt) gesture.panAt = at;
      gesture.end = at;
      draw();
    } else movePointer(event);
  }, { ...listener, passive: false });
  function redrawOrthogonal(shift, alt) {
    flushPointerMove();
    if (!shift) shiftGuide = null;
    if (!lastPointer) return;
    lastPointer.shift = shift;
    if (alt !== undefined) lastPointer.alt = alt;
    const point = world(lastPointer.at);
    if (gesture?.type === "grip") {
      updateGrip(point, lastPointer.alt, shift);
      cursor = snap || point;
    } else if (gesture?.type === "scale" && gesture.parameters) {
      updateScaleGesture(point, shift, lastPointer.alt);
      cursor = snap || point;
    } else if (!gesture && (tool === "arc" || tool === "mirror" || pending.length && (tool in DRAW || tool in EDIT || tool === "measure"))) {
      cursor = toolPosition(point, lastPointer.alt, shift);
      updateDistanceDirection(point, shift);
    } else return;
    draw();
  }
  canvas.addEventListener("blur", () => {
    spacePressed = false;
    lastPointer = shiftGuide = null;
  }, listener);
  canvas.addEventListener("keydown", event => {
    if (pairing) return;
    if (event.key === "ContextMenu" || event.key === "F10" && event.shiftKey) {
      event.preventDefault();
      event.stopPropagation();
      openContextMenu(lastPointer?.at || [width / 2, height / 2]);
      return;
    }
    if (event.key === "Shift" && !event.repeat) redrawOrthogonal(true);
    if (event.key === "Alt" && !event.repeat) redrawOrthogonal(event.shiftKey, true);
    if (event.key === "Control" && !event.repeat && !running && !gesture && (tool === "move" || tool === "rotate")) {
      copyMode = !copyMode;
      update();
    }
  }, listener);
  canvas.addEventListener("keyup", event => {
    if (event.code === "Space") spacePressed = false;
    if (event.key === "Shift") redrawOrthogonal(event.shiftKey);
    if (event.key === "Alt") redrawOrthogonal(event.shiftKey, false);
  }, listener);
  root.addEventListener("keydown", event => {
    if (patternWorkspace?.isVisible() || event.defaultPrevented || event.altKey || event.isComposing || !(event.ctrlKey || event.metaKey)
        || root.querySelector("dialog[open]") || !container.getClientRects().length) return;
    const target = event.target;
    if (!container.contains(target)) return;
    const key = /^Key[CSVYZ]$/.test(event.code) ? event.code.at(-1).toLowerCase() : event.key.toLowerCase();
    if (key === "s" && !event.shiftKey) {
      event.preventDefault();
      event.stopPropagation();
      if (!event.repeat && !pairing) actions.save.click();
      return;
    }
    if (pairing) return;
    if (target.closest?.("input, textarea, select, [role=textbox]") || target.isContentEditable) return;
    if (!event.shiftKey && (key === "c" || key === "v")) {
      // Let the browser emit copy/paste. Native-only formats may produce no paste event.
      if (event.repeat) event.preventDefault();
      else if (key === "v" && event.isTrusted && !layoutPart) {
        window.clearTimeout(pasteTimer);
        pasteTimer = window.setTimeout(() => {
          if (container.contains(root.activeElement)) pasteAutoCad();
        }, 200);
      }
      event.stopPropagation();
      return;
    }
    if (key !== "z" && (key !== "y" || event.shiftKey)) return;
    event.preventDefault();
    event.stopPropagation();
    if (key === "y" || event.shiftKey) undo(future, previous);
    else undo(previous, future);
  }, { ...listener, capture: true });
  container.addEventListener("keydown", event => {
    if (pairing) return;
    if (event.target !== canvas || event.defaultPrevented) return;
    if (event.key !== "Shift") flushPointerMove();
    const key = event.key.toLowerCase();
    if (offsetPreview && !event.ctrlKey && !event.metaKey && !event.altKey && !event.isComposing) {
      if (key === "enter") {
        if (!event.repeat) setOffsetTarget(true);
      } else if (key === "backspace") {
        if (!offsetPreview.applying) {
          distanceInput = distanceInput.slice(0, -1);
          setOffsetTarget();
        }
      } else if (/^\d$/.test(key) || key === "." || key === ",") {
        if (!offsetPreview.applying && distanceInput.length < 16 && (/^\d$/.test(key) || !/[.,]/.test(distanceInput))) {
          distanceInput += key;
          setOffsetTarget();
        }
      } else if (key === "escape") {
        choose("select");
      } else {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    if (pastePlacement && key === "enter" && !event.ctrlKey && !event.metaKey && !event.altKey && !event.isComposing) {
      if (!event.repeat) pasteAt(cursor || center);
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    const mirrorEnter = key === "enter" && tool === "mirror" && !event.ctrlKey && !event.metaKey && !event.altKey && !event.isComposing;
    if (mirrorEnter && !event.repeat) applyMirror(cursor);
    if (mirrorEnter || handleCopyArrayInput(event, key) || handleRotationInput(event, key) || handleDirectDistance(event, key)) {
      event.preventDefault();
      event.stopPropagation();
    }
  }, { ...listener, capture: true });
  container.addEventListener("keydown", event => {
    if (event.defaultPrevented || patternWorkspace?.isVisible()) return;
    const key = event.key.toLowerCase();
    if (pairing) {
      if (key === "escape") {
        event.preventDefault();
        event.stopPropagation();
        setPairing(false);
        pairStart.focus();
      } else if (key === "delete" && event.target === canvas && selectedPairArrow) {
        event.preventDefault();
        event.stopPropagation();
        if (!event.repeat) removeSelectedPair();
      } else if (event.target === canvas && event.code === "Space") {
        event.preventDefault();
        spacePressed = true;
      }
      return;
    }
    if (key === "escape") {
      event.preventDefault();
      event.stopPropagation();
      if (!toolsPanel.hidden) {
        showTools(false, true);
        return;
      }
      if (running) return;
      if (tool === "select" && activeGroup.length && !gesture && !offsetPreview && !notchPreview) {
        exitGroup();
        return;
      }
      notchPreview = null;
      choose("select");
      return;
    }
    if (event.target.matches("input, select, textarea")) return;
    if (event.target === canvas && event.code === "Space") {
      event.preventDefault();
    } else if (event.target === canvas && key === "delete") {
      event.preventDefault();
      removeSelected();
    } else if (event.target === canvas && key === "enter" && !actions.finish.disabled && !views.finish.hidden) {
      event.preventDefault();
      if (!event.repeat) build(pending);
    } else if (event.target === canvas && key === "enter" && tool === "erase") {
      event.preventDefault();
      removeSelected();
    }
  }, listener);

  const observer = new ResizeObserver(([entry]) => {
    const box = entry.contentRect;
    if (!box.width || !box.height) return;
    width = box.width;
    height = box.height;
    pixelRatio = root.defaultView.devicePixelRatio || 1;
    const backingWidth = Math.round(width * pixelRatio);
    const backingHeight = Math.round(height * pixelRatio);
    if (canvas.width !== backingWidth) canvas.width = backingWidth;
    if (canvas.height !== backingHeight) canvas.height = backingHeight;
    if (fitOnSize) {
      fitOnSize = false;
      if (useStampSizingFallback) sizeStampComments();
      fit();
    } else draw();
  });
  observer.observe(canvas);
  if (annotationEnabled) {
    annotationForm.addEventListener("submit", event => {
      event.preventDefault();
      if (!annotationDraft) return;
      const text = fields.annotation.value.trim();
      if (!text) {
        fields.annotation.setCustomValidity("Введите текст.");
        fields.annotation.reportValidity();
        return;
      }
      const annotation = { ...annotationDraft, text };
      closeAnnotationEditor();
      changeAnnotation(annotation);
    }, listener);
    fields.annotation.addEventListener("input", () => fields.annotation.setCustomValidity(""), listener);
    annotationEditor.addEventListener("keydown", event => {
      event.stopPropagation();
      if (event.key === "Escape") {
        event.preventDefault();
        closeAnnotationEditor();
      } else if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing) {
        event.preventDefault();
        annotationForm.requestSubmit();
      }
    }, listener);
    window.addEventListener("beforeprint", () => { printing = true; draw(); }, listener);
    window.addEventListener("afterprint", () => { printing = false; draw(); }, listener);
    void root.fonts?.load('14px "OpenGost Type B"').then(() => {
      if (lifecycle.signal.aborted) return;
      if (useStampSizingFallback) sizeStampComments();
      draw();
    }, () => {});
  }
  if (sketchupDesign) {
    const header = container.querySelector(".cad-actions");
    const work = container.querySelector(".cad-work");
    const footer = container.querySelector(".cad-footer");
    const workspace = root.createElement("section");
    workspace.className = "pattern-3d";
    workspace.hidden = true;
    work.after(workspace);
    const file = root.createElement("input");
    file.type = "file";
    file.accept = ".skp";
    file.hidden = true;
    const import3d = root.createElement("button");
    import3d.type = "button";
    import3d.className = "button cad-import-3d";
    import3d.innerHTML = '<span class="cad-cube" aria-hidden="true"></span>Импортировать 3D';
    const mode = root.createElement("button");
    mode.type = "button";
    mode.className = "button";
    mode.textContent = "Модель 3D";
    mode.setAttribute("aria-pressed", "false");
    mode.hidden = !model3d;
    header.prepend(import3d, file, mode);

    function show2d() {
      workspace.hidden = true;
      patternWorkspace?.setVisible(false);
      work.hidden = footer.hidden = false;
      actions.import.hidden = actions.part.hidden = false;
      mode.textContent = "Модель 3D";
      mode.setAttribute("aria-pressed", "false");
      canvas.focus({ preventScroll: true });
    }

    async function show3d(loadModel = true) {
      if (running) return false;
      if (!patternWorkspace) {
        const { mountSurfaceEditor } = await import("/designer-3d.js");
        if (lifecycle.signal.aborted) return false;
        patternWorkspace ??= mountSurfaceEditor(workspace, { request, initial: model3d, icon: cadIcon, onSyncPatterns,
          history: { busy: historyBusy, canUndo: () => Boolean(previous.length), canRedo: () => Boolean(future.length),
            undo: () => undo(previous, future), redo: () => undo(future, previous) },
          onChange(attachment) {
            if (model3d?.id === attachment.id && model3d !== attachment) rememberEdit();
            model3d = attachment;
            mode.hidden = false;
          },
          async onTransfer(entities, { attachment = model3d, warnings = [], patterns = {} }) {
            if (!sameProjectionSource(attachment)) return 0;
            const result = await onSyncPatterns({ entities, patterns, issues: [] }, attachment, null, true);
            const notices = [...new Set([...current.warnings, ...warnings])].slice(-32);
            if (JSON.stringify(notices) !== JSON.stringify(current.warnings)) {
              setCurrent({ ...current, warnings: notices });
              updateWarnings(notices);
            }
            return Object.keys(patterns).length - result.conflicts.filter(issue => Object.hasOwn(patterns, issue.id)).length;
          },
        });
      }
      closeContextMenu();
      stopSavedPartFocus();
      work.hidden = footer.hidden = true;
      actions.import.hidden = actions.part.hidden = true;
      workspace.hidden = false;
      mode.hidden = false;
      mode.textContent = "Чертёж 2D";
      mode.setAttribute("aria-pressed", "true");
      patternWorkspace.setVisible(true, loadModel);
      return true;
    }

    import3d.addEventListener("click", () => file.click(), listener);
    file.addEventListener("change", async () => {
      const selectedFile = file.files[0];
      file.value = "";
      if (!selectedFile || patternWorkspace?.busy()) return;
      if (model3d && !await confirmAction({ title: "Заменить 3D-модель?",
        message: "Новая модель заменит текущую 3D-модель и её разметку.",
        confirmLabel: "Заменить модель", danger: true })) return;
      try {
        if (await show3d(false)) await patternWorkspace.importFile(selectedFile);
      } catch (error) { log(error.message, true); }
    }, listener);
    mode.addEventListener("click", async () => {
      if (patternWorkspace?.busy()) return;
      if (!workspace.hidden) return show2d();
      try { await show3d(); } catch (error) { log(error.message, true); }
    }, listener);
  }
  updateSnapButton();
  updateWarnings(current.warnings);
  update();
  if (mainDrawing) setSavedParts(savedParts);
  canvas.focus({ preventScroll: true });
  if (sketchupDesign && model3d && (model3d.state?.panels?.length || Object.keys(model3d.state?.cadLinks || {}).length)) {
    void requestCadProjection();
  }
  const autosaveTimer = window.setInterval(() => {
    if (patternWorkspace?.isVisible() || pairing || actions.save.disabled
        || historyBusy() || root.querySelector("dialog[open]") || !fields.name.value.trim() || !hasDocumentChanges()) return;
    void saveDocument(true);
  }, 60_000);
  return {
    setSavedParts,
    setPartPairs,
    hasUnsavedChanges: () => hasDocumentChanges() || Boolean(annotationDraft && fields.annotation.value.trim() !== annotationDraft.text),
    isBusy: () => running || savingPairs || Boolean(offsetPreview?.applying) || Boolean(patternWorkspace?.busy()),
    destroy() {
      window.clearInterval(autosaveTimer);
      stopSavedPartFocus();
      clearPointerMove();
      clearOffset();
      lifecycle.abort();
      patternWorkspace?.destroy();
      observer.disconnect();
      container.classList.remove("cad-editor");
      container.replaceChildren();
    },
  };
}
