import test from 'node:test';
import assert from 'node:assert/strict';
import {draftFacts} from '../src/components/assistant/draft-receipt.ts';

const step = (summary, tool='experiments.draft_update') =>
  ({event:'step',data:{status:'ok',tool,result_summary:summary}});
const write = step({operation:'write',committed:true,revision:3});
const read = step({operation:'read',revision:3},'experiments.draft_get');
const show = (...entries) => draftFacts(entries,entries.length).join('');

test('one saved card takes precedence over later read on the same object', () => {
  assert.match(show(write, read), /已保存/);
  assert.equal(show(write,step({},'experiments.draft_presentation'),read),'');
  assert.match(show(read,step({},'experiments.csv_training_created')), /本轮未修改/);
});
test('historical writes, no-op and unknown outcome remain distinct', () => {
  assert.match(show(write,{event:'user'},read), /本轮未修改/);
  assert.match(show(step({operation:'write',historical:true,committed:true}),read),/本轮未修改/);
  assert.match(show(step({operation:'write',previous_revision:3,revision:3})),/已符合/);
  assert.match(show(step({operation:'write',write_status:'unknown'}), read),/勿重复提交/);
});
