import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';
import { decodeSegments, hitTest, overlayBounds } from '../src/components/annotation/canvas/segments.ts';
import { createDatasetActions } from '../src/components/datasets/actions.ts';
import { createCatalogController } from '../src/components/datasets/catalog.ts';
import { datasetSearchText, filterDatasets } from '../src/components/datasets/filters.ts';
import { recordsInOrder } from '../src/components/datasets/selection.ts';

test('switching projects stops superseded catalog page reads', async () => {
  let finish;
  const calls = [];
  const controller = createCatalogController({
    catalog(limit, offset) {
      calls.push([limit, offset]);
      if (calls.length === 1) return new Promise(resolve => { finish = resolve; });
      return { limit, offset, datasets: [{ id: 'target' }], total: 1 };
    },
  }, () => {});
  const old = controller.load(1);
  controller.reset(1);
  await controller.load();
  finish({ limit: 200, offset: 0, datasets: [{ id: 'obsolete' }], total: 50000 });
  await old;
  assert.deepEqual(calls, [[200, 0], [200, 0]]);
  assert.deepEqual(controller.snapshot().records, [{ id: 'target' }]);
});

test('compact receipts preserve partial success, order and batch duplicate counts', async () => {
  const batches = [], requests = [];
  let state;
  const actions = createDatasetActions({
    chooseDirectories: async () => ['a', 'b', 'a', 'missing'],
    importReceipt: async (path, raw, project) => {
      requests.push([path, raw, project]);
      if (path === 'missing') throw Error('unreadable');
      return { datasets: path === 'a' ? [{ id: 'a', existing: false }]
        : [{ id: 'a', existing: true }, { id: 'b', existing: true }] };
    },
  }, { imported: async rows => batches.push(rows) }, next => { state = next; }, 'project');
  await actions.choose(true);
  assert.deepEqual(requests, ['a', 'b', 'missing'].map(path => [path, true, 'project']));
  assert.deepEqual(batches, [[{ id: 'a', existing: false }, { id: 'b', existing: true }]]);
  assert.equal(state.failedImports.items[0].path, 'missing');
  assert.match(state.message, /新增 1 个数据集，已有 1 个/);
});

test('large batch lookup is linear, stable and skips absent targets', () => {
  let reads = 0;
  const rows = Array.from({ length: 10000 }, (_, i) => ({ get id() { reads++; return String(i); } }));
  const ids = ['9', 'absent', '9', ...rows.map(row => row.id).reverse()];
  reads = 0;
  const ordered = recordsInOrder(rows, ids);
  assert.ok(reads <= rows.length);
  assert.equal(ordered.length, rows.length + 2);
  assert.equal(ordered[0], rows[9]);
  assert.equal(ordered[1], rows[9]);
  assert.equal(ordered[2], rows.at(-1));
  assert.equal(ordered.at(-1), rows[0]);
});

test('indexed search retains Unicode normalization, material and workflow filtering', () => {
  const rows = [{ id: '1', display_name: 'ＡBC', source_path: '样品/1', available: true, workflow_status: 'ready' },
    { id: '2', display_name: 'abc', source_path: '样品/2', available: false }];
  const labels = { 1: [{ id: 'l', name: '材料', code: 'PET' }] };
  const text = rows.map(row => datasetSearchText(row, labels));
  for (const query of ['', 'abc', 'ＰｅＴ   样品', 'ＡＢＣ 材料', '不存在']) {
    for (const status of ['', 'unavailable', 'labeled', 'processed']) {
      assert.deepEqual(filterDatasets(rows, labels, query, status, '', text),
        filterDatasets(rows, labels, query, status, ''));
    }
  }
  assert.deepEqual(filterDatasets(rows, labels, 'abc pet 样品', 'processed', 'l', text), [rows[0]]);
});

test('cropped overlays match full-frame pixels including holes and global hatch phase', () => {
  const file = readFileSync(new URL('../src/components/annotation/canvas/AnnotationCanvas.tsx', import.meta.url), 'utf8');
  const source = ts.createSourceFile('canvas.tsx', file, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const fn = source.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === 'blockOverlay');
  const js = ts.transpileModule(fn.getText(source), { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText;
  const document = { createElement: () => ({ getContext() { return {
    createImageData: (w, h) => ({ data: new Uint8ClampedArray(w * h * 4) }),
    putImageData: pixels => { this.data = pixels.data; },
  }; } }) };
  const render = new Function('document', 'overlayBounds', js + '\nreturn blockOverlay;')(document, overlayBounds);
  const width = 53, height = 29, rgba = new Uint8ClampedArray(width * height * 4);
  const counts = Array(258).fill(0);
  for (let i = 0; i < width * height; i++) {
    const x = i % width, y = Math.floor(i / width);
    const id = x > 10 && x < 21 && y > 3 && y < 14 && x !== y ? 257 : i === width * height - 1 ? 1 : 0;
    counts[id]++;
    rgba[i * 4] = id % 256; rgba[i * 4 + 1] = id >> 8;
  }
  const decoded = decodeSegments(rgba, { shape: [height, width], counts });
  assert.equal(hitTest(decoded, 4, 11), 257);
  assert.equal(overlayBounds(decoded, [2, 500]), null);
  assert.deepEqual(overlayBounds(decoded, [257]), { x: 11, y: 4, width: 10, height: 10 });
  for (const hatch of [true, false]) {
    const colors = new Map([[257, [25, 210, 94]]]);
    if (hatch) colors.set(1, [110, 55, 42]);
    const { image, x, y } = render(decoded, colors, hatch);
    const full = new Uint8ClampedArray(rgba.length), expected = new Uint8ClampedArray(rgba.length);
    for (let r = 0; r < image.height; r++) {
      full.set(image.data.subarray(4*r*image.width, 4*(r+1)*image.width), 4*((y+r)*width+x));
    }
    decoded.ids.forEach((id, i) => {
      if (colors.has(id)) expected.set([...colors.get(id), hatch ?
        (Math.floor(i / width) + i % width) % 8 < 3 ? 190 : 65 : 110], 4 * i);
    });
    assert.deepEqual(full, expected);
  }
});
