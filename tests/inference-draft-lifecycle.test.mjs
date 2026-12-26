import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

test('submitted and legacy inference cards cannot expose editable controls', async () => {
  const server = await createServer({ server: { middlewareMode:true,watch:null,hmr:false }, appType: 'custom' });
  try {
    const { default: Card, inferenceDraft } = await server.ssrLoadModule('/src/components/assistant/InferenceDraftCard.tsx');
    const { ForegroundSuggestion } = await server.ssrLoadModule('/src/components/assistant/ForegroundProbeCard.tsx');
    const { deriveActiveDock, draftAccess } = await server.ssrLoadModule('/src/components/assistant/ActiveActionDock.tsx');
    const base = { revision:3, ready:true, envi:true, foreground_enabled:true,
      todo:'方案说明', groups:[], changes:[], raw:'{}', science:'' };
    const render = card => renderToStaticMarkup(createElement(Card, {card, active:true, canAct:true, canConfirm:true, send() {}}));
    const archived = render({...base, editable:false, state:'submitted', run_id:'run-old', restart_command:'新建推理方案 3'});
    assert.match(archived, /该方案已执行/);
    assert.match(archived, /新建推理方案/);
    assert.match(archived, /查看上次推理结果/);
    assert.doesNotMatch(archived, /微调参数|微调推理参数|确认推理|重新探查前景|关闭前景筛选|应用修改/);
    assert.doesNotMatch(render({...base, editable:true, state:'draft'}), /确认推理/);
    const editable = render({...base, editable:true, review_token:'verified', state:'draft'});
    assert.match(editable, /微调参数/);
    assert.match(editable, /确认推理/);
    const legacy = render(inferenceDraft({inference_card_json:JSON.stringify(base)}));
    assert.match(legacy, /历史方案为只读/);
    assert.doesNotMatch(legacy, /微调参数|确认推理|重新探查前景/);
    const pending = {...base, editable:true, probe_id:'p', ready:false};
    const renderPending = props => renderToStaticMarkup(createElement(Card,
      {card:pending, active:true, enabled:true, canAct:true, sessionId:'s', canConfirm:true, ...props}));
    assert.match(renderPending({}), /正在读取前景探查预览.*重新探查前景/s);
    assert.doesNotMatch(renderPending({active:false}), /正在读取|重新探查前景|确认推理/);
    assert.doesNotMatch(renderPending({editing:true}), /重新探查前景|确认推理|关闭方案/);
    const rotated={...pending,ready:true,review_token:'old'};
    assert.doesNotMatch(renderPending({card:rotated}), /确认推理/);
    const dock=deriveActiveDock({stage:'inference_draft_ready',inference:{
      active:true,revision:3,run_status:'idle',ready:true,review_token:'old'}},{infer:rotated},false);
    assert.deepEqual(dock.buttons,[]);
    const state={stage:'inference_draft_ready',inference:{
      active:true,revision:3,run_status:'idle',ready:true,review_token:'new'}};
    const access=card=>draftAccess(state,{infer:{...base,...card}});
    const archivedAccess=access({editable:false});
    assert.ok(archivedAccess.visible && !archivedAccess.current && !archivedAccess.confirm);
    assert.equal(access({editable:false,revision:2}).visible,false);
    assert.equal(access({editable:true,review_token:'old'}).current,false);
    assert.equal(access({editable:true,review_token:'new'}).confirm,true);
    assert.equal(access({...rotated,review_token:'new'}).confirm,false);
    const probe={probe_id:'p',revision:3,sample:'a.hdr',rows:128,current:true,
      suggestion:{mode:'brightness_edges',threshold:.198446488},sample_retained:.34,estimated_left:0,estimated_right:0};
    const suggestion = (patch={}, canAct=true) => renderToStaticMarkup(createElement(ForegroundSuggestion,
      {probe:{...probe,...patch},canAct,probeId:'p',revision:3}));
    assert.match(suggestion(), /0\.198446.*34\.0%.*仅代表这张图.*采用前景建议.*关闭前景筛选/s);
    assert.doesNotMatch(suggestion({suggestion:{mode:'none'}}), /采用前景建议/);
    assert.equal((suggestion({},false).match(/disabled=""/g)??[]).length,2);
    for(const stale of [{current:false},{revision:4},{revision:undefined},{probe_id:'other'}]){
      assert.match(suggestion(stale), /已失效/);
      assert.doesNotMatch(suggestion(stale), /<button|a\.hdr/);
    }
    const changes=Array.from({length:9},(_,i)=>({label:'变更'+i,before:'无',after:'有'}));
    assert.match(render({...base,editable:true,changes}),/<details><summary>本轮变更 · 9 项，展开对比.*变更8/s);
  } finally { await server.close(); }
});

test('ENVI file votes use classified pixels, coverage uses all input pixels',async()=>{
  const server=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try {
    const {InferenceSummary,InferenceFileTable}=await server.ssrLoadModule('/src/components/assistant/InferenceResultsView.tsx');
    const rows=[{name:'a',file_index:0,total:100,classified:40,excluded:60,counts:{1:30,2:10}},
      {name:'b',file_index:1,total:100,classified:0,excluded:100,counts:{}}];
    const result={kind:'envi',files:rows,classes:{1:'甲',2:'乙'}};
    const render = (component, kind='envi') => renderToStaticMarkup(createElement(component,{rows,result:{...result,kind}}));
    assert.match(render(InferenceSummary),/覆盖率.*20\.00%.*不能用作准确率/s);
    const table=render(InferenceFileTable);
    assert.match(table,/最高票占比.*覆盖率.*75\.00%.*40\.00%.*无已分类像元.*—.*0\.00%/s);
    assert.doesNotMatch(table,/NaN|Infinity/);
    assert.doesNotMatch(render(InferenceFileTable,'csv'),/最高票占比|覆盖率/);
  }finally{await server.close();}
});
