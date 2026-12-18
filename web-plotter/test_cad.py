from collections import Counter
from itertools import pairwise
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import ezdxf
from ezdxf import units
from shapely import LineString, Polygon

from cad import CURVE_TOLERANCE_MM, CadImportError, dwg_available, import_drawing, repair_closed_contours


class CadImportTests(unittest.TestCase):
    def import_document(self, document, fmt="asc"):
        with TemporaryDirectory() as directory:
            file = Path(directory) / "drawing.dxf"
            document.saveas(file, fmt=fmt)
            return import_drawing(file.read_bytes(), "деталь.DXF")

    def test_inch_contour_and_visible_layers_in_binary_dxf(self):
        doc = ezdxf.new("R2013", units=units.IN)
        doc.layers.new("Крой")
        doc.layers.new("Эскиз").off()
        model = doc.modelspace()
        model.add_lwpolyline([(0, 0), (2, 0), (2, 1), (0, 1)], close=True, dxfattribs={"layer": "Крой"})
        model.add_line((0, 0), (10, 10), dxfattribs={"layer": "Эскиз"})

        drawing = self.import_document(doc, fmt="bin")

        self.assertEqual(drawing["filename"], "деталь.DXF")
        self.assertEqual(drawing["units"], "mm")
        self.assertEqual(drawing["paths"], [
            {"points": [[0, 0], [50.8, 0], [50.8, 25.4], [0, 25.4]], "closed": True, "layer": "Крой"},
        ])
        self.assertIn("скрытые объекты", drawing["warnings"][0])

    def test_curves_and_out_of_plane_geometry(self):
        doc = ezdxf.new(units=units.MM)
        model = doc.modelspace()
        model.add_circle((25, 25), 10)
        model.add_arc((0, 0), 10, 0, 90)
        model.add_lwpolyline([(0, 0, 1), (20, 0, 0)], format="xyb")
        model.add_ellipse((0, 0), major_axis=(10, 0), ratio=0.5)
        model.add_spline([(0, 0), (4, 10), (8, -5), (12, 0)])
        model.add_line((0, 0, 0), (10, 10, 3))

        drawing = self.import_document(doc)
        circle, arc, bulge, ellipse, spline = drawing["paths"]

        self.assertTrue(circle["closed"])
        self.assertTrue(ellipse["closed"])
        self.assertFalse(arc["closed"])
        self.assertEqual(arc["points"][0], [10, 0])
        self.assertEqual(arc["points"][-1], [0, 10])
        self.assertAlmostEqual(min(y for x, y in bulge["points"]), -10, delta=0.05)
        self.assertEqual(spline["points"][0], [0, 0])
        self.assertEqual(spline["points"][-1], [12, 0])
        self.assertIn("контуры вне плоскости XY", drawing["warnings"][0])

    def test_nested_block_array_transforms_and_layer_inheritance(self):
        doc = ezdxf.new(units=units.MM)
        doc.layers.new("Крой")
        inner = doc.blocks.new("INNER", base_point=(1, 0))
        inner.add_line((1, 0), (3, 0))
        outer = doc.blocks.new("OUTER")
        outer.add_blockref("INNER", (3, 0), dxfattribs={"xscale": 2})
        ref = doc.modelspace().add_blockref("OUTER", (10, 20), dxfattribs={"rotation": 90, "layer": "Крой"})
        ref.grid(size=(1, 2), spacing=(0, 8))

        drawing = self.import_document(doc)

        self.assertEqual(drawing["paths"], [
            {"points": [[10, 23], [10, 27]], "closed": False, "layer": "Крой"},
            {"points": [[10, 31], [10, 35]], "closed": False, "layer": "Крой"},
        ])

    def test_unitless_warning_and_invalid_input(self):
        doc = ezdxf.new(units=0)
        doc.modelspace().add_line((0, 0), (8, 8))
        self.assertIn("1 мм", self.import_document(doc)["warnings"][0])

        for data, name in [(b"not a drawing", "bad.dxf"), (b"not a drawing", "bad.dwg"), (b"", "empty.dxf")]:
            with self.subTest(name=name), self.assertRaises(CadImportError):
                import_drawing(data, name)

    @unittest.skipIf(os.name == "nt", "POSIX executable permissions")
    def test_dwg_converter_must_be_executable(self):
        with TemporaryDirectory() as directory:
            tool = Path(directory) / "dwg2dxf"
            tool.touch(mode=0o600)
            with patch.dict(os.environ, PLOTTER_DWG2DXF=str(tool)):
                self.assertFalse(dwg_available())
                with self.assertRaisesRegex(CadImportError, "LibreDWG"):
                    import_drawing(b"AC1015", "test.DWG")
                tool.chmod(0o700)
                self.assertTrue(dwg_available())

    def test_import_recovers_fragmented_outline_with_embedded_notch(self):
        doc = ezdxf.new(units=units.MM)
        model = doc.modelspace()
        model.add_line((0, 0), (20, 0))
        model.add_lwpolyline([(20, -5), (20, 0), (20, 10), (0, 10), (0, 0)])

        drawing = self.import_document(doc)

        self.assertEqual(drawing["closedCount"], 1)
        self.assertEqual(drawing["paths"], [
            {"points": [[20, -5], [20, 0]], "closed": False, "layer": "0"},
            {"points": [[0, 0], [20, 0], [20, 10], [0, 10]], "closed": True, "layer": "0"},
        ])

    def test_import_preserves_returning_open_notch_and_authored_closed_polyline(self):
        doc = ezdxf.new(units=units.MM)
        model = doc.modelspace()
        doc.layers.new("NOTCHES")
        layer = {"layer": "NOTCHES"}
        returning = [[10, 10], [10, 12], [10, 10]]
        closed = [[20, 10], [22, 10], [22, 12]]
        model.add_lwpolyline(returning, dxfattribs=layer)
        model.add_lwpolyline(closed, close=True, dxfattribs=layer)

        drawing = self.import_document(doc)
        self.assertEqual(drawing["warnings"], [])
        self.assertEqual(drawing["paths"], [
            {"layer": "NOTCHES", "closed": False, "points": returning},
            {"layer": "NOTCHES", "closed": True, "points": closed},
        ])

    def test_import_reduces_straight_runs_and_preserves_a_notch_junction_and_open_gap(self):
        doc = ezdxf.new(units=units.MM)
        model = doc.modelspace()
        model.add_lwpolyline([(x, 0) for x in range(21)] + [(20, 10), (0, 10)], close=True)
        model.add_line((10, 0), (10, 2))
        model.add_lwpolyline([(50 + x, 0) for x in range(21)] + [(70, 10), (50, 10), (50, 0.01)])

        drawing = self.import_document(doc)

        self.assertEqual(drawing["closedCount"], 0)
        self.assertEqual(drawing["paths"], [
            {"points": [[0, 0], [10, 0], [20, 0], [20, 10], [0, 10]], "closed": True, "layer": "0"},
            {"points": [[10, 0], [10, 2]], "closed": False, "layer": "0"},
            {"points": [[50, 0], [70, 0], [70, 10], [50, 10], [50, 0.01]], "closed": False, "layer": "0"},
        ])

    def test_import_keeps_small_noncollinear_vertices_and_direction_reversals(self):
        doc = ezdxf.new(units=units.MM)
        model = doc.modelspace()
        shallow_turn = [[0, 0], [1, 0.000001], [2, 0]]
        retrace = [[30, 0], [31, 0], [32, 0], [31, 0], [30, 0], [30, 1]]
        model.add_lwpolyline(shallow_turn)
        model.add_lwpolyline(retrace)

        drawing = self.import_document(doc)

        self.assertEqual([contour["points"] for contour in drawing["paths"]], [shallow_turn, retrace])

    def test_import_reduces_sampled_curves_and_keeps_spline_sampling(self):
        doc = ezdxf.new(units=units.MM)
        model = doc.modelspace()
        sampled = [(round(10 * math.cos(angle), 6), round(10 * math.sin(angle), 6))
                   for angle in map(math.radians, range(0, 360, 2))]
        open_arc = [(x + 50, y) for x, y in sampled[:46]]
        model.add_lwpolyline(sampled, close=True)
        model.add_polyline2d(open_arc)
        model.add_circle((100, 0), 10)
        model.add_arc((200, 0), 10, 0, 90)
        model.add_lwpolyline([(310, 0, math.tan(math.pi / 8)), (300, 10, 0)], format="xyb")
        model.add_spline([(400, 0), (404, 10), (408, -5), (412, 0)])

        closed, opened, *native = self.import_document(doc)["paths"]

        self.assertTrue(closed["closed"])
        self.assertLess(len(closed["points"]), len(sampled) // 2)
        outline = Polygon(closed["points"])
        self.assertTrue(outline.is_valid)
        self.assertEqual(outline.bounds, (-10, -10, 10, 10))
        self.assertLessEqual(Polygon(sampled).exterior.hausdorff_distance(outline.exterior), 0.02)
        self.assertFalse(opened["closed"])
        self.assertLess(len(opened["points"]), len(open_arc))
        self.assertEqual([opened["points"][0], opened["points"][-1]], [list(open_arc[0]), list(open_arc[-1])])
        self.assertLessEqual(LineString(open_arc).hausdorff_distance(LineString(opened["points"])), 0.02)
        for contour, previous in zip(native[:3], [48, 49, 17]):
            self.assertLessEqual(len(contour["points"]), previous)
        self.assertEqual(len(native[-1]["points"]), 31)

    def test_import_shallow_arc_uses_fewer_chords_within_the_cut_tolerance(self):
        doc = ezdxf.new(units=units.MM)
        arc = doc.modelspace().add_arc((10, 20), radius=2500, start_angle=0, end_angle=3)
        reference = LineString([(point.x, point.y) for point in arc.vertices(i / 100 for i in range(301))])

        contour, = self.import_document(doc)["paths"]
        points = contour["points"]

        self.assertFalse(contour["closed"])
        self.assertLessEqual(len(points) - 1, 24)
        self.assertEqual(points[0], [2510, 20])
        self.assertLess(math.dist(points[-1], reference.coords[-1]), 0.000001)
        self.assertLessEqual(LineString(points).hausdorff_distance(reference), CURVE_TOLERANCE_MM)

    def test_import_skips_sampled_curve_approximation_near_another_path(self):
        doc = ezdxf.new(units=units.MM)
        model = doc.modelspace()
        sampled = [[round(10 * math.cos(angle), 6), round(10 * math.sin(angle), 6)]
                   for angle in map(math.radians, range(0, 91, 2))]
        model.add_lwpolyline(sampled)
        model.add_line((10.05, 0), (20, 0))

        outline, neighbor = self.import_document(doc)["paths"]

        self.assertEqual(outline["points"], sampled)
        self.assertEqual(neighbor["points"], [[10.05, 0], [20, 0]])

    def test_saved_outline_repair_preserves_geometry_metadata_and_exclusions(self):
        paths = [
            {"points": [[0, 0], [20, 0]], "closed": False, "layer": "0", "partNumber": 8},
            {"points": [[40, 0], [40, 5]], "closed": False, "layer": "0", "partNumber": 9},
            {"points": [[20, -5], [20, 0], [20, 10], [0, 10], [0, 0]],
             "closed": False, "layer": "0", "partNumber": 8, "partRotation": "none", "partAngle": 127.5},
            {"points": [[50, 0], [51, 5]], "closed": False, "layer": "0", "partNumber": 9},
        ]

        repaired = repair_closed_contours(paths, [3, 1])

        def segments(paths):
            result = Counter()
            for path in paths:
                points = list(map(tuple, path["points"]))
                if path["closed"]:
                    points.append(points[0])
                result.update(tuple(sorted(edge)) for edge in pairwise(points))
            return result

        self.assertEqual(repaired.closed_count, 1)
        self.assertEqual(repaired.sources, [[1], [2], [0, 2], [3]])
        self.assertEqual(repaired.excluded, [0, 3])
        self.assertEqual(repaired.paths[2]["partNumber"], 8)
        self.assertEqual(repaired.paths[2]["partRotation"], "none")
        self.assertEqual([path.get("partAngle") for path in repaired.paths], [None, 127.5, 127.5, None])
        self.assertEqual(segments(repaired.paths), segments(paths))
        self.assertEqual(repair_closed_contours(repaired.paths).closed_count, 0)

    def test_repair_avoids_duplicate_edges_and_cross_part_loops(self):
        def open_path(points, number):
            return {"points": points, "closed": False, "layer": "0", "partNumber": number}

        base = open_path([[0, 0], [20, 0]], 1)
        sides = open_path([[20, 0], [20, 10], [0, 10], [0, 0]], 1)
        separate = {**sides, "partNumber": 2}
        gap = open_path([[20, 0], [20, 10], [0, 10], [0, 0.01]], 1)
        for paths in ([base, sides, base], [base, separate], [base, gap]):
            with self.subTest(paths=paths):
                self.assertEqual(repair_closed_contours(paths).paths, paths)

    def test_notch_cannot_supply_an_outline_edge(self):
        rim = {"layer": "0", "points": [[10, 0], [10, 83], [0, 83], [0, 0]], "closed": False}
        notch = {"layer": "0", "points": [[0, 0], [10, 0]], "closed": False, "notch": True}
        other = {"layer": "0", "points": [[30, 0], [40, 0], [40, 83], [30, 0]], "closed": False}
        paths = [rim, notch, other]
        without_edge = repair_closed_contours(paths)
        self.assertEqual(without_edge.closed_count, 1)
        self.assertEqual(without_edge.paths[:2], [rim, notch])
        self.assertEqual(without_edge.sources, [[0], [1], [2]])
        self.assertEqual(without_edge.excluded, [])

        # A real perimeter edge coincident with the mark still closes the outline.
        with_edge = repair_closed_contours([*paths, {**notch, "notch": False}])
        self.assertEqual(with_edge.closed_count, 2)
        self.assertEqual(with_edge.sources, [[1], [2], [0, 3]])
        self.assertEqual(with_edge.paths[0], notch)
        self.assertTrue(with_edge.paths[-1]["closed"])

    def test_notch_role_prevents_both_roundoff_and_manual_gap_closure(self):
        for role in ({"layer": "0", "notch": True}, {"layer": " НаДсЕчКи "}):
            for gap in (0, 0.0005, 0.012):
                with self.subTest(role=role, gap=gap):
                    mark = {**role, "closed": False, "points": [[0, 0], [2, 0], [1, 2], [0, gap]]}
                    result = repair_closed_contours([mark], bridge_small_gaps=True)
                    self.assertEqual(result.paths, [mark])
                    self.assertEqual((result.closed_count, result.small_gap_count), (0, 0))
        outline = {**mark, "notch": False}
        self.assertTrue(repair_closed_contours([outline], bridge_small_gaps=True).paths[0]["closed"])

    def test_small_single_path_roundoff_keeps_original_endpoint(self):
        points = [[0, 0], [20, 0], [20, 10], [0, 10], [0, 0.0005]]
        outline = {"points": points, "closed": False, "layer": "0"}
        self.assertEqual(repair_closed_contours([outline]).paths, [{**outline, "closed": True}])

    def test_manual_gap_repair_skips_crossing_edges_larger_gaps_and_exclusions(self):
        shapes = [
            [[0, 0], [20, 0], [20, 20], [-10, -9.991], [-10, 20], [0, 0.012]],
            [[0, 0], [20, 0], [20, 20], [0, 20], [0, 0.021]],
            [[0, 0], [20, 0], [20, 20], [0, 20], [0, 0.012]],
        ]
        paths = [{"points": points, "closed": False, "layer": "Крой", "partNumber": index + 1}
                 for index, points in enumerate(shapes)]
        result = repair_closed_contours(paths, [2], bridge_small_gaps=True)
        self.assertEqual(result.closed_count, 0)
        self.assertEqual(result.paths, paths)
        self.assertEqual(result.excluded, [2])

    def test_repair_recovers_perimeter_when_slit_endpoint_is_inside_its_first_edge(self):
        points = [[20, -125], [20, 10], [0, 10], [0, 0], [20, 0]]
        outline = {"points": points, "closed": False, "layer": "0"}
        repaired = repair_closed_contours([outline])

        self.assertEqual(repaired.paths, [
            {"points": [[20, -125], [20, 0]], "closed": False, "layer": "0"},
            {"points": [[20, 0], [20, 10], [0, 10], [0, 0]], "closed": True, "layer": "0"},
        ])
        self.assertEqual(repaired.sources, [[0], [0]])
        self.assertEqual(repair_closed_contours(repaired.paths).closed_count, 0)
