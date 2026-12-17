import json
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from unittest.mock import patch

from algorithm_programmer.models import BoxSpec, PalletSpec, PlacedBox
from algorithm_programmer.palletizer import (
    Palletizer, _generate_pinwheel_pattern, intersects_2d
)
from box_research.catalog_store import load_catalog
from box_research.skid_catalog import resolve_skid_case
from algorithm_programmer.cli import resolve_box_specs, resolve_pallet_spec
from supervisor.validate import PalletizeValidator


class IntermediateLayerHeightTests(unittest.TestCase):
    def test_intermediate_height_spread_boundary_and_last_layer_exception(self) -> None:
        pallet = PalletSpec(length=1000, width=1000, max_x_span=1000,
                            max_y_span=1000, max_height=500)
        lids = {"": {"type": "NONE", "fit_type": "なし"}}
        for spread, has_upper, violation in ((9.99, True, False), (10, True, False),
                                             (10.01, True, True), (30, False, False)):
            with self.subTest(spread=spread, has_upper=has_upper):
                low = BoxSpec("LOW", "LOW", "TP", 500, 1000, 100, 0, 0)
                high = replace(low, id="HIGH", height=100 + spread)
                specs = {low.id: low, high.id: high}
                boxes = [
                    PlacedBox(1, low.id, 0, 0, 0, 500, 1000, 100, 0, 0, 0, layer_index=0),
                    PlacedBox(2, high.id, 500, 0, 0, 500, 1000, 100 + spread, 0, 0, 0,
                              layer_index=0),
                ]
                if has_upper:
                    boxes.append(PlacedBox(3, low.id, 0, 0, 100, 500, 1000, 100, 0, 0, 0,
                                           layer_index=1, supported_by=[1]))
                engine = Palletizer(specs, pallet)
                engine_violations = engine.calculate_summary(boxes)["violations"]
                data = {"test_name": "layer_spread",
                        "coordinate_reference": "combined_footprint_min_xy_top_z",
                        "pallet": asdict(pallet), "boxes": [box.to_dict() for box in boxes]}
                report = PalletizeValidator(
                    {key: asdict(value) for key, value in specs.items()}, lids
                ).validate_geometry_data(data)
                for violations in (engine_violations, report["violations"]):
                    self.assertEqual(any("途中段の上面高さ差" in text for text in violations),
                                     violation, violations)

    def test_multiple_supports_use_highest_support_layer(self) -> None:
        pallet = PalletSpec(length=1000, width=1000, max_x_span=1000,
                            max_y_span=1000, max_height=500)
        tall = BoxSpec("TALL", "TALL", "TP", 500, 1000, 200, 0, 0)
        short = replace(tall, id="SHORT", height=100)
        wide = replace(short, id="WIDE", width=1000)
        specs = {box.id: box for box in (tall, short, wide)}
        boxes = [
            PlacedBox(1, tall.id, 0, 0, 0, 500, 1000, 200, 0, 0, 0, layer_index=0),
            PlacedBox(2, short.id, 500, 0, 0, 500, 1000, 100, 0, 0, 0, layer_index=0),
            PlacedBox(3, short.id, 500, 0, 100, 500, 1000, 100, 0, 0, 0,
                      layer_index=1, supported_by=[2]),
            PlacedBox(4, wide.id, 0, 0, 200, 1000, 1000, 100, 0, 0, 0,
                      layer_index=2, supported_by=[1, 3]),
        ]
        data = {"test_name": "multiple_supports", "input_mode": "part_number",
                "coordinate_reference": "combined_footprint_min_xy_top_z",
                "pallet": asdict(pallet), "boxes": [box.to_dict() for box in boxes]}
        validator = PalletizeValidator(
            {key: asdict(value) for key, value in specs.items()},
            {"": {"type": "NONE", "fit_type": "なし"}},
        )
        violations = validator.validate_geometry_data(data)["violations"]
        self.assertTrue(any("途中段の上面高さ差" in text for text in violations), violations)
        self.assertFalse(any("段番号" in text for text in violations), violations)
        data["boxes"][3]["layer_index"] = 1
        violations = validator.validate_geometry_data(data)["violations"]
        self.assertTrue(any("段番号" in text for text in violations), violations)


class MixedFittingDepthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        catalog, _ = load_catalog(Path(__file__).resolve().parents[1])
        cls.models = catalog["models"]
        cls.lids = catalog["lids"]
        cls.lid_id = "サンボックス330フタ"

    def test_single_layer_mixed_height_independent_of_input_order(self) -> None:
        rows = [{"box_id": "TP342", "lid_id": lid, "count": count}
                for lid, count in (("TP34蓋(IC)", 4), ("無蓋", 2))]
        pallet = PalletSpec(length=1200, width=1000, height=130,
                            max_x_span=1173, max_y_span=1005, max_height=210)
        for inputs in (rows, list(reversed(rows))):
            with self.subTest(first_lid=inputs[0]["lid_id"]):
                specs, resolved = resolve_box_specs(inputs, self.models, self.lids)
                result = Palletizer(specs, pallet).run("mixed_first_layer", resolved)
                self.assertEqual(len(result.boxes), 6)
                self.assertEqual(result.unplaced_boxes, [])
                self.assertTrue(result.summary["is_valid"], result.summary["violations"])
                report = PalletizeValidator(self.models, self.lids).validate_geometry_data(result.to_dict())
                self.assertTrue(report["is_pass"], report["violations"])

    def test_mixed_first_layer_continues_only_within_height_limit(self) -> None:
        lid_id = "TP34蓋(IC)"
        for thickness, expected in ((10, 10), (10.01, 6)):
            with self.subTest(thickness=thickness):
                lids = dict(self.lids)
                lids[lid_id] = dict(lids[lid_id], thickness=thickness)
                rows = [{"box_id": "TP342", "lid_id": lid, "count": count}
                        for lid, count in ((lid_id, 8), ("無蓋", 2))]
                specs, rows = resolve_box_specs(rows, self.models, lids)
                high, low = specs[("TP342", lid_id)], specs[("TP342", "無蓋")]
                pallet = PalletSpec(length=1200, width=1000, height=130,
                                    max_x_span=1173, max_y_span=1005, max_height=420)
                engine = Palletizer(specs, pallet)
                pool = [high] * 8 + [low] * 2
                envelope = engine._determine_mixed_envelope(pool)
                first = None
                for boxes, _ in engine._mixed_layer_candidates(
                        [high] * 4 + [low] * 2, 0, 0, [], envelope):
                    if len(boxes) == 6:
                        rearranged = engine._prioritize_mixed_base_corners(boxes)
                        if rearranged and engine._top_support(rearranged, centered=True)["is_valid"]:
                            first = rearranged
                            break
                self.assertIsNotNone(first)
                placed, unplaced = engine._palletize_mixed_layout(pool, envelope, first)
                self.assertEqual(len(placed), expected)
                with patch.object(engine, "palletize_mixed", return_value=(placed, unplaced)):
                    result = engine.run("mixed_first_layer_boundary", rows)
                report = PalletizeValidator(self.models, lids).validate_geometry_data(result.to_dict())
                self.assertTrue(report["is_pass"], report["violations"])
                self.assertEqual(max(box.layer_index for box in result.boxes),
                                 1 if thickness == 10 else 0)

    def run_with_first_layer(self, lower_id: str, upper_id: str,
                             max_height: float = 1200.0,
                             upper_depth: Optional[float] = None):
        models = dict(self.models)
        if upper_depth is not None:
            models[upper_id] = dict(models[upper_id], fitting_depth=upper_depth)
        rows = [
            {"box_id": lower_id, "count": 9, "lid_id": self.lid_id},
            {"box_id": upper_id, "count": 9, "lid_id": self.lid_id},
        ]
        specs, rows = resolve_box_specs(rows, models, self.lids)
        engine = Palletizer(specs, PalletSpec(max_height=max_height))
        lower = specs[(lower_id, self.lid_id)]
        upper = specs[(upper_id, self.lid_id)]
        pool = [lower] * 9 + [upper] * 9
        envelope = engine._determine_mixed_envelope(pool)
        first_layer, remaining = engine._pack_mixed_layer([lower] * 9, 0.0, 0, [], envelope)
        self.assertEqual(len(first_layer), 9)
        self.assertEqual(remaining, [])
        placed, unplaced = engine._palletize_mixed_layout(pool, envelope, first_layer)
        with patch.object(engine, "palletize_mixed", return_value=(placed, unplaced)):
            result = engine.run("mixed_fitting_depth", rows)
        report = PalletizeValidator(models, self.lids).validate_geometry_data(result.to_dict())
        self.assertTrue(report["is_pass"], report["violations"])
        return result

    def test_candidate_uses_upper_depth_in_both_orders_and_same_depth(self) -> None:
        for lower, upper, depth in (("TP331", "TP331.5", None),
                                    ("TP331.5", "TP331", None),
                                    ("TP331", "TP331.5", 9),
                                    ("TP331", "TP331.5", 11),
                                    ("TP331", "TP331.5", 10)):
            with self.subTest(lower=lower, upper=upper, upper_depth=depth):
                result = self.run_with_first_layer(lower, upper, upper_depth=depth)
                self.assertEqual(result.unplaced_boxes, [])
                self.assertEqual(len(result.boxes), 18)
                bottom = [box for box in result.boxes if box.layer_index == 0]
                top = [box for box in result.boxes if box.layer_index == 1]
                self.assertEqual((len(bottom), len(top)), (9, 9))
                self.assertEqual({box.box_id for box in bottom}, {lower})
                self.assertEqual({box.box_id for box in top}, {upper})
                self.assertEqual({box.z for box in top},
                                 {bottom[0].top_z - top[0].fitting_depth})
                self.assertTrue(all(len(box.supported_by) == 1 for box in top))

    def test_different_depth_height_limit_is_inclusive(self) -> None:
        for limit, expected in ((271.25, 18), (271.24, 9)):
            with self.subTest(limit=limit):
                result = self.run_with_first_layer("TP331", "TP331.5", max_height=limit)
                self.assertEqual(len(result.boxes), expected)
                self.assertEqual(sum(row["count"] for row in result.unplaced_boxes), 18 - expected)
                self.assertLessEqual(max(box.top_z for box in result.boxes), limit)

    def test_public_mixed_run_finds_valid_different_depth_stack(self) -> None:
        rows = [
            {"box_id": model, "count": 9, "lid_id": self.lid_id}
            for model in ("TP331", "TP331.5")
        ]
        specs, rows = resolve_box_specs(rows, self.models, self.lids)
        result = Palletizer(specs).run("mixed_fitting_depth", rows)
        self.assertEqual(len(result.boxes), 18)
        self.assertEqual(result.unplaced_boxes, [])
        report = PalletizeValidator(self.models, self.lids).validate_geometry_data(result.to_dict())
        self.assertTrue(report["is_pass"], report["violations"])

    def test_same_layer_uses_each_box_depth(self) -> None:
        for shallow_depth, deep_extra_height in ((9, 0), (7, 0), (7, 3)):
            with self.subTest(shallow_depth=shallow_depth, deep_extra_height=deep_extra_height):
                models = dict(self.models)
                models["SHALLOW_TEST"] = dict(models["TP331.5"], id="SHALLOW_TEST",
                                               fitting_depth=shallow_depth)
                models["DEEP_TEST"] = dict(models["TP331.5"], id="DEEP_TEST",
                                            fitting_depth=10,
                                            height=models["TP331.5"]["height"] + deep_extra_height)
                rows = [
                    {"box_id": model, "count": count, "lid_id": self.lid_id}
                    for model, count in (("TP331", 9), ("SHALLOW_TEST", 4), ("DEEP_TEST", 5))
                ]
                specs, rows = resolve_box_specs(rows, models, self.lids)
                engine = Palletizer(specs, PalletSpec(max_height=274.5))
                pool = [specs[(row["box_id"], self.lid_id)]
                        for row in rows for _ in range(row["count"])]
                envelope = engine._determine_mixed_envelope(pool)
                first, _ = engine._pack_mixed_layer([specs[("TP331", self.lid_id)]] * 9,
                                                    0.0, 0, [], envelope)
                self.assertEqual(len(first), 9)
                placed, unplaced = engine._palletize_mixed_layout(pool, envelope, first)
                with patch.object(engine, "palletize_mixed", return_value=(placed, unplaced)):
                    result = engine.run("mixed_depths_same_layer", rows)
                self.assertEqual(len(result.boxes), 18)
                self.assertEqual(result.unplaced_boxes, [])
                for box in result.boxes:
                    if box.layer_index == 1:
                        self.assertEqual(box.z, 117.5 - box.fitting_depth)
                report = PalletizeValidator(models, self.lids).validate_geometry_data(result.to_dict())
                self.assertTrue(report["is_pass"], report["violations"])

    def test_next_layer_uses_the_top_of_each_supporting_box(self) -> None:
        models = dict(self.models)
        models["SHALLOW_TEST"] = dict(models["TP331.5"], id="SHALLOW_TEST", fitting_depth=9)
        models["DEEP_TEST"] = dict(models["TP331.5"], id="DEEP_TEST", fitting_depth=10)
        rows = [
            {"box_id": model, "count": count, "lid_id": self.lid_id}
            for model, count in (("TP331", 18), ("SHALLOW_TEST", 4), ("DEEP_TEST", 5))
        ]
        specs, rows = resolve_box_specs(rows, models, self.lids)
        def balance(boxes):
            return (sum(box.box_id in ("SHALLOW_TEST", "DEEP_TEST") for box in boxes),)

        engine = Palletizer(specs, PalletSpec(max_height=500), placement_balance_score=balance)
        lower = specs[("TP331", self.lid_id)]
        pool = ([lower] * 18 + [specs[("SHALLOW_TEST", self.lid_id)]] * 4
                + [specs[("DEEP_TEST", self.lid_id)]] * 5)
        envelope = engine._determine_mixed_envelope(pool)
        first, _ = engine._pack_mixed_layer([lower] * 9, 0.0, 0, [], envelope)
        placed, unplaced = engine._palletize_mixed_layout(pool, envelope, first)
        self.assertEqual(len(placed), 27)
        self.assertEqual(unplaced, [])
        with patch.object(engine, "palletize_mixed", return_value=(placed, [])):
            result = engine.run("mixed_depths_three_layers", rows)
        self.assertEqual(len(result.boxes), 27)
        for box in result.boxes:
            if box.layer_index == 2:
                self.assertEqual(len(box.supported_by), 1)
                support = result.boxes[box.supported_by[0] - 1]
                self.assertEqual(box.z, support.top_z - box.fitting_depth)
        report = PalletizeValidator(models, self.lids).validate_geometry_data(result.to_dict())
        self.assertTrue(report["is_pass"], report["violations"])

    def test_multiple_depths_compete_using_existing_balance_score(self) -> None:
        models = dict(self.models)
        models["TP331.5_TEST"] = dict(models["TP331.5"], id="TP331.5_TEST", fitting_depth=10)
        rows = [
            {"box_id": model, "count": count, "lid_id": self.lid_id}
            for model, count in (("TP331", 9), ("TP331.5_TEST", 18), ("TP331.5", 9))
        ]
        specs, rows = resolve_box_specs(rows, models, self.lids)

        def balance(boxes):
            rates = tuple(sum(box.box_id == row["box_id"] for box in boxes) / row["count"]
                          for row in rows)
            return tuple(sorted(rates)) + rates

        engine = Palletizer(specs, PalletSpec(max_height=274.5), placement_balance_score=balance)
        lower = specs[("TP331", self.lid_id)]
        pool = [specs[(row["box_id"], self.lid_id)]
                for row in rows for _ in range(row["count"])]
        envelope = engine._determine_mixed_envelope(pool)
        first_layer, _ = engine._pack_mixed_layer([lower] * 9, 0.0, 0, [], envelope)
        self.assertEqual(len(first_layer), 9)
        placed, unplaced = engine._palletize_mixed_layout(pool, envelope, first_layer)
        with patch.object(engine, "palletize_mixed", return_value=(placed, unplaced)):
            result = engine.run("mixed_depth_balance", rows)
        self.assertEqual([box.box_id for box in result.boxes].count("TP331.5"), 3)
        self.assertEqual([box.box_id for box in result.boxes].count("TP331.5_TEST"), 6)
        self.assertEqual(sum(row["count"] for row in result.unplaced_boxes), 18)
        report = PalletizeValidator(models, self.lids).validate_geometry_data(result.to_dict())
        self.assertTrue(report["is_pass"], report["violations"])


class SingleLayerPatternTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = BoxSpec(
            id="SINGLE-TEST", name="単載回帰テスト", type="TP",
            width=400.0, length=600.0, height=200.0,
            fitting_depth=10.0, rib_thickness=22.0
        )

    def assert_identical_layers(self, boxes: List[PlacedBox], count: int,
                                layers: int) -> None:
        patterns: Dict[int, List[Tuple[float, float, int]]] = {}
        for box in boxes:
            patterns.setdefault(box.layer_index, []).append((box.x, box.y, box.rotation))
        self.assertEqual(sorted(patterns), list(range(layers)))
        for pattern in patterns.values():
            self.assertEqual(len(pattern), count)
            self.assertEqual(sorted(pattern), sorted(patterns[0]))

    def test_asymmetric_split_repeats_through_public_run(self) -> None:
        engine = Palletizer({self.box.id: self.box})
        result = engine.run("single_split", [{"box_id": self.box.id, "count": 15}])
        self.assertEqual(result.unplaced_boxes, [])
        base = [box for box in result.boxes if box.layer_index == 0]
        self.assertEqual({box.rotation for box in base}, {0, 90})
        original = {(box.x, box.y, box.rotation) for box in base}
        reflected = {(1200 - box.x - box.width, 1000 - box.y - box.length, box.rotation)
                     for box in base}
        self.assertNotEqual(original, reflected)
        self.assert_identical_layers(result.boxes, 5, 3)
        self.assertEqual({box.z for box in result.boxes}, {0.0, 190.0, 380.0})
        self.assertEqual([box.order for box in result.boxes], list(range(1, 16)))
        for box in result.boxes:
            if box.layer_index > 0:
                self.assertEqual(len(box.supported_by), 1)
                self.assertLess(box.supported_by[0], box.order)
        lids = {"": {"type": "NONE", "fit_type": "なし"}}
        validator = PalletizeValidator({self.box.id: asdict(self.box)}, lids)
        validation = validator.validate_geometry_data(result.to_dict())
        self.assertEqual(validation["violations"], [])

    def test_grid_retains_positions_and_height(self) -> None:
        box = replace(self.box, width=335.0, length=335.0)
        engine = Palletizer({box.id: box})
        placed, unplaced = engine.palletize_single([box] * 18)
        self.assertEqual(unplaced, [])
        self.assert_identical_layers(placed, 9, 2)
        self.assertEqual({item.x for item in placed}, {97.5, 432.5, 767.5})
        self.assertEqual({item.y for item in placed}, {-2.5, 332.5, 667.5})
        self.assertEqual(max(item.top_z for item in placed), 390.0)

    def test_column_variants_repeat_and_pass_validation(self) -> None:
        for box_type, fit_type in (("NON_TP", "なし"), ("TP", "外嵌め"), ("TP", "内嵌め")):
            with self.subTest(box_type=box_type, fit_type=fit_type):
                box = replace(self.box, type=box_type)
                item = {"box_id": box.id, "count": 15}
                if fit_type != "なし":
                    box = replace(box, width=380.0, length=580.0)
                    item["lid_id"] = "LID"
                    box = replace(box, lid_id="LID", lid_width=400.0, lid_length=600.0,
                                  lid_thickness=5.0, lid_fit_type=fit_type)
                    specs = {(box.id, "LID"): box}
                    lids = {"LID": {"width": 400.0, "length": 600.0,
                                    "thickness": 5.0, "fit_type": fit_type}}
                else:
                    specs = {box.id: box}
                    lids = {"": {"type": "NONE", "fit_type": "なし"}}
                result = Palletizer(specs).run("single_variant", [item])
                if fit_type == "内嵌め":
                    self.assertEqual(result.unplaced_boxes, [{
                        "box_id": box.id, "count": 10,
                        "reason": "下段隅の被覆条件を満たせず上段に配置できません"
                    }])
                    self.assert_identical_layers(result.boxes, 5, 1)
                else:
                    self.assertEqual(result.unplaced_boxes, [])
                    self.assert_identical_layers(result.boxes, 5, 3)
                effective_height = 205.0 if fit_type != "なし" else 200.0
                for placed in result.boxes:
                    self.assertEqual(placed.z, placed.layer_index * (effective_height - 10.0))
                    self.assertEqual(placed.height, effective_height)
                    if fit_type != "なし":
                        self.assertEqual(placed.x - placed.footprint_min_x, 10.0)
                        self.assertEqual(placed.y - placed.footprint_min_y, 10.0)
                validator = PalletizeValidator({box.id: asdict(box)}, lids)
                validation = validator.validate_geometry_data(result.to_dict())
                self.assertEqual(validation["violations"], [])

    def test_stable_remainder_creates_only_final_partial_layer(self) -> None:
        engine = Palletizer({self.box.id: self.box})
        for count, per_layer in ((5, 5), (7, 3), (10, 5), (15, 5)):
            with self.subTest(count=count):
                result = engine.run("single_remainder", [{"box_id": self.box.id, "count": count}])
                if count == 7:
                    base = [b for b in result.boxes if b.layer_index == 0]
                    top = [b for b in result.boxes if b.layer_index == 1]
                    self.assertEqual((len(base), len(top)), (5, 0))
                    self.assertTrue({(b.x, b.y, b.rotation) for b in top}.issubset(
                        {(b.x, b.y, b.rotation) for b in base}))
                else:
                    self.assert_identical_layers(result.boxes, per_layer, count // per_layer)
                if count == 7:
                    self.assertEqual(sum(b["count"] for b in result.unplaced_boxes), 2)
                else:
                    self.assertEqual(result.unplaced_boxes, [])
                self.assertTrue(result.summary["is_valid"])

    def test_tp341_total_count_then_height_and_constraints(self) -> None:
        catalog, _ = load_catalog(Path(__file__).resolve().parents[1])
        raw = catalog["models"]["TP341"]
        box = BoxSpec.from_dict(raw)
        lids = {"": {"type": "NONE", "fit_type": "なし"}}
        cases = (
            (15, 1200.0, 7, 2, 195.0),
            (14, 1200.0, 7, 2, 195.0),
            (30, 1200.0, 6, 5, 472.5),
            (16, 1200.0, 6, 3, 287.5),
            (15, 287.4, 7, 2, 195.0),
            (15, 287.5, 7, 2, 195.0),
        )
        for count, limit, per_layer, layers, height in cases:
            with self.subTest(count=count, limit=limit):
                engine = Palletizer({box.id: box}, PalletSpec(max_height=limit))
                result = engine.run("tp341_selection", [{"box_id": box.id, "count": count}])
                if count == 16:
                    self.assertEqual([sum(b.layer_index == i for b in result.boxes)
                                      for i in range(layers)], [6, 6, 4])
                    self.assert_identical_layers(result.boxes[:12], 6, 2)
                else:
                    self.assert_identical_layers(result.boxes, per_layer, layers)
                self.assertEqual(max(item.top_z for item in result.boxes), height)
                self.assertEqual(sum(item["count"] for item in result.unplaced_boxes),
                                 max(0, count - per_layer * layers))
                self.assertTrue(result.summary["is_valid"])
                validator = PalletizeValidator({box.id: raw}, lids)
                validation = validator.validate_geometry_data(result.to_dict())
                self.assertEqual(validation["violations"], [])
                self.assertEqual(result.to_dict(), engine.run(
                    "tp341_selection", [{"box_id": box.id, "count": count}]).to_dict())

    def test_reduced_layers_with_lids_and_non_tp(self) -> None:
        for box_type, fit_type in (("NON_TP", "なし"), ("TP", "外嵌め"), ("TP", "内嵌め")):
            box = replace(self.box, type=box_type, width=335.0, length=502.5, height=102.5)
            thickness = 0.0 if fit_type == "なし" else 5.0
            lids = {"TEST-LID": {"width": 335.0, "length": 502.5,
                                 "thickness": thickness, "fit_type": fit_type}}
            item = {"box_id": box.id, "count": 15, "lid_id": "TEST-LID"}
            box = replace(box, lid_id="TEST-LID", lid_width=335.0, lid_length=502.5,
                          lid_thickness=thickness, lid_fit_type=fit_type)
            full_height = 287.5 + 3 * thickness
            for limit, per_layer, layers in ((full_height, 7, 2), (full_height - 0.1, 7, 2)):
                with self.subTest(box_type=box_type, fit_type=fit_type, limit=limit):
                    engine = Palletizer({(box.id, "TEST-LID"): box},
                                        PalletSpec(max_height=limit))
                    result = engine.run("single_reduced_variant", [item])
                    self.assert_identical_layers(result.boxes, per_layer, layers)
                    self.assertEqual(max(b.top_z for b in result.boxes),
                                     102.5 + thickness + (layers - 1) * (92.5 + thickness))
                    validator = PalletizeValidator({box.id: asdict(box)}, lids)
                    validation = validator.validate_geometry_data(result.to_dict())
                    self.assertEqual(validation["violations"], [])

    def test_reduced_split_patterns_are_generated_without_duplicates(self) -> None:
        engine = Palletizer({self.box.id: self.box})
        patterns = engine._generate_single_2d_patterns(335.0, 502.5)
        for x_span, y_span in ((837.5, 1005.0), (1005.0, 837.5)):
            with self.subTest(x_span=x_span, y_span=y_span):
                self.assertTrue(any(len(pattern["boxes"]) == 5
                                    and pattern["x_span"] == x_span
                                    and pattern["y_span"] == y_span for pattern in patterns))
        keys = [tuple(sorted((b["x"], b["y"], b["w"], b["l"], b["rot"])
                             for b in pattern["boxes"])) for pattern in patterns]
        self.assertEqual(len(keys), len(set(keys)))

    def test_missing_corner_pattern_without_opposing_support_is_rejected(self) -> None:
        engine = Palletizer({self.box.id: self.box})
        full = next(pattern for pattern in engine._generate_single_2d_patterns(400.0, 600.0)
                    if len(pattern["boxes"]) == 5)
        missing_corner = dict(full, boxes=full["boxes"][:-1])
        with patch.object(engine, "_generate_single_2d_patterns",
                          return_value=[missing_corner, full]), patch(
                              "algorithm_programmer.palletizer._generate_pinwheel_pattern",
                              return_value=None):
            placed, unplaced = engine.palletize_single([self.box] * 12)
        self.assertEqual(len(placed), 10)
        self.assertEqual([sum(b.layer_index == i for b in placed) for i in range(2)], [5, 5])
        self.assertEqual(sum(b["count"] for b in unplaced), 2)
        support = engine.calculate_summary(placed)["top_support"]
        self.assertTrue(support["is_valid"])
        self.assertFalse(support["long_edge_exception"])
        self.assertEqual(support["corners_supported"], [True] * 4)

    def test_no_placement_when_height_or_footprint_cannot_fit(self) -> None:
        for box, pallet in ((self.box, PalletSpec(max_height=199.0)),
                            (replace(self.box, width=1400.0), PalletSpec())):
            with self.subTest(box=box, pallet=pallet):
                result = Palletizer({box.id: box}, pallet).run(
                    "single_impossible", [{"box_id": box.id, "count": 15}])
                self.assertEqual(result.boxes, [])
                self.assertEqual(sum(item["count"] for item in result.unplaced_boxes), 15)
                self.assertFalse(result.summary["is_valid"])

    def test_small_input_rejected_by_support_area_and_short_side(self) -> None:
        engine = Palletizer({self.box.id: self.box})
        placed, unplaced = engine.palletize_single([self.box] * 2)
        self.assertEqual(placed, [])
        self.assertFalse(engine.calculate_summary(placed)["is_valid"])
        self.assertEqual(sum(item["count"] for item in unplaced), 2)

    def test_height_limit_keeps_complete_layers(self) -> None:
        for limit, layers in ((579.0, 2), (580.0, 3), (1200.0, 6)):
            with self.subTest(limit=limit):
                engine = Palletizer({self.box.id: self.box}, PalletSpec(max_height=limit))
                placed, unplaced = engine.palletize_single([self.box] * 40)
                self.assert_identical_layers(placed, 5, layers)
                self.assertLessEqual(max(box.top_z for box in placed), limit)
                self.assertEqual(unplaced, [{"box_id": self.box.id, "count": 40 - 5 * layers,
                                            "reason": "最大積載高さの上限に達しました"}])

    def test_real_cases_repeat_and_pass_top_support_validation(self) -> None:
        root = Path(__file__).resolve().parents[1]
        catalog, _ = load_catalog(root)
        models = catalog["models"]
        lids = catalog["lids"]
        parts = catalog["parts"]
        validator = PalletizeValidator(models, lids)
        for name, per_layer, layers, unplaced in (
                ("1019ZOGAE_04", 4, 1, 0),
                ("1019ZOGAC_08", 4, 2, 0),
                ("49190UNTO_08", 4, 2, 0),
                ("49190UNTO_09", 3, 3, 0)):
            with self.subTest(name=name):
                case = resolve_skid_case(catalog["cases"]["test_cases"][name], catalog)
                grouped_counts = {}
                box_specs = {}
                for row in case["box_list"]:
                    part = parts[row["part_number"]]
                    key = (part["box_model_id"], part["lid_id"])
                    grouped_counts[key] = grouped_counts.get(key, 0) + row["count"]
                    if key not in box_specs:
                        spec = BoxSpec.from_dict(models[key[0]])
                        lid = lids[key[1]]
                        spec.lid_id = key[1]
                        spec.lid_width = lid["width"]
                        spec.lid_length = lid["length"]
                        spec.lid_thickness = lid["thickness"]
                        spec.lid_fit_type = lid["fit_type"]
                        box_specs[key] = spec
                box_list = [{"box_id": model_id, "lid_id": lid_id, "count": count}
                            for (model_id, lid_id), count in grouped_counts.items()]
                engine = Palletizer(box_specs, resolve_pallet_spec(case, catalog["pallets"]))
                result = engine.run(name, box_list)
                self.assert_identical_layers(result.boxes, per_layer, layers)
                bounds = result.summary["bounding_box"]
                self.assertLessEqual(bounds["x_span"], engine.pallet.max_x_span + 1e-9)
                self.assertLessEqual(bounds["y_span"], engine.pallet.max_y_span + 1e-9)
                self.assertLessEqual(bounds["max_z"], engine.pallet.max_height + 1e-9)
                self.assertEqual(sum(row["count"] for row in result.unplaced_boxes), unplaced)
                base = [box for box in result.boxes if box.layer_index == 0]
                center_x = engine.pallet.length / 2.0
                center_y = engine.pallet.width / 2.0
                self.assertTrue(result.summary["top_support"]["is_valid"])
                for index, box in enumerate(base):
                    if name == "49190UNTO_08":
                        self.assertFalse(box.footprint_min_x < center_x < box.max_x and
                                         box.footprint_min_y < center_y < box.max_y)
                    for other in base[index + 1:]:
                        self.assertFalse(intersects_2d(
                            box.footprint_min_x, box.footprint_min_y,
                            box.footprint_width, box.footprint_length,
                            other.footprint_min_x, other.footprint_min_y,
                            other.footprint_width, other.footprint_length))
                for box in result.boxes:
                    if box.layer_index > 0:
                        self.assertEqual(len(box.supported_by), 1)
                        self.assertLess(box.supported_by[0], box.order)
                self.assertEqual(result.input_boxes_count, len(result.boxes) + unplaced)
                validation = validator.validate_geometry_data(result.to_dict())
                self.assertEqual(validation["violations"], [])

    def test_occupancy_uses_lid_footprint_and_same_column_positions(self) -> None:
        box = replace(self.box, type="NON_TP", width=300.0, length=600.0,
                      lid_id="LID", lid_width=335.0, lid_length=670.0,
                      lid_thickness=15.0, lid_fit_type="外嵌め")
        engine = Palletizer({box.id: box}, PalletSpec(max_x_span=1340.0, max_y_span=1005.0))
        placed, unplaced = engine.palletize_single([box] * 8)
        self.assert_identical_layers(placed, 4, 2)
        self.assertEqual(unplaced, [])
        summary = engine.calculate_summary(placed)
        self.assertEqual(summary["bounding_box"]["x_span"], 1005.0)
        self.assertEqual(summary["bounding_box"]["y_span"], 1005.0)
        self.assertTrue(summary["is_valid"])

    def test_gap_free_intermediate_layer_outranks_even_layer_counts(self) -> None:
        box = replace(self.box, width=335.0, length=335.0, height=102.5)
        engine = Palletizer({box.id: box}, PalletSpec(
            max_x_span=1005.0, max_y_span=1005.0))
        result = engine.run("gap_first", [{"box_id": box.id, "count": 13}])
        layer_counts = [sum(box.layer_index == index for box in result.boxes)
                        for index in sorted({box.layer_index for box in result.boxes})]
        self.assertEqual(layer_counts, [9, 4])
        self.assertEqual(engine._intermediate_layer_gaps(result.boxes), [])
        self.assertEqual(result.unplaced_boxes, [])
        self.assertEqual(result.summary["top_support"]["corners_supported"], [True] * 4)

    def test_intermediate_gap_free_layout_outranks_one_more_box(self) -> None:
        box = replace(self.box, width=335.0, length=335.0, height=102.5)
        engine = Palletizer({box.id: box}, PalletSpec(
            length=1005.0, width=1005.0, max_x_span=1005.0, max_y_span=1005.0))
        full_grid = {"boxes": [
            {"x": (cell % 3) * 335.0, "y": (cell // 3) * 335.0,
             "w": 335.0, "l": 335.0, "rot": 0}
            for cell in range(9)
        ]}
        five_points = {"boxes": [
            {"x": x, "y": y, "w": 335.0, "l": 335.0, "rot": 0}
            for x, y in ((0, 0), (670, 0), (0, 670), (670, 670), (335, 335))
        ]}
        gap_free = engine._single_pattern_boxes(box, full_grid)
        gapful = []
        for layer_index, z in ((0, 0.0), (1, 92.5)):
            for placed in engine._single_pattern_boxes(box, five_points):
                placed.layer_index = layer_index
                placed.z = z
                gapful.append(placed)

        self.assertEqual(len(gap_free), 9)
        self.assertEqual(len(gapful), 10)
        self.assertTrue(engine.calculate_summary(gap_free)["is_valid"])
        self.assertTrue(engine.calculate_summary(gapful)["is_valid"])
        self.assertEqual(engine._intermediate_layer_gaps(gap_free), [])
        self.assertEqual(len(engine._intermediate_layer_gaps(gapful)), 1)
        self.assertGreater(engine._single_candidate_score(gap_free),
                           engine._single_candidate_score(gapful))

    def test_intermediate_box_sized_gap_is_reported_but_top_layer_is_ignored(self) -> None:
        box = replace(self.box, width=335.0, length=335.0, height=102.5)
        engine = Palletizer({box.id: box}, PalletSpec(
            length=1005.0, width=1005.0, max_x_span=1005.0, max_y_span=1005.0))
        pattern = {
            "boxes": [
                {"x": x, "y": y, "w": 335.0, "l": 335.0, "rot": 0}
                for x, y in ((0, 0), (670, 0), (0, 670), (670, 670), (335, 335))
            ]
        }
        boxes = []
        for layer_index, z in ((0, 0.0), (1, 92.5)):
            for placed in engine._single_pattern_boxes(box, pattern):
                placed.layer_index = layer_index
                placed.z = z
                boxes.append(placed)

        gaps = engine._intermediate_layer_gaps(boxes)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["layer_index"], 0)
        summary = engine.calculate_summary(boxes)
        self.assertEqual(len([warning for warning in summary["warnings"]
                              if "段目の箱の並び内" in warning]), 1)
        report = PalletizeValidator(
            {box.id: asdict(box)}, {"": {"type": "NONE", "fit_type": "なし"}}
        ).validate_geometry_data({
            "test_name": "intermediate_gap_warning",
            "coordinate_reference": "combined_footprint_min_xy_top_z",
            "pallet": asdict(engine.pallet),
            "boxes": [placed.to_dict() for placed in engine.assign_loading_orders(boxes)],
        })
        self.assertTrue(report["is_pass"], report["violations"])

    def test_lower_height_outranks_higher_occupancy(self) -> None:
        box = replace(self.box, width=335.0, length=670.0)
        result = Palletizer({box.id: box}, PalletSpec(
            max_x_span=1340.0, max_y_span=1005.0)).run(
                "height_first", [{"box_id": box.id, "count": 6}])
        self.assert_identical_layers(result.boxes, 6, 1)
        self.assertEqual(result.summary["bounding_box"]["x_span"], 1340.0)
        self.assertEqual(result.summary["bounding_box"]["y_span"], 1005.0)

    def test_score_occupancy_tie_prefers_x_long_independent_of_candidate_order(self) -> None:
        box = replace(self.box, width=335.0, length=335.0)
        engine = Palletizer({box.id: box}, PalletSpec(max_x_span=1005.0, max_y_span=1005.0))
        patterns = [pattern for pattern in engine._generate_single_2d_patterns(335.0, 335.0)
                    if len(pattern["boxes"]) == 2]
        for candidates in (patterns, list(reversed(patterns))):
            with self.subTest(first=candidates[0]["boxes"]):
                layouts = [engine._single_pattern_boxes(box, p) for p in candidates]
                placed = max(layouts, key=engine._layout_score)
                expected = next(p for p in candidates if p["x_span"] >= p["y_span"])
                bounds = engine.calculate_summary(placed)["bounding_box"]
                self.assertEqual((bounds["x_span"], bounds["y_span"]),
                                 (expected["x_span"], expected["y_span"]))

    def test_invalid_support_rejects_wider_pinwheel(self) -> None:
        box = replace(self.box, width=335.0, length=670.0)
        engine = Palletizer({box.id: box}, PalletSpec(
            length=800.0, width=800.0, max_x_span=1005.0, max_y_span=1005.0))
        result = engine.run("support_first", [{"box_id": box.id, "count": 4}])
        self.assertEqual(result.boxes, [])
        self.assertFalse(result.summary["is_valid"])
        self.assertLess(800 * 800 / (1005 * 1005), 0.67)

    def test_pinwheel_limit_inclusive_and_below_limit_rejected(self) -> None:
        box = replace(self.box, width=335.0, length=670.0)
        for x_limit, y_limit, placed_count in ((1005.0, 1005.0, 4),
                                              (1005.0, 1004.99, 0),
                                              (1004.99, 1004.99, 0)):
            with self.subTest(x_limit=x_limit, y_limit=y_limit):
                engine = Palletizer({box.id: box}, PalletSpec(
                    max_x_span=x_limit, max_y_span=y_limit))
                result = engine.run("pinwheel_boundary", [{"box_id": box.id, "count": 4}])
                self.assertEqual(len(result.boxes), placed_count)
                self.assertEqual(result.summary["is_valid"], placed_count > 0)
                if placed_count:
                    self.assert_identical_layers(result.boxes, placed_count, 1)

    def test_pinwheel_geometry_handles_both_footprint_orientations(self) -> None:
        for w, l in ((335.0, 670.0), (670.0, 335.0)):
            with self.subTest(w=w, l=l):
                pattern = _generate_pinwheel_pattern(w, l, 1005.0, 1005.0)
                self.assertIsNotNone(pattern)
                if pattern is None:
                    self.fail("A rectangular footprint must produce one pinwheel")
                self.assertEqual(len(pattern["boxes"]), 4)
                self.assertEqual(pattern["x_span"], 1005.0)
                self.assertEqual(pattern["y_span"], 1005.0)
                for item in pattern["boxes"]:
                    self.assertEqual((item["w"], item["l"]),
                                     (w, l) if item["rot"] == 0 else (l, w))
        self.assertIsNone(_generate_pinwheel_pattern(335.0, 335.0, 1005.0, 1005.0))
        self.assertIsNone(_generate_pinwheel_pattern(335.0, 670.0, 1004.99, 1005.0))
        self.assertIsNone(_generate_pinwheel_pattern(335.0, 670.0, 1005.0, 1004.99))

    def test_small_input_does_not_generate_pinwheel(self) -> None:
        box = replace(self.box, length=800.0)
        engine = Palletizer({box.id: box}, PalletSpec(max_x_span=1200, max_y_span=800))
        with patch("algorithm_programmer.palletizer._generate_pinwheel_pattern") as generate:
            placed, unplaced = engine.palletize_single([box] * 3)
        generate.assert_not_called()
        self.assert_identical_layers(placed, 3, 1)
        self.assertEqual(unplaced, [])

    def test_dominated_pinwheel_skips_detailed_support_evaluation(self) -> None:
        box = replace(self.box, width=335.0, length=670.0)
        engine = Palletizer({box.id: box}, PalletSpec(
            max_x_span=1340.0, max_y_span=1005.0))
        with patch.object(engine, "_pallet_support_is_valid",
                          wraps=engine._pallet_support_is_valid) as support:
            placed, unplaced = engine.palletize_single([box] * 6)
        self.assert_identical_layers(placed, 6, 1)
        self.assertEqual(unplaced, [])
        self.assertNotIn(4, [len(call.args[0]) for call in support.call_args_list])

    def test_mixed_pinwheel_retains_geometry_inventory_and_upper_layer(self) -> None:
        other = replace(self.box, id="OTHER")
        engine = Palletizer({self.box.id: self.box, other.id: other})
        envelope = {"x_span": 1000.0, "y_span": 1000.0}
        candidates = engine._pinwheel_layer_candidates(
            [self.box] * 5 + [other], 0.0, 0, [], envelope)
        self.assertEqual(len(candidates), 1)
        layer, remaining = candidates[0]
        self.assertEqual([(box.x, box.y, box.rotation) for box in layer],
                         [(0.0, 0.0, 90), (600.0, 0.0, 0),
                          (400.0, 600.0, 90), (0.0, 400.0, 0)])
        self.assertEqual(remaining, [self.box, other])
        upper_candidates = engine._pinwheel_layer_candidates(
            [self.box] * 4, 190.0, 1, layer, envelope)
        self.assertEqual(len(upper_candidates), 1)
        upper, remaining = upper_candidates[0]
        self.assertEqual(remaining, [])
        self.assertEqual([(box.x, box.y, box.rotation) for box in upper],
                         [(box.x, box.y, box.rotation) for box in layer])
        self.assertEqual({box.z for box in upper}, {190.0})


if __name__ == "__main__":
    unittest.main()
