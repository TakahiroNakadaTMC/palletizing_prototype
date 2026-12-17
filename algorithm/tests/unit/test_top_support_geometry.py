"""Self-contained geometry tests for the migrated top-support helper."""

import unittest

from palletizing.top_support import TopSurface, evaluate_top_support


def surface(bounds, top=100.0, order=1, bottom=0.0):
    return TopSurface(order, "GEOMETRY_FIXTURE", bounds, bottom, top)


class TopSupportGeometryTests(unittest.TestCase):
    def evaluate(self, surfaces, max_x_span=800.0, max_y_span=800.0):
        return evaluate_top_support(surfaces, 1200.0, 1000.0,
                                    max_x_span, max_y_span)

    def test_four_corner_support_is_valid_without_center_contact(self):
        rectangles = ((200, 100, 400, 300), (800, 100, 1000, 300),
                      (200, 700, 400, 900), (800, 700, 1000, 900))
        result = self.evaluate([surface(rect, order=i + 1)
                                for i, rect in enumerate(rectangles)])
        self.assertTrue(result["is_valid"], result["violations"])
        self.assertEqual(result["corners_supported"], [True] * 4)
        self.assertFalse(result["center_supported"])

    def test_center_only_contact_does_not_meet_support_requirements(self):
        result = self.evaluate([surface((500, 400, 700, 600))])
        self.assertFalse(result["is_valid"])
        self.assertTrue(result["center_supported"])
        self.assertTrue(result["violations"])

    def test_same_height_tolerance_includes_three_mm_not_three_point_zero_one(self):
        rectangles = ((200, 100, 400, 300), (800, 100, 1000, 300),
                      (200, 700, 400, 900), (800, 700, 1000, 900))
        at_limit = [surface(rect, top=100.0 if i else 97.0, order=i + 1)
                    for i, rect in enumerate(rectangles)]
        beyond_limit = [surface(rect, top=100.0 if i else 96.99, order=i + 1)
                        for i, rect in enumerate(rectangles)]
        self.assertTrue(self.evaluate(at_limit)["is_valid"])
        self.assertFalse(self.evaluate(beyond_limit)["is_valid"])

    def test_hull_area_ratio_boundary_is_inclusive_at_sixty_seven_percent(self):
        outcomes = []
        for height in (669.99, 670.0, 670.01):
            y0, y1 = 500.0 - height / 2.0, 500.0 + height / 2.0
            rectangles = ((100, y0, 250, y0 + 150), (950, y0, 1100, y0 + 150),
                          (100, y1 - 150, 250, y1), (950, y1 - 150, 1100, y1))
            result = evaluate_top_support(
                [surface(rect, order=i + 1) for i, rect in enumerate(rectangles)],
                1200.0, 1000.0, 1000.0, 1000.0)
            outcomes.append(result["is_valid"])
            self.assertAlmostEqual(result["support_area_ratio"], height / 1000.0)
        self.assertEqual(outcomes, [False, True, True])


if __name__ == "__main__":
    unittest.main()
