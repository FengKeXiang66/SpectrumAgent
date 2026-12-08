import assert from 'node:assert/strict';
import test from 'node:test';
import { spawnSync } from 'node:child_process';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';
import { editorNames } from '../src/components/preprocess/operator-catalog.ts';

test('offline form lists are a checked projection of the shared Python catalog', () => {
  const python = process.env.SPECTRUMAGENT_TEST_PYTHON;
  assert.ok(python, 'explicit isolated validation interpreter required');
  const result = spawnSync(python, ['scripts/update_operator_surfaces.py', '--check'], { encoding: 'utf8' });
  assert.equal(result.status, 0, result.stdout + result.stderr);
});

test('existing forms use server catalog lists and an empty list stays closed', async () => {
  const capability = available => ({ available, applicable: null, reasons: [], pending: [] });
  assert.deepEqual(editorNames([
    { op: 'pca', implemented: true, capabilities: { plan: capability(false) } },
    { op: 'snv', implemented: true, capabilities: { plan: capability(true) } },
    { op: 'absent', implemented: false, capabilities: { plan: capability(true) } },
  ]), ['snv']);
  const server = await createServer({ server: { middlewareMode: true, watch: null, hmr: false }, appType: 'custom' });
  try {
    const { default: Fields } = await server.ssrLoadModule('/src/components/assistant/ClassificationPreprocessingFields.tsx');
    const { default: Pipeline } = await server.ssrLoadModule('/src/components/preprocess/PipelineEditor.tsx');
    for (const Component of [Fields, Pipeline]) {
      const html = renderToStaticMarkup(createElement(Component, { steps: [], onChange() {}, initialAxis: [], bands: 6, disabled: false, operators: [] }));
      assert.doesNotMatch(html, /<option/);
      assert.match(html, /<button[^>]*disabled=""[^>]*>添加一步/);
      const limited = renderToStaticMarkup(createElement(Component, { steps: [], onChange() {}, initialAxis: [], bands: 6, disabled: false, operators: ['snv'] }));
      assert.match(limited, /<option[^>]*>snv<\/option>/);
      assert.doesNotMatch(limited, /<option[^>]*>pca<\/option>/);
    }
  } finally { await server.close(); }
});
