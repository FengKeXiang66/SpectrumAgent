import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';
import { createCatalogController } from '../src/components/datasets/catalog.ts';

const rows = Array.from({ length: 11 }, (_, i) => ({
  id: `00000000-0000-4000-8000-${String(i + 1).padStart(12, '0')}`,
  display_name: `plastic-${i + 1}`, shape: [640, 231, 200],
  wavelength_range: null, raw: false, source_path: '', available: true,
}));
const step = (tool, status) => ({ event: 'step', data: {
  seq: 1, tool, status: 'ok', result_summary: { status, dataset_count: 11, truncated: true },
} });
const imported = step('datasets.import', 'imported');

test('assistant mutations synchronize the dashboard catalog before navigation', async t => {
  const server = await createServer({ server: { middlewareMode: true, watch: null, hmr: false }, appType: 'custom' });
  try {
    const { default: useSession } = await server.ssrLoadModule('/src/components/assistant/useSession.ts');
    const { agent } = await server.ssrLoadModule('/src/components/assistant/api.ts');
    agent.activateSession = async id => {
      assert.ok(id);
      return {session_id: id};
    };
    const { default: Dashboard } = await server.ssrLoadModule('/src/screens/S02.tsx');
    const { default: DataIntakeCard } = await server.ssrLoadModule('/src/components/assistant/DataIntakeCard.tsx');
    const { default: AssistantBar } = await server.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
    const id = '10000000-0000-4000-8000-000000000001';
    const detail = { id, title: 'test', created_at: '', updated_at: '', boot_id: 'boot',
      scope: { kind: 'global' }, pending: null, request: null, history_watermark: 0 };
    agent.createSession = async () => detail;
    agent.getSession = async () => detail;
    agent.getHistory = async () => ({ session_id: id, events: [], next_before: null });
    agent.selectProject = async project_id => ({current_project_id: project_id});
    agent.listSessions = async () => ({sessions: [], next_cursor: null});

    for (const mode of ['streamed', 'buffered', 'three_directories', 'external_annotations', 'interrupted', 'need_confirm', 'deleted']) {
      await t.test(mode, async () => {
        let available = rows.slice(0, 1), reads = 0, refresh;
        const controller = createCatalogController({ catalog: async (limit, offset) => {
          reads++;
          // Deliberately paginate: event summaries may omit most imported IDs.
          await new Promise(resolve => setTimeout(resolve, 2));
          return { datasets: available.slice(offset, offset + 4), total: available.length, limit, offset };
        } }, () => {});
        controller.reset(1);
        await controller.load();
        let navigated = false, navigation, session;
        function Probe() {
          session = useSession({ enabled: true, generation: 1, bootId: 'boot',
            onCatalogChanged: () => (refresh = controller.load()),
            onWorkspaceChange: selection => {
              if (!selection.cube_id) return;
              navigated = true;
              assert.equal(controller.snapshot().records.length, 11);
            },
            onWorkspaceNavigate: selection => { navigation = selection; },
          });
          return null;
        }
        renderToStaticMarkup(createElement(Probe));
        await session.changeProject('test-project');
        const before = reads;
        agent.sendMessage = async (_id, _body, receive) => {
          const workspace = { event: 'workspace', data: { cube_id: rows[0].id, display_name: rows[0].display_name,
            ...(mode === 'external_annotations' ? { stage: 'preprocess' } : {}) } };
          if (mode === 'three_directories') {
            for (const count of [3, 7, 11]) {
              available = rows.slice(0, count);
              receive(imported);
            }
            receive(workspace);
            return { events: [] };
          }
          available = mode === 'deleted' ? [] : mode === 'need_confirm' ? available : rows;
          const mutation = mode === 'external_annotations' ? step('annotations.external_import', 'saved')
            : mode === 'deleted' ? step('datasets.delete', 'deleted')
            : mode === 'need_confirm' ? step('datasets.import', 'need_confirm') : imported;
          if (mode === 'buffered') return { events: [mutation, workspace] };
          receive(mutation);
          if (mode === 'interrupted') throw new Error('stream interrupted after committed import');
          if (mode === 'streamed' || mode === 'external_annotations') receive(workspace);
          return { events: [] };
        };
        await session.request({ content: '导入全部三个目录' });
        await refresh;
        const state = controller.snapshot();
        assert.equal(state.phase, 'ready');
        assert.equal(state.records.length, mode === 'need_confirm' ? 1 : mode === 'deleted' ? 0 : 11);
        assert.equal(reads > before, mode !== 'need_confirm');
        assert.equal(navigated, ['streamed', 'buffered', 'three_directories', 'external_annotations'].includes(mode));
        assert.equal(navigation?.stage, mode === 'external_annotations' ? 'preprocess' : undefined);
        if (mode === 'streamed' || mode === 'buffered') {
          const html = renderToStaticMarkup(createElement(Dashboard, {
            records: state.records, catalogPhase: state.phase, catalogError: '', projectName:'测试', detail:true, overview:{data:null, loading:false, error:''},
            results:{data:null,loading:false,error:''}, status: { phase: 'Ready', generation_id: 1 },
            onOpenData() {}, onOpenResult() {}, onOpenResults() {}, onAssistant() {}, onContinueAnnotation() {},
          }));
          assert.match(html, /已登记 11 个数据集/);
          // A later selected-cube name refresh must retain all imported rows.
          await controller.refreshNames([rows[0].id]);
          assert.equal(controller.snapshot().records.length, 11);
        }
      });
    }

    await t.test('dashboard hides stale counts while loading or after catalog failure', () => {
      for (const phase of ['loading', 'error']) {
        const html = renderToStaticMarkup(createElement(Dashboard, {
          records: rows.slice(0, 1), catalogPhase: phase, catalogError: '目录读取失败', projectName:'测试', detail:true, overview:{data:null, loading:false, error:''},
          results:{data:null,loading:false,error:''}, status: { phase: 'Ready', generation_id: 1 },
          onOpenData() {}, onOpenResult() {}, onOpenResults() {}, onAssistant() {}, onContinueAnnotation() {},
        }));
        assert.doesNotMatch(html, /已登记 1 个数据集/);
        assert.match(html, phase === 'loading' ? /正在读取已登记数据集/ : /目录读取失败/);
      }
    });
    await t.test('project selection reports success only after catalog restoration and handles rejection', async () => {
      let session,complete=false;
      function Probe(){session=useSession({enabled:true,generation:1,bootId:'boot',onCatalogChanged:async()=>{complete=true;}});return null;}
      renderToStaticMarkup(createElement(Probe));
      assert.equal(await session.changeProject('test-project'),true);assert.equal(complete,true);
      const original=agent.selectProject;
      agent.selectProject=async()=>{throw Error('selection rejected');};
      try{assert.equal(await session.changeProject('other-project'),false);}
      finally{agent.selectProject=original;}
    });
    await t.test('intake cards expose only actions appropriate to the current stage and disable history', () => {
      const card = { id, stage: 'choose_mode', mode: null, image_names: ['plastic'], annotation_names: [], classes: [],
        image_count: 11, paired_count: 9, missing_count: 2, issue_count: 1, imported_count: 11, ready_count: 9,
        pairs: [{ image_name: 'sample.hdr', annotation_name: 'sample.json', region_count: 3, labels: ['pe'] }] };
      const render = (stage, active = true, imported_count = card.imported_count, issue_count = card.issue_count) =>
        renderToStaticMarkup(createElement(DataIntakeCard, {
          card: { ...card, stage, imported_count, issue_count }, active, enabled: true, send() {}, edit() {},
      }));
      const choose = render('choose_mode');
      assert.match(choose, /尚未标注/); assert.match(choose, /已有标注/);
      assert.doesNotMatch(choose, /进入预处理/);
      assert.match(render('need_annotations'), /与原图同目录/);
      for (const stage of ['need_annotations','review']) {
        assert.match(render(stage, true, 0), /<button>按未标注直接导入<\/button>/);
        assert.match(render(stage, false, 0), /<button disabled="">按未标注直接导入<\/button>/);
        assert.doesNotMatch(render(stage), /按未标注直接导入/);
      }
      const review = render('review');
      assert.match(review, /使用成功配对的 9 个标注/);
      assert.match(review, /sample\.hdr/); assert.match(review, /sample\.json/);
      assert.match(render('imported'), /配置预处理与训练/);
      assert.doesNotMatch(render('imported'), />进入预处理</);
      const labelForm = renderToStaticMarkup(createElement(DataIntakeCard, {
        card: { ...card, stage: 'labels', label_form_open: true, label_draft: ['PA/PE', 'PET'] }, active: true, enabled: true, send() {}, edit() {},
      }));
      assert.match(labelForm, /aria-label="批量创建标签"/);
      assert.match(labelForm, /aria-label="标签名称 1"[^>]*value="PA\/PE"/);
      assert.match(labelForm, /aria-label="标签名称 2"[^>]*value="PET"/);
      assert.match(labelForm, /按 \/ 拆分为 2 项/);
      assert.match(labelForm, /删除输入项 1|\+ 添加/);
      assert.doesNotMatch(labelForm, /<textarea/);
      assert.match(labelForm, /<button type="submit">预览创建标签<\/button>/);
      assert.doesNotMatch(labelForm, /创建并保存标签/);
      assert.doesNotMatch(labelForm, /进入人工标注/);
      for (const stage of ['choose_mode', 'need_images', 'need_annotations']) {
        assert.match(render(stage, true, 0, 1), /<button>查看接入异常<\/button>/);
        assert.match(render(stage, false, 0, 1), /<button disabled="">查看接入异常<\/button>/);
        assert.doesNotMatch(render(stage, true, 0, 0), /查看接入异常/);
      }
      const history = render('choose_mode', false);
      assert.equal((history.match(/<button disabled=""/g) ?? []).length, 4);
      assert.match(history, /历史导入记录/);
    });
    await t.test('labels and saved regions are distinct and successful creation recommends annotation', () => {
      const card = { id, stage: 'imported', mode: 'unlabeled', image_names: ['plastic'], annotation_names: [], classes: [],
        image_count: 11, paired_count: 0, missing_count: 0, issue_count: 0, imported_count: 11, ready_count: 0,
        labels: ['PP', 'PET', 'PE'].map((name, index) => ({ id: String(index), name, code: `L00${index}`, color_hex: '#123456', existing: true })) };
      const render = (value, active = true) => renderToStaticMarkup(createElement(DataIntakeCard, {
        card: value, active, enabled: true, send() {}, edit() {}, message() {}, onExtract() {},
      }));
      const retry = {...card, stage:'imported', annotation_retry:true, missing_labels:['EPS','纸']};
      assert.match(render(retry), /创建缺失标签（2）/);
      assert.doesNotMatch(render({...retry,annotation_retry:false}), /创建缺失标签/);
      assert.doesNotMatch(render({...retry,missing_labels:[]}), /创建缺失标签/);
      const linked = render({...retry, missing_labels:[], ready_count:1});
      assert.match(linked, /标签已补齐，请重新接入已配对的 ROI 标注/);
      assert.match(linked, /<button class="draft-primary">重新接入标注/);
      assert.equal(linked.match(/class="draft-primary"/g)?.length, 1);
      assert.doesNotMatch(linked, /点击“开始数据标注”/);
      const review = render({...card, stage:'review', missing_labels:['EPS','纸']});
      assert.match(review, /当前项目缺少标签：EPS、纸/);
      assert.match(review, /创建缺失标签（2）/);
      assert.doesNotMatch(render({...card, stage:'review', missing_labels:[]}), /创建缺失标签/);
      const html = render(card);
      assert.match(html, /已有标签 · 3<\/summary>PP、PET、PE/);
      assert.match(html, /已保存 0 张 · 待标注 11 张/);
      assert.match(html, /class="draft-primary"[^>]*>预览本批自动标注/);
      assert.doesNotMatch(html, /下一步：选择标注方式|请选择标注方式/);
      assert.match(html, />进入人工标注</);
      assert.doesNotMatch(html, /采样提取为轻数据|配置预处理与训练/);
      assert.match(render({...card,ready_count:1}), />打开采样卡</);
      assert.doesNotMatch(html, /<button[^>]*>进入预处理<\/button>/);
      assert.doesNotMatch(html, /aria-label="批量创建标签"/);
      assert.match(html, /<details><summary>已有区域标注文件？/);
      assert.doesNotMatch(render({ ...card, label_form_open: true }, false), /<textarea/);
      assert.match(render({ ...card, stage: 'need_annotations' }), /返回人工标注/);
    });
    await t.test('the intake batch has one active annotation entry without a second mode-choice card', () => {
      const card = { id, stage: 'imported', mode: 'unlabeled', image_names: ['plastic'], annotation_names: [], classes: [],
        image_count: 11, paired_count: 0, missing_count: 0, issue_count: 0, imported_count: 11, ready_count: 0,
        labels: [{ id: 'label', name: 'PP', code: 'L001', color_hex: '#123456', existing: true }] };
      const entries = [
        { event: 'user', data: { content: '创建标签：PP' } },
        { event: 'done', data: { content: '标签已就绪，下一步进行人工标注', step_count: 1, data_intake: card } },
        { event: 'user', data: { content: `进入人工标注 ${id}` } },
        { event: 'done', data: { content: '请选择超像素生成方式', step_count: 0, data_intake: card,
          annotation_target_cube_ids: rows.map(row => row.id) } },
      ];
      function Probe() {
        const session = useSession({ enabled: true, generation: 1, bootId: 'boot', records: rows });
        const value = { ...session, projectId: 'test-project', activeSessionId:'chat',
          active:{id:'chat',project_id:'test-project',current_intake:card},
          canSend: true, state: { ...session.state, entries } };
        return createElement(AssistantBar, {session:value, onHistory() {}, onViewer() {}});
      }
      const html = renderToStaticMarkup(createElement(Probe));
      assert.equal((html.match(/data-event="annotation-choice"/g) ?? []).length, 0);
      assert.equal((html.match(/>按文件夹绑定类别<\/button>/g) ?? []).length, 1);
      assert.doesNotMatch(html, /class="draft-primary"[^>]*>预览本批自动标注/);
      assert.doesNotMatch(html, /<button[^>]*>(?:SAM 智能选物（推荐）|逐张生成超像素|提前生成全部)<\/button>/);
      assert.equal((html.match(/aria-label="数据接入"/g) ?? []).length, 1);
      assert.doesNotMatch(html, /<textarea[^>]*id="intake-labels-/);
    });
    await t.test('a direct annotation request offers one start button and preserves its exact scope', () => {
      const entries = [{event:'user',data:{content:'标注 D1–D3'}},
        {event:'done',requestId:'selection',data:{content:'进入工作台选择工具',step_count:0,annotation_target_cube_ids:rows.slice(0,3).map(r=>r.id)}}];
      function Probe({request}){
        const session=useSession({enabled:true,generation:1,bootId:'boot',records:rows});
        return createElement(AssistantBar,{session:{...session,projectId:'test-project',activeSessionId:'chat',
          active:{id:'chat',project_id:'test-project',annotation_target_request:request},
          canSend:true,enabled:true,loading:false,state:{...session.state,entries}},onHistory(){},onViewer(){}});
      }
      const html=renderToStaticMarkup(createElement(Probe,{request:'selection'}));
      assert.equal((html.match(/<button>进入人工标注<\/button>/g)??[]).length,1);
      const stale=renderToStaticMarkup(createElement(Probe,{request:'another'}));
      assert.doesNotMatch(stale,/<button>进入人工标注<\/button>/);
      assert.match(html,/本次已确定的数据，共 3 张/);
      assert.doesNotMatch(html,/请选择标注方式|逐张生成超像素|提前生成全部|SAM 智能选物（推荐）/);
    });
    await t.test('manual intake selects the first image in chat without opening a separate workbench or starting segmentation', async () => {
      let session, opened, selected;
      const targetIds=rows.slice(2,5).map(r=>r.id);
      function Probe(){
        session=useSession({enabled:true,generation:1,bootId:'boot',records:rows,
          onAnnotationOpen:(ids,method)=>{opened={ids,method};}});return null;
      }
      renderToStaticMarkup(createElement(Probe));
      await session.changeProject('test-project');
      agent.sendMessage=async()=>({events:[{event:'done',data:{content:'开始数据标注',step_count:0,
        data_intake:{id,stage:'imported'},annotation_target_cube_ids:targetIds}}]});
      agent.selectCube=async(_sid,cube)=>{selected=cube;return {};};
      agent.startAnnotation=async()=>{throw Error('Opening must not start segmentation');};
      await session.sendAction({kind:'intake_enter_annotation',intake_id:id});
      assert.equal(selected,targetIds[0]);assert.equal(opened,undefined);
      opened=undefined;selected=undefined;
      await session.request({content:'看看当前数据'}); // An unrelated reply/history never auto-opens the workbench.
      assert.equal(opened,undefined);assert.equal(selected,undefined);
      await session.sendAction({kind:'intake_enter_annotation',intake_id:rows[0].id});
      assert.equal(opened,undefined);assert.equal(selected,undefined);
      agent.sendMessage=async()=>({events:[{event:'done',data:{content:'开始数据标注',step_count:0,
        data_intake:{id,stage:'imported'},annotation_target_cube_ids:['10000000-0000-4000-8000-000000000099']}}]});
      await session.sendAction({kind:'intake_enter_annotation',intake_id:id});
      assert.equal(opened,undefined);assert.equal(selected,undefined);
    });
    await t.test('manual guide opens only the original intake on a completed live request',async()=>{
      let session,selected,requestId;
      function Probe(){
        session=useSession({enabled:true,generation:1,bootId:'boot',records:rows});
        return null;
      }
      renderToStaticMarkup(createElement(Probe));
      await session.changeProject('test-project');
      const targets=rows.slice(1,4).map(row=>row.id);
      const previous=agent.getSession;
      try{
        agent.selectCube=async(_sid,cube)=>{selected=cube;return detail;};
        agent.sendMessage=async(_sid,body)=>{
          requestId=body.request_id;
          return {events:[
            {event:'step',data:{seq:1,tool:'annotation.guide',status:'ok',result_summary:{kind:'manual'}}},
            {event:'done',data:{content:'请核对',step_count:1,canvas_command:{action:'open',targets,intake_id:id}}}
          ]};
        };
        for(const [status,intakeId,expected] of [['completed',rows[0].id],['failed',id],['completed',id,targets[0]]]){
          selected=undefined;
          agent.getSession=async()=>({...detail,request:{request_id:requestId,status},
            current_intake:{stage:'imported',id:intakeId,imported_count:3}});
          await session.submitComposer('进入人工标注');
          assert.equal(selected,expected);
        }
      }finally{agent.getSession=previous;}
    });
    await t.test('the training editor is attached to the active draft and labels regression without changing its protocol', async () => {
      const {default:Editor}=await server.ssrLoadModule('/src/components/assistant/PreprocessingEditorCard.tsx');
      const session={canSend:true,editorBuffers:{current:new Map()},records:[],state:{pending:null,entries:[]}};
      const render=taskType=>renderToStaticMarkup(createElement(Editor,{session,kind:'classification',taskType,onClose(){}}));
      assert.match(render('regression'),/aria-label="回归预处理参数表单".*回归训练预处理.*当前还没有训练方案/s);
      assert.match(render(undefined),/aria-label="分类预处理参数表单".*分类训练预处理.*当前还没有分类训练方案/s);
      const bar=await readFile('src/components/assistant/AssistantBar.tsx','utf8');
      assert.equal(bar.split('<PreprocessingEditorCard').length,2);
      assert.match(bar,/<DraftCard .*?setEditorOpen\(editorKey\).*?currentDraft&&editorOpen===editorKey&&<PreprocessingEditorCard.*?kind="classification" taskType=.*?card.task_type.*?training_draft/s);
      const editor=await readFile('src/components/assistant/PreprocessingEditorCard.tsx','utf8');
      assert.match(editor,/scrollIntoView\(\{behavior:'smooth',block:'nearest'/);
    });
    await t.test('the current training draft stays usable and submitted cards remain historical', () => {
      const review = { draft_revision: 4, draft_ready: true, draft_review_token: id,
        draft_summary: '训练 11 幅 · 测试 1 幅\n测试用途：独立测试\n预处理：SNV',
        draft_changes: '测试输入已更新', draft_images: '第 1 张 · PE_01 · PE 32 像元' };
      const user = content => ({ event: 'user', data: { content } });
      const receipt = (tool, result_summary = {}) => ({event:'step',data:{seq:1,tool,status:'ok',result_summary}});
      const reply = {event:'clarify',data:{question:'请核对并确认执行。'}};
      const prefix = [user('生成方案'), receipt('experiments.draft_presentation', review), reply,
        user('谢谢，我先看一下'), {event:'done',data:{content:'可以查看方案。'}}];
      const activeDraft = {id,workflow_state:{stage:'training_draft_ready',
        training_draft:{active:true,revision:4,ready:true,run_status:'idle',review_token:id},
        inference:{active:true,revision:1,ready:true,run_status:'idle',review_token:'inference-review'}}};
      function render(entries, busy = false, active = activeDraft) {
        function Probe() {
          const session = useSession({ enabled: true, generation: 1, bootId: 'boot', records: rows });
          const value = { ...session, active, projectId: 'test-project', canSend: true, state: { ...session.state, entries, busy } };
          return createElement(AssistantBar, {session:value, onHistory() {}, onViewer() {}});
        }
        return renderToStaticMarkup(createElement(Probe));
      }
      const html = render(prefix);
      const workspace = {...review, draft_workspace:true, draft_image_roles:[
        {number:1, name:'PE_01', label:'PE', role:'train'},
        {number:2, name:'PP_01', label:'PP', role:'test'},
        {number:3, name:'PP_02', label:'PP', role:'inference'},
      ]};
      for (const detail of [undefined, {train_total:1,test_total:1,train_items:[],test_items:[]}]) {
        const current = render([user('选择图片'), receipt('experiments.draft_presentation',
          {...workspace,draft_split_detail:detail}), reply]);
        assert.match(current,/在对话中改参<\/button><button[^>]*>另选图片建新方案/);
        assert.match(current,/设置图片用途 · 训练 1 \/ 测试 1 \/ 仅推理 1/);
      }
      assert.doesNotMatch(render(prefix,false,null), /<button[^>]*>开始训练<\/button>/);
      const read = receipt('experiments.study_result', {study_id:id, show_card:false});
      const open = receipt('experiments.study_result', {study_id:id, show_card:true});
      const run = receipt('experiments.study', {study_id:id});
      const studies = (...steps) => (render(steps,false,{id}).match(/aria-label="训练集寻优"/g)??[]).length;
      assert.equal(studies(read),0);
      assert.equal(studies(read,open),1);
      assert.equal(studies(read,run,run,read),1);
      assert.equal(studies(run,read,open),2);
      assert.match(html, /<button class="draft-primary">开始训练<\/button>/);
      assert.match(html, /编辑预处理参数/);
      assert.match(html, /<details class="draft-details"><summary>图片清单与编号<\/summary><pre>第 1 张/);
      assert.match(html, /本轮变更/);
      const {draft_changes: omitted, ...unchanged} = review;
      const blocked = render([user('请加 SG'), receipt('experiments.draft_presentation', {
        ...unchanged, draft_changed:false, draft_unapplied:'当前波长轴非等距，SG 未应用。', draft_advice:'先重采样到等距网格。',
      }), reply]);
      assert.match(blocked, /class="draft-unapplied".*本轮请求未生效（原方案保持不变）.*class="draft-summary".*class="draft-advice"/s);
      assert.doesNotMatch(blocked, /class="draft-changes"/);
      assert.match(render(prefix, true), /<button class="draft-primary" disabled="">开始训练<\/button>/);
      const combined = [...prefix, user('配置推理'), receipt('experiments.inference_presentation', {
        inference_card_json: JSON.stringify({revision:1, todo:'核对推理输入', groups:[], changes:[], ready:true, editable:true, review_token:'inference-review'}),
      }), reply];
      assert.match(render(combined), />关闭训练方案<.*>关闭推理方案</s);
      const failure={event:'error',data:{code:'AGENT_NO_PROGRESS', detail:'后续请求失败'}};
      for(const [steps,kind] of [[prefix.slice(0,2),'training'],[combined.slice(0,-1),'inference']]){
        const retained=render([...steps,failure]);
        assert.match(retained,new RegExp('data-event="error"[^>]*data-current="'+kind+'"'));
        assert.match(retained,/role="alert" class="agent-error">[^<]+/);
      }
      const closed=render([...combined,receipt('experiments.draft_cancelled')]);
      assert.equal(closed.match(/>关闭推理方案</g)?.length,1);
      assert.doesNotMatch(closed,/>开始训练</);
      assert.match(closed,/>确认推理</);
      assert.match(render(combined), /class="draft-primary">开始训练<.*class="draft-primary">确认推理</s);
      assert.match(render([...combined, receipt('experiments.inference_run')]), /class="draft-primary">开始训练</);
      assert.match(render([...combined, receipt('experiments.run')]), /class="draft-primary">确认推理</);
      for (const terminal of ['experiments.run', 'experiments.draft_cancelled']) {
        const submitted=render([...prefix, receipt(terminal)]);
        assert.match(submitted, /data-draft="history"/);
        assert.doesNotMatch(submitted, /<button[^>]*>开始训练<\/button>/);
      }
      assert.match(render([user('生成方案'), receipt('experiments.draft_presentation', {...review, study_folds:3}), reply]),
        /<button class="draft-primary">开始训练<\/button>/);
      const inf = {revision:1, envi:true, editable:true, ready:false, probe_id:'probe-a',
        todo:'选择前景', groups:[], changes:[], raw:'{}', science:''};
      const present = card => receipt('experiments.inference_presentation',{inference_card_json:JSON.stringify(card)});
      const probing = [user('使用模型建稿'),receipt('experiments.foreground_probe',
        {foreground_probe:true,probe_id:'probe-a'}),present(inf),reply];
      const pending = {id,workflow_state:{stage:'inference_draft_incomplete',
        inference:{active:true,ready:false,revision:1,run_status:'idle'}}};
      const pendingHtml = render(probing,false,pending);
      assert.match(pendingHtml,/推理方案 · 修订 1 · 待选择前景.*aria-label="推理方案".*正在读取前景探查预览.*重新探查前景/s);
      assert.equal(pendingHtml.split('正在读取前景探查预览').length,2);
      assert.doesNotMatch(pendingHtml,/>确认推理</);
      const reviewed = [...probing,user('采用前景建议'),
        present({...inf,revision:2,ready:true,probe_id:undefined,review_token:'token-2',foreground_enabled:true}),reply];
      const after = render(reviewed,false,{id,workflow_state:{stage:'inference_draft_ready',
        inference:{active:true,ready:true,revision:2,review_token:'token-2',run_status:'idle'}}});
      assert.match(after,/data-draft="history".*推理方案 · 修订 2 · 待确认.*>确认推理</s);
      assert.doesNotMatch(after,/正在读取前景探查预览/);
      assert.equal(after.split('>确认推理<').length,2);
    });
  } finally { await server.close(); }
});

test('key bands reuse exact ranked wavelengths, with an independent frozen list', async () => {
  const vite = await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try {
    const {bandAction} = await vite.ssrLoadModule('/src/components/assistant/BandReuse.tsx');
    const {WavelengthImportance} = await vite.ssrLoadModule('/src/components/assistant/ExperimentResults.tsx');
    const waves = [1317.589125, 1201.000001];
    const id='43103baa-1c5d-4bcd-8263-27120be03fd0';
    for (const source_label of ['key_bands','frozen_bands']) {
      assert.deepEqual(bandAction(waves,source_label,id), {
        kind:'apply_explicit_bands',source_label,source_experiment_id:id,wavelengths_nm:waves,tolerance_nm:1,
      });
    }
    const show = (count,bandsDisabled=false) => renderToStaticMarkup(createElement(WavelengthImportance, {
      enabled:true,bandsDisabled,result:{experiment_id:id,wavelength_importance:{method:'plsda_vip',selected_wavelengths_nm:waves,
        top_wavelengths:Array.from({length:count},(_,i)=>({rank:i+1,wavelength_nm:1100+i,vip:1}))}},
      onAction(){},
    }));
    assert.equal(show(32,true).match(/<button[^>]*disabled/g).length,2);
    const html=show(32);
    assert.match(html,/VIP 排名前 15 的波段.*展开其余排名（共 32 个）.*取前 .*min="2" max="32".*value="8".*用前 8 个关键波段建方案.*用冻结入选波段建方案/s);
    assert.equal(html.split('展开其余排名')[0].match(/scope="row"/g).length,15);
    assert.match(show(3),/排名前 3 的波段.*max="3".*用前 3 个关键波段建方案/s);
    assert.doesNotMatch(show(3),/展开其余排名/);
    assert.doesNotMatch(show(1),/个关键波段建方案/);
  } finally {await vite.close();}
});
