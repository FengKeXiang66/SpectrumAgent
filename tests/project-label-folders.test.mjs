import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import React from 'react';
import ts from 'typescript';
import * as names from '../src/components/annotation/folderNames.ts';

const source = source_path => ({ source_path, available: true });

test('project folder candidates merge case, skip missing images and support explicit directory levels', () => {
  const rows = [source('D:\\train\\PP\\sample1\\a.hdr'), source('/test/pp/b.hdr'),
    source('/data/PE/capture/c.hdr'), source('/data/混合/d.hdr'), source('D:\\root.hdr'),
    source('\\\\server\\share\\no-class.hdr'), { ...source('/data/ghost/a.hdr'), available: false }];
  assert.deepEqual(names.folderNames(rows), [
    { name: 'PP', count: 2, suggested: true }, { name: 'PE', count: 1, suggested: true },
    { name: '混合', count: 1, suggested: false }
  ]);
  assert.deepEqual(names.folderNames(rows.slice(0,1), 1), [{ name: 'sample1', count: 1, suggested: false }]);
  assert.equal(names.folderNames(rows.slice(0,1), 2)[0].name, 'PP');
  assert.equal(names.folderNames(rows.slice(0,1), 3)[0].suggested, false);
  assert.deepEqual(names.reviewedNames([' PS ', 'ps', 'PP', ''], new Set(['pp'])), ['PS']);
});

test('mixed and reference ancestors cannot preselect a nested category', () => {
  for (const parent of ['mixed', '混装样品', '背景', 'PP+PE']) {
    const rows = [source('/data/PP/a.hdr'), source('/data/'+parent+'/PP/b.hdr')];
    assert.deepEqual(names.folderNames(rows), [{ name:'PP', count:2, suggested:false }]);
  }
});


function compile(file, resolve) {
  const source = readFileSync(new URL('../src/components/annotation/' + file, import.meta.url), 'utf8');
  const compiled = ts.transpileModule(source, {fileName: file, compilerOptions: {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React
  }}).outputText;
  const exports = {};
  new Function('React', 'require', 'exports', compiled)(React, resolve, exports);
  return exports;
}

test('folder review sends only checked, corrected names after explicit confirmation', async () => {
  const sent = [], states = [];
  let cursor;
  const hooks = {
    useMemo: fn => fn(),
    useState(initial) {
      const i = cursor++;
      if (!(i in states)) states[i] = initial;
      return [states[i], v => { states[i] = typeof v === 'function' ? v(states[i]) : v; }];
    }
  };
  const Review = compile('FolderNameReview.tsx', name =>
    name === 'react' ? hooks : name.endsWith('folderNames.ts') ? names : {}).default;
  const api = compile('api.ts', () => ({})).annotationClient(async (command, args) => {
    sent.push({command, ...args}); return [];
  });
  const records = ['PP', 'Pee', 'PS', 'mixed'].map(dir => source('/data/' + dir + '/sample.hdr'));
  function render(labels = []) {
    cursor = 0;
    const elements = [];
    function visit(node) {
      if (!React.isValidElement(node)) return;
      elements.push(node);
      React.Children.forEach(node.props.children, visit);
    }
    visit(Review({records, labels, disabled: false, confirm: values => api.ensureLabels('project', values)}));
    return elements;
  }
  const field = name => render().find(el => el.props['aria-label'] === name).props;
  field('Pee 的标签名称').onChange({ target: { value: 'PE' } });
  render().filter(el => el.props.type === 'checkbox')[2].props.onChange({ target: { checked: false } });
  field('补充项目标签').onChange({ target: { value: 'PVC' } });
  assert.deepEqual(sent, []);
  render().filter(el => el.type === 'button').at(-1).props.onClick();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(sent, [{command: 'annotations_forward', request: {
    op: 'add_label', body: { project_id: 'project', names: ['PP', 'PE', 'PVC'] }
  }}]);
  assert.equal(render([{name:'PP'}]).some(el => el.type === 'fieldset'), false);
});
