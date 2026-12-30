import test from 'node:test';
import assert from 'node:assert/strict';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {canvasReceipt,confirmsCanvas} from '../src/components/assistant/chat-annotation.ts';

test('canvas questions and free text reach the Agent without local navigation', async t=>{
  const vite=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  t.after(()=>vite.close());
  const {default:Bar}=await vite.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
  const {default:useSession}=await vite.ssrLoadModule('/src/components/assistant/useSession.ts');
  const submitted=[],local=[];
  async function submit(content,open=true,confirmation=false){
    let form;
    function find(el){
      if(Array.isArray(el))return el.forEach(find);
      if(!el?.props)return;
      if(el.props.id==='assistant-compose-form')form=el;
      find(el.props.children);
    }
    function Probe(){
      const session=useSession({enabled:true,generation:1});
      const controller={confirm:text=>confirmsCanvas(text,confirmation?'remove':undefined)};
      find(Bar({session:{...session,projectId:'p',active:{id:'s',project_id:'p',
        current_intake:{id:'intake',stage:'imported',imported_count:1,ready_count:0}},
        chatScope:open?{items:[{id:'image',name:'example'}]}:undefined,
        canvasControl:{current:open?controller:null},canSend:true,enabled:true,loading:false,content,
        setContent:text=>local.push(text),request:()=>local.push('request'),openChatScope:()=>local.push('close'),
        submitComposer:text=>submitted.push(text)}}));
      return null;
    }
    renderToStaticMarkup(createElement(Probe));
    await form.props.onSubmit({preventDefault(){}});
  }
  const inputs=['自动标注是什么原理？','预览自动标注','下一张','删除区域','确认删除','把标签改为甲','批量保存','撤销','退出标注'];
  for(const text of inputs)await submit(text);
  await submit('进入人工标注',false);
  assert.deepEqual(local,[]);
  assert.deepEqual(submitted,[...inputs,'进入人工标注']);
  await submit('确认删除',true,true);
  assert.deepEqual(local,['']);
  assert.equal(submitted.length,inputs.length+1);
});

test('only the exact confirmation for the pending edit may run locally',()=>{
  for(const [kind,text] of Object.entries({class:'确认改类',review:'确认本图轮廓',add:'确认补标',
    remove:'确认删除',cut:'确认删除',undo:'确认撤销'})){
    assert.equal(confirmsCanvas(' '+text+' ',kind),true);
    for(const value of [text+'？','不要'+text,'请'+text,'确认保存','取消修改'])
      assert.equal(confirmsCanvas(value,kind),false);
    assert.equal(confirmsCanvas(text),false);
  }
  assert.equal(confirmsCanvas('确认改类','remove'),false);
});

test('only a successful guide step and its matching final receipt can control the canvas',()=>{
  const command={action:'goto',image_number:2};
  const step={event:'step',data:{tool:'annotation.guide',status:'ok',result_summary:{kind:'canvas'}}};
  const done={event:'done',data:{canvas_command:command}};
  assert.equal(canvasReceipt([step,done]),command);
  for(const events of [[done],[step],[step,{event:'done',data:{content:'下一张'}}],
    [step,done,{event:'error'}],[{...step,data:{...step.data,status:'rejected'}},done],
    [{...step,data:{...step.data,tool:'automatic.plan'}},done],
    [step,{event:'done',data:{canvas_command:{action:'open'}}}]]){
    assert.equal(canvasReceipt(events),undefined);
  }
});
