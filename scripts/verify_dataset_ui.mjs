import assert from 'node:assert/strict';
import { setImmediate } from 'node:timers/promises';
import { test } from 'node:test';
import { createDatasetActions } from '../src/components/datasets/actions.ts';
import { filterDatasets } from '../src/components/datasets/filters.ts';
import { toggleSelectAll } from '../src/components/datasets/selection.ts';
import { createThumbnailQueue } from '../src/components/datasets/thumbnails.ts';
import { pendingImages } from '../src/components/annotation/pending.ts';
import { annotationBadge } from '../src/components/annotation/annotationStatus.ts';
import { classificationPlan, regressionCheck } from '../src/components/modeling/checks.ts';
import { createBatchMonitor } from '../src/components/modeling/localBatch.ts';
import { createCatalogController } from '../src/components/datasets/catalog.ts';
import { trainingMonitor } from '../src/components/modeling/training.ts';

test('workflow receipts update existing items without rescanning files or reviving deleted records', async () => {
  let calls = 0;
  const catalog = createCatalogController({ catalog: async () => {
    calls++;
    return { datasets: [{ id: 'a', workflow_status: 'need_annotation' }], offset: 0, total: 1, limit: 100 };
  } }, () => {});
  await catalog.load(1);
  catalog.updateWorkflow(new Map([['a', 'ready'], ['removed', 'ready']]));
  assert.deepEqual(catalog.snapshot().records, [{ id: 'a', workflow_status: 'ready' }]);
  assert.equal(calls, 1);
});

test('switching projects stops the old training monitor before its next request', async () => {
  let calls = 0;
  const monitor = trainingMonitor({ submit: async id => ({ job_id: id, status: 'queued' }),
    status: async () => { calls++; throw new Error('stale request'); } }, async () => monitor.reset());
  await assert.rejects(monitor.train({}, () => {}), /已切换/);
  assert.equal(calls, 0);
  assert.equal(monitor.snapshot().job, null);
});

test('local batch stops between files and drops receipts after a project switch', async () => {
  const monitor = createBatchMonitor('预处理');
  const items = ['a','b','c'].map(id => ({ id, name: id }));
  const calls = [];
  await monitor.start(items, async id => {
    calls.push(id);
    if (id === 'a') throw new Error('invalid bands');
    monitor.stop();
    return 'run-b';
  });
  assert.deepEqual(calls, ['a','b']);
  assert.equal(monitor.snapshot().results[0].error, 'invalid bands');
  assert.equal(monitor.snapshot().results[1].run, 'run-b');
  assert.equal(monitor.snapshot().running, false);
  await monitor.start(items, async () => { monitor.reset(); return 'stale'; });
  assert.deepEqual(monitor.snapshot().results, []);
  assert.equal(monitor.snapshot().total, 0);
});

test('classification keeps source references aligned and requires complete physical groups', () => {
  const rows = ['a','b','c','d'].map(cube_id => ({ cube_id, run_id: cube_id+'-run', annotation_id: cube_id+'-roi' }));
  const plan = groups => classificationPlan(rows, 3, groups, true, 'nested_group_cv');
  assert.match(plan({a:'1'}), /实物样品编号/);
  assert.match(plan({a:'1',b:'1',c:'2',d:'2'}), /折数/);
  const ready = plan({a:'1',b:' 1 ',c:'2',d:'3'});
  assert.deepEqual(ready.sample_groups, {a:'1',b:'1',c:'2',d:'3'});
  assert.deepEqual(ready.preprocess_run_ids, ['a-run','b-run','c-run','d-run']);
  assert.equal(classificationPlan(rows, 3, {}, false, 'nested_group_cv').sample_groups, undefined);
});

test('regression mirrors KS rounding and foldwise component bounds', () => {
  assert.match(regressionCheck(3, .25, 'loo', 5, ''), /至少/);
  assert.equal(regressionCheck(7, .5, 'kfold', 4, '2'), '');
  assert.match(regressionCheck(9, .5, 'kfold', 5, ''), /4 个样品/);
  assert.match(regressionCheck(7, .5, 'kfold', 4, '3'), /LV/);
  assert.equal(regressionCheck(4, .25, 'loo', 0, '1'), '');
});

test('pending navigation wraps, skips saved images and never loops to the current image', () => {
  const rows = ['need_annotation', 'ready', 'need_annotation', 'need_preprocess', 'need_annotation']
    .map((workflow_status, index) => ({ id: String(index), workflow_status }));
  assert.deepEqual(pendingImages(rows, 2), [4, 0]);
  assert.deepEqual(pendingImages(rows, -1), []);
  assert.deepEqual(pendingImages(rows.slice(0, 2), 0), []);
  assert.match(annotationBadge({ exists: false }, 1).label, /已保存/);
  assert.equal(annotationBadge({ exists: false }, 0).label, '未标注');
});

test('combines data search, material and workflow status within the supplied catalog', () => {
  const rows = [
    { id: 'first', display_name: 'Sample A', source_path: 'C:/班次/Source-01.hdr', workflow_status: 'ready', available: true },
    { id: 'second', display_name: 'Sample B', source_path: 'C:/班次/Source-02.hdr', workflow_status: 'need_preprocess', available: true },
    { id: 'missing', display_name: 'Sample C', workflow_status: 'ready', source_path: 'D:/外置盘/Source-03.hdr', available: false },
    { id: 'new', display_name: 'Sample D', source_path: 'D:/新目录/Source-04.hdr', available: true },
  ];
  const materials = { first: [{ id: 'pet', code: 'PET', name: '聚酯' }], second: [{ id: 'pp', code: 'PP', name: '聚丙烯' }] };
  const ids = (query, status = '', material = '') => filterDatasets(rows, materials, query, status, material).map(row => row.id);
  assert.deepEqual(ids('ｐｅｔ source-01', 'labeled', 'pet'), ['first']);
  assert.deepEqual(ids('班次', 'labeled'), ['first', 'second']);
  assert.deepEqual(ids('', 'processed'), ['first']);
  assert.deepEqual(ids('外置盘', 'unavailable'), ['missing']);
  assert.deepEqual(ids('', 'unlabeled'), ['new']);
  assert.deepEqual(ids('Sample', 'labeled', 'missing-label'), []);
});

test('selecting or deselecting a page preserves other page selections', () => {
  assert.deepEqual(toggleSelectAll(['other'], ['first', 'second']), ['other', 'first', 'second']);
  assert.deepEqual(toggleSelectAll(['other', 'first', 'second'], ['first', 'second']), ['other']);
  assert.deepEqual(toggleSelectAll(['other'], []), ['other']);
});

test('failed imports retry only failed paths, within the original project and read mode', async () => {
  const calls = [], batches = [];
  let current, blocked = true;
  const actions = createDatasetActions({
    async importDirectory(path, raw, confirm, project) {
      calls.push([path, raw, confirm, project]);
      if (blocked && path === 'bad.hdr') throw new Error('源文件缺失');
      return { datasets: path === 'other.hdr' ? [{ id: path, existing: false }, { id: 'good.hdr', existing: true }]
        : [{ id: path, existing: false }] };
    },
  }, { imported: async rows => batches.push(rows.map(row => row.id)) }, next => { current = next; }, 'current-project');

  await actions.choose(true, async () => ['bad.hdr', 'good.hdr', 'other.hdr', 'good.hdr']);
  assert.deepEqual(batches, [['good.hdr', 'other.hdr']]);
  assert.match(current.message, /新增 2 个数据集，已有 0 个/);
  assert.deepEqual(current.failedImports, { raw: true, items: [{ path: 'bad.hdr', error: '源文件缺失' }] });
  await actions.choose(false, async () => null);
  assert.equal(current.failedImports.raw, true);
  blocked = false;
  await actions.retryFailedImports();
  assert.equal(current.failedImports, null);
  assert.equal(current.busy, false);
  assert.deepEqual(calls, ['bad.hdr', 'good.hdr', 'other.hdr', 'bad.hdr'].map(path => [path, true, undefined, 'current-project']));
  assert.deepEqual(batches, [['good.hdr', 'other.hdr'], ['bad.hdr']]);
});

test('leaving the data page publishes the in-flight receipt and stops pending paths', async () => {
  const calls = [], batches = [];
  let complete;
  const actions = createDatasetActions({
    importDirectory(path) {
      calls.push(path);
      return new Promise(resolve => { complete = resolve; });
    },
  }, { imported: async rows => batches.push(rows.map(row => row.id)) }, () => {});
  const importing = actions.choose(false, async () => ['first.hdr', 'second.hdr']);
  await setImmediate();
  actions.dispose();
  complete({ datasets: [{ id: 'first', existing: false }] });
  await importing;
  assert.deepEqual(calls, ['first.hdr']);
  assert.deepEqual(batches, [['first']]);
});

test('thumbnail requests release a slot on failure and skip cancelled rows', async () => {
  const starts = [], received = [], failures = [];
  const wait = new Map();
  const queue = createThumbnailQueue({
    preview(id, band) {
      assert.equal(band, 0);
      starts.push(id);
      return new Promise((resolve, reject) => wait.set(id, { resolve, reject }));
    },
  });
  const cancelled = ['a', 'b', 'c', 'd', 'e'].map(id => queue(id, result => received.push(result.id), () => failures.push(id)));
  await setImmediate();
  assert.deepEqual(starts, ['a', 'b', 'c']);
  cancelled[2]();
  cancelled[3]();
  wait.get('a').reject(new Error('preview unavailable'));
  await setImmediate();
  assert.deepEqual(starts, ['a', 'b', 'c', 'e']);
  assert.deepEqual(failures, ['a']);
  for (const id of ['b', 'c', 'e']) wait.get(id).resolve({ id });
  await setImmediate();
  assert.deepEqual(received, ['b', 'e']);
});
