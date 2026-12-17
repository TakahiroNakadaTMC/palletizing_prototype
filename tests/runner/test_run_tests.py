import contextlib
import io
import shutil
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import run_tests


class RunCatalogTestsTests(unittest.TestCase):
    def setUp(self):
        self.output_dir = Path(__file__).resolve().parent / ("unit-output-" + uuid.uuid4().hex)

    def tearDown(self):
        if self.output_dir.exists():
            shutil.rmtree(self.output_dir)

    def test_approved_cases_are_classified_and_manifest_quantities_are_aggregated(self):
        cases = {
            "approved-pass": {"name": "approved-pass"},
            "approved-fail": {"name": "approved-fail"},
            "approved-error": {"name": "approved-error"},
            "not-approved": {"name": "not-approved"},
        }
        data = {
            "cases": {
                "test_cases": cases,
                "approval_state": {
                    "approved-pass": True,
                    "approved-fail": True,
                    "approved-error": True,
                    "not-approved": False,
                },
            },
            "pallets": {"pallets": {}},
        }
        load_catalog = Mock(return_value=(data, "catalog-revision"))
        catalog_pallets = Mock(return_value={})
        resolve_skid_case = Mock(side_effect=lambda case, _catalog: case)
        resolve_pallet_spec = Mock(side_effect=lambda case, _pallets: case)

        def run_case(name, *_args):
            if name == "approved-error":
                raise ValueError("mock execution error")
            valid = name == "approved-pass"
            input_count = 3 if valid else 4
            placed_count = input_count if valid else 2
            return {
                "summary": {"is_valid": valid, "violations": [] if valid else ["mock failure"]},
                "input_boxes_count": input_count,
                "placed_boxes_count": placed_count,
                "unplaced_boxes_count": input_count - placed_count,
            }

        run_catalog_case = Mock(side_effect=run_case)
        save_result = Mock()
        apis = (
            run_catalog_case,
            resolve_pallet_spec,
            catalog_pallets,
            load_catalog,
            resolve_skid_case,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(run_tests, "_load_apis", return_value=apis), \
                patch.object(run_tests, "_save_result_atomic", save_result), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exit_code = run_tests.run_catalog_tests(self.output_dir)

        self.assertEqual(exit_code, 1)
        self.assertEqual([call.args[0] for call in run_catalog_case.call_args_list], [
            "approved-pass", "approved-fail", "approved-error",
        ])
        self.assertIn("PASS [approved-pass]: 3/3箱 / 未配置0箱", stdout.getvalue())
        self.assertIn("FAIL [approved-fail]: 2/4箱 / 未配置2箱", stdout.getvalue())
        self.assertIn("ERROR [approved-error]: mock execution error", stderr.getvalue())

        saved = {call.args[0].name: call.args[1] for call in save_result.call_args_list}
        self.assertEqual(set(saved), {"result_approved-pass.json", "result_approved-fail.json", "run_manifest.json"})
        manifest = saved["run_manifest.json"]
        self.assertEqual(manifest["input_mode"], "part_number")
        self.assertEqual(manifest["source"], "catalog_store")
        self.assertEqual(manifest["catalog_revision"], "catalog-revision")
        self.assertEqual(manifest["counts"], {
            "cases": 3,
            "passed": 1,
            "failed": 1,
            "errors": 1,
            "input": 7,
            "placed": 5,
            "unplaced": 2,
        })
        self.assertEqual([row["status"] for row in manifest["cases"]], ["PASS", "FAIL", "ERROR"])
        self.assertEqual(manifest["cases"][2]["error"], "mock execution error")


if __name__ == "__main__":
    unittest.main()
