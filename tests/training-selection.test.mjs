import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';

test('training picker preserves project order and only shows saved, usable class members',async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try {
    const {trainingImages,TrainingChoices,ImageRoles,updateRole}=await server.ssrLoadModule('/src/components/assistant/TrainingSelection.tsx');
    const {default:Welcome}=await server.ssrLoadModule('/src/components/assistant/ProjectWelcome.tsx');
    const records=Array.from({length:8},(_,i)=>({id:String(i),display_name:'图'+i,workflow_status:'need_preprocess'}));
    const summaries=records.map(({id})=>({
      cube_id:id,status:'saved',available:true,folder:{id:'a',name:'红波旁'},
      directory:'原始数据/第一批',directory_ref:'f1',stamp:'v1',
    }));
    summaries[1].folder={id:'b',name:'卡蒂姆'};
    summaries[2].directory_ref='f2';
    summaries[2].directory='原始数据/第二批';
    summaries[3].status='pending';
    summaries[4].dirty=true;
    summaries[5].available=false;
    summaries[6].needs_review=true;
    summaries[7].folder=null;
    const {reviewScope}=await server.ssrLoadModule('/src/components/assistant/AutoChatResults.tsx');
    const batch=Array.from({length:12},(_,i)=>({id:'cube-'+i,name:'same'}));
    const rows=batch.map(({id},i)=>({cube_id:id,status:i<10?'saved':'pending',needs_review:i>=10}));
    const scope=reviewScope(batch,rows.toReversed());
    assert.deepEqual(scope.saved.map(r=>r.cube_id),batch.slice(0,10).map(i=>i.id));
    assert.deepEqual(scope.review.map(r=>r.cube_id),['cube-10','cube-11']);
    rows[0].dirty=true;
    rows[11].status='failed';
    assert.equal(reviewScope(batch,rows).saved.length,9);
    assert.equal(reviewScope(batch,rows).failed.length,1);
    const images=trainingImages(records,summaries.reverse());
    assert.deepEqual(images.map(row=>row.id),['0','1','2']);
    const checked=summaries.map(row=>row.cube_id==='1'?{...row,training_issue:'标注版本需核对'}:row);
    assert.deepEqual(trainingImages(records,checked).map(row=>row.id),['0','2']);
    const html=renderToStaticMarkup(createElement(TrainingChoices,{images,selected:new Set(['1','2'])}));
    assert.match(html,/按类别.*按文件夹.*全选可用图片/s);
    assert.match(html,/红波旁.*1 \/ 2 张.*图0.*图2.*第二批.*卡蒂姆.*1 \/ 1 张.*图1/s);
    assert.doesNotMatch(html,/图[3-7]/);
    const roles=renderToStaticMarkup(createElement(ImageRoles,{revision:2,disabled:false,items:
      ['train','test','inference'].map((role,i)=>({number:i+1,name:'图'+i,label:'标签',role,fixed:i===2}))}));
    assert.match(roles,/训练 1 \/ 测试 1 \/ 仅推理 1/);
    assert.match(roles,/第 3 张用途.*disabled="" aria-pressed="true">仅推理/s);
    assert.match(roles,/应用图片用途/);
    const {DraftCard}=await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
    const items=['train','test','inference'].map((role,i)=>({number:i+1,name:'图'+i,label:'标签',role,fixed:i===2}));
    const card={draft_revision:2,draft_ready:true,draft_review_token:'token',input_kind:'roi_images',
      study_folds:3,study_label:'3 折',draft_image_roles:items};
    const render=changes=>renderToStaticMarkup(createElement(DraftCard,{
      card,details:'方案',active:true,canAct:true,canConfirm:true,roles:changes,
    }));
    const changed=updateRole({},items[1],'inference');
    assert.deepEqual(updateRole(changed,items[2],'test'),changed);
    const pending=render(changed);
    assert.match(pending,/图片用途尚未应用.*设置图片用途（待应用） · 训练 1 \/ 测试 0 \/ 仅推理 2/s);
    assert.match(pending,/<button[^>]+disabled=""[^>]*><strong>训练集内自动寻优/);
    assert.match(pending,/<button[^>]+disabled=""[^>]*>开始训练/);
    assert.match(pending,/<button[^>]+disabled=""[^>]*>查看训练集分布/);
    assert.match(pending,/<button type="button">应用图片用途/);
    const reset=render(updateRole(changed,items[1],'test'));
    assert.doesNotMatch(reset,/图片用途尚未应用|待应用/);
    assert.match(reset,/<button class="draft-primary">开始训练/);
    assert.match(reset,/<button class="draft-primary"><strong>训练集内自动寻优/);
    const session={records,projectId:'coffee',projects:[{id:'coffee',name:'咖啡豆'}],canSend:true,state:{}};
    for (const conversationTitle of [undefined,'对话']) {
      const header=renderToStaticMarkup(createElement(Welcome,{session,conversationTitle,onSelectTraining(){}}));
      assert.match(header,/选择已标注图片建方案/);
      assert.doesNotMatch(header,/training-groups/);
    }
    const autoResults=await readFile('src/components/assistant/AutoChatResults.tsx','utf8');
    assert.match(autoResults,/closeSave=\(\)=>\{setSave\(undefined\);refreshScope\(\);\}/);
    assert.match(autoResults,/onSummary=\{value=>\{\s*if\(value\.items\.some\(row=>row\.issues\.includes\('当前结果已保存'\)\)\) refreshScope\(\);/s);
    assert.match(autoResults,/cancel=\{closeSave\}/);
  } finally {await server.close();}
});
