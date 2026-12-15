import json
import math
import os
import tempfile
import unittest
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from algorithm_programmer.cli import resolve_box_specs
from algorithm_programmer.models import BoxSpec, PalletSpec, PlacedBox
from algorithm_programmer.palletizer import Palletizer
from box_research.catalog_store import load_catalog
from supervisor.validate import (
    EPS,
    PalletizeValidator,
    get_footprint_bounds,
    normalize_result_coordinates,
    resolve_pallet_dims,
)


class PalletCaseBuilderMixin:
    """結果JSONを組み立て、一時ファイル経由で validate_case を呼び出す共通ヘルパー。"""

    @classmethod
    def setUpClass(cls):
        catalog, _ = load_catalog(Path(__file__).resolve().parent.parent)
        cls.box_db = catalog["models"]
        cls.lid_db = catalog["lids"]
        cls.validator = PalletizeValidator(cls.box_db, cls.lid_db)
        cls.no_lid_id = next(lid_id for lid_id, lid in cls.lid_db.items() if lid.get("type") == "NONE")

    def build_box(self, spec):
        master = self.box_db[spec["box_id"]]
        rotation = spec.get("rotation", 0)
        lid_id = spec.get("lid_id", self.no_lid_id)
        lid = self.lid_db[lid_id]
        body_width, body_length = (
            (master["width"], master["length"])
            if rotation == 0 else (master["length"], master["width"])
        )
        body_width = spec.get("body_width", body_width)
        body_length = spec.get("body_length", body_length)
        lid_width, lid_length = (
            (lid["width"], lid["length"])
            if rotation == 0 else (lid["length"], lid["width"])
        )
        return {
            "order": spec.get("order", 1),
            "box_id": spec["box_id"],
            "position": {"x": spec["x"], "y": spec["y"], "z": spec.get("z", 0.0)},
            "dimensions": {
                "width": body_width,
                "length": body_length,
                "height": master["height"] + lid["thickness"]
            },
            "rotation": rotation,
            "fitting_depth": master["fitting_depth"],
            "lid_id": lid_id,
            "lid_thickness": lid["thickness"],
            "lid_dimensions": {"width": lid_width, "length": lid_length},
            "lid_fit_type": lid["fit_type"]
        }

    def validate_boxes(self, box_specs, pallet=None, extra_pallet=None, omit_pallet=False):
        boxes = []
        for order, spec in enumerate(box_specs, start=1):
            spec = dict(spec)
            spec.setdefault("order", order)
            boxes.append(self.build_box(spec))

        data = {"test_name": "case", "boxes": boxes}
        if not omit_pallet:
            pallet_data = dict(pallet) if pallet is not None else {"length": 1200.0, "width": 1000.0}
            if extra_pallet:
                pallet_data.update(extra_pallet)
            data["pallet"] = pallet_data

        return self.validator._validate_geometry(data)

class CenteredSupportValidationTests(PalletCaseBuilderMixin, unittest.TestCase):
    def test_centered_support_rectangle_is_recomputed_from_boxes(self):
        boxes = []
        positions = ((46.5, 12.5, 0), (415.5, 12.5, 0), (784.5, 12.5, 0),
                     (-6, 618.5, 90), (600, 618.5, 90))
        for index, (x, y, rotation) in enumerate(positions, 1):
            box = self.build_box({"box_id": "サンボックス#22G", "x": x, "y": y,
                                  "rotation": rotation, "order": index,
                                  "lid_id": "サンボックス#22Bフタ"})
            box["position"]["z"] = box["dimensions"]["height"]
            box["layer_index"] = 0
            box["supported_by"] = []
            boxes.append(box)
        data = {"test_name": "centered_support",
                "coordinate_reference": "combined_footprint_min_xy_top_z",
                "pallet": {"length": 1200, "width": 1000, "height": 130,
                           "max_x_span": 1212, "max_y_span": 975, "max_height": 777},
                "boxes": boxes, "summary": {"is_valid": False}}
        report = self.validator.validate_geometry_data(data)
        self.assertTrue(report["is_pass"], report["violations"])
        self.assertEqual(report["top_support"]["centered_rectangle"],
                         [46.5, 12.5, 1153.5, 987.5])
        self.assertTrue(report["warnings"])

    def test_missing_corner_centroid_boundary_is_recomputed_from_boxes(self):
        lower = BoxSpec("LOWER", "LOWER", "TP", 1005, 1005, 50, 0, 0)
        for axis in (0, 1):
            for offset, valid in ((167.49, True), (167.5, False), (167.51, False)):
                with self.subTest(axis=axis, offset=offset):
                    width, length = (700, 1000) if axis == 0 else (1000, 700)
                    upper = BoxSpec("UPPER", "UPPER", "TP", width, length, 50, 0, 0)
                    center = [600.0, 600.0]
                    center[axis] += offset
                    boxes = [
                        PlacedBox(1, lower.id, 97.5, 97.5, 0, 1005, 1005, 50, 0, 0, 0),
                        PlacedBox(2, upper.id, center[0] - width / 2, center[1] - length / 2,
                                  50, width, length, 50, 0, 0, 0),
                    ]
                    data = {
                        "coordinate_reference": "combined_footprint_min_xy_top_z",
                        "pallet": {"length": 1200, "width": 1200, "height": 130,
                                   "max_x_span": 1005, "max_y_span": 1005, "max_height": 100},
                        "boxes": [box.to_dict() for box in boxes],
                        "summary": {"is_valid": not valid},
                    }
                    validator = PalletizeValidator(
                        {lower.id: asdict(lower), upper.id: asdict(upper)},
                        {"": {"type": "NONE", "fit_type": "なし"}},
                    )
                    report = validator.validate_geometry_data(data)
                    # The synthetic stack isolates upper-pallet support, not all stacking rules.
                    support = report["top_support"]
                    self.assertFalse(all(support["corners_supported"]))
                    self.assertAlmostEqual(support["centroid_offset_mm"][axis], offset)
                    self.assertEqual(support["is_valid"], valid)
                    self.assertEqual(any("one-sixth" in v for v in report["violations"]), not valid)


class FittingHeightValidationTests(unittest.TestCase):
    def test_multiple_supports_keep_existing_height_tolerance(self):
        lower = BoxSpec("LOWER", "LOWER", "TP", 500, 1000, 100, 10, 0)
        lower_short = replace(lower, id="SHORT", height=99.2)
        upper = replace(lower, id="UPPER", width=1000)
        specs = {box.id: asdict(box) for box in (lower, lower_short, upper)}
        boxes = [
            PlacedBox(1, lower.id, 0, 0, 0, 500, 1000, 100, 10, 0, 0),
            PlacedBox(2, lower_short.id, 500, 0, 0, 500, 1000, 99.2, 10, 0, 0),
            PlacedBox(3, upper.id, 0, 0, 90, 1000, 1000, 100, 10, 0, 0,
                      layer_index=1, supported_by=[1, 2]),
        ]
        data = {"test_name": "multiple_fitting_supports",
                "coordinate_reference": "combined_footprint_min_xy_top_z",
                "pallet": asdict(PalletSpec(length=1000, width=1000, height=130,
                                             max_x_span=1000, max_y_span=1000, max_height=500)),
                "boxes": [box.to_dict() for box in boxes]}
        validator = PalletizeValidator(specs, {"": {"type": "NONE", "fit_type": "なし"}})
        report = validator.validate_geometry_data(data)
        self.assertTrue(report["is_pass"], report["violations"])
        data["boxes"][2]["position"]["z"] += 0.5
        report = validator.validate_geometry_data(data)
        self.assertTrue(any("嵌合高さ" in text for text in report["violations"]),
                        report["violations"])


class PalletDimensionValidationTests(PalletCaseBuilderMixin, unittest.TestCase):
    """新パレット6項目 (length/width/height/max_x_span/max_y_span/max_height) の検証。

    下限(旧800mm)・軸別オーバーハング上限・670mm例外・旧 max_small_edge_overhang_mm は
    すべて廃止された。各上限は inclusive (境界値そのものは合格)。
    """

    def test_resolve_pallet_dims_uses_six_defaults_when_omitted(self):
        violations = []
        resolved = resolve_pallet_dims({}, violations)
        self.assertEqual(violations, [])
        self.assertEqual(resolved, {
            "length": 1200.0, "width": 1000.0, "height": 130.0,
            "max_x_span": 1360.0, "max_y_span": 1100.0, "max_height": 1200.0
        })

    def test_resolve_pallet_dims_accepts_none_and_missing_pallet(self):
        violations = []
        resolved = resolve_pallet_dims(None, violations)
        self.assertEqual(violations, [])
        self.assertEqual(resolved["max_height"], 1200.0)

    def test_resolve_pallet_dims_rejects_non_dict_pallet(self):
        violations = []
        resolved = resolve_pallet_dims("bad", violations)
        self.assertTrue(any("オブジェクト形式" in v for v in violations))
        self.assertEqual(resolved["length"], 1200.0)

    def test_retired_keys_are_ignored_without_errors(self):
        violations = []
        resolved = resolve_pallet_dims({
            "min_x_span": 800.0, "min_y_span": 800.0,
            "max_overhang_x_mm": -5.0, "max_overhang_y_mm": "bad",
            "max_small_edge_overhang_mm": 30.0
        }, violations)
        self.assertEqual(violations, [])
        self.assertEqual(resolved, {
            "length": 1200.0, "width": 1000.0, "height": 130.0,
            "max_x_span": 1360.0, "max_y_span": 1100.0, "max_height": 1200.0
        })

    def test_invalid_dimension_values_are_reported_explicitly_and_fallback_applied(self):
        for field in ("length", "width", "height", "max_x_span", "max_y_span", "max_height"):
            for bad_value in (0, -1, float("nan"), float("inf"), "bad", True):
                with self.subTest(field=field, value=bad_value):
                    violations = []
                    resolved = resolve_pallet_dims({field: bad_value}, violations)
                    self.assertTrue(
                        any(f"pallet.{field}" in v for v in violations),
                        f"expected explicit violation for {field}={bad_value!r}: {violations}"
                    )
                    # 無効値は既定値へフォールバックするが、検証は常に明示的に報告される
                    # (サイレントフォールバックではない)
                    default_map = {
                        "length": 1200.0, "width": 1000.0, "height": 130.0,
                        "max_x_span": 1360.0, "max_y_span": 1100.0, "max_height": 1200.0
                    }
                    if field not in ("length", "width"):
                        self.assertEqual(resolved[field], default_map[field])

    def test_max_y_span_cannot_exceed_max_x_span(self):
        violations = []
        resolve_pallet_dims({"max_x_span": 900.0, "max_y_span": 1000.0}, violations)
        self.assertTrue(any("max_x_span" in v and "max_y_span" in v for v in violations))

    def test_length_width_swap_is_preserved(self):
        violations = []
        resolved = resolve_pallet_dims({"length": 900.0, "width": 1100.0}, violations)
        self.assertEqual((resolved["length"], resolved["width"]), (1100.0, 900.0))
        self.assertEqual(violations, [])

class PalletBoundaryIntegrationTests(PalletCaseBuilderMixin, unittest.TestCase):
    """validate_case 全体を通した、境界値(inclusive)・下限なし・空結果の検証。"""

    def test_default_pallet_centered_small_box_fails_only_upper_support(self):
        result = self.validate_boxes(
            [{"box_id": "TP331", "x": 432.5, "y": 332.5}], omit_pallet=True
        )
        self.assertEqual(result["violations"], result["top_support"]["violations"])
        self.assertTrue(any("area ratio" in v for v in result["violations"]))
        self.assertTrue(any("multiple outer corners" in v for v in result["violations"]))

    def test_long_side_span_boundary_is_inclusive(self):
        at_limit = self.validate_boxes(
            [{"box_id": "TP331", "x": 432.5, "y": 332.5}],
            extra_pallet={"max_x_span": 335.0, "max_y_span": 335.0}
        )
        over_limit = self.validate_boxes(
            [{"box_id": "TP331", "x": 432.5, "y": 332.5}],
            extra_pallet={"max_x_span": 334.99, "max_y_span": 334.99}
        )
        self.assertEqual(at_limit["violations"], at_limit["top_support"]["violations"])
        self.assertTrue(any("長辺荷姿スパン超過" in v for v in over_limit["violations"]))

    def test_short_side_span_boundary_is_inclusive(self):
        at_limit = self.validate_boxes(
            [{"box_id": "TP331", "x": 432.5, "y": 332.5}],
            extra_pallet={"max_y_span": 335.0}
        )
        over_limit = self.validate_boxes(
            [{"box_id": "TP331", "x": 432.5, "y": 332.5}],
            extra_pallet={"max_y_span": 334.99}
        )
        self.assertEqual(at_limit["violations"], at_limit["top_support"]["violations"])
        self.assertTrue(any("短辺荷姿スパン超過" in v for v in over_limit["violations"]))

    def test_max_height_boundary_is_inclusive(self):
        at_limit = self.validate_boxes(
            [{"box_id": "TP331", "x": 432.5, "y": 332.5}],
            extra_pallet={"max_height": 102.5}
        )
        over_limit = self.validate_boxes(
            [{"box_id": "TP331", "x": 432.5, "y": 332.5}],
            extra_pallet={"max_height": 102.49}
        )
        self.assertEqual(at_limit["violations"], at_limit["top_support"]["violations"])
        self.assertTrue(any("最大積載高さ超過" in v for v in over_limit["violations"]))

    def test_case_specific_max_height_is_authoritative_no_fixed_1200_cap(self):
        # 旧実装の固定1200mmキャップは廃止。ケースごとの pallet.max_height が常に権威値。
        result = self.validate_boxes(
            [{"box_id": "TP331", "x": 432.5, "y": 332.5, "z": 0.0}],
            extra_pallet={"max_height": 5000.0}
        )
        self.assertEqual(result["violations"], result["top_support"]["violations"])
        exceeding_default_only = self.validate_boxes(
            [{"box_id": "TP331", "x": 432.5, "y": 332.5, "z": 1150.0}],
            extra_pallet={"max_height": 5000.0}
        )
        # z=1150 + height(102.5) = 1252.5 > 旧固定1200mmだが、max_height=5000なので合格
        self.assertFalse(any("最大積載高さ超過" in v for v in exceeding_default_only["violations"]))

    def test_no_minimum_span_small_single_box_passes(self):
        result = self.validate_boxes([{
            "box_id": "TP331", "x": 575.0, "y": 475.0,
            "body_width": 50.0, "body_length": 50.0
        }])
        self.assertEqual(result["x_span"], 50.0)
        self.assertEqual(result["y_span"], 50.0)
        self.assertFalse(any("不足" in v for v in result["violations"]))

    def test_empty_boxes_still_reports_pallet_dimension_errors_without_keyerror(self):
        result = self.validate_boxes([], extra_pallet={"max_height": -1.0})
        self.assertFalse(result["is_pass"])
        self.assertEqual(result["total_boxes"], 0)
        self.assertEqual(result["x_span"], 0.0)
        self.assertEqual(result["y_span"], 0.0)
        self.assertEqual(result["max_z"], 0.0)
        self.assertEqual(result["vol_eff"], 0.0)
        self.assertIn("overhang_mm", result)
        self.assertTrue(any("配置箱数が0です" in v for v in result["violations"]))
        self.assertTrue(any("pallet.max_height" in v for v in result["violations"]))

    def test_missing_result_file_does_not_raise(self):
        result = self.validator.validate_case(
            os.path.join(tempfile.gettempdir(), "does-not-exist-supervisor-validate.json")
        )
        self.assertFalse(result["is_pass"])
        self.assertEqual(result["total_boxes"], 0)

class OverhangInformationalWarningTests(PalletCaseBuilderMixin, unittest.TestCase):
    """オーバーハングは合否に影響しない参考情報。overhang_mm (left/right/front/back) と
    warnings に記録されるのみで、violations には現れない。
    """

    def test_overhang_is_warning_not_violation(self):
        result = self.validate_boxes([{"box_id": "TP331", "x": -16.0, "y": 300.0}])

        self.assertFalse(any("オーバーハング" in v for v in result["violations"]))
        self.assertEqual(result["overhang_mm"], {"left": 16.0, "right": 0.0, "front": 0.0, "back": 0.0})
        self.assertTrue(any("はみ出し" in w for w in result["warnings"]))

    def test_fully_inside_pallet_has_zero_overhang_and_no_warning(self):
        result = self.validate_boxes([{"box_id": "TP331", "x": 432.5, "y": 332.5}])

        self.assertEqual(result["overhang_mm"], {"left": 0.0, "right": 0.0, "front": 0.0, "back": 0.0})
        self.assertEqual(result["warnings"], [])

    def test_right_and_back_overhang_are_measured_independently(self):
        result = self.validate_boxes([{"box_id": "TP331", "x": 900.0, "y": 700.0}])

        # x: min=900,max=1235 -> right = 1235-1200 = 35 ; y: min=700,max=1035 -> back = 1035-1000=35
        self.assertEqual(result["overhang_mm"], {"left": 0.0, "right": 35.0, "front": 0.0, "back": 35.0})

    def test_external_lid_combined_footprint_is_used_for_overhang(self):
        # 箱本体のみなら上限内(16mm)だが、蓋込み外形では超過(20.5mm)する
        result = self.validate_boxes([{
            "box_id": "TP331", "x": -16.0, "y": 300.0,
            "lid_id": "サンボックス330フタ"
        }])

        self.assertGreater(result["overhang_mm"]["left"], 16.0)

    def test_old_retired_overhang_keys_do_not_affect_warning_or_violations(self):
        with_retired = self.validate_boxes(
            [{"box_id": "TP331", "x": -16.0, "y": 300.0}],
            extra_pallet={"max_overhang_x_mm": 0.0, "max_small_edge_overhang_mm": 5.0}
        )
        without_retired = self.validate_boxes([{"box_id": "TP331", "x": -16.0, "y": 300.0}])

        self.assertEqual(with_retired["overhang_mm"], without_retired["overhang_mm"])
        self.assertEqual(with_retired["violations"], without_retired["violations"])


class PalletBottomSupportTests(PalletCaseBuilderMixin, unittest.TestCase):
    """85%底面支持率は、パレット直置き分も箱本体底面とパレット矩形(原点0,0〜
    length×width)との実交差面積で判定する。
    """

    def test_support_math_matches_engine_formula_at_exact_85_percent_boundary(self):
        from supervisor.validate import get_intersection_area, MIN_SUPPORT_RATIO, SUPPORT_RATIO_TOLERANCE

        # engine._support_ratio(0, 0, 1000, 850, 0, 0, []) と同一の数値例
        area = get_intersection_area(0.0, 0.0, 1000.0, 850.0, 0.0, 0.0, 850.0, 850.0)
        ratio = area / (1000.0 * 850.0)
        self.assertAlmostEqual(ratio, 0.85)
        self.assertGreaterEqual(ratio, MIN_SUPPORT_RATIO - SUPPORT_RATIO_TOLERANCE)

    def test_box_mostly_outside_small_pallet_fails_support_ratio(self):
        # TP331(335x335) をパレット(167.5x167.5)の角に直置き -> 支持率25%
        result = self.validate_boxes(
            [{"box_id": "TP331", "x": 0.0, "y": 0.0}],
            pallet={"length": 167.5, "width": 167.5}
        )
        self.assertTrue(any("支持面積不足" in v for v in result["violations"]))

    def test_box_fully_within_pallet_at_origin_passes_support_ratio(self):
        result = self.validate_boxes(
            [{"box_id": "TP331", "x": 0.0, "y": 0.0}],
            pallet={"length": 335.0, "width": 335.0}
        )
        self.assertFalse(any("支持面積不足" in v or "空中浮遊" in v for v in result["violations"]))

    def test_box_entirely_off_pallet_is_floating(self):
        result = self.validate_boxes(
            [{"box_id": "TP331", "x": 10000.0, "y": 10000.0}],
            pallet={"length": 335.0, "width": 335.0}
        )
        self.assertTrue(any("空中浮遊エラー" in v for v in result["violations"]))

class CoordinateReferenceAndCenteringTests(PalletCaseBuilderMixin, unittest.TestCase):
    def test_off_center_load_is_rejected(self):
        result = self.validate_boxes([{"box_id": "TP362", "x": 0.0, "y": 100.0}])

        self.assertTrue(any("荷姿センタリング違反" in v for v in result["violations"]))

    def test_new_position_reference_normalizes_xy_and_top_z(self):
        data = {
            "coordinate_reference": "combined_footprint_min_xy_top_z",
            "boxes": [{
                "position": {"x": 10.0, "y": 20.0, "z": 120.0},
                "dimensions": {"width": 100.0, "length": 200.0, "height": 120.0},
                "lid_dimensions": {"width": 140.0, "length": 220.0},
                "lid_fit_type": "外嵌め"
            }]
        }

        normalized = normalize_result_coordinates(data)
        box = normalized["boxes"][0]

        self.assertEqual(box["position"], {"x": 30.0, "y": 30.0, "z": 0.0})
        self.assertEqual(get_footprint_bounds(box), (10.0, 20.0, 150.0, 240.0))
        self.assertEqual(data["boxes"][0]["position"]["z"], 120.0)

    def test_legacy_position_reference_is_left_unchanged(self):
        data = {"boxes": [{"position": {"x": 10.0, "y": 20.0, "z": 30.0}}]}

        normalized = normalize_result_coordinates(data)

        self.assertIs(normalized, data)
        self.assertEqual(normalized["boxes"][0]["position"]["z"], 30.0)


class ExternalLidColumnStackTests(PalletCaseBuilderMixin, unittest.TestCase):
    def _stacked_z(self, lower_box_id: str, upper_box_id: str, lid_id: str) -> float:
        lower = self.build_box({"box_id": lower_box_id, "x": 0.0, "y": 0.0, "z": 0.0, "lid_id": lid_id})
        return lower["dimensions"]["height"] - self.box_db[upper_box_id]["fitting_depth"]

    def test_external_lid_tp_column_allows_different_box_ids(self):
        z = self._stacked_z("TP331", "TP331.5", "サンボックス330フタ")
        result = self.validate_boxes([
            {"box_id": "TP331", "x": 428.0, "y": 328.0,
             "lid_id": "サンボックス330フタ"},
            {"box_id": "TP331.5", "x": 428.0, "y": 328.0, "z": z,
             "lid_id": "サンボックス330フタ"}
        ])

        self.assertFalse(any("コラム積み条件違反" in v for v in result["violations"]))
        self.assertFalse(any("互換性がありません" in v for v in result["violations"]))

    def test_external_lid_tp_column_rejects_different_lid(self):
        z = self._stacked_z("TP331", "TP332", "サンボックス330フタ")
        result = self.validate_boxes([
            {"box_id": "TP331", "x": 428.0, "y": 328.0,
             "lid_id": "サンボックス330フタ"},
            {"box_id": "TP332", "x": 428.0, "y": 328.0, "z": z,
             "lid_id": "TP330フタ"}
        ])

        self.assertTrue(any("コラム積み条件違反" in v for v in result["violations"]))

    def test_external_lid_tp_column_rejects_offset_positions(self):
        z = self._stacked_z("TP331", "TP331.5", "サンボックス330フタ")
        result = self.validate_boxes([
            {"box_id": "TP331", "x": 428.0, "y": 328.0,
             "lid_id": "サンボックス330フタ"},
            {"box_id": "TP331.5", "x": 428.02, "y": 328.0, "z": z,
             "lid_id": "サンボックス330フタ"}
        ])

        self.assertTrue(any("コラム積み条件違反" in v for v in result["violations"]))

    def test_palletizer_stacks_different_tp_ids_with_the_same_external_lid(self):
        box_db = dict(self.box_db)
        upper_id = "TEST_UPPER"
        # Isolate lid compatibility from mixed-layer fitting-depth selection.
        box_db[upper_id] = dict(self.box_db["TP331.5"], id=upper_id,
                                fitting_depth=self.box_db["TP331"]["fitting_depth"])
        box_list = [
            {"box_id": "TP331", "count": 9, "lid_id": "サンボックス330フタ"},
            {"box_id": upper_id, "count": 9, "lid_id": "サンボックス330フタ"},
        ]
        box_specs, box_list = resolve_box_specs(box_list, box_db, self.lid_db)
        palletizer = Palletizer(box_specs, PalletSpec())
        result = palletizer.run("external_lid_tp_column", box_list)

        result_data = result.to_dict()
        self.assertEqual(result_data["coordinate_reference"],
                         "combined_footprint_min_xy_top_z")
        for placed_box, result_box in zip(result.boxes, result_data["boxes"]):
            self.assertAlmostEqual(result_box["position"]["x"], placed_box.footprint_min_x)
            self.assertAlmostEqual(result_box["position"]["y"], placed_box.footprint_min_y)
            self.assertAlmostEqual(result_box["position"]["z"], placed_box.top_z)

        bottom_boxes = [box for box in result.boxes if box.box_id == "TP331"]
        upper_boxes = [box for box in result.boxes if box.box_id == upper_id and box.z > 0.0]
        self.assertEqual(len(bottom_boxes), 9)
        self.assertEqual(len(upper_boxes), 9)
        for upper in upper_boxes:
            self.assertTrue(any(
                abs(lower.footprint_min_x - upper.footprint_min_x) <= 0.01
                and abs(lower.footprint_min_y - upper.footprint_min_y) <= 0.01
                and abs(lower.max_x - upper.max_x) <= 0.01
                and abs(lower.max_y - upper.max_y) <= 0.01
                for lower in bottom_boxes
            ))
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as output:
            json.dump(result.to_dict(), output)
            result_path = output.name
        try:
            payload = json.loads(Path(result_path).read_text(encoding="utf-8"))
            validation = PalletizeValidator(box_db, self.lid_db)._validate_geometry(payload)
        finally:
            os.unlink(result_path)
        self.assertTrue(validation["is_pass"], validation["violations"])

    def test_palletizer_does_not_stack_external_lid_tp_on_a_different_lid(self):
        first_lid = "サンボックス330フタ"
        second_lid = "テスト用別外蓋"
        box_db = dict(self.box_db)
        box_db["TP331"] = dict(self.box_db["TP331"],
                               compatible_lids=self.box_db["TP331"]["compatible_lids"] + [second_lid])
        lid_db = dict(self.lid_db)
        lid_db[second_lid] = dict(self.lid_db[first_lid], id=second_lid)
        box_list = [
            {"box_id": "TP331", "count": 2, "lid_id": first_lid},
            {"box_id": "TP331", "count": 2, "lid_id": second_lid},
        ]
        box_specs, box_list = resolve_box_specs(box_list, box_db, lid_db)
        palletizer = Palletizer(box_specs, PalletSpec())
        result = palletizer.run("external_lid_tp_different_lids", box_list)

        self.assertEqual({box.lid_id for box in result.boxes}, {first_lid, second_lid})
        lower = next(box for box in result.boxes if box.lid_id == first_lid)
        upper = replace(lower, z=lower.top_z - lower.fitting_depth)
        self.assertTrue(palletizer._column_stack_is_allowed(
            box_specs[("TP331", first_lid)], upper, [lower]))
        upper.lid_id = second_lid
        self.assertFalse(palletizer._column_stack_is_allowed(
            box_specs[("TP331", second_lid)], upper, [lower]))

class MixedLayerSearchTests(unittest.TestCase):
    """行探索の組み合わせ回帰テスト。旧 max_overhang_y_mm 由来のエンベロープ計算は
    廃止され、_determine_mixed_envelope は pallet.max_x_span / max_y_span を
    そのまま返す (inclusive、ケースごとの上限がそのまま探索幅になる)。
    """

    @classmethod
    def setUpClass(cls):
        catalog, _ = load_catalog(Path(__file__).resolve().parent.parent)
        cls.box_db = catalog["models"]
        cls.lid_db = catalog["lids"]
        no_lid_id = next(key for key, row in cls.lid_db.items() if row.get("type") == "NONE")
        cls.testcase = {
            "name": "mixed_fixture",
            "pallet": {"max_x_span": 1360.0, "max_y_span": 1100.0, "max_height": 1200.0},
            "box_list": [
                {"box_id": "TP331", "count": 18, "lid_id": no_lid_id},
                {"box_id": "TP341", "count": 18, "lid_id": no_lid_id},
            ],
        }
        cls.validator = PalletizeValidator(cls.box_db, cls.lid_db)

    def make_engine_and_pool(self, max_y_span=None):
        """独立行探索テスト専用フィクスチャで、max_y_span差分だけを評価する。"""
        pallet_spec = PalletSpec.from_dict(self.testcase["pallet"])
        if max_y_span is not None:
            pallet_spec.max_y_span = max_y_span
        box_specs, box_list = resolve_box_specs(
            self.testcase["box_list"], self.box_db, self.lid_db
        )
        engine = Palletizer(box_specs, pallet_spec)
        pool = []
        for entry in box_list:
            spec = box_specs[(entry["box_id"], entry["lid_id"])]
            pool.extend([spec] * entry["count"])
        return engine, pool

    def test_mixed_depth_combination_is_retained(self):
        engine, pool = self.make_engine_and_pool()
        envelope = engine._determine_mixed_envelope(pool)
        self.assertEqual(envelope["y_span"], engine.pallet.max_y_span)
        self.assertGreater(envelope["y_span"], 0)
        layer_pool = [box for box in pool if box.height + box.lid_thickness > 0]
        candidates = engine._mixed_layer_candidates(layer_pool, 0.0, 0, [], envelope)
        self.assertTrue(candidates)
        for boxes, _ in candidates:
            span_y = max(box.max_y for box in boxes) - min(box.footprint_min_y for box in boxes)
            self.assertLessEqual(span_y, envelope["y_span"] + EPS)

    def test_mixed_envelope_is_the_case_max_span_directly(self):
        """_determine_mixed_envelope は pallet.max_x_span / max_y_span をそのまま
        返す(ケースごとの上限がそのまま探索幅になる。旧オーバーハング由来の
        1040mm相当の計算式は存在しない)。
        """
        engine, pool = self.make_engine_and_pool(max_y_span=1040.0)
        envelope = engine._determine_mixed_envelope(pool)
        self.assertEqual(envelope["y_span"], 1040.0)
        self.assertEqual(envelope["x_span"], engine.pallet.max_x_span)

        layer_pool = [box for box in pool if box.height + box.lid_thickness > 0]
        candidates = engine._mixed_layer_candidates(layer_pool, 0.0, 0, [], envelope)
        spans = [
            max(box.max_y for box in boxes) - min(box.footprint_min_y for box in boxes)
            for boxes, _ in candidates
        ]
        self.assertTrue(all(span <= envelope["y_span"] + EPS for span in spans))

        # max_y_spanを厳しく絞ると、同じ幅の組み合わせ候補は生成されなくなる
        engine.pallet.max_y_span = 1000.0
        strict_envelope = engine._determine_mixed_envelope(pool)
        self.assertAlmostEqual(strict_envelope["y_span"], 1000.0)
        strict_candidates = engine._mixed_layer_candidates(layer_pool, 0.0, 0, [], strict_envelope)
        strict_spans = [
            max(box.max_y for box in boxes) - min(box.footprint_min_y for box in boxes)
            for boxes, _ in strict_candidates
        ]
        self.assertTrue(all(span <= strict_envelope["y_span"] + EPS for span in strict_spans))
        self.assertTrue(all(span <= strict_envelope["y_span"] + EPS for span in strict_spans))

    def test_candidate_limit_inventory_and_input_are_preserved(self):
        from algorithm_programmer.palletizer import MIXED_LAYER_SEARCH_WIDTH
        engine, pool = self.make_engine_and_pool()
        layer_pool = [box for box in pool if box.height + box.lid_thickness > 0]
        original_specs = [dict(box.__dict__) for box in layer_pool]
        original_counts = Counter(box.pool_key for box in layer_pool)
        candidates = engine._mixed_layer_candidates(
            layer_pool, 0.0, 0, [], engine._determine_mixed_envelope(pool)
        )
        self.assertLessEqual(len(candidates), MIXED_LAYER_SEARCH_WIDTH)
        for boxes, remaining in candidates:
            counts = Counter((box.box_id, box.lid_id) for box in boxes)
            counts.update(box.pool_key for box in remaining)
            self.assertEqual(counts, original_counts)
        self.assertEqual([dict(box.__dict__) for box in layer_pool], original_specs)

    def test_tighter_depth_limit_is_respected(self):
        engine, pool = self.make_engine_and_pool()
        engine.pallet.max_y_span = 1034.0
        envelope = engine._determine_mixed_envelope(pool)
        layer_pool = [box for box in pool if box.height + box.lid_thickness > 0]
        candidates = engine._mixed_layer_candidates(layer_pool, 0.0, 0, [], envelope)
        self.assertTrue(candidates)
        for boxes, _ in candidates:
            self.assertLessEqual(max(box.max_y for box in boxes), envelope["y_span"] + 1e-3)

    def test_final_layout_improves_loading_and_passes_validation(self):
        engine, _ = self.make_engine_and_pool()
        _, box_list = resolve_box_specs(self.testcase["box_list"], self.box_db, self.lid_db)
        result = engine.run(self.testcase["name"], box_list)
        self.assertGreaterEqual(len(result.boxes), 1)
        counts = Counter(box.box_id for box in result.boxes)
        for entry in result.unplaced_boxes:
            counts[entry["box_id"]] += entry["count"]
        self.assertEqual(counts, Counter({entry["box_id"]: entry["count"]
                                         for entry in self.testcase["box_list"]}))
        validation = self.validator._validate_geometry(result.to_dict())
        self.assertTrue(validation["is_pass"], validation["violations"])


if __name__ == "__main__":
    unittest.main()
