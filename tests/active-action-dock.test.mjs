import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {createElement as h} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
const vite=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
test.after(()=>vite.close());
import {readFileSync} from 'node:fs';
const {deriveActiveDock:derive}=await vite.ssrLoadModule('/src/components/assistant/ActiveActionDock.tsx');
const {default:AssistantBar}=await vite.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
const {default:useSession}=await vite.ssrLoadModule('/src/components/assistant/useSession.ts');

test('chat and dock agree on independent training, inference and Study receipts',()=>{
  const train={draft_revision:4,draft_ready:true,draft_review_token:'train',draft_summary:'SNV'};
  const infer={revision:2,editable:true,ready:true,review_token:'infer',todo:'核对',groups:[],changes:[]};
  const study={study_preview_id:'study',training_revision:4,study_confirm:'确认寻优',study_overview:'核对'};
  const training_draft={active:true,ready:true,revision:4,review_token:'train',run_status:'idle'};
  const inference={active:true,ready:true,revision:2,review_token:'infer',run_status:'idle'};
  const both={stage:'inference_draft_ready',training_draft,inference,
    active_confirmation:{kind:'inference',revision:2,review_token:'infer'}};
  const tuning={...both,stage:'study_preview',study:{preview_pending:true,study_id:'study'},
    training_draft:{...training_draft,ready:false,review_token:null},
    active_confirmation:{kind:'study',revision:4,review_token:'study'}};
  const turn=(name,result_summary)=>[
    {event:'user',data:{content:'打开方案'}},
    {event:'step',data:{seq:1,tool:'experiments.'+name,status:'ok',result_summary}},
    {event:'clarify',data:{question:'核对'}}];
  const drafts=[...turn('draft_presentation',train),...turn('inference_presentation',{inference_card_json:JSON.stringify(infer)})];
  function check(snapshot,expected) {
    const entries=snapshot.study?[...drafts,...turn('study_preview',study)]:drafts;
    function Probe(){
      const base=useSession({enabled:true,generation:1});
      return h(AssistantBar,{session:{...base,active:{id:'s',workflow_state:snapshot},projectId:'p',
        canSend:true,state:{...base.state,entries}},onHistory(){},onViewer(){}});
    }
    const html=renderToStaticMarkup(h(Probe));
    for(const [key,card,text,kind] of [['train',train,'开始训练','experiment_confirm'],
      ['infer',infer,'确认推理','inference_confirm'],['study',study,'确认寻优','study_confirm']]){
      assert.equal(new RegExp('<button(?![^>]*disabled)[^>]*>'+text+'</button>').test(html),expected.includes(key),'chat '+key);
      const dock=derive(snapshot,{[key]:card},false);
      assert.equal(!!dock?.buttons.some(b=>b.action.kind===kind),expected.includes(key),'dock '+key);
    }
  }
  check(both,['train','infer']);
  check(tuning,['study','infer']);
  check({...both,active_confirmation:{...both.active_confirmation,review_token:'wrong'}},['train']);
  check({...both,training_draft:null},['infer']);
  check({...both,inference:null},['train']);
  check({...both,stage:'empty'},[]);
  for(const change of [{revision:5},{review_token:'rotated'},{active:false},{ready:false,review_token:null}]){
    check({...both,training_draft:{...training_draft,...change}},['infer']);
    check({...both,inference:{...inference,...change}},['train']);
  }
  check({...tuning,study:{...tuning.study,preview_pending:false}},['infer']);
  check({...tuning,study:{...tuning.study,study_id:'replaced'}},['infer']);
  check({...tuning,active_confirmation:{...tuning.active_confirmation,review_token:'rotated'}},['infer']);
  check({...tuning,training_draft:{...tuning.training_draft,revision:5}},['infer']);
  check({stage:'empty'},[]);
});
test('only matching ready receipts enable deterministic actions',()=>{
  const auth={kind:'experiment',revision:3,review_token:'token'};
  const s={stage:'training_draft_ready',training_draft:{active:true,run_status:"idle",ready:true,revision:3,has_preprocessing:true},active_confirmation:auth};
  const c={train:{draft_ready:true,draft_revision:3,draft_review_token:'token'}};
  assert.deepEqual(derive(s,c,false).buttons.map(b=>b.action.kind),['experiment_confirm','data_profile_run']);
  const dirty=derive(s,{...c,rolesPending:true},false);
  assert.deepEqual(dirty.buttons,[]);
  assert.match(dirty.title,/待应用或重置/);
  assert.ok(derive(s,c,true).disabled);
  assert.equal(derive({...s,stage:'training_draft_incomplete'},c,false).buttons.length,0);
  assert.equal(derive({...s,active_confirmation:{...auth,review_token:'expired'}},c,false).buttons.length,0);
  assert.equal(derive(s,{train:{...c.train,draft_revision:2}},false),null);
  for(const stage of ['training_running','study_running','inference_running','empty'])assert.equal(derive({...s,stage},c,false),null);
  const study={...s,stage:'study_preview',study:{preview_pending:true,study_id:'token'},active_confirmation:{...auth,kind:'study'}};
  assert.equal(derive({...study,active_confirmation:null},{study:{study_preview_id:'token'}},false).buttons.length,0);
  assert.equal(derive(study,{study:{study_preview_id:'token'}},false).buttons[0].action.kind,'study_confirm');
  assert.deepEqual(derive(study,{study:{study_preview_id:'token'},rolesPending:true},false).buttons,[]);
  const infer={stage:'inference_draft_ready',inference:{active:true,run_status:"idle",ready:true,revision:3},active_confirmation:{...auth,kind:'inference'}};
  const card={revision:3,ready:true,editable:true,review_token:'token'};
  assert.equal(derive(infer,{infer:card},false).buttons[0].action.kind,'inference_confirm');
  assert.equal(derive(infer,{infer:card,rolesPending:true},false).buttons[0].action.kind,'inference_confirm');
  assert.equal(derive(infer,{infer:{...card,ready:false}},false).buttons.length,0);
  const csv={stage:'imported',source_ref:'S1',table_id:'id',has_target:true};
  assert.equal(derive({stage:'csv_imported',csv_import:csv},{csv},false).buttons[0].action.kind,'csv_start_training');
  assert.equal(derive({stage:'csv_review',csv_import:csv},{csv:{...csv,stage:'review'}},false).buttons.length,0);
  assert.equal(derive({stage:'data_intake',data_intake:{intake_id:'id',stage:'review'}},{intake:{id:'id',stage:'review'}},false).buttons.length,0);
});
test('history and viewer actions return to guide before dispatch',()=>{
  const src=readFileSync('src/screens/S01.tsx','utf8');
  assert.match(src,/sendFromTab:[^{}]+\{\s*openTab\('guide'\);\s*return session.sendAction\(action\)/);
  assert.match(readFileSync('src/components/assistant/WorkViewer.tsx','utf8'),/<StudyLeaderboard [^>]*send=\{send\}/);
  assert.match(src,/onAction=\{sendFromTab\}/);
  assert.match(src,/send=\{sendFromTab\}/);
});
