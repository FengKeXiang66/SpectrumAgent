import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
const vite=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
test.after(()=>vite.close());
const {default:Panel,splitRows,splitGroups}=await vite.ssrLoadModule('/src/components/assistant/SplitDetailPanel.tsx');
const items=Array.from({length:31},(_,i)=>({number:i+1,name:'Item'+(i+1),counts:{[i===23?'PET':'PP']:1}}));
test('limits and searches apply independently per split',()=>{
  assert.equal(splitRows(items.slice(0,30),'',false).rows.length,30);
  assert.deepEqual(splitRows(items,'',false).rows,[...items.slice(0,20),...items.slice(-5)]);
  assert.equal(splitRows(items,'',true).rows.length,31);
  for(const query of ['pet','24','item24'])assert.deepEqual(splitRows(items,query,false).rows,[items[23]]);
  const detail={train_total:50,test_total:1,train_items:items,test_items:[items[0]],truncated:true};
  assert.deepEqual(splitGroups(detail,'test','',{}).map(g=>g.role),['test']);
  assert.equal(splitGroups(detail,'train','pet',{})[0].rows.length,1);
  assert.equal(splitGroups(detail,'test','pet',{})[0].rows.length,0);
  assert.deepEqual(splitGroups(detail,'all','',{train:true}).map(g=>g.rows.length),[31,1]);
  const html=renderToStaticMarkup(createElement(Panel,{detail}));
  for(const text of ['划分明细（训练 50 / 测试 1）','训练集 · 31','测试集 · 1','全部','展开本侧全部','仅展示部分明细'])assert.ok(html.includes(text));
  assert.doesNotMatch(html,/Item24/);
  const merged=renderToStaticMarkup(createElement(Panel,{detail,independenceDetail:'检查结论：仅作探索/开发验证'}));
  assert.match(merged,/划分明细与独立性（训练 50 \/ 测试 1）.*split-independence.*检查结论：仅作探索\/开发验证.*训练集 · 31/s);
});

test('DraftCard merges split+independence details and folds embedded full plan by default',async()=>{
  const {DraftCard,extractDraftExtraDetails}=await vite.ssrLoadModule('/src/components/assistant/AssistantBar.tsx');
  const plan='实验名称：当前标注 SVM\n训练数据：原图与ROI，共 15 个显式配对\n  S1: HDR S1，ROI S3，数据 S2';
  const todo='请补充或修正：\n• 波长映射窗口';
  const card={
    draft_revision:6,draft_ready:false,draft_plan:plan,draft_todo:todo,
    draft_summary:'预处理：L2归一化 → PCA(80维)',
    draft_advice:'请先补齐映射窗口',
    draft_split_detail:{train_total:15,test_total:3,train_items:items.slice(0,2),test_items:[items[2]],truncated:false},
    draft_independence_detail:'检查结论：仅作探索/开发验证\n缺少实物编号：图片 1、2',
  };
  const directDetails='请先补齐映射窗口\n\n当前训练方案\n'+plan+'\n\n'+todo;
  assert.equal(extractDraftExtraDetails(directDetails,plan,card,todo),'');
  assert.equal(extractDraftExtraDetails('已取消待确认寻优。\n\n当前训练方案\n'+plan+'\n\n'+todo,plan,card,todo),'已取消待确认寻优。');
  const html=renderToStaticMarkup(createElement(DraftCard,{
    card,details:directDetails,active:true,canAct:true,canConfirm:false,roles:{},
    onRoles(){},send(){},onViewer(){},onEdit(){},onPreprocess(){},onSelectTraining(){},
  }));
  assert.match(html,/划分明细与独立性（训练 15 \/ 测试 3）/);
  assert.doesNotMatch(html,/查看划分与独立性详情/);
  assert.match(html,/class="draft-advice">请先补齐映射窗口</);
  assert.match(html,/<details class="draft-details"><summary>完整配置 · 修订 6<\/summary><pre>实验名称：当前标注 SVM/);
  assert.doesNotMatch(html,/<\/details><div class="agent-text"/);
});
