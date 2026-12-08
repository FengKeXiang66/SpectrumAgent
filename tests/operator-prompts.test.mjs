import assert from 'node:assert/strict';
import test from 'node:test';
import {createServer} from 'vite';
import {requests} from '../src/components/assistant/api.ts';
import {schemaValues,fieldValues} from '../src/components/assistant/operator-prompt-types.ts';

test('schema fields inherit only server defaults and selectors',()=>{
  const schema={properties:{method:{enum:['a','b']},count:{default:2},required:{type:'number'},flag:{default:false}}};
  const values=schemaValues(schema,{method:'b'});
  assert.deepEqual(values,{method:'"b"',count:'2',required:'',flag:'false'});
  assert.deepEqual(fieldValues(values),{method:'b',count:2,flag:false});
  assert.throws(()=>fieldValues({method:'ambiguous prose'}));
});
test('prompt verification references and exact edited content survive IPC',async()=>{
  const reference={prompt_id:'prompt',verification_id:'verified'};
  assert.deepEqual(requests.sendMessage('session',{content:'exact edited JSON',operator_prompt:reference}).body,
    {content:'exact edited JSON',operator_prompt:reference});
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try{
    const {agentClient}=await server.ssrLoadModule('/src/components/assistant/api.ts');
    const calls=[];
    const client=agentClient(async(_command,{request})=>{calls.push(request);return {};});
    await client.operatorPromptOptions('sid','cube');
    await client.operatorPromptPreview('sid',{params:{zero_std:'zeros'}});
    await client.operatorPromptVerify('sid','pid','edited');
    await client.operatorPromptGet('sid','pid');
    assert.deepEqual(calls.map(r=>r.action),['options','preview','verify','get']);
    assert.deepEqual(calls[2],{op:'operator_prompts',id:'sid',action:'verify',prompt_id:'pid',body:{text:'edited'}});
  }finally{await server.close();}
});
