#!/usr/bin/env python3
"""
パレタイズ計算エンジン (palletizer.py)
HM-Palletizer:
1. 嵌合沈み込み計算 (fitting_depth)
2. TP規格モジュール嵌合段積み & 非TPコラム積み
3. ケース別の荷山最大L/W/H以下、下限・はみ出し制約なし (v2026-11-03)
4. 上載せ支持凸包67%・面積重心偏り・複数隅短辺670mm・四隅直上候補 (v2026-11-05、凸包67%は2026-12-07)
5. トポロジカル積み順付番 (Order)
"""

import math
import copy
from collections import Counter
from itertools import combinations
from typing import Callable, List, Dict, Tuple, Optional, Any, Union
from algorithm_programmer.models import BoxSpec, PlacedBox, PalletSpec, PalletizeResult
from constraints.top_support import TopSurface, evaluate_top_support

SUPPORT_CORNER_TOLERANCE_MM = 0.01
GEOMETRY_EPS_MM = 1e-3
MAX_INTERMEDIATE_LAYER_SPREAD_MM = 10.0
MIXED_LAYER_SEARCH_WIDTH = 16

def _generate_pinwheel_pattern(w: float, l: float, max_x: float,
                               max_y: float) -> Optional[Dict[str, Any]]:
    """箱・蓋を含む外形から、中央を空けた4箱の風車配置を1候補作る。"""
    long_side = max(w, l)
    short_side = min(w, l)
    span = long_side + short_side
    if w == l or span > max_x + 1e-9 or span > max_y + 1e-9:
        return None
    horizontal = 0 if w >= l else 90
    vertical = 90 - horizontal
    positions = [(0.0, 0.0, horizontal), (long_side, 0.0, vertical),
                 (short_side, long_side, horizontal), (0.0, short_side, vertical)]
    return {
        "type": "pinwheel",
        "boxes": [
            {"x": x, "y": y, "w": w if rotation == 0 else l,
             "l": l if rotation == 0 else w, "rot": rotation}
            for x, y, rotation in positions
        ],
        "x_span": span,
        "y_span": span
    }

def calculate_max_layers(height: float, fitting_depth: float, max_height: float) -> int:
    """嵌合沈み込みを考慮した最大積載段数を算出"""
    if height <= 0 or max_height + 1e-9 < height:
        return 0
    effective_h = height - fitting_depth
    if effective_h <= 0:
        return math.floor((max_height + 1e-9) / height)
    return math.floor((max_height - height + 1e-9) / effective_h) + 1

def intersects_2d(x1: float, y1: float, w1: float, l1: float,
                  x2: float, y2: float, w2: float, l2: float, eps: float = 1e-4) -> bool:
    """2D矩形の交差（重なり）判定"""
    return not (x1 + w1 <= x2 + eps or x2 + w2 <= x1 + eps or
                y1 + l1 <= y2 + eps or y2 + l2 <= y1 + eps)

def check_collision_3d(b1: PlacedBox, x2: float, y2: float, z2: float,
                       w2: float, l2: float, h2: float, d2: float, eps: float = 1e-4) -> bool:
    """3D空間での干渉判定（嵌合深さ沈み込みを許容）"""
    if not intersects_2d(b1.footprint_min_x, b1.footprint_min_y,
                         b1.max_x - b1.footprint_min_x, b1.max_y - b1.footprint_min_y,
                         x2, y2, w2, l2, eps):
        return False

    b1_top = b1.z + b1.height
    box2_top = z2 + h2

    if z2 >= b1_top - d2 - eps:
        return False
    if b1.z >= box2_top - b1.fitting_depth - eps:
        return False

    return not (b1_top <= z2 + eps or box2_top <= b1.z + eps)

class Palletizer:
    def __init__(
        self,
        box_specs: Dict[Union[str, Tuple[str, str]], BoxSpec],
        pallet: Optional[PalletSpec] = None,
        placement_balance_score: Optional[Callable[[List[PlacedBox]], Tuple[Any, ...]]] = None,
    ):
        self.box_specs: Dict[Tuple[str, str], BoxSpec] = {}
        for key, spec in box_specs.items():
            if isinstance(key, tuple):
                if len(key) != 2:
                    raise ValueError("箱仕様のキーは (box_id, lid_id) の組で指定してください")
                box_id, lid_id = key
            else:
                box_id, lid_id = key, spec.lid_id
            if box_id != spec.id:
                raise ValueError(f"箱仕様のキーとIDが一致しません: {box_id}")
            self.box_specs[(box_id, lid_id)] = spec
        self._gap_footprints = []
        seen_footprints = set()
        for spec in self.box_specs.values():
            for width, length in ((spec.footprint_width, spec.footprint_length),
                                  (spec.footprint_length, spec.footprint_width)):
                if (width, length) not in seen_footprints:
                    seen_footprints.add((width, length))
                    self._gap_footprints.append((spec.id, width, length))
        self.pallet = pallet or PalletSpec()
        self.placement_balance_score = placement_balance_score
        self._single_pattern_cache: Dict[Tuple[float, float], List[Dict[str, Any]]] = {}

    def _get_box_spec(self, box_id: str, lid_id: str = "") -> Optional[BoxSpec]:
        spec = self.box_specs.get((box_id, lid_id))
        if spec is not None or lid_id:
            return spec
        matching_specs = [
            candidate for (candidate_id, _), candidate in self.box_specs.items()
            if candidate_id == box_id
        ]
        return matching_specs[0] if len(matching_specs) == 1 else None

    def _top_support(self, boxes: List[PlacedBox], centered: bool = False) -> Dict[str, Any]:
        shift_x, shift_y = self._centered_shift(boxes) if centered and boxes else (0.0, 0.0)
        surfaces = []
        for box in boxes:
            spec = self._get_box_spec(box.box_id, box.lid_id)
            if spec is None:
                raise ValueError(f"配置箱の仕様が見つかりません: {box.box_id}/{box.lid_id}")
            surfaces.append(TopSurface(
                box.order, box.box_id,
                (box.footprint_min_x + shift_x, box.footprint_min_y + shift_y,
                 box.max_x + shift_x, box.max_y + shift_y),
                box.z, box.top_z, spec.required_top_support_points
            ))
        return evaluate_top_support(surfaces, self.pallet.length, self.pallet.width,
                                    self.pallet.max_x_span, self.pallet.max_y_span)

    def _column_stack_group(self, box_id: str, lid_id: str,
                            lid_fit_type: str) -> Optional[Tuple[str, str]]:
        spec = self._get_box_spec(box_id, lid_id)
        if spec is None:
            return None
        if spec.is_tp and lid_fit_type == "外嵌め":
            return "TP_EXTERNAL_LID", lid_id
        if not spec.is_tp:
            return "NON_TP", box_id
        return None

    def _column_stack_is_allowed(self, upper_spec: BoxSpec, upper: PlacedBox,
                                 lower_boxes: List[PlacedBox]) -> bool:
        upper_group = upper_spec.column_stack_group
        lower_direct = [
            lower for lower in lower_boxes
            if abs(lower.top_z - (upper.z + upper.fitting_depth)) <= 1.0
            and intersects_2d(
                upper.footprint_min_x, upper.footprint_min_y,
                upper.max_x - upper.footprint_min_x, upper.max_y - upper.footprint_min_y,
                lower.footprint_min_x, lower.footprint_min_y,
                lower.max_x - lower.footprint_min_x, lower.max_y - lower.footprint_min_y
            )
        ]
        lower_groups = {
            id(lower): self._column_stack_group(
                lower.box_id, lower.lid_id, lower.lid_fit_type
            )
            for lower in lower_direct
        }

        if upper_group is None:
            return not any(group is not None for group in lower_groups.values())

        matching = [
            lower for lower in lower_direct
            if lower_groups[id(lower)] == upper_group
            and abs(lower.footprint_min_x - upper.footprint_min_x) <= 0.01
            and abs(lower.footprint_min_y - upper.footprint_min_y) <= 0.01
            and abs(lower.max_x - upper.max_x) <= 0.01
            and abs(lower.max_y - upper.max_y) <= 0.01
        ]
        return len(matching) == 1 and len(lower_direct) == 1

    def _pallet_support_is_valid(self, boxes: List[PlacedBox], shift_x: float = 0.0,
                                 shift_y: float = 0.0) -> bool:
        """最下段本体の実接地面積を確認する。蓋の張り出しは支持面にしない。"""
        for box in boxes:
            if box.z <= GEOMETRY_EPS_MM and self._support_ratio(
                    box.x + shift_x, box.y + shift_y, box.width, box.length,
                    box.z, box.fitting_depth, []) < 0.85 - 1e-6:
                return False
        return True

    def _centered_shift(self, boxes: List[PlacedBox]) -> Tuple[float, float]:
        min_x = min(box.footprint_min_x for box in boxes)
        max_x = max(box.max_x for box in boxes)
        min_y = min(box.footprint_min_y for box in boxes)
        max_y = max(box.max_y for box in boxes)
        return (
            (self.pallet.length - (max_x - min_x)) / 2.0 - min_x,
            (self.pallet.width - (max_y - min_y)) / 2.0 - min_y
        )

    def _centered_pallet_support_is_valid(self, boxes: List[PlacedBox]) -> bool:
        if not boxes:
            return True
        shift_x, shift_y = self._centered_shift(boxes)
        return self._pallet_support_is_valid(boxes, shift_x, shift_y)

    def run(self, test_name: str, box_input_list: List[Dict[str, Any]]) -> PalletizeResult:
        """テストケース投入リストを受け取り、単載または混載アルゴリズムを実行
        
        Args:
            test_name: テスト名
            box_input_list: 投入箱リスト [{"box_id": "TP-332", "count": 60, "lid_id": "蓋ID"}, ...]
        """
        input_boxes_count = sum(max(0, int(item.get("count", 1))) for item in box_input_list)

        expanded_boxes: List[BoxSpec] = []
        unplaced_boxes: List[Dict[str, Any]] = []
        input_variants = set()
        
        for item in box_input_list:
            bid = item["box_id"]
            cnt = item.get("count", 1)
            lid_id = item.get("lid_id", "")
            spec = self._get_box_spec(bid, lid_id)

            if spec is not None:
                lid_id = spec.lid_id
                for _ in range(cnt):
                    expanded_boxes.append(copy.copy(spec))
            if cnt > 0:
                input_variants.add((bid, lid_id))
            if spec is None and cnt > 0:
                unplaced_boxes.append({
                    "box_id": bid,
                    "count": cnt,
                    "reason": "選択された箱・蓋の仕様が見つかりません"
                })

        input_box_variants = [
            {"box_id": box_id, "lid_id": lid_id}
            for box_id, lid_id in sorted(input_variants)
        ]

        if not expanded_boxes:
            return PalletizeResult(
                test_name=test_name,
                pallet=self.pallet,
                boxes=[],
                summary=self.calculate_summary([]),
                unplaced_boxes=unplaced_boxes,
                input_boxes_count=input_boxes_count,
                input_box_variants=input_box_variants
            )

        unique_variants = set(b.pool_key for b in expanded_boxes)
        if len(unique_variants) == 1:
            placed, algorithm_unplaced = self.palletize_single(expanded_boxes)
        else:
            placed, algorithm_unplaced = self.palletize_mixed(expanded_boxes)
        unplaced_boxes.extend(algorithm_unplaced)

        # 上載せ平パレットの支持調整
        placed, unplaced_boxes = self.level_top_four_corners(placed, unplaced_boxes)
        self._align_pallet_bounds(placed)

        # トポロジカルソートで積み順 order を付番
        placed = self.assign_loading_orders(placed)

        # 荷姿サマリーの算出
        summary = self.calculate_summary(placed)

        return PalletizeResult(
            test_name=test_name,
            pallet=self.pallet,
            boxes=placed,
            summary=summary,
            unplaced_boxes=unplaced_boxes,
            input_boxes_count=input_boxes_count,
            input_box_variants=input_box_variants
        )

    # -------------------------------------------------------------------------
    # 1. 単載パレタイズ — v2026-11-05: 安定した端数最上段・四隅優先
    # -------------------------------------------------------------------------
    def palletize_single(self, boxes: List[BoxSpec]
                         ) -> Tuple[List[PlacedBox], List[Dict[str, Any]]]:
        """下段は同一配置で繰り返し、最上段のみ安定した部分集合を許可する。"""
        sample_box = boxes[0]
        w, l, h = sample_box.width, sample_box.length, sample_box.height
        depth = sample_box.fitting_depth
        effective_height = h + sample_box.lid_thickness
        footprint_w = sample_box.footprint_width
        footprint_l = sample_box.footprint_length

        max_layers = calculate_max_layers(effective_height, depth, self.pallet.max_height)
        corner_limited = (
            sample_box.column_stack_group is None and
            ((footprint_w - w) / 2.0 > SUPPORT_CORNER_TOLERANCE_MM + 1e-9 or
             (footprint_l - l) / 2.0 > SUPPORT_CORNER_TOLERANCE_MM + 1e-9)
        )
        if corner_limited:
            # 全段同一配置では、本体から張り出す蓋の隅に上段底面が届かない。
            max_layers = min(max_layers, 1)
        candidate_patterns = self._generate_single_2d_patterns(footprint_w, footprint_l)
        if len(boxes) >= 4 and max_layers > 0:
            pinwheel = _generate_pinwheel_pattern(
                footprint_w, footprint_l, self.pallet.max_x_span, self.pallet.max_y_span
            )
            if pinwheel is not None:
                candidate_patterns.append(pinwheel)
        if len(boxes) >= 5:
            for fw, fl, rotation in ((footprint_w, footprint_l, 0),
                                     (footprint_l, footprint_w, 90)):
                if 3 * fw <= self.pallet.max_x_span + 1e-9 and 3 * fl <= self.pallet.max_y_span + 1e-9:
                    candidate_patterns.append({
                        "type": "five_points", "x_span": 3 * fw, "y_span": 3 * fl,
                        "boxes": [{"x": x, "y": y, "w": fw, "l": fl, "rot": rotation}
                                  for x, y in ((0, 0), (2 * fw, 0), (0, 2 * fl),
                                               (2 * fw, 2 * fl), (fw, fl))]
                    })

        best: List[PlacedBox] = []
        best_score = None
        for pattern in candidate_patterns:
            if max_layers <= 0:
                break
            if (pattern["x_span"] > self.pallet.max_x_span + 1e-9 or
                    pattern["y_span"] > self.pallet.max_y_span + 1e-9):
                continue
            possible_count = min(len(boxes), len(pattern["boxes"]) * max_layers)
            needed_layers = math.ceil(possible_count / len(pattern["boxes"]))
            best_possible = (
                0, possible_count, 1,
                -(effective_height + (needed_layers - 1) * (effective_height - depth)),
                1, 1.0,
                pattern["x_span"] * pattern["y_span"] / (self.pallet.max_x_span * self.pallet.max_y_span),
                int(pattern["x_span"] >= pattern["y_span"] - 1e-9), 1)
            if best_score is not None and best_possible <= best_score:
                continue
            base = self._single_pattern_boxes(sample_box, pattern)
            self._align_pallet_bounds(base)
            if not self._pallet_support_is_valid(base):
                continue
            per_layer = len(base)
            complete = min(len(boxes) // per_layer, max_layers)
            remainder = min(len(boxes) - complete * per_layer, per_layer - 1)
            if complete == 0:
                remainder = min(len(boxes), per_layer)
            full_layout: List[PlacedBox] = []
            for layer in range(complete):
                for box in base:
                    placed = copy.copy(box)
                    placed.layer_index = layer
                    placed.z = round(layer * (effective_height - depth), 2)
                    full_layout.append(placed)
            candidate = full_layout
            if remainder and complete < max_layers:
                top = []
                for box in base:
                    placed = copy.copy(box)
                    placed.layer_index = complete
                    placed.z = round(complete * (effective_height - depth), 2)
                    top.append(placed)
                partial = self._select_partial_top(full_layout, top, remainder)
                if partial:
                    candidate = full_layout + partial
            if not candidate:
                continue
            self._align_pallet_bounds(candidate)
            if not self._top_support(candidate)["is_valid"] or not self._pallet_support_is_valid(candidate):
                continue
            if any(not self._support_corners_allowed(box, candidate) for box in candidate):
                continue
            score = self._single_candidate_score(candidate)
            if best_score is None or score > best_score:
                best, best_score = candidate, score

        missing = len(boxes) - len(best)
        reason = ("下段隅の被覆条件を満たせず上段に配置できません" if corner_limited else
                  "荷山最大外形・高さ・底面支持率・上載せ支持条件を満たす配置がありません")
        if not corner_limited and best and max(b.layer_index for b in best) == max_layers - 1:
            reason = "最大積載高さの上限に達しました"
        return best, [{"box_id": sample_box.id, "count": missing, "reason": reason}] if missing else []

    def _single_pattern_boxes(self, spec: BoxSpec, pattern: Dict[str, Any]) -> List[PlacedBox]:
        boxes = []
        for item in pattern["boxes"]:
            rotation = item["rot"]
            w, l = (spec.width, spec.length) if rotation == 0 else (spec.length, spec.width)
            lw, ll = (spec.lid_width, spec.lid_length) if rotation == 0 else (spec.lid_length, spec.lid_width)
            boxes.append(PlacedBox(
                order=0, box_id=spec.id, x=item["x"] + (item["w"] - w) / 2.0,
                y=item["y"] + (item["l"] - l) / 2.0, z=0.0, width=w, length=l,
                height=spec.height + spec.lid_thickness, fitting_depth=spec.fitting_depth,
                rib_thickness=spec.rib_thickness, rotation=rotation, lid_id=spec.lid_id,
                lid_width=lw, lid_length=ll, lid_thickness=spec.lid_thickness,
                lid_fit_type=spec.lid_fit_type
            ))
        return boxes

    def _layout_score(self, boxes: List[PlacedBox]) -> Tuple[int, int, float, int, float, int, int]:
        support = self._top_support(boxes, centered=True)
        x_span = max(b.max_x for b in boxes) - min(b.footprint_min_x for b in boxes)
        y_span = max(b.max_y for b in boxes) - min(b.footprint_min_y for b in boxes)
        layer_counts = Counter(b.layer_index for b in boxes)
        return (len(boxes), int(all(support["corners_supported"])),
                -max(b.top_z for b in boxes),
                int(len(set(layer_counts.values())) == 1),
                x_span * y_span / (self.pallet.max_x_span * self.pallet.max_y_span),
                int(x_span >= y_span - 1e-9), int(support["center_supported"]))

    def _intermediate_layer_gaps(
        self, boxes: List[PlacedBox], include_top: bool = False
    ) -> List[Dict[str, Any]]:
        layers: Dict[int, List[PlacedBox]] = {}
        for box in boxes:
            layers.setdefault(box.layer_index, []).append(box)
        if len(layers) < 2:
            return []

        gaps = []
        layer_indices = sorted(layers)
        if not include_top:
            layer_indices = layer_indices[:-1]
        for layer_index in layer_indices:
            layer = layers[layer_index]
            min_x = min(box.footprint_min_x for box in layer)
            max_x = max(box.max_x for box in layer)
            min_y = min(box.footprint_min_y for box in layer)
            max_y = max(box.max_y for box in layer)
            for box_id, width, length in self._gap_footprints:
                position = self._find_free_footprint(
                    layer, min_x, max_x, min_y, max_y, width, length
                )
                if position is not None:
                    gaps.append({
                        "layer_index": layer_index,
                        "box_id": box_id,
                        "width": width,
                        "length": length,
                        "x": position[0],
                        "y": position[1],
                    })
                    break
        return gaps

    @staticmethod
    def _find_free_footprint(
        layer: List[PlacedBox],
        min_x: float,
        max_x: float,
        min_y: float,
        max_y: float,
        width: float,
        length: float,
    ) -> Optional[Tuple[float, float]]:
        epsilon = 1e-9
        if width > max_x - min_x + epsilon or length > max_y - min_y + epsilon:
            return None

        x_positions = {min_x, max_x - width}
        for box in layer:
            x_positions.update((box.max_x, box.footprint_min_x - width))

        for x in sorted(x_positions):
            if x < min_x - epsilon or x + width > max_x + epsilon:
                continue
            blocked_intervals = sorted(
                (box.footprint_min_y, box.max_y)
                for box in layer
                if x < box.max_x - epsilon and box.footprint_min_x < x + width - epsilon
            )
            y = min_y
            for blocked_start, blocked_end in blocked_intervals:
                if blocked_start - y >= length - epsilon:
                    return x, y
                y = max(y, blocked_end)
            if max_y - y >= length - epsilon:
                return x, y
        return None

    def _single_layout_score(self, boxes: List[PlacedBox]) -> Tuple[int, int, float, int, float, float, int, int]:
        score = self._layout_score(boxes)
        layers: Dict[int, List[PlacedBox]] = {}
        for box in boxes:
            layers.setdefault(box.layer_index, []).append(box)
        box_area = sum(box.footprint_width * box.footprint_length for box in boxes)
        bounding_area = sum(
            (max(box.max_x for box in layer) - min(box.footprint_min_x for box in layer)) *
            (max(box.max_y for box in layer) - min(box.footprint_min_y for box in layer))
            for layer in layers.values()
        )
        compactness = min(1.0, box_area / bounding_area)
        return score[:4] + (compactness,) + score[4:]

    def _single_candidate_score(self, boxes: List[PlacedBox]) -> Tuple[Any, ...]:
        return (-len(self._intermediate_layer_gaps(boxes)),) + self._single_layout_score(boxes)

    def _select_partial_top(self, lower: List[PlacedBox], top: List[PlacedBox],
                            count: int) -> List[PlacedBox]:
        """小さい層は全部分集合、大きい層は幅制限付き削除探索で安定した端数段を選ぶ。"""
        beam = [tuple(range(len(top)))]
        for target in range(count, 0, -1):
            if math.comb(len(top), target) <= 4096:
                subsets = combinations(range(len(top)), target)
            else:
                while len(beam[0]) > target:
                    children = {indices[:i] + indices[i + 1:]
                                for indices in beam for i in range(len(indices))}
                    beam = sorted(sorted(children), key=lambda indices: self._partial_support_score(
                        lower, [top[i] for i in indices]), reverse=True)[:MIXED_LAYER_SEARCH_WIDTH]
                subsets = iter(beam)
            best: List[PlacedBox] = []
            best_score = None
            for indices in subsets:
                selected = [top[i] for i in indices]
                combined = lower + selected
                if not self._top_support(combined, centered=True)["is_valid"]:
                    continue
                if any(not self._support_corners_allowed(b, combined) for b in selected):
                    continue
                if not self._centered_pallet_support_is_valid(combined):
                    continue
                score = self._single_candidate_score(combined)
                if best_score is None or score > best_score:
                    best, best_score = selected, score
            if best:
                return best
        return []

    def _partial_support_score(self, lower: List[PlacedBox], top: List[PlacedBox]
                               ) -> Tuple[int, int, int, float]:
        support = self._top_support(lower + top, centered=True)
        edges = support["opposing_edge_lengths_mm"]
        return (int(support["is_valid"]), int(support["balanced"]),
                    sum(support["corners_supported"]),
                    min(edges.values()))

    def _generate_single_2d_patterns(self, w: float, l: float) -> List[Dict[str, Any]]:
        patterns = []
        max_x = self.pallet.max_x_span
        max_y = self.pallet.max_y_span

        nx1 = math.floor((max_x + 1e-9) / w)
        ny1 = math.floor((max_y + 1e-9) / l)
        for count_x in range(1, nx1 + 1):
            for count_y in range(1, ny1 + 1):
                boxes0 = [
                    {"x": ix * w, "y": iy * l, "w": w, "l": l, "rot": 0}
                    for ix in range(count_x) for iy in range(count_y)
                ]
                patterns.append({
                    "type": "grid_0",
                    "boxes": boxes0,
                    "x_span": count_x * w,
                    "y_span": count_y * l
                })

        nx2 = math.floor((max_x + 1e-9) / l)
        ny2 = math.floor((max_y + 1e-9) / w)
        for count_x in range(1, nx2 + 1):
            for count_y in range(1, ny2 + 1):
                boxes90 = [
                    {"x": ix * l, "y": iy * w, "w": l, "l": w, "rot": 90}
                    for ix in range(count_x) for iy in range(count_y)
                ]
                patterns.append({
                    "type": "grid_90",
                    "boxes": boxes90,
                    "x_span": count_x * l,
                    "y_span": count_y * w
                })

        reduced_patterns = []
        for split_nx_0 in range(1, nx1 + 1):
            width_used_0 = split_nx_0 * w
            max_nx_90 = math.floor((max_x - width_used_0 + 1e-9) / l)
            for split_nx_90 in range(max_nx_90, 0, -1):
                for count_y_0 in range(ny1, 0, -1):
                    for count_y_90 in range(ny2, 0, -1):
                        span_y = max(count_y_0 * l, count_y_90 * w)
                        boxes_split = [
                            {"x": ix * w, "y": iy * l + (span_y - count_y_0 * l) / 2,
                             "w": w, "l": l, "rot": 0}
                            for ix in range(split_nx_0) for iy in range(count_y_0)
                        ] + [
                            {"x": width_used_0 + ix * l, "y": iy * w + (span_y - count_y_90 * w) / 2,
                             "w": l, "l": w, "rot": 90}
                            for ix in range(split_nx_90) for iy in range(count_y_90)
                        ]
                        target = patterns if (split_nx_90 == max_nx_90
                                              and count_y_0 == ny1 and count_y_90 == ny2) else reduced_patterns
                        target.append({
                            "type": "split_x", "boxes": boxes_split,
                            "x_span": width_used_0 + split_nx_90 * l,
                            "y_span": span_y
                        })

        for split_ny_0 in range(1, ny1 + 1):
            len_used_0 = split_ny_0 * l
            max_ny_90 = math.floor((max_y - len_used_0 + 1e-9) / w)
            for split_ny_90 in range(max_ny_90, 0, -1):
                for count_x_0 in range(nx1, 0, -1):
                    for count_x_90 in range(nx2, 0, -1):
                        span_x = max(count_x_0 * w, count_x_90 * l)
                        boxes_split = [
                            {"x": ix * w + (span_x - count_x_0 * w) / 2, "y": iy * l,
                             "w": w, "l": l, "rot": 0}
                            for ix in range(count_x_0) for iy in range(split_ny_0)
                        ] + [
                            {"x": ix * l + (span_x - count_x_90 * l) / 2, "y": len_used_0 + iy * w,
                             "w": l, "l": w, "rot": 90}
                            for ix in range(count_x_90) for iy in range(split_ny_90)
                        ]
                        target = patterns if (split_ny_90 == max_ny_90
                                              and count_x_0 == nx1 and count_x_90 == nx2) else reduced_patterns
                        target.append({
                            "type": "split_y", "boxes": boxes_split,
                            "x_span": span_x,
                            "y_span": len_used_0 + split_ny_90 * w
                        })

        # 同点では従来の候補順を保ち、新しい小さな分割候補は後ろに追加する。
        unique_patterns = {}
        for pattern in patterns + reduced_patterns:
            key = tuple(sorted((b["x"], b["y"], b["w"], b["l"], b["rot"])
                               for b in pattern["boxes"]))
            unique_patterns.setdefault(key, pattern)
        patterns = list(unique_patterns.values())
        patterns.sort(key=lambda p: (len(p["boxes"]), p["y_span"]), reverse=True)
        return patterns

    # -------------------------------------------------------------------------
    # 2. 混載パレタイズ (Mixed-load Palletizer)
    #    MSP-EP ハイブリッド方式:
    #      - Module-Aware Strip Packing (行分割 + 行内FFD詰め) を主アルゴリズムとし、
    #      - 残渣は Extreme Points 法（既配置箱の右端・下端から動的候補生成）で補完する。
    #    層ループは箱切れ/高さ超過/配置不能のいずれかでのみ終了し、中間層の四隅不一致で
    #    打ち切らない（四隅高さ揃えは最上段のみ level_top_four_corners で保証する）。
    # -------------------------------------------------------------------------
    def palletize_mixed(self, boxes: List[BoxSpec]) -> Tuple[List[PlacedBox], List[Dict[str, Any]]]:
        """混載パレタイズ: MSP-EPハイブリッドによるレイヤー別パッキング
        
        Args:
            boxes: 投入箱リスト
        """
        placed_boxes: List[PlacedBox] = []

        box_pool = sorted(
            boxes,
            key=lambda b: (b.footprint_width * b.footprint_length, b.height + b.lid_thickness),
            reverse=True
        )

        envelope = self._determine_mixed_envelope(box_pool)
        first_layers = []
        candidate_pool = [box for box in box_pool
                          if box.height + box.lid_thickness <= self.pallet.max_height + 1e-9]
        mixed_pool = list(candidate_pool)
        height_groups = 0
        while candidate_pool:
            height_groups += 1
            layer_height = self._choose_layer_height(candidate_pool)
            height_pool = [box for box in candidate_pool
                           if abs(box.height + box.lid_thickness - layer_height) <= 1.0]
            first_layers.extend(candidate[0] for candidate in self._mixed_layer_candidates(
                height_pool, 0.0, 0, [], envelope
            ))
            candidate_pool = [box for box in candidate_pool
                              if abs(box.height + box.lid_thickness - layer_height) > 1.0]
        first_layers.sort(key=lambda layer: self._mixed_layer_candidate_score([], layer), reverse=True)

        layouts = [self._palletize_mixed_layout(box_pool, envelope)]
        for first_layer, _ in self._three_by_three_support_candidates(
                box_pool, 0.0, 0, [], envelope):
            layouts.append(self._palletize_mixed_layout(box_pool, envelope, first_layer))
        for first_layer in first_layers[:MIXED_LAYER_SEARCH_WIDTH]:
            layouts.append(self._palletize_mixed_layout(box_pool, envelope, first_layer))
        if height_groups > 1:
            mixed_layers = []
            for layer, _ in self._mixed_layer_candidates(mixed_pool, 0.0, 0, [], envelope):
                mixed_layers.append(layer)
                rearranged = self._prioritize_mixed_base_corners(layer)
                if rearranged is not None:
                    mixed_layers.append(rearranged)
            mixed_layers.sort(key=lambda layer: self._mixed_layer_candidate_score([], layer),
                              reverse=True)
            for first_layer in mixed_layers[:MIXED_LAYER_SEARCH_WIDTH]:
                layouts.append(self._palletize_mixed_layout(box_pool, envelope, first_layer))

        best_layout = layouts[0]
        best_score = None
        for placed, unplaced in layouts:
            placed, unplaced = self.level_top_four_corners(placed, unplaced)
            self._align_pallet_bounds(placed)
            placed = self._center_short_groups(placed)
            summary = self.calculate_summary(placed, include_gap_warnings=False)
            balance_score = self.placement_balance_score(placed) if self.placement_balance_score else ()
            gap_score = -len(self._intermediate_layer_gaps(placed))
            score = (int(summary["is_valid"]),) + balance_score + (gap_score,) + (
                self._layout_score(placed) if placed else (0, 0, 0.0, 0, 0.0, 0, 0))
            if best_score is None or score > best_score:
                best_layout = placed, unplaced
                best_score = score
        return best_layout

    def _prioritize_mixed_base_corners(self, boxes: List[PlacedBox]) -> Optional[List[PlacedBox]]:
        if not boxes:
            return None
        min_x = min(box.footprint_min_x for box in boxes)
        max_x = max(box.max_x for box in boxes)
        min_y = min(box.footprint_min_y for box in boxes)
        max_y = max(box.max_y for box in boxes)
        groups: Dict[Tuple[float, float], List[PlacedBox]] = {}
        candidate = [copy.copy(box) for box in boxes]
        for box in candidate:
            groups.setdefault((box.footprint_width, box.footprint_length), []).append(box)
        changed = False
        for group in groups.values():
            if len({box.top_z for box in group}) < 2:
                continue
            slots = sorted(
                ((box.footprint_min_x, box.footprint_min_y) for box in group),
                key=lambda slot: min(
                    abs(slot[0] - x) + abs(slot[1] - y)
                    for x in (min_x, max_x - group[0].footprint_width)
                    for y in (min_y, max_y - group[0].footprint_length)
                ),
            )
            for box, (x, y) in zip(sorted(group, key=lambda item: -item.top_z), slots):
                dx, dy = x - box.footprint_min_x, y - box.footprint_min_y
                if abs(dx) > 1e-9 or abs(dy) > 1e-9:
                    box.x = round(box.x + dx, 2)
                    box.y = round(box.y + dy, 2)
                    changed = True
        if changed:
            for i, box in enumerate(candidate):
                if any(intersects_2d(box.footprint_min_x, box.footprint_min_y,
                                     box.footprint_width, box.footprint_length,
                                     other.footprint_min_x, other.footprint_min_y,
                                     other.footprint_width, other.footprint_length)
                       for other in candidate[:i]):
                    return None
        return candidate if changed else None

    def _center_short_groups(self, boxes: List[PlacedBox]) -> List[PlacedBox]:
        """分割配置の短いブロックを中央寄せし、同じコラム全段をまとめて移動する。"""
        if not boxes:
            return boxes
        base = [b for b in boxes if b.z <= GEOMETRY_EPS_MM]
        groups = [[b for b in base if b.rotation == r] for r in (0, 90)]
        if not all(groups):
            return boxes
        bounds = [(min(b.footprint_min_x for b in g), min(b.footprint_min_y for b in g),
                   max(b.max_x for b in g), max(b.max_y for b in g)) for g in groups]
        a, b = bounds
        axis = ("y" if a[2] <= b[0] + 1e-9 or b[2] <= a[0] + 1e-9 else
                "x" if a[3] <= b[1] + 1e-9 or b[3] <= a[1] + 1e-9 else "")
        if not axis:
            return boxes
        offset = 0 if axis == "x" else 1
        center = (min(r[offset] for r in bounds) + max(r[offset + 2] for r in bounds)) / 2
        shifts = {r: center - (rect[offset] + rect[offset + 2]) / 2
                  for r, rect in zip((0, 90), bounds)}
        candidate = [copy.copy(box) for box in boxes]
        for box in candidate:
            setattr(box, axis, round(getattr(box, axis) + shifts[box.rotation], 2))
        self._align_pallet_bounds(candidate)
        for box in candidate:
            if box.layer_index > 0 and not self._has_exact_upper_bases(
                    [box], [lower for lower in candidate if lower.layer_index < box.layer_index]):
                return boxes
        if not self.calculate_summary(candidate, include_gap_warnings=False)["is_valid"]:
            return boxes
        if self._layout_score(candidate) < self._layout_score(boxes):
            return boxes
        for i, box in enumerate(candidate):
            if any(check_collision_3d(other, box.footprint_min_x, box.footprint_min_y, box.z,
                                      box.footprint_width, box.footprint_length, box.height,
                                      box.fitting_depth) for other in candidate[:i]):
                return boxes
        return candidate

    def _palletize_mixed_layout(self, pool: List[BoxSpec], envelope: Dict[str, float],
                                first_layer: Optional[List[PlacedBox]] = None
                                ) -> Tuple[List[PlacedBox], List[Dict[str, Any]]]:
        """最下段候補を起点に上段まで配置し、残箱を記録する。"""
        placed_boxes = [copy.copy(box) for box in first_layer] if first_layer else []
        box_pool = list(pool)
        if first_layer:
            consumed = Counter((box.box_id, box.lid_id) for box in first_layer)
            box_pool = []
            for box in pool:
                if consumed[box.pool_key] > 0:
                    consumed[box.pool_key] -= 1
                else:
                    box_pool.append(box)

        layer_top = max(box.top_z for box in placed_boxes) if placed_boxes else 0.0
        previous_z = placed_boxes[0].z if placed_boxes else 0.0
        current_z = layer_top - placed_boxes[0].fitting_depth if placed_boxes else 0.0
        if placed_boxes and current_z <= 0.0:
            current_z = layer_top
        layer_idx = 1 if placed_boxes else 0
        stop_reason = None
        terminal_layouts: List[Tuple[List[PlacedBox], List[BoxSpec]]] = []

        while box_pool:
            previous_layer = [box for box in placed_boxes if box.layer_index == layer_idx - 1]
            if (previous_layer and max(box.top_z for box in previous_layer) -
                    min(box.top_z for box in previous_layer) > MAX_INTERMEDIATE_LAYER_SPREAD_MM + 1e-9):
                stop_reason = "途中段の上面高さ差の制限により追加配置できません"
                break
            layer_placed: List[PlacedBox] = []
            remaining_layer_pool: List[BoxSpec] = []
            selected_layer_pool: List[BoxSpec] = []
            best_layer_score = None
            selected_z = current_z
            candidate_zs = [current_z]
            if placed_boxes:
                for depth in dict.fromkeys(b.fitting_depth for b in box_pool):
                    base_z = layer_top - depth
                    if base_z > previous_z and base_z not in candidate_zs:
                        candidate_zs.append(base_z)

            height_eligible = False
            candidate_modes = [(z, False) for z in candidate_zs]
            if placed_boxes:
                candidate_modes.append((current_z, True))
            for base_z, individual_z in candidate_modes:
                if not individual_z and base_z >= self.pallet.max_height:
                    continue
                if individual_z:
                    candidate_pool = [
                        box for box in box_pool
                        if any(round(lower.top_z - box.fitting_depth, 2) > lower.z + GEOMETRY_EPS_MM
                               and round(lower.top_z - box.fitting_depth, 2) + box.height
                               + box.lid_thickness <= self.pallet.max_height + 1e-9
                               for lower in placed_boxes)
                    ]
                else:
                    candidate_pool = [
                        box for box in box_pool
                        if base_z + box.height + box.lid_thickness <= self.pallet.max_height + 1e-9
                    ]
                height_eligible = height_eligible or bool(candidate_pool)
                height_groups: List[List[BoxSpec]] = []
                remaining_candidates = candidate_pool
                while remaining_candidates:
                    layer_h = self._choose_layer_height(remaining_candidates)
                    height_groups.append([
                        b for b in remaining_candidates
                        if abs(b.height + b.lid_thickness - layer_h) <= 1.0
                    ])
                    remaining_candidates = [
                        b for b in remaining_candidates
                        if abs(b.height + b.lid_thickness - layer_h) > 1.0
                    ]
                if individual_z and len(height_groups) > 1:
                    height_groups.append(candidate_pool)
                for layer_pool in height_groups:
                    if individual_z:
                        candidate_placed, candidate_remaining = self._pack_mixed_layer(
                            layer_pool, base_z, layer_idx, placed_boxes, envelope, individual_z=True
                        )
                    else:
                        candidate_placed, candidate_remaining = self._pack_mixed_layer(
                            layer_pool, base_z, layer_idx, placed_boxes, envelope
                        )
                    exact_heights = not placed_boxes or self._has_exact_upper_bases(
                        candidate_placed, placed_boxes)
                    expected_layer = not placed_boxes or self._has_expected_support_layer(
                        candidate_placed, placed_boxes, layer_idx)
                    if (candidate_placed and exact_heights and expected_layer and
                            max(pb.top_z for pb in candidate_placed) <= self.pallet.max_height + 1e-9):
                        candidate_score = self._mixed_layer_candidate_score(placed_boxes, candidate_placed)
                        spread = max(pb.top_z for pb in candidate_placed) - min(
                            pb.top_z for pb in candidate_placed)
                        if spread > MAX_INTERMEDIATE_LAYER_SPREAD_MM + 1e-9:
                            carry_over = [b for b in box_pool if b not in layer_pool]
                            terminal_layouts.append((
                                placed_boxes + candidate_placed, candidate_remaining + carry_over
                            ))
                            continue
                        if best_layer_score is None or candidate_score > best_layer_score:
                            layer_placed = candidate_placed
                            remaining_layer_pool = candidate_remaining
                            selected_layer_pool = layer_pool
                            selected_z = min(pb.z for pb in candidate_placed)
                            best_layer_score = candidate_score

            carry_over_pool = [b for b in box_pool if b not in selected_layer_pool]
            if not layer_placed:
                stop_reason = ("配置スペース、支持率、箱の向きなどの制約を満たす場所がありません"
                               if height_eligible else "残箱を積むには最大積載高さを超えます")
                break

            layer_top = max(pb.top_z for pb in layer_placed)
            if layer_top > self.pallet.max_height + 1e-9:
                # この層は積載高さを超過するため積まない
                stop_reason = "次の層を積むと最大積載高さを超えます"
                break

            placed_boxes.extend(layer_placed)
            box_pool = remaining_layer_pool + carry_over_pool
            layer_idx += 1
            previous_z = selected_z

            next_z = layer_top - layer_placed[0].fitting_depth
            if next_z <= previous_z:
                next_z = layer_top
            current_z = next_z

        layouts = [(placed_boxes, box_pool, stop_reason)] + [
            (placed, remaining, "途中段の上面高さ差または配置条件を満たす追加配置がありません")
            for placed, remaining in terminal_layouts
        ]
        best_layout: Tuple[List[PlacedBox], List[Dict[str, Any]]] = ([], [])
        best_score = None
        for placed, remaining, reason in layouts:
            unplaced_map: Dict[str, int] = {}
            for box in remaining:
                unplaced_map[box.id] = unplaced_map.get(box.id, 0) + 1
            unplaced_boxes = [
                {"box_id": bid, "count": cnt,
                 "reason": reason or "最大積載高さの上限に達しました"}
                for bid, cnt in unplaced_map.items()
            ]
            candidate = [copy.copy(box) for box in placed]
            candidate, unplaced_boxes = self.level_top_four_corners(candidate, unplaced_boxes)
            self._align_pallet_bounds(candidate)
            summary = self.calculate_summary(candidate, include_gap_warnings=False)
            balance_score = self.placement_balance_score(candidate) if self.placement_balance_score else ()
            gap_score = -len(self._intermediate_layer_gaps(candidate))
            score = (int(summary["is_valid"]),) + balance_score + (gap_score,) + (
                self._layout_score(candidate) if candidate else (0, 0, 0.0, 0, 0.0, 0, 0))
            if best_score is None or score > best_score:
                best_layout = candidate, unplaced_boxes
                best_score = score
        return best_layout

    def _choose_layer_height(self, pool: List[BoxSpec]) -> float:
        """現在の残り箱プールから、この層で使う代表高さを選ぶ。

        同一層内で高さの異なる箱が混在すると層の上面が四隅で不揃いになり
        `level_top_four_corners` の判定基準（最上段のみ四隅一致）を崩す
        原因になるため、層ごとに単一の高さグループのみを対象とする。
        代表高さは残数（総個数）が最も多い高さを優先し、同数の場合は
        低い箱を優先して高さの余裕を残す。
        """
        counts: Dict[float, int] = {}
        best_area: Dict[float, float] = {}
        for b in pool:
            h = round(b.height + b.lid_thickness, 1)
            counts[h] = counts.get(h, 0) + 1
            area = b.footprint_width * b.footprint_length
            if area > best_area.get(h, -1.0):
                best_area[h] = area

        return max(counts.keys(), key=lambda h: (counts[h], -h, best_area[h]))

    def _mixed_layer_candidate_score(self, placed_boxes: List[PlacedBox],
                                    candidate_boxes: List[PlacedBox],
                                    gap_score: Optional[int] = None
                                    ) -> Tuple[Any, ...]:
        """上載せ支持を優先し、配置数と次段の高さ余裕を評価する。"""
        boxes = placed_boxes + candidate_boxes
        support = self._top_support(boxes, centered=True)
        coverage = sum(support.get("corners_supported", []))
        heights = [s["top_z"] for s in support["support_boxes"]]
        spread = max(heights) - min(heights) if heights else float("inf")
        candidate_top = max(box.top_z for box in candidate_boxes)

        leading = (int(support["is_valid"]),)
        if gap_score is None:
            gap_score = -len(self._intermediate_layer_gaps(placed_boxes, include_top=True))
        if self.placement_balance_score:
            return leading + self.placement_balance_score(boxes) + (
                gap_score,
                int(coverage == 4),
                len(candidate_boxes),
                -candidate_top,
                coverage,
                -spread,
            )
        return leading + (
            gap_score,
            int(coverage == 4),
            len(candidate_boxes),
            -candidate_top,
            coverage,
            -spread,
        )

    def _three_by_three_support_candidates(
        self,
        pool: List[BoxSpec],
        base_z: float,
        layer_idx: int,
        placed_so_far: List[PlacedBox],
        envelope: Dict[str, float],
        individual_z: bool = False,
    ) -> List[Tuple[List[PlacedBox], List[BoxSpec]]]:
        specs: Dict[Tuple[str, str], BoxSpec] = {}
        counts = Counter(box.pool_key for box in pool)
        for box in pool:
            specs.setdefault(box.pool_key, box)
        lower_boxes = (list(placed_so_far) if individual_z else
                       [box for box in placed_so_far if box.z < base_z - 1e-3]) if layer_idx > 0 else []
        candidates = []

        def finish_candidate(layer: List[PlacedBox]) -> None:
            if not self._centered_pallet_support_is_valid(placed_so_far + layer):
                return
            remaining_counts = Counter(counts)
            for box in layer:
                remaining_counts[(box.box_id, box.lid_id)] -= 1
            remaining = []
            for box in pool:
                if remaining_counts[box.pool_key] > 0:
                    remaining.append(box)
                    remaining_counts[box.pool_key] -= 1
            candidates.append((layer, remaining))

        for spec in specs.values():
            width, length = spec.footprint_width, spec.footprint_length
            if 3 * width > envelope["x_span"] + 1e-9 or 3 * length > envelope["y_span"] + 1e-9:
                continue
            if spec.required_top_support_points == 5 and counts[spec.pool_key] >= 9:
                layer = []
                for cell in range(9):
                    placed = self._try_place_at(
                        (cell % 3) * width, (cell // 3) * length, spec, 0, layer,
                        envelope["x_span"], envelope["y_span"], base_z, layer_idx, lower_boxes,
                        individual_z=individual_z)
                    if placed is None:
                        layer = []
                        break
                    layer.append(placed)
                if len(layer) == 9:
                    finish_candidate(layer)

            if spec.required_top_support_points != 5 or counts[spec.pool_key] < 5:
                continue
            for filler in specs.values():
                if filler.pool_key == spec.pool_key or counts[filler.pool_key] <= 0:
                    continue
                orientations = []
                for rotation, fill_width, fill_length in (
                        (0, filler.footprint_width, filler.footprint_length),
                        (90, filler.footprint_length, filler.footprint_width)):
                    if ((abs(2 * fill_width - width) <= 1e-9 and
                         abs(fill_length - length) <= 1e-9) or
                            (abs(fill_width - width) <= 1e-9 and
                             abs(2 * fill_length - length) <= 1e-9)):
                        orientations.append((rotation, fill_width, fill_length))
                if not orientations:
                    continue
                rotation, fill_width, fill_length = orientations[0]
                if counts[spec.pool_key] >= 5:
                    layer = []
                    valid = True
                    for cell in (0, 2, 4, 6, 8):
                        placed = self._try_place_at(
                            (cell % 3) * width, (cell // 3) * length, spec, 0, layer,
                            envelope["x_span"], envelope["y_span"], base_z, layer_idx, lower_boxes,
                            individual_z=individual_z)
                        if placed is None:
                            valid = False
                            break
                        layer.append(placed)
                    fill_count = min(counts[filler.pool_key], 8)
                    for cell in (1, 3, 5, 7):
                        cell_x, cell_y = (cell % 3) * width, (cell // 3) * length
                        for half in range(min(2, fill_count)):
                            x = cell_x + (half * fill_width
                                          if abs(2 * fill_width - width) <= 1e-9 else 0)
                            y = cell_y + (half * fill_length
                                          if abs(2 * fill_length - length) <= 1e-9 else 0)
                            placed = self._try_place_at(
                                x, y, filler, rotation, layer, envelope["x_span"],
                                envelope["y_span"], base_z, layer_idx, lower_boxes,
                                individual_z=individual_z)
                            if placed is None:
                                valid = False
                                break
                            layer.append(placed)
                        fill_count -= min(2, fill_count)
                        if fill_count == 0 or not valid:
                            break
                    if valid and len(layer) > 5:
                        finish_candidate(layer)

                if counts[spec.pool_key] < 6 or counts[filler.pool_key] < 6:
                    continue
                for extra_cell in (1, 3, 5, 7):
                    large_cells = {0, 2, 4, 6, 8, extra_cell}
                    layer = []
                    valid = True
                    for cell in sorted(large_cells):
                        placed = self._try_place_at(
                            (cell % 3) * width, (cell // 3) * length, spec, 0, layer,
                            envelope["x_span"], envelope["y_span"], base_z, layer_idx, lower_boxes,
                            individual_z=individual_z)
                        if placed is None:
                            valid = False
                            break
                        layer.append(placed)
                    if not valid:
                        continue
                    for cell in sorted(set(range(9)) - large_cells):
                        cell_x, cell_y = (cell % 3) * width, (cell // 3) * length
                        for half in range(2):
                            x = cell_x + (half * fill_width
                                          if abs(2 * fill_width - width) <= 1e-9 else 0)
                            y = cell_y + (half * fill_length
                                          if abs(2 * fill_length - length) <= 1e-9 else 0)
                            placed = self._try_place_at(
                                x, y, filler, rotation, layer, envelope["x_span"],
                                envelope["y_span"], base_z, layer_idx, lower_boxes,
                                individual_z=individual_z)
                            if placed is None:
                                valid = False
                                break
                            layer.append(placed)
                        if not valid:
                            break
                    if valid and len(layer) == 12:
                        finish_candidate(layer)
        return candidates

    def _determine_mixed_envelope(self, pool: List[BoxSpec]) -> Dict[str, float]:
        """異なる箱寸法の行も組み合わせられる全層共通の探索範囲を返す。"""
        return {
            "x_span": self.pallet.max_x_span,
            "y_span": self.pallet.max_y_span
        }

    def _support_ratio(self, x: float, y: float, w: float, l: float,
                       base_z: float, fitting_depth: float,
                       lower_boxes: List[PlacedBox], tol: float = 1.0) -> float:
        """パレット直置き、または直下段箱に対する底面支持面積比率を算出"""
        bottom_area = w * l
        if bottom_area <= 0:
            return 0.0
        if base_z <= 1e-3:
            supported_w = max(0.0, min(x + w, self.pallet.length) - max(x, 0.0))
            supported_l = max(0.0, min(y + l, self.pallet.width) - max(y, 0.0))
            return supported_w * supported_l / bottom_area

        total_support = 0.0
        for ob in lower_boxes:
            if abs(ob.top_z - (base_z + fitting_depth)) > tol:
                continue
            ix_min = max(x, ob.footprint_min_x)
            ix_max = min(x + w, ob.max_x)
            iy_min = max(y, ob.footprint_min_y)
            iy_max = min(y + l, ob.max_y)
            if ix_max > ix_min and iy_max > iy_min:
                total_support += (ix_max - ix_min) * (iy_max - iy_min)

        return total_support / bottom_area

    @staticmethod
    def _collides_with_lower(box: PlacedBox, lower_boxes: List[PlacedBox]) -> bool:
        return any(check_collision_3d(
            lower, box.footprint_min_x, box.footprint_min_y, box.z,
            box.footprint_width, box.footprint_length, box.height, box.fitting_depth
        ) for lower in lower_boxes)

    @staticmethod
    def _upper_base_z(box: PlacedBox, lower_boxes: List[PlacedBox]) -> Optional[float]:
        overlapping = [
            lower for lower in lower_boxes
            if intersects_2d(box.footprint_min_x, box.footprint_min_y,
                             box.footprint_width, box.footprint_length,
                             lower.footprint_min_x, lower.footprint_min_y,
                             lower.footprint_width, lower.footprint_length)
        ]
        if not overlapping:
            return None
        base_z = round(max(lower.top_z for lower in overlapping) - box.fitting_depth, 2)
        if base_z <= max(lower.z for lower in overlapping) + GEOMETRY_EPS_MM:
            return None
        return base_z

    def _has_exact_upper_bases(self, boxes: List[PlacedBox],
                               lower_boxes: List[PlacedBox]) -> bool:
        for box in boxes:
            base_z = self._upper_base_z(box, lower_boxes)
            if base_z is None or abs(box.z - base_z) > GEOMETRY_EPS_MM:
                return False
        return True

    @staticmethod
    def _has_expected_support_layer(boxes: List[PlacedBox], lower_boxes: List[PlacedBox],
                                    layer_index: int) -> bool:
        for box in boxes:
            supports = [
                lower.layer_index for lower in lower_boxes
                if abs(lower.top_z - (box.z + box.fitting_depth)) <= 1.0
                and intersects_2d(box.footprint_min_x, box.footprint_min_y,
                                  box.footprint_width, box.footprint_length,
                                  lower.footprint_min_x, lower.footprint_min_y,
                                  lower.footprint_width, lower.footprint_length)
            ]
            if not supports or max(supports) + 1 != layer_index:
                return False
        return True

    def _set_individual_base_z(self, box: PlacedBox, lower_boxes: List[PlacedBox]) -> bool:
        base_z = self._upper_base_z(box, lower_boxes)
        if base_z is None or base_z + box.height > self.pallet.max_height + 1e-9:
            return False
        box.z = base_z
        return True

    # v2026-10-27: 支持箱群の被覆隅は異なるXY位置で2か所以上。適合コラム積みは免除。
    def _covered_support_corners(self, upper: PlacedBox,
                                 lower_boxes: List[PlacedBox]) -> List[Tuple[float, float]]:
        """本体底面に含まれる直接支持箱の外形隅を、XY位置で重複除外する。"""
        points: List[Tuple[float, float]] = []
        tolerance = SUPPORT_CORNER_TOLERANCE_MM + 1e-9
        for lower in lower_boxes:
            if lower is upper or abs(lower.top_z - (upper.z + upper.fitting_depth)) > 1.0:
                continue
            if not intersects_2d(upper.x, upper.y, upper.width, upper.length,
                                 lower.footprint_min_x, lower.footprint_min_y,
                                 lower.max_x - lower.footprint_min_x,
                                 lower.max_y - lower.footprint_min_y):
                continue
            for x in (lower.footprint_min_x, lower.max_x):
                for y in (lower.footprint_min_y, lower.max_y):
                    if (upper.x - tolerance <= x <= upper.x + upper.width + tolerance and
                        upper.y - tolerance <= y <= upper.y + upper.length + tolerance):
                        points.append((x, y))
        unique: List[Tuple[float, float]] = []
        for point in sorted(points):
            if not any(abs(point[0] - other[0]) <= tolerance and
                       abs(point[1] - other[1]) <= tolerance for other in unique):
                unique.append(point)
        return unique

    def _support_corners_allowed(self, upper: PlacedBox,
                                 lower_boxes: List[PlacedBox]) -> bool:
        if upper.z <= 1e-3:
            return True
        if self._column_stack_group(upper.box_id, upper.lid_id, upper.lid_fit_type) is not None:
            spec = self._get_box_spec(upper.box_id, upper.lid_id)
            if spec is None:
                return False
            return self._column_stack_is_allowed(
                spec, upper, [lower for lower in lower_boxes if lower is not upper]
            )
        return len(self._covered_support_corners(upper, lower_boxes)) >= 2

    @staticmethod
    def _is_oversized_support(lower_w: float, lower_l: float, upper_w: float, upper_l: float,
                              tol: float = 1.0) -> bool:
        """下段箱が上段箱より幅・奥行きの両方とも大きいか判定する。

        下段（支持側）箱が上段（被支持側）箱よりも幅・奥行きの両方で大きい場合、
        上段箱が下段箱の縁からずれて安定した嵌合が期待できず、荷崩れの
        危険性があるため段積み不可とする。片方の寸法のみ大きい場合や
        同一サイズの場合は許容する。
        """
        return lower_w > upper_w + tol and lower_l > upper_l + tol

    def _has_oversized_support(self, x: float, y: float, w: float, l: float,
                               base_z: float, fitting_depth: float,
                               lower_boxes: List[PlacedBox], tol: float = 1.0) -> bool:
        """直下段の支持箱の中に、上段箱より幅・奥行き両方とも大きい箱が
        含まれるかを判定する（パレット直置きの場合は下段箱が無いのでFalse）。
        """
        if base_z <= 1e-3:
            return False

        for ob in lower_boxes:
            if abs(ob.top_z - (base_z + fitting_depth)) > tol:
                continue
            # 2D的に支持面へ関与しているか（重なりがあるか）
            ix_min = max(x, ob.footprint_min_x)
            ix_max = min(x + w, ob.max_x)
            iy_min = max(y, ob.footprint_min_y)
            iy_max = min(y + l, ob.max_y)
            if ix_max <= ix_min or iy_max <= iy_min:
                continue
            if self._is_oversized_support(ob.width, ob.length, w, l, tol):
                return True

        return False

    def _row_free_intervals(self, layer_boxes: List[PlacedBox], row_y: float,
                            row_depth: float, max_row_width: float,
                            tol: float = 1e-3) -> List[Tuple[float, float]]:
        """指定した行(Y帯域)における、既配置箱に占有されていないX区間を算出"""
        intervals = [(0.0, max_row_width)]
        row_top = row_y + row_depth

        for pb in layer_boxes:
            if pb.footprint_min_y < row_top - tol and pb.max_y > row_y + tol:
                new_intervals = []
                for (s, e) in intervals:
                    if pb.max_x <= s + tol or pb.footprint_min_x >= e - tol:
                        new_intervals.append((s, e))
                        continue
                    if pb.footprint_min_x > s + tol:
                        new_intervals.append((s, pb.footprint_min_x))
                    if pb.max_x < e - tol:
                        new_intervals.append((pb.max_x, e))
                intervals = new_intervals

        return [(s, e) for (s, e) in intervals if e - s > tol]

    def _eligible_row_items(self, pool_counter: Counter, id_to_spec: Dict[Tuple[str, str], BoxSpec],
                            row_depth: float, tol: float = 1.0) -> List[Tuple[BoxSpec, int, float, float]]:
        """行の深さ(row_depth)に適合する箱の(仕様, 回転, 幅, 奥行)候補を列挙"""
        eligible = []
        for pool_key, cnt in pool_counter.items():
            if cnt <= 0:
                continue
            spec = id_to_spec[pool_key]
            is_square = abs(spec.footprint_width - spec.footprint_length) <= tol
            if abs(spec.footprint_length - row_depth) <= tol:
                eligible.append((spec, 0, spec.footprint_width, spec.footprint_length))
            if not is_square and abs(spec.footprint_width - row_depth) <= tol:
                eligible.append((spec, 90, spec.footprint_length, spec.footprint_width))
        eligible.sort(key=lambda it: it[2], reverse=True)
        return eligible

    def _fill_row_intervals(self, intervals: List[Tuple[float, float]], row_y: float,
                           row_depth: float, pool_counter: Counter, id_to_spec: Dict[Tuple[str, str], BoxSpec],
                           base_z: float, layer_idx: int, lower_boxes: List[PlacedBox],
                           tol: float = 1e-3, row_match_tol: float = 1.0,
                           balance_context: Optional[List[PlacedBox]] = None,
                           individual_z: bool = False) -> List[PlacedBox]:
        """行の空きX区間を、在庫箱でFFD(First-Fit-Decreasing)的に詰める"""
        placed: List[PlacedBox] = []

        for (s, e) in intervals:
            x_cursor = s
            progress = True
            while progress and x_cursor < e - tol:
                progress = False
                eligible = self._eligible_row_items(pool_counter, id_to_spec, row_depth, row_match_tol)
                best_choice = None
                for spec, rot, w, l in eligible:
                    if pool_counter[spec.pool_key] <= 0:
                        continue
                    if x_cursor + w > e + 1e-9:
                        continue
                    box_w, box_l = (spec.width, spec.length) if rot == 0 else (spec.length, spec.width)
                    box_x = x_cursor + (w - box_w) / 2.0
                    box_y = row_y + (l - box_l) / 2.0
                    lid_w, lid_l = (spec.lid_width, spec.lid_length) if rot == 0 else (spec.lid_length, spec.lid_width)
                    pb = PlacedBox(
                        order=0,
                        box_id=spec.id,
                        x=round(box_x, 2),
                        y=round(box_y, 2),
                        z=round(base_z, 2),
                        width=box_w,
                        length=box_l,
                        height=spec.height + spec.lid_thickness,
                        fitting_depth=spec.fitting_depth,
                        rib_thickness=spec.rib_thickness,
                        rotation=rot,
                        layer_index=layer_idx,
                        lid_id=spec.lid_id,
                        lid_thickness=spec.lid_thickness,
                        lid_width=lid_w,
                        lid_length=lid_l,
                        lid_fit_type=spec.lid_fit_type
                    )
                    if layer_idx > 0:
                        if individual_z and not self._set_individual_base_z(pb, lower_boxes):
                            continue
                        if self._collides_with_lower(pb, lower_boxes):
                            continue
                        ratio = self._support_ratio(box_x, box_y, box_w, box_l, pb.z, spec.fitting_depth, lower_boxes)
                        if ratio < 0.85 - 1e-6:
                            continue
                        if self._has_oversized_support(box_x, box_y, box_w, box_l, pb.z, spec.fitting_depth, lower_boxes):
                            continue
                        if not self._column_stack_is_allowed(spec, pb, lower_boxes):
                            continue
                    if not self._support_corners_allowed(pb, lower_boxes):
                        continue
                    if not self.placement_balance_score or balance_context is None:
                        best_choice = (None, pb, spec, w)
                        break
                    score = self.placement_balance_score(balance_context + placed + [pb])
                    if best_choice is None or score > best_choice[0]:
                        best_choice = (score, pb, spec, w)
                if best_choice:
                    _, pb, spec, w = best_choice
                    placed.append(pb)
                    pool_counter[spec.pool_key] -= 1
                    x_cursor += w
                    progress = True

        return placed

    def _try_place_at(self, x: float, y: float, spec: BoxSpec, rot: int,
                      layer_boxes: List[PlacedBox], max_row_width: float, max_total_depth: float,
                      base_z: float, layer_idx: int, lower_boxes: List[PlacedBox],
                      tol: float = 1e-3, individual_z: bool = False) -> Optional[PlacedBox]:
        """指定座標・回転で箱を置けるか判定し、置ければPlacedBoxを返す"""
        footprint_w = spec.footprint_width if rot == 0 else spec.footprint_length
        footprint_l = spec.footprint_length if rot == 0 else spec.footprint_width
        box_w, box_l = (spec.width, spec.length) if rot == 0 else (spec.length, spec.width)
        lid_w, lid_l = (spec.lid_width, spec.lid_length) if rot == 0 else (spec.lid_length, spec.lid_width)

        if (x < -tol or y < -tol or x + footprint_w > max_row_width + 1e-9
                or y + footprint_l > max_total_depth + 1e-9):
            return None

        for placed in layer_boxes:
            if intersects_2d(x, y, footprint_w, footprint_l,
                             placed.footprint_min_x, placed.footprint_min_y,
                             placed.max_x - placed.footprint_min_x, placed.max_y - placed.footprint_min_y):
                return None

        box_x = x + (footprint_w - box_w) / 2.0
        box_y = y + (footprint_l - box_l) / 2.0
        placed_box = PlacedBox(
            order=0,
            box_id=spec.id,
            x=round(box_x, 2),
            y=round(box_y, 2),
            z=round(base_z, 2),
            width=box_w,
            length=box_l,
            height=spec.height + spec.lid_thickness,
            fitting_depth=spec.fitting_depth,
            rib_thickness=spec.rib_thickness,
            rotation=rot,
            layer_index=layer_idx,
            lid_id=spec.lid_id,
            lid_thickness=spec.lid_thickness,
            lid_width=lid_w,
            lid_length=lid_l,
            lid_fit_type=spec.lid_fit_type
        )
        if layer_idx > 0:
            if individual_z and not self._set_individual_base_z(placed_box, lower_boxes):
                return None
            if self._collides_with_lower(placed_box, lower_boxes):
                return None
            ratio = self._support_ratio(box_x, box_y, box_w, box_l, placed_box.z, spec.fitting_depth, lower_boxes)
            if ratio < 0.85 - 1e-6:
                return None
            if self._has_oversized_support(box_x, box_y, box_w, box_l, placed_box.z, spec.fitting_depth, lower_boxes):
                return None
            if not self._column_stack_is_allowed(spec, placed_box, lower_boxes):
                return None
        if not self._support_corners_allowed(placed_box, lower_boxes):
            return None
        return placed_box

    # [廃止] Anchor Corners メソッド
    # 制約仕様に「パレット4隅への配置要件」は存在しない
    # 最上層の四隅高さ揃えは level_top_four_corners() で対応済み
    # def _anchor_corners(self, layer_boxes: List[PlacedBox], pool_counter: Counter,
    #                     id_to_spec: Dict[str, BoxSpec], max_row_width: float, max_total_depth: float,
    #                     base_z: float, layer_idx: int, lower_boxes: List[PlacedBox]) -> None:
    #     """層の四隅（上端を優先）に在庫箱を1個ずつ仮配置し、最上段になった場合でも
    #     四隅高さ揃えチェックを通過しやすくする。在庫が少ない最終層でも、
    #     連続した1行ではなく4隅individual配置になるためコーナー欠落を防げる。
    #     """
    #     # 上端(Y最大側)から埋めることで、行詰めが下から積み上がっても
    #     # 最終的に上端コーナーが空のまま残るリスクを減らす。
    #     corner_targets = [
    #         ("top", "left"), ("top", "right"),
    #         ("bottom", "left"), ("bottom", "right"),
    #     ]
    #
    #     for cy_mode, cx_mode in corner_targets:
    #         candidates = sorted(
    #             (bid for bid, cnt in pool_counter.items() if cnt > 0),
    #             key=lambda bid: id_to_spec[bid].width * id_to_spec[bid].length,
    #             reverse=True
    #         )
    #         for bid in candidates:
    #             spec = id_to_spec[bid]
    #             placed_here = False
    #             for rot in (0, 90):
    #                 w, l = (spec.width, spec.length) if rot == 0 else (spec.length, spec.width)
    #                 x = 0.0 if cx_mode == "left" else max_row_width - w
    #                 y = 0.0 if cy_mode == "bottom" else max_total_depth - l
    #                 pb = self._try_place_at(x, y, spec, rot, layer_boxes, max_row_width, max_total_depth,
    #                                         base_z, layer_idx, lower_boxes)
    #                 if pb is not None:
    #                     layer_boxes.append(pb)
    #                     pool_counter[bid] -= 1
    #                     placed_here = True
    #                     break
    #             if placed_here:
    #                 break

    def _ep_fill_layer(self, layer_boxes: List[PlacedBox], pool_counter: Counter,
                       id_to_spec: Dict[Tuple[str, str], BoxSpec], max_row_width: float, max_total_depth: float,
                       base_z: float, layer_idx: int, lower_boxes: List[PlacedBox],
                       balance_context: Optional[List[PlacedBox]] = None,
                       individual_z: bool = False) -> None:
        """Extreme Points法によるフォールバック充填: 既配置箱の右端・下端＋原点を
        動的な候補位置とし、行詰めで埋まらなかった残渣を可能な限り充填する。
        """
        changed = True
        ep_round = 0
        while changed:
            ep_round += 1
            changed = False
            candidates = {(0.0, 0.0)}
            for pb in layer_boxes:
                candidates.add((round(pb.max_x, 2), round(pb.footprint_min_y, 2)))
                candidates.add((round(pb.footprint_min_x, 2), round(pb.max_y, 2)))
            sorted_candidates = sorted(candidates, key=lambda p: (p[1], p[0]))

            remaining_ids = sorted(
                (pool_key for pool_key, cnt in pool_counter.items() if cnt > 0),
                key=lambda pool_key: id_to_spec[pool_key].footprint_width * id_to_spec[pool_key].footprint_length,
                reverse=True
            )

            best_choice = None
            first_fit = not self.placement_balance_score or balance_context is None
            for pool_key in remaining_ids:
                spec = id_to_spec[pool_key]
                for (cx, cy) in sorted_candidates:
                    for rot in (0, 90):
                        pb = self._try_place_at(cx, cy, spec, rot, layer_boxes, max_row_width, max_total_depth,
                                                base_z, layer_idx, lower_boxes, individual_z=individual_z)
                        
                        if pb is not None:
                            if not self._centered_pallet_support_is_valid(
                                    lower_boxes + layer_boxes + [pb]):
                                continue
                            if not self.placement_balance_score or balance_context is None:
                                best_choice = (None, pb, pool_key)
                                break
                            score = self.placement_balance_score(balance_context + layer_boxes + [pb])
                            if best_choice is None or score > best_choice[0]:
                                best_choice = (score, pb, pool_key)
                    if best_choice and first_fit:
                        break
                if best_choice and first_fit:
                    break
            if best_choice:
                _, pb, pool_key = best_choice
                layer_boxes.append(pb)
                pool_counter[pool_key] -= 1
                changed = True

    def _pack_mixed_layer(self, pool: List[BoxSpec], base_z: float, layer_idx: int,
                          placed_so_far: List[PlacedBox], envelope: Dict[str, float],
                          individual_z: bool = False
                          ) -> Tuple[List[PlacedBox], List[BoxSpec]]:
        """複数の行組み合わせから四隅と配置数が良い層を選ぶ。"""
        candidates = self._mixed_layer_candidates(
            pool, base_z, layer_idx, placed_so_far, envelope, individual_z)
        if not candidates:
            return [], pool
        return candidates[0]

    def _mixed_layer_candidates(self, pool: List[BoxSpec], base_z: float, layer_idx: int,
                                placed_so_far: List[PlacedBox], envelope: Dict[str, float],
                                individual_z: bool = False
                                ) -> List[Tuple[List[PlacedBox], List[BoxSpec]]]:
        """残数を候補ごとに管理し、上限付きで行の組み合わせを探索する。"""
        if not pool:
            return []
        gap_score = -len(self._intermediate_layer_gaps(placed_so_far, include_top=True))
        max_row_width = envelope["x_span"]
        max_total_depth = envelope["y_span"]
        id_to_spec = {box.pool_key: box for box in pool}
        lower_boxes = (list(placed_so_far) if individual_z else
                       [box for box in placed_so_far if box.z < base_z - 1e-3]) if layer_idx > 0 else []
        states = [(0.0, [], Counter(box.pool_key for box in pool))]
        completed = []

        while states:
            next_states = []
            for row_y, layer_boxes, remaining in states:
                depths = sorted({
                    round(dimension, 1)
                    for pool_key, count in remaining.items() if count > 0
                    for dimension in (id_to_spec[pool_key].footprint_width,
                                      id_to_spec[pool_key].footprint_length)
                    if 0 < dimension <= max_total_depth - row_y + 1e-9
                }, reverse=True)
                extended = False
                for depth in depths:
                    trial_counter = Counter(remaining)
                    intervals = self._row_free_intervals(layer_boxes, row_y, depth, max_row_width)
                    row_boxes = self._fill_row_intervals(
                        intervals, row_y, depth, trial_counter, id_to_spec,
                        base_z, layer_idx, lower_boxes, row_match_tol=GEOMETRY_EPS_MM,
                        balance_context=placed_so_far + layer_boxes, individual_z=individual_z
                    )
                    if not row_boxes:
                        continue
                    candidate_boxes = layer_boxes + row_boxes
                    next_y = max(box.max_y for box in candidate_boxes)
                    if next_y > max_total_depth + 1e-9:
                        continue
                    if not self._centered_pallet_support_is_valid(placed_so_far + candidate_boxes):
                        continue
                    next_states.append((next_y, candidate_boxes, trial_counter))
                    extended = True
                if not extended and layer_boxes:
                    completed.append((row_y, layer_boxes, remaining))
            next_states.sort(key=lambda state: (
                len(state[1]),
                sum((box.max_x - box.footprint_min_x) * (box.max_y - box.footprint_min_y)
                    for box in state[1]),
                -state[0]
            ), reverse=True)
            states = next_states[:MIXED_LAYER_SEARCH_WIDTH]

        support_candidates = self._three_by_three_support_candidates(
            pool, base_z, layer_idx, placed_so_far, envelope, individual_z
        )
        candidates = self._pinwheel_layer_candidates(
            pool, base_z, layer_idx, placed_so_far, envelope, individual_z
        )
        candidates.extend(self._homogeneous_pattern_candidates(
            pool, base_z, layer_idx, placed_so_far, envelope, individual_z
        ))
        signatures = set()
        greedy_boxes, greedy_remaining = self._pack_mixed_layer_greedy(
            pool, base_z, layer_idx, placed_so_far, envelope, individual_z
        )
        if greedy_boxes:
            candidates.append((greedy_boxes, greedy_remaining))
        for _, layer_boxes, remaining in completed:
            layer_boxes = [copy.copy(box) for box in layer_boxes]
            trial_counter = Counter(remaining)
            self._ep_fill_layer(layer_boxes, trial_counter, id_to_spec, max_row_width,
                                max_total_depth, base_z, layer_idx, lower_boxes, placed_so_far,
                                individual_z)
            signature = tuple((box.box_id, box.lid_id, box.x, box.y, box.rotation)
                              for box in layer_boxes)
            if signature in signatures:
                continue
            signatures.add(signature)
            counts_left = Counter(trial_counter)
            remaining_pool = []
            for box in pool:
                if counts_left[box.pool_key] > 0:
                    remaining_pool.append(box)
                    counts_left[box.pool_key] -= 1
            candidates.append((layer_boxes, remaining_pool))
        candidates.sort(key=lambda candidate: self._mixed_layer_candidate_score(
            placed_so_far, candidate[0], gap_score
        ), reverse=True)
        if self.placement_balance_score:
            partial_candidates = []
            seen = {
                tuple((box.box_id, box.lid_id, box.x, box.y, box.rotation) for box in boxes)
                for boxes, _ in candidates[:MIXED_LAYER_SEARCH_WIDTH]
            }
            for layer_boxes, remaining in candidates[:MIXED_LAYER_SEARCH_WIDTH]:
                best_partial = None
                for index, removed in enumerate(layer_boxes):
                    partial = layer_boxes[:index] + layer_boxes[index + 1:]
                    if not partial or not self._centered_pallet_support_is_valid(
                            placed_so_far + partial):
                        continue
                    signature = tuple(
                        (box.box_id, box.lid_id, box.x, box.y, box.rotation) for box in partial
                    )
                    if signature in seen:
                        continue
                    seen.add(signature)
                    score = self._mixed_layer_candidate_score(placed_so_far, partial, gap_score)
                    if best_partial is None or score > best_partial[0]:
                        best_partial = (score, partial, remaining, removed)
                if best_partial:
                    _, partial, remaining, removed = best_partial
                    counts_left = Counter(box.pool_key for box in remaining)
                    counts_left[(removed.box_id, removed.lid_id)] += 1
                    remaining_pool = []
                    for box in pool:
                        if counts_left[box.pool_key] > 0:
                            remaining_pool.append(box)
                            counts_left[box.pool_key] -= 1
                    partial_candidates.append((partial, remaining_pool))
            candidates = candidates[:MIXED_LAYER_SEARCH_WIDTH] + partial_candidates
        candidates.sort(key=lambda candidate: self._mixed_layer_candidate_score(
                placed_so_far, candidate[0], gap_score
        ), reverse=True)
        grid_signatures = {
            tuple(sorted((box.box_id, box.lid_id, round(box.footprint_min_x, 2),
                          round(box.footprint_min_y, 2), round(box.footprint_width, 2),
                          round(box.footprint_length, 2)) for box in boxes))
            for boxes, _ in support_candidates
        }
        selected = support_candidates + [
            candidate for candidate in candidates[:MIXED_LAYER_SEARCH_WIDTH]
            if tuple(sorted((box.box_id, box.lid_id, round(box.footprint_min_x, 2),
                             round(box.footprint_min_y, 2), round(box.footprint_width, 2),
                             round(box.footprint_length, 2)) for box in candidate[0]))
            not in grid_signatures
        ]
        selected.extend(self._corner_column_candidates(
            pool, base_z, layer_idx, placed_so_far, envelope, individual_z)
        )
        selected.sort(key=lambda candidate: self._mixed_layer_candidate_score(
            placed_so_far, candidate[0], gap_score
        ), reverse=True)
        return selected

    def _homogeneous_pattern_candidates(
        self, pool: List[BoxSpec], base_z: float, layer_idx: int,
        placed_so_far: List[PlacedBox], envelope: Dict[str, float],
        individual_z: bool = False,
    ) -> List[Tuple[List[PlacedBox], List[BoxSpec]]]:
        """Add full single-variant layouts to the mixed-layer search."""
        counts = Counter(box.pool_key for box in pool)
        specs = {box.pool_key: box for box in pool}
        lower_boxes = (list(placed_so_far) if individual_z else
                       [box for box in placed_so_far if box.z < base_z - 1e-3]) if layer_idx > 0 else []
        candidates = []

        for key, spec in specs.items():
            cache_key = (spec.footprint_width, spec.footprint_length)
            if cache_key not in self._single_pattern_cache:
                self._single_pattern_cache[cache_key] = self._generate_single_2d_patterns(*cache_key)
            eligible = [
                pattern for pattern in self._single_pattern_cache[cache_key]
                if 0 < len(pattern["boxes"]) <= counts[key]
                and pattern["x_span"] <= envelope["x_span"] + 1e-9
                and pattern["y_span"] <= envelope["y_span"] + 1e-9
            ]
            if not eligible:
                continue
            max_count = max(len(pattern["boxes"]) for pattern in eligible)

            for pattern in (p for p in eligible if len(p["boxes"]) == max_count):
                layer = []
                for item in pattern["boxes"]:
                    placed = self._try_place_at(
                        item["x"], item["y"], spec, item["rot"], layer,
                        envelope["x_span"], envelope["y_span"], base_z, layer_idx, lower_boxes,
                        individual_z=individual_z
                    )
                    if placed is None:
                        layer = []
                        break
                    layer.append(placed)
                if not layer or not self._centered_pallet_support_is_valid(placed_so_far + layer):
                    continue

                remaining_counts = Counter(counts)
                for box in layer:
                    remaining_counts[(box.box_id, box.lid_id)] -= 1
                remaining = []
                for box in pool:
                    if remaining_counts[box.pool_key] > 0:
                        remaining.append(box)
                        remaining_counts[box.pool_key] -= 1
                candidates.append((layer, remaining))

        return candidates

    def _corner_column_candidates(self, pool: List[BoxSpec], base_z: float, layer_idx: int,
                                  placed_so_far: List[PlacedBox], envelope: Dict[str, float],
                                  individual_z: bool = False
                                  ) -> List[Tuple[List[PlacedBox], List[BoxSpec]]]:
        """既存候補とは別枠で、下段四隅の直上配置と残箱充填案を追加する。"""
        if not placed_so_far or layer_idx == 0:
            return []
        lower = (list(placed_so_far) if individual_z else
                 [b for b in placed_so_far if b.z < base_z - GEOMETRY_EPS_MM])
        x0 = min(b.footprint_min_x for b in placed_so_far)
        y0 = min(b.footprint_min_y for b in placed_so_far)
        x1 = max(b.max_x for b in placed_so_far)
        y1 = max(b.max_y for b in placed_so_far)
        anchors = []
        for x, y in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
            matches = [b for b in lower
                       if b.footprint_min_x - 1e-9 <= x <= b.max_x + 1e-9 and
                       b.footprint_min_y - 1e-9 <= y <= b.max_y + 1e-9]
            if not matches:
                return []
            anchor = max(matches, key=lambda b: b.top_z)
            if anchor not in anchors:
                anchors.append(anchor)
        specs = {b.pool_key: b for b in pool}
        states = [([], Counter(b.pool_key for b in pool))]
        for anchor in anchors:
            next_states = []
            for layer, remaining in states:
                for key, spec in specs.items():
                    if remaining[key] <= 0:
                        continue
                    for rotation in (0, 90):
                        fw, fl = ((spec.footprint_width, spec.footprint_length) if rotation == 0
                                  else (spec.footprint_length, spec.footprint_width))
                        if (abs(fw - (anchor.max_x - anchor.footprint_min_x)) > GEOMETRY_EPS_MM or
                                abs(fl - (anchor.max_y - anchor.footprint_min_y)) > GEOMETRY_EPS_MM):
                            continue
                        placed = self._try_place_at(
                            anchor.footprint_min_x, anchor.footprint_min_y, spec, rotation,
                            layer, envelope["x_span"], envelope["y_span"], base_z, layer_idx, lower,
                            individual_z=individual_z)
                        if placed is not None:
                            rest = Counter(remaining)
                            rest[key] -= 1
                            next_states.append((layer + [placed], rest))
            states = next_states[:MIXED_LAYER_SEARCH_WIDTH]
        candidates = []
        for layer, remaining in states:
            for fill in (False, True):
                selected = [copy.copy(b) for b in layer]
                rest = Counter(remaining)
                if fill:
                    self._ep_fill_layer(selected, rest, specs, envelope["x_span"],
                                        envelope["y_span"], base_z, layer_idx, lower, placed_so_far,
                                        individual_z)
                if not self._centered_pallet_support_is_valid(placed_so_far + selected):
                    continue
                leftover = []
                for box in pool:
                    if rest[box.pool_key] > 0:
                        leftover.append(box)
                        rest[box.pool_key] -= 1
                candidates.append((selected, leftover))
        return candidates

    def _pinwheel_layer_candidates(self, pool: List[BoxSpec], base_z: float, layer_idx: int,
                                   placed_so_far: List[PlacedBox], envelope: Dict[str, float],
                                   individual_z: bool = False
                                   ) -> List[Tuple[List[PlacedBox], List[BoxSpec]]]:
        """狭い通常許容枠でも四隅を覆える、同一矩形4箱の風車配置を候補に加える。"""
        counts = Counter(box.pool_key for box in pool)
        specs = {box.pool_key: box for box in pool}
        lower_boxes = (list(placed_so_far) if individual_z else
                       [box for box in placed_so_far if box.z < base_z - 1e-3])
        candidates = []
        for key, spec in specs.items():
            if counts[key] < 4:
                continue
            pattern = _generate_pinwheel_pattern(
                spec.footprint_width, spec.footprint_length,
                envelope["x_span"], envelope["y_span"]
            )
            if pattern is None:
                continue
            layer = []
            for item in pattern["boxes"]:
                placed = self._try_place_at(
                    item["x"], item["y"], spec, item["rot"], layer,
                    envelope["x_span"], envelope["y_span"],
                    base_z, layer_idx, lower_boxes, individual_z=individual_z
                )
                if placed is None:
                    break
                layer.append(placed)
            if len(layer) != 4 or not self._centered_pallet_support_is_valid(placed_so_far + layer):
                continue
            remaining = []
            consumed = 0
            for box in pool:
                if box.pool_key == key and consumed < 4:
                    consumed += 1
                else:
                    remaining.append(box)
            candidates.append((layer, remaining))
        return candidates

    def _pack_mixed_layer_greedy(self, pool: List[BoxSpec], base_z: float, layer_idx: int,
                                 placed_so_far: List[PlacedBox], envelope: Dict[str, float],
                                 individual_z: bool = False
                                 ) -> Tuple[List[PlacedBox], List[BoxSpec]]:
        """1つの層（レイヤー）をMSP-EPハイブリッドでパッキングする。

        Phase A: 廃止（四隅への先置きは行わない）
        Phase B: Module-Aware Strip Packing（行分割 + 行内FFD詰め）
        Phase C: Extreme Points法による残渣充填
        """
        if not pool:
            return [], pool

        max_row_width = envelope["x_span"]
        max_total_depth = envelope["y_span"]

        pool_counter: Counter = Counter(b.pool_key for b in pool)
        id_to_spec: Dict[Tuple[str, str], BoxSpec] = {}
        for b in pool:
            id_to_spec.setdefault(b.pool_key, b)

        # 上段の支持率判定に用いる「直下段」の箱リスト
        lower_boxes = (list(placed_so_far) if individual_z else
                       [pb for pb in placed_so_far if pb.z < base_z - 1e-3]) if layer_idx > 0 else []

        layer_boxes: List[PlacedBox] = []

        # Phase A: 四隅アンカー（廃止）
        # Anchor Corners の制約はパレット仕様に存在しない
        # 最上層の四隅高さ揃えは level_top_four_corners() で対応済み
        # self._anchor_corners(layer_boxes, pool_counter, id_to_spec, max_row_width, max_total_depth,
        #                     base_z, layer_idx, lower_boxes)

        # Phase B: 行分割 + 行内FFD詰め（ボトムアップ）
        # Phase B: 行分割 + 行内FFD詰め（ボトムアップ）
        y_cursor = 0.0
        phase_b_round = 0
        while y_cursor < max_total_depth - 1e-3:
            phase_b_round += 1
            remaining_ids = [pool_key for pool_key, cnt in pool_counter.items() if cnt > 0]
            if not remaining_ids:
                break

            depth_budget = max_total_depth - y_cursor
            
            candidate_depths = sorted(
                {round(id_to_spec[key].footprint_width, 1) for key in remaining_ids if id_to_spec[key].footprint_width <= depth_budget + 1.0} |
                {round(id_to_spec[key].footprint_length, 1) for key in remaining_ids if id_to_spec[key].footprint_length <= depth_budget + 1.0},
                reverse=True
            )

            best = None
            for d in candidate_depths:
                if y_cursor + d > max_total_depth + 1e-9:
                    continue
                
                intervals = self._row_free_intervals(layer_boxes, y_cursor, d, max_row_width)
                if not intervals:
                    continue
                trial_counter = Counter(pool_counter)
                row_boxes = self._fill_row_intervals(intervals, y_cursor, d, trial_counter, id_to_spec,
                                                     base_z, layer_idx, lower_boxes,
                                                     balance_context=placed_so_far + layer_boxes,
                                                     individual_z=individual_z)
                if not row_boxes:
                    continue
                if not self._centered_pallet_support_is_valid(placed_so_far + layer_boxes + row_boxes):
                    continue
                
                fill = sum(rb.width for rb in row_boxes)
                if best is None or fill > best[0]:
                    best = (fill, d, row_boxes, trial_counter)

            if best is None:
                break

            _, d, row_boxes, trial_counter = best
            
            layer_boxes.extend(row_boxes)
            pool_counter = trial_counter
            y_cursor += d

        # Phase C: Extreme Points法による残渣充填
        self._ep_fill_layer(layer_boxes, pool_counter, id_to_spec, max_row_width, max_total_depth,
                           base_z, layer_idx, lower_boxes, placed_so_far, individual_z)

        if not layer_boxes:
            return [], pool

        # 消費されなかった箱をpoolから再構成
        counts_left = dict(pool_counter)
        remaining_pool: List[BoxSpec] = []
        for b in pool:
            if counts_left.get(b.pool_key, 0) > 0:
                remaining_pool.append(b)
                counts_left[b.pool_key] -= 1

        for idx, pb in enumerate(layer_boxes, start=1):
            pb.order = idx

        return layer_boxes, remaining_pool

    def _align_pallet_bounds(self, placed_boxes: List[PlacedBox]):
        if not placed_boxes:
            return

        min_x = min(pb.footprint_min_x for pb in placed_boxes)
        max_x = max(pb.max_x for pb in placed_boxes)
        x_span = max_x - min_x

        min_y = min(pb.footprint_min_y for pb in placed_boxes)
        max_y = max(pb.max_y for pb in placed_boxes)
        y_span = max_y - min_y

        shift_x, shift_y = self._centered_shift(placed_boxes)
        for box in placed_boxes:
            box.x = round(box.x + shift_x, 2)
            box.y = round(box.y + shift_y, 2)

    # -------------------------------------------------------------------------
    # 3. 上載せ支持の調整 — v2026-11-05
    # -------------------------------------------------------------------------
    def level_top_four_corners(self, placed_boxes: List[PlacedBox],
                               unplaced_boxes: List[Dict[str, Any]]) -> Tuple[List[PlacedBox], List[Dict[str, Any]]]:
        """上載せ支持が安定する最高の切り下げ高さを選ぶ。旧名は呼出互換のため維持。"""
        if not placed_boxes:
            return placed_boxes, unplaced_boxes

        if self._top_support(placed_boxes, centered=True)["is_valid"]:
            return placed_boxes, unplaced_boxes

        leveled_boxes = placed_boxes
        for height in sorted({pb.top_z for pb in placed_boxes}, reverse=True):
            candidate = [pb for pb in placed_boxes if pb.top_z <= height + 1e-9]
            if self._top_support(candidate, centered=True)["is_valid"]:
                leveled_boxes = candidate
                break
        if leveled_boxes is placed_boxes:
            return placed_boxes, unplaced_boxes

        removed_count: Dict[str, int] = {}
        retained = {id(pb) for pb in leveled_boxes}
        for pb in placed_boxes:
            if id(pb) not in retained:
                removed_count[pb.box_id] = removed_count.get(pb.box_id, 0) + 1

        unplaced_map = {item["box_id"]: dict(item) for item in unplaced_boxes}
        for bid, cnt in removed_count.items():
            item = unplaced_map.setdefault(bid, {"box_id": bid, "count": 0, "reason": ""})
            item["count"] += cnt
            reason = "上載せ平パレットの支持安定性を確保するため除外されました"
            if item["reason"] and reason not in item["reason"]:
                item["reason"] += " / " + reason
            elif not item["reason"]:
                item["reason"] = reason

        new_unplaced = [item for item in unplaced_map.values() if item["count"] > 0]

        return leveled_boxes, new_unplaced

    # -------------------------------------------------------------------------
    # 4. 積み順（Order）決定 & サマリー計算
    # -------------------------------------------------------------------------
    def assign_loading_orders(self, placed_boxes: List[PlacedBox]) -> List[PlacedBox]:
        sorted_boxes = sorted(
            placed_boxes,
            key=lambda b: (round(b.z, 2), round(b.y, 2), round(b.x, 2))
        )

        for idx, pb in enumerate(sorted_boxes, start=1):
            pb.order = idx
            supporting_orders = []
            if pb.z > 1e-4:
                for other in sorted_boxes:
                    if other.order >= pb.order:
                        break
                    if intersects_2d(pb.footprint_min_x, pb.footprint_min_y,
                                     pb.max_x - pb.footprint_min_x, pb.max_y - pb.footprint_min_y,
                                     other.footprint_min_x, other.footprint_min_y,
                                     other.max_x - other.footprint_min_x, other.max_y - other.footprint_min_y):
                        if abs(other.top_z - (pb.z + pb.fitting_depth)) <= 1.0:
                            supporting_orders.append(other.order)
            pb.supported_by = supporting_orders

        return sorted_boxes

    def calculate_summary(self, placed_boxes: List[PlacedBox],
                          include_gap_warnings: bool = True) -> Dict[str, Any]:
        if not placed_boxes:
            return {
                "total_boxes": 0,
                "total_layers": 0,
                "bounding_box": {"min_x": 0.0, "max_x": 0.0, "x_span": 0.0,
                                 "min_y": 0.0, "max_y": 0.0, "y_span": 0.0, "max_z": 0.0},
                "volume_efficiency_percent": 0.0,
                "overhang_mm": {"left": 0.0, "right": 0.0, "front": 0.0, "back": 0.0},
                "total_height": self.pallet.height,
                "warnings": [],
                "top_support": self._top_support([]),
                "is_valid": False,
                "violations": ["No boxes placed"]
            }

        min_x = min(pb.footprint_min_x for pb in placed_boxes)
        max_x = max(pb.max_x for pb in placed_boxes)
        x_span = max_x - min_x

        min_y = min(pb.footprint_min_y for pb in placed_boxes)
        max_y = max(pb.max_y for pb in placed_boxes)
        y_span = max_y - min_y

        max_z = max(pb.top_z for pb in placed_boxes)
        layer_heights: Dict[int, List[float]] = {}
        for box in placed_boxes:
            layer_heights.setdefault(box.layer_index, []).append(box.top_z)
        layers = len(layer_heights)

        pallet_vol = self.pallet.width * self.pallet.length * self.pallet.max_height
        box_vol = sum(pb.width * pb.length * pb.height for pb in placed_boxes)
        vol_efficiency = (box_vol / pallet_vol) * 100.0

        violations = []
        top_layer = max(layer_heights)
        for layer_index, heights in sorted(layer_heights.items()):
            spread = max(heights) - min(heights)
            if layer_index < top_layer and spread > MAX_INTERMEDIATE_LAYER_SPREAD_MM + 1e-9:
                violations.append(
                    f"途中段の上面高さ差: {layer_index + 1}段目 {spread:.2f}mm > 10.00mm"
                )
        if max_z > self.pallet.max_height + 1e-9:
            violations.append(f"Max height exceeded: {max_z:.1f}mm > {self.pallet.max_height}mm")
        if x_span > self.pallet.max_x_span + 1e-9:
            violations.append(f"Long side span exceeded: {x_span:.1f}mm > {self.pallet.max_x_span}mm")
        if y_span > self.pallet.max_y_span + 1e-9:
            violations.append(f"Short side span exceeded: {y_span:.1f}mm > {self.pallet.max_y_span}mm")

        center_x = (min_x + max_x) / 2.0
        center_y = (min_y + max_y) / 2.0
        if (abs(center_x - self.pallet.length / 2.0) > 0.01 or
            abs(center_y - self.pallet.width / 2.0) > 0.01):
            violations.append("Palletized load is not centered on the pallet")

        for box in placed_boxes:
            if self._support_ratio(box.x, box.y, box.width, box.length,
                                   box.z, box.fitting_depth, placed_boxes) < 0.85 - 1e-6:
                violations.append(f"Order #{box.order} ({box.box_id}): 底面支持率85%未満")
            if not self._support_corners_allowed(box, placed_boxes):
                violations.append(
                    f"Order #{box.order} ({box.box_id}): 下段隅の被覆またはコラム積み条件違反"
                )

        top_support = self._top_support(placed_boxes)
        violations.extend(top_support["violations"])

        overhang = {
            "left": round(max(0.0, -min_x), 2),
            "right": round(max(0.0, max_x - self.pallet.length), 2),
            "front": round(max(0.0, -min_y), 2),
            "back": round(max(0.0, max_y - self.pallet.width), 2)
        }
        warnings = []
        if any(value > 0 for value in overhang.values()):
            warnings.append(
                "要確認: パレットからのはみ出し "
                f"左{overhang['left']} / 右{overhang['right']} / "
                f"手前{overhang['front']} / 奥{overhang['back']}mm（合否とは別の確認情報）"
            )
        if include_gap_warnings:
            for gap in self._intermediate_layer_gaps(placed_boxes):
                warnings.append(
                    f"要確認: {gap['layer_index'] + 1}段目の箱の並び内に、寸法上 "
                    f"{gap['width']:.2f}×{gap['length']:.2f}mmの箱が置ける空きがあります "
                    f"(位置 X={gap['x']:.2f}, Y={gap['y']:.2f}mm。制約合否とは別の確認情報)"
                )
        return {
            "total_boxes": len(placed_boxes),
            "total_layers": layers,
            "bounding_box": {
                "min_x": round(min_x, 2),
                "max_x": round(max_x, 2),
                "x_span": round(x_span, 2),
                "min_y": round(min_y, 2),
                "max_y": round(max_y, 2),
                "y_span": round(y_span, 2),
                "max_z": round(max_z, 2)
            },
            "volume_efficiency_percent": round(vol_efficiency, 2),
            "overhang_mm": overhang,
            "total_height": round(self.pallet.height + max_z, 2),
            "warnings": warnings,
            "top_support": top_support,
            "is_valid": len(violations) == 0,
            "violations": violations
        }
