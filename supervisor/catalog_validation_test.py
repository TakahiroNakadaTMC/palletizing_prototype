"""品番・共通モデル・数量を信用せず独立に照合するテスト。"""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from algorithm_programmer.catalog import run_catalog_case
from algorithm_programmer.cli import resolve_pallet_spec
from box_research.catalog_store import catalog_pallets, load_catalog
from box_research.skid_catalog import resolve_skid_case
from supervisor.catalog_validation import validate_catalog_run
from supervisor.validate import PalletizeValidator


ROOT = Path(__file__).resolve().parent.parent


class CatalogValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog, cls.revision = load_catalog(ROOT)
        cls.pallets = catalog_pallets(ROOT)
        case = resolve_skid_case(cls.catalog["cases"]["test_cases"]["26413D_15-15"], cls.catalog)
        cls.result = run_catalog_case("26413D_15-15", case, cls.catalog,
                                     resolve_pallet_spec(case, cls.pallets), cls.revision)
        case = resolve_skid_case(cls.catalog["cases"]["test_cases"]["26413D_12-11"], cls.catalog)
        cls.result_unplaced = run_catalog_case("26413D_12-11", case, cls.catalog,
                                              resolve_pallet_spec(case, cls.pallets), cls.revision)

    def validate(self, data, catalog=None, revision=None):
        catalog = catalog or self.catalog
        validator = PalletizeValidator(catalog["models"], catalog["lids"],
                                      catalog, revision or self.revision, self.pallets)
        return validator.validate_data(data)

    def test_valid_alias_stack_and_quantities(self):
        report = self.validate(self.result)
        self.assertTrue(report["is_pass"], report["violations"])
        self.assertEqual(report["part_counts"], self.result["part_counts"])
        self.assertEqual(report["input_boxes_count"], 30)
        self.assertEqual(report["unplaced_boxes_count"], self.result["unplaced_boxes_count"])
        for box in report["top_support"]["support_boxes"]:
            self.assertIn("part_number", box)
            self.assertIn(box["box_id"], ("NP22C", "NPP24"))

    def test_forged_layer_indices_are_rejected(self):
        data = copy.deepcopy(self.result)
        self.assertTrue(any(box["layer_index"] > 0 for box in data["boxes"]))
        for box in data["boxes"]:
            box["layer_index"] = 0
        report = self.validate(data)
        self.assertFalse(report["is_pass"])
        self.assertTrue(any("段番号" in text for text in report["violations"]))

    def test_layer_count_is_checked_against_support_relationships(self):
        for value in (999, 0, True, 1.5, None):
            with self.subTest(value=value):
                data = copy.deepcopy(self.result)
                data["summary"]["total_layers"] = value
                report = self.validate(data)
                self.assertFalse(report["is_pass"])
                self.assertTrue(any("段数の記録" in text for text in report["violations"]),
                                report["violations"])
        data = copy.deepcopy(self.result)
        del data["summary"]["total_layers"]
        report = self.validate(data)
        self.assertFalse(report["is_pass"])
        self.assertTrue(any("段数の記録" in text for text in report["violations"]),
                        report["violations"])
        data = copy.deepcopy(self.result)
        for box in data["boxes"]:
            box["layer_index"] = 0
        data["summary"]["total_layers"] = 1
        report = self.validate(data)
        self.assertTrue(any("段番号" in text for text in report["violations"]), report["violations"])
        self.assertTrue(any("段数の記録" in text for text in report["violations"]),
                        report["violations"])

    def test_upper_fitting_height_is_independently_checked(self):
        top_layer = max(box["layer_index"] for box in self.result["boxes"])
        for difference, valid in ((0.02, True), (0.03, False), (0.5, False)):
            with self.subTest(difference=difference):
                data = copy.deepcopy(self.result)
                box = next(box for box in data["boxes"] if box["layer_index"] == top_layer)
                box["position"]["z"] = round(box["position"]["z"] + difference, 2)
                report = self.validate(data)
                self.assertEqual(any("嵌合高さ" in text for text in report["violations"]),
                                 not valid, report["violations"])
                if valid:
                    self.assertTrue(report["is_pass"], report["violations"])

    def test_no_catalog_is_explicit_failure(self):
        report = PalletizeValidator({}, {}).validate_data(self.result)
        self.assertFalse(report["is_pass"])
        self.assertIn("品番結果の検証エラー", report["violations"][0])

    def test_identity_forgery_is_rejected(self):
        self.assertTrue(self.result_unplaced["unplaced_boxes"])
        for field in ("part_number", "supplier_name", "box_id", "box_name", "box_model_id", "lid_id"):
            for section in ("boxes", "unplaced_boxes", "input_parts", "part_counts"):
                with self.subTest(field=field, section=section):
                    data = copy.deepcopy(self.result_unplaced)
                    data[section][0][field] = "偽の参照"
                    self.assertFalse(self.validate(data)["is_pass"])

    def test_stale_result_and_changed_case_are_rejected(self):
        self.assertFalse(self.validate(self.result, revision="different")["is_pass"])
        data = copy.deepcopy(self.result)
        data["test_name"] = "missing"
        self.assertFalse(self.validate(data)["is_pass"])
        for field in ("supplier_name", "pallet_id", "skid_id", "skid_updated_at"):
            data = copy.deepcopy(self.result)
            data[field] = "different"
            self.assertFalse(self.validate(data)["is_pass"])
        changed = copy.deepcopy(self.catalog)
        changed["cases"]["test_cases"]["26413D_15-15"]["box_list"][0]["count"] += 1
        self.assertFalse(self.validate(self.result, catalog=changed)["is_pass"])
        changed = copy.deepcopy(self.catalog)
        skid = changed["skids"][self.result["skid_id"]]
        skid["pallet"]["max_height"] += 1
        self.assertFalse(self.validate(self.result, catalog=changed)["is_pass"])
        skid["pallet_id"] = None
        self.assertFalse(self.validate(self.result, catalog=changed)["is_pass"])

    def test_counts_and_derived_lists_are_recomputed(self):
        self.assertGreater(self.result_unplaced["unplaced_boxes_count"], 0)
        for field in ("input_boxes_count", "placed_boxes_count", "unplaced_boxes_count"):
            for value in (0, True, 1.5, None):
                with self.subTest(field=field, value=value):
                    data = copy.deepcopy(self.result_unplaced)
                    data[field] = value
                    self.assertFalse(self.validate(data)["is_pass"])
        for field in ("input_parts", "part_counts", "input_box_variants", "unplaced_boxes"):
            for value in (None, {}, []):
                with self.subTest(field=field, value=value):
                    data = copy.deepcopy(self.result_unplaced)
                    data[field] = value
                    self.assertFalse(self.validate(data)["is_pass"])
        for field in ("input_count", "placed_count", "unplaced_count"):
            data = copy.deepcopy(self.result)
            data["part_counts"][0][field] = True
            self.assertFalse(self.validate(data)["is_pass"])

    def test_input_model_lid_snapshot_is_verified_when_present(self):
        self.assertTrue(self.validate(self.result)["is_pass"])
        old_result = copy.deepcopy(self.result)
        del old_result["input_model_dimensions"]
        del old_result["input_lid_dimensions"]
        self.assertTrue(self.validate(old_result)["is_pass"])
        legacy = copy.deepcopy(old_result)
        pairs = dict.fromkeys((row["box_model_id"], row["lid_id"]) for row in legacy["part_counts"])
        legacy["input_model_lids"] = [
            {"box_model_id": model_id, "lid_id": lid_id,
             "box_dimensions": copy.deepcopy(self.result["input_model_dimensions"][model_id]),
             "lid_type": self.result["input_lid_dimensions"][lid_id]["type"],
             "lid_dimensions": {key: self.result["input_lid_dimensions"][lid_id][key]
                                for key in ("length", "width", "thickness")}}
            for model_id, lid_id in pairs
        ]
        self.assertTrue(self.validate(legacy)["is_pass"])
        for change in ("missing", "extra", "lid_type", "box", "lid", "boolean", "both", "old_tampered"):
            with self.subTest(change=change):
                data = copy.deepcopy(legacy if change == "old_tampered" else self.result)
                model_id = next(iter(self.result["input_model_dimensions"]))
                lid_id = next(iter(self.result["input_lid_dimensions"]))
                if change == "missing":
                    del data["input_model_dimensions"]
                elif change == "extra":
                    data["input_model_dimensions"]["unknown"] = data["input_model_dimensions"][model_id]
                elif change == "lid_type":
                    data["input_lid_dimensions"][lid_id]["type"] = "unknown"
                elif change == "box":
                    data["input_model_dimensions"][model_id]["height"] += 1
                elif change == "lid":
                    data["input_lid_dimensions"][lid_id]["thickness"] += 1
                elif change == "boolean":
                    data["input_model_dimensions"][model_id]["height"] = True
                elif change == "both":
                    data["input_model_lids"] = legacy["input_model_lids"]
                elif change == "old_tampered":
                    data["input_model_lids"][0]["box_dimensions"]["height"] += 1
                report = self.validate(data)
                self.assertFalse(report["is_pass"], report)

    def test_unbalanced_part_assignment_is_rejected(self):
        data = copy.deepcopy(self.result)
        first = data["boxes"][0]
        replacement = next(row for row in data["input_parts"]
                          if row["part_number"] != first["part_number"])
        for field in ("part_number", "supplier_name", "box_name", "box_id", "box_model_id", "lid_id"):
            first[field] = replacement[field]
        report = self.validate(data)
        self.assertFalse(report["is_pass"])
        self.assertTrue(any("返却率優先の品番配分" in item for item in report["violations"]))

    def test_nonfinite_numbers_order_and_fitting_are_rejected(self):
        for section, field, value in (
            ("position", "x", float("nan")), ("position", "z", float("inf")),
            ("dimensions", "height", -1), ("lid_dimensions", "width", float("inf")),
        ):
            with self.subTest(section=section, field=field):
                data = copy.deepcopy(self.result)
                data["boxes"][0][section][field] = value
                self.assertFalse(self.validate(data)["is_pass"])
        for field, value in (("order", 2), ("order", True), ("rotation", True),
                             ("fitting_depth", 99), ("supported_by", [1]), ("layer_index", -1)):
            data = copy.deepcopy(self.result)
            data["boxes"][0][field] = value
            self.assertFalse(self.validate(data)["is_pass"])
        data = copy.deepcopy(self.result)
        upper = next(box for box in data["boxes"] if box["supported_by"])
        upper["supported_by"] = []
        self.assertFalse(self.validate(data)["is_pass"])

    def test_pallet_settings_are_checked_against_authoritative_data(self):
        for key in ("length", "width", "height", "max_x_span", "max_y_span", "max_height"):
            data = copy.deepcopy(self.result)
            data["pallet"][key] += 100
            self.assertFalse(self.validate(data)["is_pass"])

    def test_geometry_and_lids_are_independent_of_success_summary(self):
        for change in ("shift", "floating", "lid", "height", "bottom", "rotation"):
            with self.subTest(change=change):
                data = copy.deepcopy(self.result)
                box = data["boxes"][-1]
                if change == "shift":
                    box["position"]["x"] += 20
                elif change == "floating":
                    box["position"]["z"] += 100
                elif change == "lid":
                    box["lid_dimensions"]["width"] += 10
                elif change == "height":
                    box["dimensions"]["height"] += 10
                elif change == "bottom":
                    data["boxes"][0]["position"]["z"] = 0
                elif change == "rotation":
                    box["rotation"] = 45
                data["summary"]["is_valid"] = True
                self.assertFalse(self.validate(data)["is_pass"])
        data = copy.deepcopy(self.result)
        data["summary"] = {"is_valid": False, "violations": ["not authoritative"],
                           "total_layers": self.result["summary"]["total_layers"]}
        self.assertTrue(self.validate(data)["is_pass"])

    def test_external_tp_column_keeps_same_lid_alignment_and_single_support(self):
        catalog = copy.deepcopy(self.catalog)
        data = copy.deepcopy(self.result)
        first = data["input_parts"][0]["part_number"]
        model_id = catalog["parts"][first]["box_model_id"]
        lid_id = catalog["parts"][first]["lid_id"]
        catalog["models"][model_id]["type"] = "TP"
        catalog["lids"][lid_id]["fit_type"] = "外嵌め"
        for box in data["boxes"]:
            box["lid_fit_type"] = "外嵌め"
        valid = self.validate(data, catalog)
        self.assertTrue(valid["is_pass"], valid["violations"])
        for change in ("offset", "multiple_supports"):
            with self.subTest(change=change):
                modified = copy.deepcopy(data)
                if change == "offset":
                    modified["boxes"][-1]["position"]["x"] += 0.02
                else:
                    modified["boxes"][1]["position"] = dict(modified["boxes"][0]["position"])
                report = self.validate(modified, catalog)
                self.assertFalse(report["is_pass"])
                self.assertTrue(any("コラム積み条件違反" in item for item in report["violations"]),
                                report["violations"])

    def test_external_tp_different_lids_require_separate_columns(self):
        catalog = copy.deepcopy(self.catalog)
        data = copy.deepcopy(self.result_unplaced)
        first, second = [row["part_number"] for row in data["input_parts"]]
        model_id = catalog["parts"][first]["box_model_id"]
        lid_id = catalog["parts"][first]["lid_id"]
        catalog["models"][model_id]["type"] = "TP"
        catalog["lids"][lid_id]["fit_type"] = "外嵌め"
        catalog["lids"]["別の外蓋"] = dict(catalog["lids"][lid_id], id="別の外蓋")
        catalog["models"][model_id]["compatible_lids"].append("別の外蓋")
        catalog["parts"][second]["lid_id"] = "別の外蓋"
        for field in ("boxes", "unplaced_boxes", "input_parts", "part_counts", "input_box_variants"):
            for row in data[field]:
                if row["part_number"] == second:
                    row["lid_id"] = "別の外蓋"
        data["input_lid_dimensions"]["別の外蓋"] = dict(data["input_lid_dimensions"][lid_id])
        for box in data["boxes"]:
            box["lid_fit_type"] = "外嵌め"
        data["algorithm_mode"] = "mixed"

        with self.subTest(arrangement="separate_columns"):
            report = self.validate(data, catalog)
            self.assertTrue(report["is_pass"], report["violations"])
            self.assertEqual(report["part_counts"], data["part_counts"])

        with self.subTest(arrangement="mixed_lid_column"):
            modified = copy.deepcopy(data)
            upper_first = next(box for box in modified["boxes"]
                               if box["supported_by"] and box["part_number"] == first)
            upper_second = next(box for box in modified["boxes"]
                                if box["supported_by"] and box["part_number"] == second)
            fields = ("part_number", "supplier_name", "box_name", "box_id", "box_model_id", "lid_id")
            first_identity = {field: upper_first[field] for field in fields}
            second_identity = {field: upper_second[field] for field in fields}
            upper_first.update(second_identity)
            upper_second.update(first_identity)
            report = self.validate(modified, catalog)
            self.assertFalse(report["is_pass"])
            self.assertTrue(any("コラム積み条件違反" in item for item in report["violations"]),
                            report["violations"])
            self.assertFalse(any("品番結果の検証エラー" in item for item in report["violations"]),
                             report["violations"])

    def test_saved_result_file_api_and_invalid_json(self):
        validator = PalletizeValidator(self.catalog["models"], self.catalog["lids"],
                                      self.catalog, self.revision, self.pallets)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            path.write_text(json.dumps(self.result, ensure_ascii=False), encoding="utf-8")
            self.assertTrue(validator.validate_case(str(path))["is_pass"])
            path.write_text("{", encoding="utf-8")
            self.assertFalse(validator.validate_case(str(path))["is_pass"])

    def fixture_run(self, directory):
        catalog = copy.deepcopy(self.catalog)
        catalog["cases"]["test_cases"] = {"26413D_15-15": catalog["cases"]["test_cases"]["26413D_15-15"]}
        catalog["cases"]["approval_state"] = {"26413D_15-15": True}
        path = Path(directory) / "results"
        path.mkdir()
        (path / "result_26413D_15-15.json").write_text(json.dumps(self.result), encoding="utf-8")
        counts = dict(cases=1, passed=1, failed=0, errors=0,
                      input=self.result["input_boxes_count"],
                      placed=self.result["placed_boxes_count"],
                      unplaced=self.result["unplaced_boxes_count"])
        manifest = dict(input_mode="part_number", catalog_revision=self.revision,
                        source="catalog_store", counts=counts,
                        cases=[dict(
                            name="26413D_15-15", result_file="result_26413D_15-15.json", status="PASS",
                            input=self.result["input_boxes_count"],
                            placed=self.result["placed_boxes_count"],
                            unplaced=self.result["unplaced_boxes_count"],
                        )])
        (path / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return catalog, path, manifest

    def test_run_reports_quantity_and_does_not_trust_manifest_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog, results, manifest = self.fixture_run(directory)
            with patch("supervisor.catalog_validation.load_catalog", return_value=(catalog, self.revision)), \
                 redirect_stdout(StringIO()):
                reports = Path(directory) / "reports"
                self.assertEqual(validate_catalog_run(ROOT, results, reports), 0)
                report = json.loads((reports / "report_26413D_15-15.json").read_text(encoding="utf-8"))
                self.assertEqual(report["part_counts"], self.result["part_counts"])
                self.assertTrue((reports / "validation_report.md").exists())
                with self.assertRaises(FileExistsError):
                    validate_catalog_run(ROOT, results, reports)
                data = copy.deepcopy(self.result)
                data["boxes"][0]["fitting_depth"] += 10
                (results / "result_26413D_15-15.json").write_text(json.dumps(data), encoding="utf-8")
                bad = Path(directory) / "bad"
                self.assertEqual(validate_catalog_run(ROOT, results, bad), 1)
                report = json.loads((bad / "report_26413D_15-15.json").read_text(encoding="utf-8"))
                self.assertFalse(report["is_pass"])
                summary = json.loads((bad / "validation_summary.json").read_text(encoding="utf-8"))
                self.assertEqual(summary["runner_counts"]["passed"], 1)
                self.assertEqual(summary["runner_counts"]["failed"], 0)
                self.assertEqual(summary["independent_counts"]["failed"], 1)

    def test_manifest_result_quantity_mismatch_is_reported_as_error(self):
        for field in ("input", "placed", "unplaced", "balanced"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                catalog, results, manifest = self.fixture_run(directory)
                fields = ("input", "unplaced") if field == "balanced" else (field,)
                for key in fields:
                    manifest["cases"][0][key] += 1
                    manifest["counts"][key] += 1
                (results / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                with patch("supervisor.catalog_validation.load_catalog",
                           return_value=(catalog, self.revision)), redirect_stdout(StringIO()):
                    target = Path(directory) / "reports"
                    self.assertEqual(validate_catalog_run(ROOT, results, target), 1)
                report = json.loads((target / "report_26413D_15-15.json").read_text(encoding="utf-8"))
                self.assertIn("実行一覧と一致しません", report["violations"][0])
                summary = json.loads((target / "validation_summary.json").read_text(encoding="utf-8"))
                self.assertEqual(summary["runner_counts"]["passed"], 1)
                self.assertEqual(summary["independent_counts"]["passed"], 0)
                self.assertEqual(summary["independent_counts"]["errors"], 1)
                self.assertEqual(summary["independent_counts"]["input"], 0)
                self.assertIn("| 26413D_15-15 | ERROR |",
                              (target / "validation_report.md").read_text(encoding="utf-8"))

    def test_runner_error_row_failed0_errors1_persists_report(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog, results, manifest = self.fixture_run(directory)
            manifest["cases"] = [dict(name="26413D_15-15", status="ERROR", error="calculation failed")]
            manifest["counts"] = dict(cases=1, passed=0, failed=0, errors=1, input=0, placed=0, unplaced=0)
            (results / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with patch("supervisor.catalog_validation.load_catalog", return_value=(catalog, self.revision)), \
                 redirect_stdout(StringIO()):
                target = Path(directory) / "report"
                self.assertEqual(validate_catalog_run(ROOT, results, target), 1)
                report = json.loads((target / "report_26413D_15-15.json").read_text(encoding="utf-8"))
                self.assertFalse(report["is_pass"])
                self.assertIn("計算時エラー", report["violations"][0])
                summary = json.loads((target / "validation_summary.json").read_text(encoding="utf-8"))
                self.assertEqual(summary["runner_counts"]["failed"], 0)
                self.assertEqual(summary["runner_counts"]["errors"], 1)
                self.assertEqual(summary["independent_counts"]["failed"], 0)
                self.assertEqual(summary["independent_counts"]["errors"], 1)
                self.assertIn("| 26413D_15-15 | ERROR |", (target / "validation_report.md").read_text(encoding="utf-8"))

    def test_manifest_missing_case_revision_wrong_file_and_stale_error_result(self):
        for change in ("missing", "revision", "filename", "case_name", "error"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                catalog, results, manifest = self.fixture_run(directory)
                if change == "missing":
                    manifest["cases"] = []
                elif change == "revision":
                    manifest["catalog_revision"] = "changed"
                elif change == "filename":
                    manifest["cases"][0]["result_file"] = "..\\result.json"
                elif change == "case_name":
                    data = copy.deepcopy(self.result)
                    data["test_name"] = "10194030J_11"
                    (results / "result_26413D_15-15.json").write_text(json.dumps(data), encoding="utf-8")
                    manifest["counts"] = dict(
                        cases=1, passed=1, failed=0, errors=0,
                        input=self.result["input_boxes_count"],
                        placed=self.result["placed_boxes_count"],
                        unplaced=self.result["unplaced_boxes_count"],
                    )
                elif change == "error":
                    manifest["cases"][0].update(status="ERROR", error="calculation failed")
                    manifest["counts"] = dict(cases=1, passed=0, failed=0, errors=1, input=0, placed=0, unplaced=0)
                (results / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                with patch("supervisor.catalog_validation.load_catalog", return_value=(catalog, self.revision)), \
                     redirect_stdout(StringIO()):
                    if change in ("case_name", "error"):
                        target = Path(directory) / "report"
                        self.assertEqual(validate_catalog_run(ROOT, results, target), 1)
                        report = json.loads((target / "report_26413D_15-15.json").read_text(encoding="utf-8"))
                        self.assertFalse(report["is_pass"])
                    else:
                        with self.assertRaises(ValueError):
                            validate_catalog_run(ROOT, results, Path(directory) / "report")

    def test_invalid_manifest_counts_are_rejected_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog, results, manifest = self.fixture_run(directory)
            manifest["counts"] = dict(cases=1, passed=True, failed=0, errors=0, input=30, placed=24, unplaced=6)
            (results / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with patch("supervisor.catalog_validation.load_catalog", return_value=(catalog, self.revision)), \
                 redirect_stdout(StringIO()), \
                 self.assertRaisesRegex(ValueError, "counts\\.passed"):
                validate_catalog_run(ROOT, results, Path(directory) / "report")

    def test_uses_loaded_catalog_pallet_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            catalog, results, _ = self.fixture_run(directory)

            def _catalog_pallets(_root, pallet_database=None):
                self.assertEqual(pallet_database, catalog["pallets"])
                return pallet_database

            with patch("supervisor.catalog_validation.load_catalog", return_value=(catalog, self.revision)), \
                 patch("supervisor.catalog_validation.catalog_pallets", side_effect=_catalog_pallets), \
                 redirect_stdout(StringIO()):
                self.assertEqual(validate_catalog_run(ROOT, results, Path(directory) / "report"), 0)

    def test_cli_rejects_stale_manifest_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            _, results, manifest = self.fixture_run(directory)
            manifest["catalog_revision"] = "stale"
            (results / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            run = subprocess.run([sys.executable, str(ROOT / "supervisor" / "validate.py"),
                                  "--results-dir", str(results), "--report-dir",
                                  str(Path(directory) / "reports")], capture_output=True, encoding="utf-8")
            self.assertEqual(run.returncode, 1)
            self.assertIn("再計算", run.stderr)


if __name__ == "__main__":
    unittest.main()
