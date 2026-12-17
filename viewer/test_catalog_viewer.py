import copy
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from viewer.catalog_http import handle_catalog
from viewer.catalog_store import (
    _paths, _reject_migration_dependent_renames, load_catalog,
    preview_skid_changes, save_catalog,
)
from viewer.database_validation import STANDARD_PALLET


VIEWER_DIR = Path(__file__).resolve().parent


def fixture_data():
    supplier = "Supplier A"
    return {
        "parts": {
            "PART-A": {"id": "PART-A", "supplier_name": supplier, "box_name": "Box A",
                       "box_model_id": "MODEL-A", "lid_id": "LID-A"},
        },
        "models": {
            "MODEL-A": {"id": "MODEL-A", "type": "NON_TP", "length": 600, "width": 400,
                        "height": 200, "fitting_depth": 10, "rib_thickness": 5,
                        "compatible_lids": ["LID-A"]},
        },
        "lids": {
            "LID-NONE": {"id": "LID-NONE", "type": "NONE", "fit_type": "なし",
                         "length": 0, "width": 0, "thickness": 0},
            "LID-A": {"id": "LID-A", "type": "OTHER", "fit_type": "内嵌め",
                      "length": 600, "width": 400, "thickness": 10},
        },
        "skids": {
            "0001AA": {"id": "0001AA", "supplier_name": supplier, "pallet_id": "PALLET-A",
                        "pallet": {"max_x_span": 1000, "max_y_span": 800, "max_height": 1200},
                        "part_numbers": ["PART-A"], "updated_at": "", "history": []},
        },
        "suppliers": {"0001": {"id": "0001", "supplier_name": supplier}},
        "pallets": {"pallets": {
            "STANDARD_1200x1000x130": copy.deepcopy(STANDARD_PALLET),
            "PALLET-A": {"id": "PALLET-A", "model": "PALLET-A", "length": 1000,
                         "width": 800, "height": 120, "suppliers": [supplier]},
        }},
        "cases": {"schema_version": 2,
                  "test_cases": {"CASE-A": {"name": "CASE-A", "description": "Fixture case",
                                               "supplier_name": supplier, "skid_id": "0001AA",
                                               "box_list": [{"part_number": "PART-A", "count": 1}]}},
                  "approval_state": {"CASE-A": False}},
    }


class FakeHandler:
    def __init__(self):
        self.headers = {"Content-Length": "0"}
        self.rfile = io.BytesIO()
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers = {}

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def log_error(self, *args):
        pass

    def response_json(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


class CatalogViewerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="_catalog_test_", dir=str(VIEWER_DIR)))
        (self.root / "db").mkdir()
        (self.root / "tests").mkdir()
        data = fixture_data()
        for name, path in _paths(self.root).items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data[name], ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(str(self.root), ignore_errors=True)

    def test_paths_and_load_save_need_no_migration_file(self):
        paths = _paths(self.root)
        self.assertEqual(paths["parts"], self.root / "db" / "box_type_db.json")
        self.assertEqual(paths["models"], self.root / "db" / "box_model_db.json")
        self.assertEqual(paths["lids"], self.root / "db" / "lid_db.json")
        self.assertEqual(paths["skids"], self.root / "db" / "skid_db.json")
        self.assertEqual(paths["suppliers"], self.root / "db" / "supplier_db.json")
        self.assertEqual(paths["pallets"], self.root / "db" / "pallet_db.json")
        self.assertEqual(paths["cases"], self.root / "tests" / "test_cases.json")
        self.assertFalse((self.root / "migration.json").exists())

        data, revision = load_catalog(self.root)
        data["parts"]["PART-A"]["box_name"] = "Edited box"
        save_catalog(self.root, data, revision)
        loaded, _ = load_catalog(self.root)
        self.assertEqual(loaded["parts"]["PART-A"]["box_name"], "Edited box")
        self.assertFalse((self.root / "migration.json").exists())

    def test_rename_endpoints_are_rejected_directly(self):
        for path in ("/api/catalog/rename-preview", "/api/catalog/rename"):
            for method in ("POST", "GET"):
                handler = FakeHandler()
                self.assertTrue(handle_catalog(handler, self.root, method, path))
                self.assertEqual(handler.status, 410)

    def test_ui_does_not_offer_migration_dependent_renames(self):
        source = (VIEWER_DIR / "catalog_viewer.js").read_text(encoding="utf-8")
        for marker in ("renameRecord", "rename-preview", "'/rename'", "名前変更"):
            self.assertNotIn(marker, source)
        self.assertIn("for (const key of ['model', 'length', 'width', 'height'])", source)
        self.assertIn("$(`field-${key}`).disabled = true", source)

    def test_save_rejects_unreferenced_id_replacement(self):
        data, revision = load_catalog(self.root)
        unused_part = dict(data["parts"]["PART-A"], id="PART-UNUSED")
        data["parts"]["PART-UNUSED"] = unused_part
        data["skids"]["0001AA"]["part_numbers"] = ["PART-UNUSED"]
        data["cases"]["test_cases"]["CASE-A"]["box_list"][0]["part_number"] = "PART-UNUSED"
        preview = preview_skid_changes(
            self.root, data["skids"], revision,
            updates={"parts": data["parts"], "cases": data["cases"]})
        revision = save_catalog(self.root, data, revision, preview["confirmation"])

        data, revision = load_catalog(self.root)
        data["parts"]["PART-B"] = dict(data["parts"].pop("PART-A"), id="PART-B")
        request = json.dumps({"revision": revision, "parts": data["parts"]}).encode("utf-8")
        handler = FakeHandler()
        handler.headers["Content-Length"] = str(len(request))
        handler.rfile = io.BytesIO(request)
        self.assertTrue(handle_catalog(handler, self.root, "POST", "/api/catalog/save"))
        self.assertEqual(handler.status, 400)
        self.assertIn("parts", handler.response_json()["message"])

        saved, _ = load_catalog(self.root)
        self.assertIn("PART-A", saved["parts"])
        self.assertNotIn("PART-B", saved["parts"])

    def test_save_allows_unrelated_delete_and_create(self):
        data, revision = load_catalog(self.root)
        data["parts"]["PART-UNUSED"] = dict(data["parts"]["PART-A"], id="PART-UNUSED")
        revision = save_catalog(self.root, data, revision)

        data, revision = load_catalog(self.root)
        data["parts"].pop("PART-UNUSED")
        data["parts"]["PART-NEW"] = dict(
            data["parts"]["PART-A"], id="PART-NEW", box_name="Different box")
        save_catalog(self.root, data, revision)

        saved, _ = load_catalog(self.root)
        self.assertNotIn("PART-UNUSED", saved["parts"])
        self.assertIn("PART-NEW", saved["parts"])

    def test_save_rejects_referenced_id_changes_for_all_renameable_records(self):
        data, _ = load_catalog(self.root)
        draft = copy.deepcopy(data)
        draft["parts"]["PART-B"] = dict(draft["parts"].pop("PART-A"), id="PART-B")
        draft["skids"]["0001AA"]["part_numbers"] = ["PART-B"]
        draft["cases"]["test_cases"]["CASE-A"]["box_list"][0]["part_number"] = "PART-B"

        current, _ = load_catalog(self.root)
        with self.assertRaisesRegex(ValueError, "parts"):
            _reject_migration_dependent_renames(current, draft)

        draft = copy.deepcopy(data)
        draft["models"]["MODEL-B"] = dict(draft["models"].pop("MODEL-A"), id="MODEL-B")
        draft["parts"]["PART-A"]["box_model_id"] = "MODEL-B"
        with self.assertRaisesRegex(ValueError, "models"):
            _reject_migration_dependent_renames(data, draft)

        draft = copy.deepcopy(data)
        draft["lids"]["LID-B"] = dict(draft["lids"].pop("LID-A"), id="LID-B")
        draft["parts"]["PART-A"]["lid_id"] = "LID-B"
        draft["models"]["MODEL-A"]["compatible_lids"] = ["LID-B"]
        with self.assertRaisesRegex(ValueError, "lids"):
            _reject_migration_dependent_renames(data, draft)

        draft = copy.deepcopy(data)
        draft["pallets"]["pallets"]["PALLET-B"] = dict(
            draft["pallets"]["pallets"].pop("PALLET-A"), id="PALLET-B")
        draft["skids"]["0001AA"]["pallet_id"] = "PALLET-B"
        with self.assertRaisesRegex(ValueError, "pallets"):
            _reject_migration_dependent_renames(data, draft)

    def test_skid_id_change_keeps_confirmation_and_history_flow(self):
        data, revision = load_catalog(self.root)
        renamed = data["skids"].pop("0001AA")
        renamed["id"] = "0001AB"
        data["skids"]["0001AB"] = renamed
        mapping = {"0001AA": "0001AB"}
        preview = preview_skid_changes(self.root, data["skids"], revision,
                                       skid_renames=mapping)
        save_catalog(self.root, data, revision, preview["confirmation"], mapping)
        saved, _ = load_catalog(self.root)
        self.assertEqual(saved["cases"]["test_cases"]["CASE-A"]["skid_id"], "0001AB")
        history = saved["skids"]["0001AB"]["history"]
        self.assertEqual(history[-1]["previous_id"], "0001AA")
        self.assertEqual(history[-1]["skid_id"], "0001AB")

    def test_supplier_name_correction_keeps_confirmation_and_reference_updates(self):
        data, revision = load_catalog(self.root)
        data["suppliers"]["0001"]["supplier_name"] = "Supplier A corrected"
        preview = preview_skid_changes(self.root, None, revision,
                                       updates={"suppliers": data["suppliers"]})
        save_catalog(self.root, data, revision, preview["confirmation"])
        saved, _ = load_catalog(self.root)
        self.assertEqual(saved["parts"]["PART-A"]["supplier_name"], "Supplier A corrected")
        self.assertEqual(saved["skids"]["0001AA"]["supplier_name"], "Supplier A corrected")
        self.assertEqual(saved["cases"]["test_cases"]["CASE-A"]["supplier_name"],
                         "Supplier A corrected")
        self.assertEqual(saved["pallets"]["pallets"]["PALLET-A"]["suppliers"],
                         ["Supplier A corrected"])


if __name__ == "__main__":
    unittest.main()
