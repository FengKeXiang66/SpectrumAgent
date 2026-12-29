import {test} from 'node:test';
import assert from 'node:assert/strict';
import {belongs, canInterrupt, instruction, labels} from '../src/components/assistant/goal-state.ts';

test('busy text stays available, attachments, pending actions and locks remain protected',()=>{
  assert.equal(canInterrupt(true,false,false,false,false),true);
  for(let i=0;i<5;i++){
    const flags=[true,false,false,false,false];
    flags[i]=!flags[i];
    assert.equal(canInterrupt(...flags),false);
  }
});
test('queue receipts and retries stay with original owner and version',()=>{
  const state={project_id:'p',session_id:'s',goal_id:'g',goal_version:2};
  assert.ok(!belongs(state,'s2','p')&&!belongs(state,'s','q'));
  assert.ok(belongs(state,'s','p'));
  const first=instruction(state,'message','SG 平滑做什么');
  assert.equal(instruction({...state,goal_version:3},'message',first.content,first),first);
  assert.notEqual(instruction(state,'revise',first.content,first).request_id,first.request_id);
  assert.equal(labels.effective,'目标已生效');
  assert.ok(labels.interrupted&&labels.conflict&&labels.accepted);
});
