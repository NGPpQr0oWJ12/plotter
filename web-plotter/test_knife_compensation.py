import unittest
from unittest.mock import patch

from shapely.geometry import Polygon

from knife_compensation import compensate_closed_paths, validate_perimeter_directions
from machine import PlotterError


def ring(points, **metadata):
    return {"points": points, "closed": True, "layer": "SP4", **metadata}


class KnifeCompensationTests(unittest.TestCase):
    def test_opposite_directions_and_hole_preserve_cut_order_entry_and_metadata(self):
        ccw = ring([[103, 103], [20, 103], [20, 20], [103, 20]], partNumber=1)
        hole = ring([[40, 40], [40, 60], [60, 60], [60, 40]], partNumber=1, layer="hole")
        cw = ring([[120, 20], [120, 103], [203, 103], [203, 20]], partNumber=2)
        result = compensate_closed_paths([ccw, hole, cw], 1.5)
        for source, corrected, bounds, entry in zip(
            (ccw, hole, cw), result,
            ((21.5, 21.5, 101.5, 101.5), (38.5, 38.5, 61.5, 61.5), (118.5, 18.5, 204.5, 104.5)),
            ([101.5, 101.5], [38.5, 38.5], [118.5, 18.5]),
        ):
            with self.subTest(bounds=bounds):
                poly = Polygon(corrected["points"])
                self.assertEqual(poly.bounds, bounds)
                self.assertEqual(poly.exterior.is_ccw, Polygon(source["points"]).exterior.is_ccw)
                self.assertEqual(corrected["points"][0], entry)
                self.assertEqual({**corrected, "points": source["points"]}, source)
        self.assertEqual(ccw["points"][0], [103, 103])

    def test_independent_signed_radial_offsets_preserve_winding_and_notches(self):
        outer = ring([[20, 20], [70, 20], [70, 70], [20, 70]], partNumber=1)
        hole = ring([[40, 40], [40, 50], [50, 50], [50, 40]], partNumber=1)
        notch = {"points": [[40, 18], [40, 21]], "closed": False, "notch": True, "partNumber": 1}
        result = compensate_closed_paths([outer, hole, notch], sp4_compensation={
            "clockwiseMm": 2.5, "counterclockwiseMm": -0.75,
        })
        for source, shifted, bounds in zip((outer, hole), result,
                                           ((20.75, 20.75, 69.25, 69.25), (37.5, 37.5, 52.5, 52.5))):
            polygon = Polygon(shifted["points"])
            self.assertEqual(polygon.bounds, bounds)
            self.assertEqual(polygon.exterior.is_ccw, Polygon(source["points"]).exterior.is_ccw)
            self.assertEqual(shifted["partNumber"], 1)
        self.assertIs(result[2], notch)
        _, unshifted, _ = compensate_closed_paths([outer, hole, notch], 1.5, sp4_compensation={
            "clockwiseMm": 0, "counterclockwiseMm": -2,
        })
        self.assertIs(unshifted, hole)

    def test_rigid_motion_and_reflection_of_concave_part(self):
        points = [[2, 3], [24, 3], [24, 7], [10, 7], [10, 16], [2, 16]]
        def move(point):
            x, y = point
            return [75.25 - y, 35.75 + x]

        corrected = compensate_closed_paths([ring(points)], 1.5)[0]["points"]
        turned = compensate_closed_paths([ring(list(map(move, points)))], 1.5)[0]["points"]
        self.assertEqual(turned, list(map(move, corrected)))
        # A reflection changes the side of travel, so it also flips the
        # compensation sign for the reflected coordinates to agree.
        reflected = [[-x, y] for x, y in points]
        shifted = compensate_closed_paths([ring(reflected)], -1.5)[0]["points"]
        self.assertEqual(shifted, [[-x, y] for x, y in corrected])

    def test_open_strokes_and_notches_are_reused_with_their_metadata(self):
        open_path = {"points": [[4, 5], [9, 5]], "closed": False}
        notch = {**open_path, "notch": True, "partNumber": 12}
        closed_notch = {**notch, "closed": True, "points": [[5, 5], [6, 5], [6, 6]]}
        source = [open_path, notch, closed_notch]
        for before, after in zip(source, compensate_closed_paths(source, 1.5)):
            self.assertIs(after, before)
        self.assertIs(compensate_closed_paths(source, 0), source)

    def test_repeated_closing_vertex_remains_explicit_without_extra_strokes(self):
        source = [[1, 1], [15, 1], [15, 12], [1, 12], [1, 1], [1, 1]]
        path, = compensate_closed_paths([ring(source)], 1.5)
        self.assertEqual(path["points"], [[2.5, 2.5], [13.5, 2.5], [13.5, 10.5], [2.5, 10.5], [2.5, 2.5]])

    def test_start_in_middle_of_edge_stays_at_the_corresponding_cut_position(self):
        source = [[25, 2], [30, 2], [30, 22], [5, 22], [5, 2]]
        path, = compensate_closed_paths([ring(source)], 1.5)
        self.assertEqual(path["points"][0], [25, 3.5])
        self.assertEqual(Polygon(path["points"]).area, 22 * 17)

    def test_invalid_coordinates_degenerate_and_intersecting_outlines_fail_with_number(self):
        open_path = {"points": [[4, 5], [9, 5]], "closed": False}
        for points in (
            [], [[1, 2], [3, 4], [5]], [[1, 2], [3, 4], [float("nan"), 5]],
            [[0, 0], [1, 0], [2, 0]], [[0, 0], [5, 5], [0, 5], [5, 0]],
        ):
            with self.subTest(points=points), self.assertRaisesRegex(PlotterError, "Контур 2"):
                compensate_closed_paths([open_path, ring(points)], 1.5)

    def test_narrow_sections_collapse_split_or_form_new_holes(self):
        rectangle = [[0, 0], [2, 0], [2, 20], [0, 20]]
        dumbbell = [[0, 0], [10, 0], [10, 4], [20, 4], [20, 0], [30, 0],
                    [30, 10], [20, 10], [20, 6], [10, 6], [10, 10], [0, 10]]
        keyhole = [[0, 0], [20, 0], [20, 9], [15, 9], [15, 5], [5, 5],
                   [5, 15], [15, 15], [15, 11], [20, 11], [20, 20], [0, 20]]
        finger = [[0, 0], [10, 0], [10, 4], [20, 4], [20, 6], [10, 6], [10, 10], [0, 10]]
        for points, left in ((rectangle, 1.5), (dumbbell, 1.5), (keyhole, -1.5), (finger, 1.5)):
            with self.subTest(points=points), self.assertRaisesRegex(PlotterError, "Контур 1"):
                compensate_closed_paths([ring(points)], left)

    def test_round_trip_accepts_shallow_steps_but_rejects_larger_ones(self):
        for offset in (-1.5, 1.5):
            for depth in (0.2, 0.3):
                edge = 20 + (-depth if offset > 0 else depth)
                source = ring([[0, 0], [20, 0], [20, 10], [edge, 10], [edge, 10.1],
                               [20, 10.1], [20, 20], [0, 20]], partNumber=3)
                with self.subTest(offset=offset, depth=depth):
                    if depth == 0.3:
                        with self.assertRaisesRegex(PlotterError, "искажает узкий участок"):
                            compensate_closed_paths([source], -offset)
                        continue
                    corrected, = compensate_closed_paths([source], -offset)
                    self.assertTrue(Polygon(corrected["points"]).equals(
                        Polygon(source["points"]).buffer(offset, join_style="mitre")))
                    self.assertEqual(corrected["partNumber"], 3)
                    self.assertNotEqual(source["points"], corrected["points"])

    def test_round_trip_accepts_outline_deviation_within_updated_limit(self):
        source = ring([[0, 0], [20, 0], [20, 10], [19.48, 10.55], [20, 11.1], [20, 20], [0, 20]])
        corrected, = compensate_closed_paths([source], -1.5)
        self.assertTrue(Polygon(corrected["points"]).equals(
            Polygon(source["points"]).buffer(1.5, join_style="mitre")))

    def test_round_trip_rejects_a_deep_slot_running_close_to_an_edge(self):
        source = ring([[0, 0], [100, 0], [100, 100], [0.04, 100], [0.04, 20],
                       [0.02, 20], [0.02, 100], [0, 100]])
        with self.assertRaisesRegex(PlotterError, "искажает узкий участок"):
            compensate_closed_paths([source], -1.5)

    def test_point_budget_is_cumulative_and_nonfinite_distances_are_rejected(self):
        square = ring([[1, 1], [9, 1], [9, 9], [1, 9]])
        with patch("knife_compensation.MAX_POINTS", 7), self.assertRaisesRegex(PlotterError, "Контур 2"):
            compensate_closed_paths([square, square], 1)
        for distance in (float("inf"), float("nan"), True):
            with self.subTest(distance=distance), self.assertRaises(PlotterError):
                compensate_closed_paths([square], distance)


class PerimeterDirectionTests(unittest.TestCase):
    def test_opposed_segments_forming_a_ring_must_be_repaired_before_cutting(self):
        paths = [
            {"points": [[0, 0], [83, 0], [83, 83]], "layer": "0", "closed": False},
            {"points": [[0, 0], [0, 83], [83, 83]], "layer": "0", "closed": False},
        ]
        with self.assertRaisesRegex(PlotterError, "Контур 1.+редакторе 2D"):
            validate_perimeter_directions(paths)
        from cad import repair_closed_contours
        repaired = repair_closed_contours(paths).paths
        self.assertTrue(repaired[0]["closed"])
        validate_perimeter_directions(repaired)

    def test_perimeter_gaps_and_ambiguous_duplicate_boundaries_are_detected(self):
        first = {"points": [[0, 0], [20, 0], [20, 20]], "closed": False}
        second = {"points": [[.013, 0], [0, 20], [20.008, 20]], "closed": False}
        with self.assertRaisesRegex(PlotterError, "Периметр|периметр"):
            validate_perimeter_directions([first, second])
        almost_closed = {"points": [[0, 0], [20, 0], [20, 20], [0, 20], [0, .012]], "closed": False}
        with self.assertRaisesRegex(PlotterError, "Контур 1"):
            validate_perimeter_directions([almost_closed])
        exact = {**second, "points": [[0, 0], [0, 20], [20, 20]]}
        with self.assertRaisesRegex(PlotterError, "Контур 1"):
            validate_perimeter_directions([first, exact, exact.copy()])

    def test_identified_external_fragments_including_different_layers_are_guarded(self):
        first = {"points": [[2, 5], [30, 5]], "partNumber": 6, "closed": False}
        second = {"points": [[30.01, 5], [30, 20]], "partNumber": 6, "closed": False, "layer": "other"}
        with self.assertRaisesRegex(PlotterError, "Контур 1"):
            validate_perimeter_directions([first, second])
        validate_perimeter_directions([first, {**second, "partNumber": 8}])
        validate_perimeter_directions([first, {**second, "points": [[12, 15], [28, 15]]}])

    def test_open_artwork_internal_strokes_and_explicit_notches_remain_available(self):
        outline = ring([[0, 0], [90, 0], [90, 80], [0, 80]], partNumber=5)
        a = {"points": [[5, 10], [25, 10]], "partNumber": 5, "closed": False}
        b = {**a, "points": [[25, 10], [25, 27]]}
        notch = {**a, "points": [[5, 10], [5, 2]], "notch": True}
        validate_perimeter_directions([outline, a, b, notch])
        validate_perimeter_directions([a, notch])
        validate_perimeter_directions([{**a, "partNumber": None}, {**b, "partNumber": None}])


if __name__ == "__main__":
    unittest.main()
