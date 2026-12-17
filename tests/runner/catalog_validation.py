"""Resolve and independently check current part-number result identity."""

import copy
import math
from collections import Counter
from fractions import Fraction
from typing import Any, Dict, List, Optional, Tuple

from viewer.skid_catalog import resolve_skid_case

IDENTITY_FIELDS = ("part_number", "supplier_name", "box_name", "box_id", "box_model_id", "lid_id")

def _integer(value: Any, label: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(label + ": 不正な整数です")
    return value

def _number(value: Any, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(label + ": 有限の数値が必要です")
    return value

def resolve_catalog_result(
    data: Dict[str, Any], catalog: Optional[Dict[str, Any]], revision: Optional[str],
    pallets: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """数量・品番・固定蓋等を検証後、幾何判定用のモデルIDに解決する。"""
    if catalog is None or revision is None or pallets is None:
        raise ValueError("品番DBを読み込んで検証してください（--results-dir）")
    if (data.get("schema_version") != 2 or data.get("input_mode") != "part_number"
            or data.get("coordinate_reference") != "combined_footprint_min_xy_top_z"):
        raise ValueError("品番結果の形式・座標基準が不正です")
    if data.get("catalog_revision") != revision:
        raise ValueError("結果と現在のDB・ケースの照合値が異なります。再計算してください")
    name = data.get("test_name")
    cases = catalog.get("cases", {}).get("test_cases", {})
    if not isinstance(name, str) or name not in cases:
        raise ValueError("結果のケース名が保存済み品番ケースにありません")
    case = resolve_skid_case(cases[name], catalog)
    skid = catalog["skids"][case["skid_id"]]
    if (data.get("skid_id") != case["skid_id"]
            or data.get("skid_updated_at") != skid["updated_at"]):
        raise ValueError("結果のKEY2・スキッド更新日時が現在のDBと一致しません")
    if data.get("supplier_name") != case["supplier_name"] or data.get("pallet_id") != case["pallet_id"]:
        raise ValueError("結果の仕入先・パレットIDがケースと一致しません")
    pallet = pallets["pallets"][case["pallet_id"]]
    expected_pallet = {key: pallet[key] for key in ("length", "width", "height")}
    expected_pallet.update(case["pallet"])
    if not isinstance(data.get("pallet"), dict):
        raise ValueError("結果のパレット設定がありません")
    for key, expected in expected_pallet.items():
        if _number(data["pallet"].get(key), "pallet." + key) != expected:
            raise ValueError("結果のパレット設定がDB・ケースと異なります: " + key)

    expected_counts: Dict[str, int] = {}
    for row in case["box_list"]:
        key = row["part_number"]
        expected_counts[key] = expected_counts.get(key, 0) + row["count"]
    parts = catalog["parts"]
    identities = {
        key: dict(part_number=key, box_id=parts[key]["box_name"],
                  **{field: parts[key][field] for field in
                     ("supplier_name", "box_name", "box_model_id", "lid_id")})
        for key in expected_counts
    }

    def identity(row: Any) -> str:
        if not isinstance(row, dict):
            raise ValueError("箱・品番行はオブジェクトが必要です")
        key = row.get("part_number")
        if not isinstance(key, str) or key not in identities:
            raise ValueError("投入していない品番が結果にあります")
        if any(row.get(field) != identities[key][field] for field in IDENTITY_FIELDS):
            raise ValueError(key + ": 箱名称・共通モデル・仕入先・固定蓋がDBと一致しません")
        return key

    boxes = data.get("boxes")
    if not isinstance(boxes, list):
        raise ValueError("配置箱一覧がありません")
    placed: Counter = Counter()
    orders = []
    model_groups: Dict[Tuple[str, str], List[str]] = {}
    for key in expected_counts:
        part = parts[key]
        model_groups.setdefault((part["box_model_id"], part["lid_id"]), []).append(key)
    if "input_model_dimensions" in data or "input_lid_dimensions" in data:
        if "input_model_lids" in data:
            raise ValueError("投入箱・蓋の寸法記録が重複しています")
        for field, database, ids, axes in (
            ("input_model_dimensions", catalog["models"], {pair[0] for pair in model_groups},
             ("length", "width", "height")),
            ("input_lid_dimensions", catalog["lids"], {pair[1] for pair in model_groups},
             ("length", "width", "thickness")),
        ):
            records = data.get(field)
            if not isinstance(records, dict) or set(records) != ids:
                raise ValueError("投入箱・蓋の寸法一覧がケースと一致しません: " + field)
            for item_id, dimensions in records.items():
                if not isinstance(dimensions, dict):
                    raise ValueError("投入箱・蓋の寸法がありません")
                if field == "input_lid_dimensions" and dimensions.get("type") != database[item_id]["type"]:
                    raise ValueError("投入蓋の規格がDBと一致しません")
                for axis in axes:
                    if _number(dimensions.get(axis), field + "." + axis) != database[item_id][axis]:
                        raise ValueError("投入箱・蓋の寸法がDBと一致しません")
    if "input_model_lids" in data:
        rows = data["input_model_lids"]
        if not isinstance(rows, list) or len(rows) != len(model_groups):
            raise ValueError("投入箱・蓋の寸法一覧が不正です")
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("投入箱・蓋の寸法一覧が不正です")
            model_id, lid_id = row.get("box_model_id"), row.get("lid_id")
            if not isinstance(model_id, str) or not isinstance(lid_id, str):
                raise ValueError("投入箱・蓋のIDが不正です")
            pair = (model_id, lid_id)
            if pair not in model_groups or pair in seen:
                raise ValueError("投入箱・蓋の組み合わせがケースと一致しません")
            seen.add(pair)
            lid = catalog["lids"][lid_id]
            if row.get("lid_type") != lid["type"]:
                raise ValueError("投入蓋の規格がDBと一致しません")
            for field, source, axes in (
                ("box_dimensions", catalog["models"][model_id], ("length", "width", "height")),
                ("lid_dimensions", lid, ("length", "width", "thickness")),
            ):
                dimensions = row.get(field)
                if not isinstance(dimensions, dict):
                    raise ValueError("投入箱・蓋の寸法がありません")
                for axis in axes:
                    if _number(dimensions.get(axis), field + "." + axis) != source[axis]:
                        raise ValueError("投入箱・蓋の寸法がDBと一致しません")
    allocation_counts: Counter = Counter()
    for box in boxes:
        key = identity(box)
        order = _integer(box.get("order"), key + ".order", 1)
        orders.append(order)
        placed[key] += 1
        if box.get("rotation") not in (0, 90) or type(box.get("rotation")) is not int:
            raise ValueError(key + ": 回転角は整数0または90です")
        for field in ("position", "dimensions", "lid_dimensions"):
            record = box.get(field)
            if not isinstance(record, dict):
                raise ValueError(key + ": " + field + "がありません")
            for axis in (("x", "y", "z") if field == "position" else
                         ("width", "length", "height") if field == "dimensions" else ("width", "length")):
                value = _number(record.get(axis), key + "." + field + "." + axis)
                if field != "position" and (value < 0 or (field == "dimensions" and value == 0)):
                    raise ValueError(key + ": 箱・蓋寸法が不正です")
        model = catalog["models"][box["box_model_id"]]
        for field in ("fitting_depth",) + (("rib_thickness",) if "rib_thickness" in box else ()):
            if abs(_number(box.get(field), key + "." + field) - model[field]) > 1e-3:
                raise ValueError(key + ": " + field + "がモデルDBと一致しません")
        _number(box.get("lid_thickness"), key + ".lid_thickness")
        _integer(box.get("layer_index"), key + ".layer_index")
        supports = box.get("supported_by")
        if (not isinstance(supports, list) or any(type(s) is not int or not 1 <= s < order for s in supports)
                or len(supports) != len(set(supports))):
            raise ValueError(key + ": 下段支持番号が不正です")
        candidates = model_groups[(box["box_model_id"], box["lid_id"])]
        eligible = [p for p in candidates if allocation_counts[p] < expected_counts[p]]
        expected_part = min(
            eligible,
            key=lambda p: (Fraction(allocation_counts[p], expected_counts[p]), candidates.index(p)),
            default=None,
        )
        if key != expected_part:
            raise ValueError("返却率優先の品番配分または投入数量が一致しません")
        allocation_counts[key] += 1
    if orders != list(range(1, len(boxes) + 1)):
        raise ValueError("積み順は1から連続した整数順である必要があります")

    missing: Counter = Counter()
    unplaced = data.get("unplaced_boxes")
    if not isinstance(unplaced, list):
        raise ValueError("未配置箱一覧がありません")
    for row in unplaced:
        key = identity(row)
        if missing[key]:
            raise ValueError(key + ": 未配置行が重複しています")
        missing[key] = _integer(row.get("count"), key + ".unplaced", 1)
        if not isinstance(row.get("reason"), str) or not row["reason"].strip():
            raise ValueError(key + ": 未配置理由がありません")
    if placed + missing != Counter(expected_counts):
        raise ValueError("品番別の投入数＝配置数＋未配置数が一致しません")
    for field, expected in (("input_boxes_count", sum(expected_counts.values())),
                            ("placed_boxes_count", len(boxes)),
                            ("unplaced_boxes_count", sum(missing.values()))):
        if _integer(data.get(field), field) != expected:
            raise ValueError(field + "が実際の数量と一致しません")
    expected_parts = [dict(identities[key], count=count) for key, count in expected_counts.items()]
    expected_rows = [dict(identities[key], input_count=count, placed_count=placed[key],
                          unplaced_count=missing[key]) for key, count in expected_counts.items()]
    for field, counts in (("input_parts", ("count",)),
                           ("part_counts", ("input_count", "placed_count", "unplaced_count"))):
        rows = data.get(field)
        if not isinstance(rows, list):
            raise ValueError(field + "がありません")
        for row in rows:
            identity(row)
            for count in counts:
                _integer(row.get(count), field + "." + count)
    if data.get("input_parts") != expected_parts or data.get("part_counts") != expected_rows:
        raise ValueError("投入品番一覧・品番別集計がケースと配置箱に一致しません")
    variants = [{field: row[field] for field in
                 ("part_number", "box_id", "box_name", "box_model_id", "lid_id")} for row in expected_parts]
    if data.get("input_box_variants") != variants:
        raise ValueError("投入箱種類が品番ケースと一致しません")
    if (data.get("allocation_method") != "balanced_return_rate" or
            data.get("algorithm_mode") != ("single" if len(model_groups) == 1 else "mixed")):
        raise ValueError("計算方式または品番配分方式が一致しません")
    resolved = copy.deepcopy(data)
    for box in resolved["boxes"]:
        box["box_id"] = parts[box["part_number"]]["box_model_id"]
        if box["position"]["z"] - box["dimensions"]["height"] < -1e-3:
            raise ValueError("箱の底面がパレット上面より下にあります")
    return resolved, expected_rows
