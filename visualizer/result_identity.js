'use strict';

const ResultIdentity = {
  supportedCoordinateReferences: new Set([
    'combined_footprint_min_xy_top_z',
  ]),
  key(box) { return box.part_number || box.box_id; },
  label(box) {
    return box.part_number ? `${box.part_number} / ${box.box_name}` : box.box_id;
  },
  boxLabel(box) {
    return box.part_number ? `${box.box_model_id} / ${box.lid_id}` : box.box_id;
  },
  escape(value) {
    return String(value ?? '').replace(/[&<>"']/g, char => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[char]);
  },
  validate(data) {
    if (data?.schema_version !== 2) throw new Error('schema_version=2 の品番結果のみ表示できます');
    if (data?.input_mode !== 'part_number') throw new Error("input_mode='part_number' の結果のみ表示できます");
    if (!this.supportedCoordinateReferences.has(data?.coordinate_reference)) {
      throw new Error(`coordinate_reference が未対応です: ${data?.coordinate_reference ?? '(未設定)'}`);
    }
    if (!Array.isArray(data.boxes) || !Array.isArray(data.part_counts) || !Array.isArray(data.unplaced_boxes)) {
      throw new Error('品番結果の形式が不正です');
    }
    const parts = new Map();
    for (const row of data.part_counts) {
      if (!row.part_number || parts.has(row.part_number) ||
          ['part_number', 'supplier_name', 'box_name', 'box_model_id', 'lid_id'].some(k => typeof row[k] !== 'string') ||
          ['input_count', 'placed_count', 'unplaced_count'].some(k => !Number.isInteger(row[k]) || row[k] < 0) ||
          row.input_count !== row.placed_count + row.unplaced_count) throw new Error('品番別数量が不正です');
      parts.set(row.part_number, {row, placed: 0, unplaced: 0});
    }
    for (const [rows, countKey, totalKey] of [
      [data.boxes, null, 'placed'], [data.unplaced_boxes, 'count', 'unplaced']
    ]) {
      for (const box of rows) {
        const part = parts.get(box.part_number);
        if (!part || ['supplier_name', 'box_name', 'box_model_id', 'lid_id'].some(k => box[k] !== part.row[k]) ||
            box.box_id !== box.box_name) throw new Error('配置・未配置箱の品番情報が一致しません');
        const count = countKey ? box[countKey] : 1;
        if (!Number.isInteger(count) || count < 1) throw new Error('品番数量が不正です');
        part[totalKey] += count;
      }
    }
    let input = 0, placed = 0, unplaced = 0;
    for (const part of parts.values()) {
      if (part.placed !== part.row.placed_count || part.unplaced !== part.row.unplaced_count)
        throw new Error('品番集計と箱一覧の数量が一致しません');
      input += part.row.input_count; placed += part.placed; unplaced += part.unplaced;
    }
    if (input !== data.input_boxes_count || placed !== data.placed_boxes_count ||
        unplaced !== data.unplaced_boxes_count) throw new Error('品番数量と全体数量が一致しません');
  },
  inputDimensions(data) {
    const models = new Map(), lids = new Map();
    const modelIds = new Set(data.part_counts.map(row => row.box_model_id));
    const lidIds = new Set(data.part_counts.map(row => row.lid_id));
    const pairs = new Set(data.part_counts.map(row => JSON.stringify([row.box_model_id, row.lid_id])));
    const error = () => { throw new Error('投入箱・蓋の寸法一覧が不正です'); };
    const validDimensions = (value, axes, allowZero) => value && typeof value === 'object' &&
      !Array.isArray(value) && axes.every(axis => typeof value[axis] === 'number' &&
        Number.isFinite(value[axis]) && (allowZero ? value[axis] >= 0 : value[axis] > 0)) &&
      value.length >= value.width;
    const addModel = (id, value) => {
      if (!modelIds.has(id) || !validDimensions(value, ['length', 'width', 'height'], false)) error();
      const record = {length: value.length, width: value.width, height: value.height};
      if (models.has(id) && JSON.stringify(models.get(id)) !== JSON.stringify(record)) error();
      models.set(id, record);
    };
    const addLid = (id, value) => {
      if (!lidIds.has(id) || !value || !['NONE', 'TP', 'OTHER'].includes(value.type) ||
          !validDimensions(value, ['length', 'width', 'thickness'], value.type === 'NONE') ||
          (value.type === 'NONE' && ['length', 'width', 'thickness'].some(axis => value[axis] !== 0))) error();
      const record = {type: value.type, length: value.length, width: value.width, thickness: value.thickness};
      if (lids.has(id) && JSON.stringify(lids.get(id)) !== JSON.stringify(record)) error();
      lids.set(id, record);
    };
    const hasNew = 'input_model_dimensions' in data || 'input_lid_dimensions' in data;
    if (hasNew) {
      if ('input_model_lids' in data) error();
      for (const [field, add] of [['input_model_dimensions', addModel], ['input_lid_dimensions', addLid]]) {
        const records = data[field];
        if (!records || typeof records !== 'object' || Array.isArray(records)) error();
        for (const [id, value] of Object.entries(records)) add(id, value);
      }
    } else if ('input_model_lids' in data) {
      if (!Array.isArray(data.input_model_lids) || data.input_model_lids.length !== pairs.size) error();
      const seen = new Set();
      for (const row of data.input_model_lids) {
        if (!row || typeof row !== 'object') error();
        const key = JSON.stringify([row.box_model_id, row.lid_id]);
        if (!pairs.has(key) || seen.has(key) || !row.lid_dimensions ||
            typeof row.lid_dimensions !== 'object' || Array.isArray(row.lid_dimensions)) error();
        seen.add(key);
        addModel(row.box_model_id, row.box_dimensions);
        addLid(row.lid_id, {...row.lid_dimensions, type: row.lid_type});
      }
    }
    if ((hasNew || 'input_model_lids' in data) && (models.size !== modelIds.size || lids.size !== lidIds.size)) error();
    return {models, lids};
  },
  renderSummary(data, showDimensions = false) {
    this.validate(data);
    const dimensions = showDimensions ? this.inputDimensions(data) : null;
    const target = document.getElementById('part-summary');
    target.replaceChildren();
    const notice = document.createElement('p');
    notice.className = 'mb-1 text-slate-400';
    notice.textContent = '品番方式・計算時点の記録です。合否バッジは計算判定です。独立検証レポートも確認してください。';
    target.appendChild(notice);

    const table = document.createElement('table');
    table.className = 'min-w-[600px] w-full border-collapse text-left';
    const head = document.createElement('thead');
    const headerRow = document.createElement('tr');
    const labels = ['品番', ...(showDimensions ? ['箱名称'] : []), '共通モデル', '蓋', '投入数', '配置数', '未配置数'];
    for (const label of labels) {
      const cell = document.createElement('th');
      cell.className = 'border-b border-slate-700 px-2 py-1 font-semibold text-slate-400';
      cell.scope = 'col';
      cell.textContent = label;
      headerRow.appendChild(cell);
    }
    head.appendChild(headerRow);
    table.appendChild(head);

    const body = document.createElement('tbody');
    for (const row of data.part_counts) {
      const line = document.createElement('tr');
      const values = [row.part_number, ...(showDimensions ? [row.box_name] : []), row.box_model_id, row.lid_id,
        row.input_count, row.placed_count, row.unplaced_count];
      const modelIndex = showDimensions ? 2 : 1;
      const lidIndex = modelIndex + 1;
      values.forEach((value, index) => {
        const cell = document.createElement('td');
        cell.className = `border-b border-slate-800 px-2 py-1 ${index > lidIndex ? 'text-right font-mono' : ''}`;
        cell.textContent = String(value);
        if (dimensions && (index === modelIndex || index === lidIndex)) {
          const item = index === modelIndex ? dimensions.models.get(row.box_model_id) : dimensions.lids.get(row.lid_id);
          const detail = document.createElement('div');
          detail.className = 'text-slate-400 whitespace-nowrap';
          detail.textContent = !item ? '寸法未記録' : index === modelIndex
            ? `${item.length} × ${item.width} × ${item.height} mm`
            : item.type === 'NONE' ? '蓋なし'
            : `${item.length} × ${item.width} mm・厚さ ${item.thickness} mm`;
          cell.appendChild(detail);
        }
        line.appendChild(cell);
      });
      body.appendChild(line);
    }
    table.appendChild(body);
    target.appendChild(table);
  },
  inspect(content, box) {
    if (!box.part_number) return;
    const detail = document.createElement('p');
    detail.id = 'part-inspector';
    detail.textContent = `仕入先: ${box.supplier_name} / 共通モデル: ${box.box_model_id}`;
    content.prepend(detail);
  }
};
