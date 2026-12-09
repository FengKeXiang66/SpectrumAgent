import assert from 'node:assert/strict';
import test from 'node:test';
import {extractionMethods,extractionPrompt,boundExtractionAnswer,ExtractionGate} from '../src/components/assistant/extraction-api.ts';

test('six stage methods use editable natural language without JSON or blank scientific parameters',()=>{
  assert.deepEqual(Object.keys(extractionMethods),['specified_pixels','region_center','stride','region_mean','region_median','eroded_mean']);
  const prompts=new Set(Object.keys(extractionMethods).map(extractionPrompt));assert.equal(prompts.size,6);
  for(const prompt of prompts){assert.ok(prompt.includes('已保存标注')&&prompt.includes('CSV'));assert.doesNotMatch(prompt,/[{}]|draft_id|revision|\[\s*\]|待填写/);}
});
test('reply binds exact draft revision automatically; prose remains intact',()=>{
  assert.equal(boundExtractionAnswer('步长改为二。',{draft_id:'draft-fixed',revision:7}),'草稿 draft-fixed 修订 7：步长改为二。');
});
test('synchronous double click gate and session/intent invalidation reject old responses',()=>{
  const gate=new ExtractionGate();const original=gate.begin();assert.notEqual(original,null);assert.equal(gate.begin(),null);
  gate.invalidate();const current=gate.begin();assert.notEqual(current,null);assert.equal(gate.current(original),false);
  gate.finish(original);assert.equal(gate.begin(),null);assert.equal(gate.current(current),true);
  gate.finish(current);assert.notEqual(gate.begin(),null);
});
