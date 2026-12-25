import test from 'node:test';
import assert from 'node:assert/strict';
import {editCommand, manualRequest} from '../src/components/assistant/chat-annotation.ts';

test('manual annotation can be entered from a direct chat request', () => {
  for (const text of ['手动标注', '帮我打开人工标注。', '开始手动修正本批图片']) {
    assert.equal(manualRequest.test(text), true);
  }
  for (const text of ['不用人工标注', '什么是手动标注？', '退出手动标注']) {
    assert.equal(manualRequest.test(text), false);
  }
});

test('chat refers to one-based image numbers and explicit editing actions', () => {
  assert.equal(editCommand('查看第 3 张图片！'), 2);
  assert.equal(editCommand('第1张'), 0);
  assert.equal(editCommand('下一张'), 'next');
  assert.equal(editCommand('手绘补标'), 'brush');
  assert.equal(editCommand('修正边缘'), 'erase');
  assert.equal(editCommand('删除区域'), 'remove');
  assert.equal(editCommand('撤销上一步'), 'undo');
  assert.equal(editCommand('核对并保存'), 'batch');
  assert.equal(editCommand('保存本图'), 'single');
});

test('questions, negations and ambiguous confirmations never select an edit tool', () => {
  for (const text of ['不要删除标注', '怎么保存标注？', '删除区域再保存', '确认保存', 'constructor']) {
    assert.equal(editCommand(text), null);
  }
});

test('conversational editing phrases must identify a single tool or label', () => {
  assert.equal(editCommand('请帮我切换到第 4 张'), 3);
  assert.equal(editCommand('看下一张吧'), 'next');
  assert.equal(editCommand('我想用橡皮擦'), 'erase');
  assert.deepEqual(editCommand('请把橡皮半径调到 8 像素'), {radius:8});
  assert.deepEqual(editCommand('把这张图的类别改为「黄芪切片」'), {label:'黄芪切片'});
  assert.equal(editCommand('先不要把橡皮改为 8 像素'), null);
  assert.equal(editCommand('标签改为西北，保存'), null);
  assert.equal(editCommand('标签改为西北？'), null);
});
