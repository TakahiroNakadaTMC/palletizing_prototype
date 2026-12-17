"""Authoritative catalog and case storage."""

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import re
from typing import Any, Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from viewer.database_validation import (
    normalize_id, validate_catalog_databases, validate_part_case_references,
    validate_pallet_database,
)
from viewer.catalog_helpers import file_sha256, read_json as _read_json, supplier_name
from viewer.skid_catalog import (
    normalize_skids, record_skid_changes, skid_changes, skid_confirmation,
    skid_incomplete, validate_skids, normalize_skid_id, normalize_suppliers,
    validate_suppliers, apply_skid_renames, apply_supplier_corrections,
)

FILES = {
    "parts": "box_type_db.json", "models": "box_model_db.json",
    "lids": "lid_db.json", "skids": "skid_db.json",
    "suppliers": "supplier_db.json", "pallets": "pallet_db.json",
}


def _encoded(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _paths(root: Path) -> Dict[str, Path]:
    directory = root / "db"
    return {**{key: directory / filename for key, filename in FILES.items()},
            "cases": root / "tests" / "test_cases.json"}


def _revision(root: Path) -> str:
    hashes = {key: file_sha256(path) if path.exists() else None
              for key, path in _paths(root).items()}
    return hashlib.sha256(_encoded(hashes)).hexdigest()


def normalize_catalog(data: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize current DB and case records without historical metadata."""
    required = set(FILES) | {"cases"}
    if not isinstance(data, dict) or set(data) != required:
        raise ValueError("Current catalog databases and cases are required")
    result = copy.deepcopy(data)
    result["suppliers"] = normalize_suppliers(result["suppliers"])
    result["skids"] = normalize_skids(result["skids"])
    for collection in ("parts", "models", "lids"):
        if not isinstance(result[collection], dict):
            raise ValueError(collection + " must be an object")
        records = {}
        for key, record in result[collection].items():
            if not isinstance(record, dict) or record.get("id") != key:
                raise ValueError(collection + ": key and id must match")
            normalized = normalize_id(key)
            if normalized in records:
                raise ValueError("Duplicate normalized ID: " + normalized)
            record["id"] = normalized
            records[normalized] = record
        result[collection] = records
    for part in result["parts"].values():
        for field in ("supplier_name", "box_name", "box_model_id", "lid_id"):
            part[field] = (supplier_name(part.get(field)) if field == "supplier_name"
                           else normalize_id(part.get(field)))
    for model in result["models"].values():
        compatible = model.get("compatible_lids")
        if not isinstance(compatible, list):
            raise ValueError("compatible_lids must be a list")
        model["compatible_lids"] = [normalize_id(value) for value in compatible]
        if "aliases" in model:
            if not isinstance(model["aliases"], list):
                raise ValueError("aliases must be a list")
            model["aliases"] = [normalize_id(value) for value in model["aliases"]]
    for case in result["cases"]["test_cases"].values():
        case["supplier_name"] = supplier_name(case.get("supplier_name"))
        case["skid_id"] = normalize_skid_id(case.get("skid_id"))
        for row in case["box_list"]:
            row["part_number"] = normalize_id(row.get("part_number"))
    return result


def validate_catalog(data: Dict[str, Any]) -> None:
    """Validate current catalog records and references without migration history."""
    required = set(FILES) | {"cases"}
    if not isinstance(data, dict) or set(data) != required:
        raise ValueError("Catalog structure is invalid")
    validate_catalog_databases(data["parts"], data["models"], data["lids"])
    validate_pallet_database(data["pallets"])
    pallets = copy.deepcopy(data["pallets"])
    for pallet in pallets["pallets"].values():
        pallet["suppliers"] = list(dict.fromkeys(
            supplier_name(name) for name in pallet["suppliers"]))
    validate_suppliers(data["suppliers"])
    registered_suppliers = {record["supplier_name"] for record in data["suppliers"].values()}
    for part_id, part in data["parts"].items():
        if part["supplier_name"] not in registered_suppliers:
            raise ValueError("{}: supplier is not registered".format(part_id))
    for pallet_id, pallet in pallets["pallets"].items():
        for name in pallet["suppliers"]:
            if name not in registered_suppliers:
                raise ValueError("{}: pallet supplier is not registered".format(pallet_id))
    validate_skids(data["skids"], data["parts"], pallets, data["suppliers"])
    validate_staged_cases(data["cases"], data["parts"], data["skids"])


def validate_staged_cases(bundle: Dict[str, Any], parts: Dict[str, Any],
                          skids: Dict[str, Any]) -> None:
    """Validate saved case definitions, quantities, and skid references."""
    if (not isinstance(bundle, dict) or set(bundle) != {"schema_version", "test_cases", "approval_state"}
            or bundle["schema_version"] != 2
            or not isinstance(bundle["test_cases"], dict)
            or not isinstance(bundle["approval_state"], dict)
            or set(bundle["test_cases"]) != set(bundle["approval_state"])):
        raise ValueError("ケースと実行対象状態の構成が不正です")
    for case_id, case in bundle["test_cases"].items():
        if not isinstance(case_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,119}", case_id):
            raise ValueError("ケースIDは英数字・ハイフン・下線で指定してください")
        if (not isinstance(case, dict) or case.get("name") != case_id
                or set(case) != {"name", "description", "supplier_name", "skid_id", "box_list"}
                or not isinstance(case.get("description"), str) or not case["description"].strip()
                or type(bundle["approval_state"][case_id]) is not bool):
            raise ValueError(case_id + ": 名前・説明・採用状態が不正です")
        validate_part_case_references(case, parts)
        if any(set(row) != {"part_number", "count"} for row in case["box_list"]):
            raise ValueError(case_id + ": 箱行には品番と数量だけを保存してください")
        skid_id = case.get("skid_id")
        if not isinstance(skid_id, str) or skid_id not in skids:
            raise ValueError(case_id + ": KEY2がスキッドDBにありません")
        skid = skids[skid_id]
        if case["supplier_name"] != skid["supplier_name"]:
            raise ValueError(case_id + ": ケースとスキッドの仕入先が一致しません")
        if any(row["part_number"] not in skid["part_numbers"] for row in case["box_list"]):
            raise ValueError(case_id + ": 使用中の品番を候補から削除できません。先にケースを修正してください")


def catalog_pallets(root: Path, pallet_database: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Read the physical pallet database and normalize supplier aliases for consumers."""
    pallets = validate_pallet_database(
        _read_json(root / "db" / "pallet_db.json") if pallet_database is None
        else copy.deepcopy(pallet_database))
    for pallet in pallets["pallets"].values():
        pallet["suppliers"] = list(dict.fromkeys(supplier_name(name) for name in pallet["suppliers"]))
    return pallets


def load_catalog(root: Path) -> Tuple[Dict[str, Any], str]:
    """保存済みカタログと変更検出用の版を取得する。"""
    revision = _revision(root)
    data = {key: _read_json(path) for key, path in _paths(root).items()
            if key != "cases" or path.exists()}
    validate_catalog(data)
    if revision != _revision(root):
        raise ValueError("読み込み中にDBが更新されました。再読み込みしてください")
    return data, revision


def save_catalog(root: Path, data: Dict[str, Any], expected_revision: Optional[str],
                 confirmation: Optional[str] = None,
                 skid_renames: Optional[Dict[str, str]] = None) -> str:
    """Validate and atomically save current DB and case files."""
    normalized = normalize_catalog(data)
    paths = _paths(root)
    directory = paths["parts"].parent
    directory.mkdir(parents=True, exist_ok=True)
    lock = directory / ".save.lock"
    try:
        descriptor = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as error:
        raise ValueError("Review the impact of skid changes before saving") from error
    os.close(descriptor)
    staged: Dict[str, Path] = {}
    backups: Dict[str, Path] = {}
    replaced = []
    retain_backups = False
    try:
        if expected_revision is None:
            if any(path.exists() for path in paths.values()):
                raise ValueError("Existing databases cannot be overwritten by an initial save")
            validate_catalog(normalized)
        elif expected_revision != _revision(root):
            raise ValueError("Database changed; reload and review before continuing")
        if expected_revision is not None:
            current, current_revision = load_catalog(root)
            if current_revision != expected_revision:
                raise ValueError("Database changed; reload and review before continuing")
            renames = apply_skid_renames(
                current, normalized, {} if skid_renames is None else skid_renames)
            supplier_changes = apply_supplier_corrections(current, normalized)
            changes = skid_changes(current, normalized, renames)
            if (changes or supplier_changes) and confirmation != skid_confirmation(
                    expected_revision, changes, supplier_changes):
                raise ValueError("Review the impact of skid changes before saving")
            record_skid_changes(current, normalized, renames)
            _reject_migration_dependent_renames(current, normalized)
            validate_catalog(normalized)
            _check_new_cases(current, normalized, renames)
        for key, path in paths.items():
            if expected_revision is not None and normalized[key] == current[key]:
                continue
            for content, collection in (
                (_encoded(normalized[key]), staged),
                (path.read_bytes() if path.exists() else None, backups),
            ):
                if content is None:
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=str(path.parent), prefix=".catalog-",
                                                 suffix=".tmp", delete=False) as temporary:
                    collection[key] = Path(temporary.name)
                    temporary.write(content)
                    temporary.flush()
                    os.fsync(temporary.fileno())
        try:
            for key, path in paths.items():
                if key not in staged:
                    continue
                os.replace(str(staged[key]), str(path))
                replaced.append(key)
        except OSError as error:
            rollback_errors = []
            for key in reversed(replaced):
                try:
                    if key in backups:
                        os.replace(str(backups[key]), str(paths[key]))
                    else:
                        paths[key].unlink()
                except OSError as rollback_error:
                    rollback_errors.append(str(rollback_error))
            if rollback_errors:
                retain_backups = True
                raise OSError("Save and rollback failed: {} / {}. Recovery copies: {}".format(
                    error, "; ".join(rollback_errors),
                    ", ".join(str(path) for path in backups.values() if path.exists()))) from error
            raise
        return _revision(root)
    finally:
        for path in list(staged.values()) + ([] if retain_backups else list(backups.values())):
            if path.exists():
                path.unlink()
        lock.unlink()


def _reject_migration_dependent_renames(current: Dict[str, Any],
                                         draft: Dict[str, Any]) -> None:
    """Reject ID-only replacements and referenced ID rewiring without migration history."""
    def references(data: Dict[str, Any], collection: str, record_id: str) -> bool:
        if collection == "parts":
            return (any(record_id in skid["part_numbers"] for skid in data["skids"].values())
                    or any(row["part_number"] == record_id
                           for case in data["cases"]["test_cases"].values()
                           for row in case["box_list"]))
        if collection == "models":
            return any(part["box_model_id"] == record_id for part in data["parts"].values())
        if collection == "lids":
            return (any(part["lid_id"] == record_id for part in data["parts"].values())
                    or any(record_id in model["compatible_lids"]
                           for model in data["models"].values()))
        return any(skid["pallet_id"] == record_id for skid in data["skids"].values())

    def without_id(record: Dict[str, Any]) -> Dict[str, Any]:
        return {key: value for key, value in record.items() if key != "id"}

    for collection in ("parts", "models", "lids"):
        previous, updated = current[collection], draft[collection]
        removed, added = set(previous) - set(updated), set(updated) - set(previous)
        for old_id in removed:
            if references(current, collection, old_id) and any(
                    references(draft, collection, new_id) for new_id in added):
                raise ValueError("{} ID changes require migration history and are disabled".format(collection))
            old_payload = without_id(previous[old_id])
            if any(old_payload == without_id(updated[new_id]) for new_id in added):
                raise ValueError("{} ID changes require migration history and are disabled".format(collection))

    previous = current["pallets"]["pallets"]
    updated = draft["pallets"]["pallets"]
    removed, added = set(previous) - set(updated), set(updated) - set(previous)
    for old_id in removed:
        if references(current, "pallets", old_id) and any(
                references(draft, "pallets", new_id) for new_id in added):
            raise ValueError("pallets ID changes require migration history and are disabled")
        old_payload = without_id(previous[old_id])
        if any(old_payload == without_id(updated[new_id]) for new_id in added):
            raise ValueError("pallets ID changes require migration history and are disabled")


def _check_new_cases(current: Dict[str, Any], draft: Dict[str, Any],
                     renames: Dict[str, str]) -> None:
    for name, case in draft["cases"]["test_cases"].items():
        old = current["cases"]["test_cases"].get(name)
        if (old is None or renames.get(old["skid_id"], old["skid_id"]) != case["skid_id"]) and skid_incomplete(
                draft["skids"][case["skid_id"]]):
            raise ValueError(name + ": Review skid changes before saving")


def preview_skid_changes(root: Path, skids: Optional[Dict[str, Any]],
                         expected_revision: str,
                         updates: Optional[Dict[str, Any]] = None,
                         skid_renames: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    current, revision = load_catalog(root)
    if expected_revision != revision:
        raise ValueError("Database changed; reload and review before continuing")
    draft = copy.deepcopy(current)
    if skids is not None:
        draft["skids"] = skids
    if updates:
        draft.update(updates)
    draft = normalize_catalog(draft)
    renames = apply_skid_renames(current, draft, {} if skid_renames is None else skid_renames)
    supplier_changes = apply_supplier_corrections(current, draft)
    changes = skid_changes(current, draft, renames)
    record_skid_changes(current, draft, renames)
    validate_catalog(draft)
    _check_new_cases(current, draft, renames)
    return dict(changes=changes, supplier_changes=supplier_changes,
                confirmation=skid_confirmation(revision, changes, supplier_changes))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", nargs="?", choices=("check",), default="check",
                        help="Validate current DB and case data")
    try:
        data, revision = load_catalog(ROOT)
        output = {"parts": len(data["parts"]), "models": len(data["models"]),
                  "lids": len(data["lids"]), "skids": len(data["skids"]),
                  "suppliers": len(data["suppliers"]),
                  "pallets": len(data["pallets"]["pallets"]),
                  "cases": len(data["cases"]["test_cases"]), "revision": revision}
        print(json.dumps(output, ensure_ascii=False, indent=2))
        print("Validated the current catalog and cases.")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, "Catalog validation failed: {}\n".format(error))
    return 0


if __name__ == "__main__":
    sys.exit(main())
