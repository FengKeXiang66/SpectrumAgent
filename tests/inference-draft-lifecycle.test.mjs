import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

test('submitted and legacy inference cards cannot expose editable controls', async () => {
  const server = await createServer({ server: { middlewareMode:true,watch:null,hmr:false }, appType: 'custom' });
  try {
    const {decodeBrightness,paintBrightness}=await server.ssrLoadModule('/src/components/assistant/brightness-preview.ts');
    const values=new Float64Array([0.1,0.2,0.3,NaN,Infinity,0.5]);
    const grid=decodeBrightness({rows:2,width:3,brightness_quantiles:{p02:0.1,p995:0.5},
      brightness_preview:{columns:3,height:2,f64le:Buffer.from(values.buffer).toString('base64')}});
    const rgba=new Uint8ClampedArray(24);
    assert.equal(paintBrightness(grid,0.2,rgba),2/6);
    assert.equal(rgba[4],0);
    assert.ok(rgba[8]>0);
    assert.equal(paintBrightness(grid,0.3,rgba),1/6);
    assert.equal(rgba[8],0);
    assert.equal(paintBrightness(grid,0,rgba,{top_min:1,right_min:1}),0);
    assert.equal(paintBrightness(grid,0,rgba,{bottom_min:1,left_min:1}),2/6);
    assert.equal(decodeBrightness({rows:1}),null);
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
    assert.match(suggestion({holdout_notice:'仅作开发验证'}), /仅作开发验证.*采用前景建议.*关闭前景筛选/s);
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

test('ENVI foreground card summarizes core settings and adjustment form folds advanced controls', async () => {
  const server = await createServer({ server: { middlewareMode:true,watch:null,hmr:false }, appType: 'custom' });
  try {
    const { default: Card } = await server.ssrLoadModule('/src/components/assistant/InferenceDraftCard.tsx');
    const { default: Form, BrightnessPreview } = await server.ssrLoadModule('/src/components/assistant/InferenceAdjustmentForm.tsx');
    const card = {
      revision: 7, ready: true, envi: true, editable: true, state: 'draft',
      foreground_enabled: true, review_token: 'tok', todo: '请确认',
      groups: [
        { title: '模型与输入', fields: [{ label: '归档模型', value: 'SVM · 9b188334' }] },
        { title: '前景筛选', fields: [
          { label: '前景规则', value: '亮度与左右边缘' },
          { label: '亮度探测波段', value: '1102.03、1198.11 nm' },
          { label: '亮度阈值', value: '0.300674' },
          { label: '边缘亮度下限', value: '0.1' },
          { label: '边缘亮度上限', value: '0.613725' },
          { label: '边缘异常比例', value: '0.5' },
          { label: '每侧探查列数', value: '128' },
          { label: '至少屏蔽左侧列数', value: '0' },
          { label: '至少屏蔽右侧列数', value: '0' },
        ]},
        { title: '质量筛选', fields: [
          { label: '最低均值', value: '0' },
          { label: '最低标准差', value: '0' },
          { label: '零值比例上限', value: '1' },
          { label: '饱和上限', value: '关闭' },
        ]},
      ],
      changes: [{ label: '复用训练预处理', before: 'SG → SNV → 中心化', after: 'SG → SNV' }],
      raw: '{}', science: '',
    };
    const html = renderToStaticMarkup(createElement(Card, {
      card, active: true, canAct: true, canConfirm: true, editing: false, onEdit() {}, send() {},
    }));
    assert.match(html, /已启用去暗背景 · 自动检测左右边缘/);
    assert.match(html, /亮度阈值.*0\.300674/s);
    assert.match(html, /查看高级筛选与质量参数（共 11 项）/);
    assert.match(html, /SG → SNV → 中心化.* 改为 .*SG → SNV/s);
    const beforeDetails = html.split('查看高级筛选与质量参数')[0];
    assert.doesNotMatch(beforeDetails, /边缘异常比例|每侧探查列数|亮度探测波段/);

    const held={...card,ready:false,review_token:null,foreground_enabled:false,foreground_pending:true,
      groups:[{title:'前景筛选',fields:[{label:'前景规则',value:'待选择'}]}],holdout_notice:'留出图片已记录，仅作开发验证'};
    const actions=[];
    const props={card:held,active:true,canAct:true,canConfirm:true,send:action=>actions.push(action)};
    const blocked=Card(props);
    const pendingHtml=renderToStaticMarkup(blocked);
    assert.match(pendingHtml,/留出图片已记录，仅作开发验证.*微调参数.*关闭前景筛选.*重新探查前景/s);
    assert.doesNotMatch(pendingHtml,/确认推理|采用下方建议/);
    blocked.props.actions.props.children.find(n=>n?.props?.children==='关闭前景筛选').props.onClick();
    assert.deepEqual(actions,[{kind:'inference_probe',action:'disable',revision:7}]);
    assert.doesNotMatch(renderToStaticMarkup(createElement(Card,{...props,active:false})),/关闭前景筛选/);
    const manual=renderToStaticMarkup(createElement(Form,{card:held,edit:{revision:7,values:{}},canAct:true}));
    assert.match(manual,/亮度阈值滑条.*四边固定裁切/s);
    const preview=renderToStaticMarkup(createElement(BrightnessPreview,{probe:{
      holdout_notice:held.holdout_notice,rows:1,width:2,brightness_quantiles:{p02:0,p995:1},
      brightness_preview:{columns:2,height:1,f64le:Buffer.alloc(16).toString('base64')}},
      threshold:.3,crop:{top_min:0}}));
    assert.match(preview,/留出图片已记录，仅作开发验证.*<canvas.*亮度阈值抽样预览/s);
    assert.match(manual,/name="threshold"/);
    const formHtml = renderToStaticMarkup(createElement(Form, {
      edit: { revision: 7, values: {} }, card, conflict: false, canAct: true,
      save() {}, send() {}, onCancel() {},
    }));
    assert.match(formHtml, /常用调整 · 前景去背景/);
    assert.match(formHtml, /aria-label="亮度阈值滑条"[^>]*min="0\.1"[^>]*max="0\.613725"/);
    assert.match(formHtml, /四边固定裁切/);
    for (const side of ['top','bottom','left','right']) assert.ok(formHtml.includes('name="'+side+'_min"'));
    const windowHtml = adjustable => renderToStaticMarkup(createElement(Form, {
      edit:{revision:7,values:{}},card:{...card,window_adjustable:adjustable,neighborhood:3},
      conflict:false,canAct:true,save(){},send(){},onCancel(){},
    }));
    assert.match(windowHtml(true),/空间平滑窗口.*5×5/s);
    assert.match(windowHtml(false),/3×3（固定与模型训练邻域一致/);
    assert.doesNotMatch(windowHtml(false),/name="neighborhood"/);
    assert.match(formHtml, /高级参数（边缘自动探测、探测波段与质量筛选，一般无需修改）/);
    assert.doesNotMatch(formHtml, /<details class="draft-details adjustment-section" open=""/);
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
