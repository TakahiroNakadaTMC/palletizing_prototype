#!/usr/bin/env python3
"""Run approved part-number cases from the current catalog into a new result folder."""

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Optional


BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parents[1]
DEFAULT_RESULTS_ROOT = BASE_DIR / "catalog_results"


def _timestamped_output_dir(base_dir: Path) -> Path:
    stem = "run_" + datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = base_dir / stem
    suffix = 1
    while candidate.exists():
        candidate = base_dir / "{}_{}".format(stem, suffix)
        suffix += 1
    return candidate


def _save_result_atomic(path: Path, payload: dict) -> None:
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=str(path.parent), mode="w", encoding="utf-8", delete=False, suffix=".tmp"
        ) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(payload, temporary, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(str(temporary_path), str(path))
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _load_apis():
    """Load current repository APIs lazily so unit tests can mock them without data access."""
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))

    from palletizing.catalog import run_catalog_case
    from palletizing.cli import resolve_pallet_spec
    from viewer.catalog_store import catalog_pallets, load_catalog
    from viewer.skid_catalog import resolve_skid_case

    return run_catalog_case, resolve_pallet_spec, catalog_pallets, load_catalog, resolve_skid_case


def run_catalog_tests(output_dir: Optional[Path] = None) -> int:
    run_catalog_case, resolve_pallet_spec, catalog_pallets, load_catalog, resolve_skid_case = _load_apis()

    data, revision = load_catalog(PROJECT_ROOT)
    cases = data["cases"]["test_cases"]
    approval = data["cases"]["approval_state"]
    selected = [(name, case) for name, case in cases.items() if approval.get(name) is True]
    if not selected:
        raise ValueError("品番方式の採用済みケースがありません")

    output_dir = Path(output_dir) if output_dir is not None else _timestamped_output_dir(DEFAULT_RESULTS_ROOT)
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=False)
    pallets = catalog_pallets(PROJECT_ROOT, data["pallets"])

    rows = []
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    print("結果フォルダ: {}".format(output_dir))
    for name, case in selected:
        start = time.monotonic()
        try:
            resolved_case = resolve_skid_case(case, data)
            result = run_catalog_case(
                name, resolved_case, data, resolve_pallet_spec(resolved_case, pallets), revision
            )
            result_path = output_dir / ("result_" + name + ".json")
            _save_result_atomic(result_path, result)
            status = "PASS" if result["summary"]["is_valid"] else "FAIL"
            row = dict(
                name=name,
                status=status,
                input=result["input_boxes_count"],
                placed=result["placed_boxes_count"],
                unplaced=result["unplaced_boxes_count"],
                violations=result["summary"]["violations"],
                result_file=result_path.name,
            )
            print("{} [{}]: {}/{}箱 / 未配置{}箱".format(
                status, name, row["placed"], row["input"], row["unplaced"]))
        except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
            row = dict(name=name, status="ERROR", error=str(error))
            print("ERROR [{}]: {}".format(name, error), file=sys.stderr)
        row["elapsed_seconds"] = round(time.monotonic() - start, 3)
        rows.append(row)

    counts = dict(
        cases=len(rows),
        passed=sum(row["status"] == "PASS" for row in rows),
        failed=sum(row["status"] == "FAIL" for row in rows),
        errors=sum(row["status"] == "ERROR" for row in rows),
        input=sum(row.get("input", 0) for row in rows),
        placed=sum(row.get("placed", 0) for row in rows),
        unplaced=sum(row.get("unplaced", 0) for row in rows),
    )
    manifest = dict(
        input_mode="part_number",
        source="catalog_store",
        catalog_revision=revision,
        started_at=started_at,
        completed_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        counts=counts,
        cases=rows,
    )
    _save_result_atomic(output_dir / "run_manifest.json", manifest)
    print(json.dumps(counts, ensure_ascii=False))
    return 1 if counts["failed"] or counts["errors"] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="採用済み品番ケースの一括実行")
    parser.add_argument("--output-dir", type=Path, help="新しい結果出力フォルダ（省略時は時刻名）")
    args = parser.parse_args()
    try:
        return run_catalog_tests(args.output_dir)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, "品番方式の一括実行エラー: {}\n".format(error))


if __name__ == "__main__":
    sys.exit(main())
