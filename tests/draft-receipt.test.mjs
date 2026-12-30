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

test('rejection is explained inline, partial and unknown writes keep distinct notices', () => {
  const refused = step({operation:'write', committed:false, error:'INVALID_SPLIT'});
  assert.equal(show(refused), '');
  assert.match(show(write, refused), /已保存至第 3 版/);
  assert.match(show(step({operation:'write', committed:true, revision:4, unapplied_notes:'取谱未改'})), /第 4 版，另有部分/);
  assert.match(show(step({operation:'write', write_status:'unknown', error:'TOOL_FAILED'})), /勿重复提交/);
});

test('work trace shows a bounded reason and system errors never echo opaque details', async () => {
  const {createServer} = await import('vite');
  const server = await createServer({server:{middlewareMode:true, watch:null, hmr:false}, appType:'custom'});
  try {
    const {workByReply} = await server.ssrLoadModule('/src/components/assistant/workTrace.ts');
    const {friendlyError} = await server.ssrLoadModule('/src/components/assistant/sse.ts');
    const entry = step({reason:'每类至少两个分组。'.repeat(10), detail:'INVALID_SPLIT'});
    entry.data.status = 'error';
    const item = workByReply([entry]).tail.items[0];
    assert.match(item.note, /^每类至少两个分组/);
    assert.ok(item.note.length <= 49);
    assert.equal(friendlyError('INVALID_REQUEST', '请补充测试比例'), '请补充测试比例');
    assert.equal(friendlyError('INVALID_REQUEST', 'INVALID_REQUEST'), '请求不合法');
    for (const code of ['LLM_HTTP','ASSISTANT_ACTION_REJECTED','AGENT_STORAGE','EGRESS_BLOCKED'])
      assert.doesNotMatch(friendlyError(code, '机密内容'), /机密内容/);
  } finally { await server.close(); }
});
