import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';

test('chat CSV card renders review gates and target-aware follow-up actions', async()=>{
  const server = await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try {
    const {default:Card,CsvReviewOptions}=await server.ssrLoadModule('/src/components/assistant/CsvImportCard.tsx');
    const render = card => renderToStaticMarkup(createElement(Card,{card,canAct:true,sessionId:'session',send:()=>{}}));
    const base={stage:'review', layout_kind:'wide_spectral', source_ref:'S1', row_count:8, column_count:17};
    const blocked=render({...base,ready:false,blocking_reasons_json:'["请确认波长单位"]'});
    assert.match(blocked,/请确认波长单位/);
    assert.match(blocked,/<button[^>]+disabled[^>]*>确认导入/);
    const ready=render({...base,ready:true,operation_ref:'csv-ui:operation',review_token:'local-capability'});
    assert.match(ready,/<button class="draft-primary">确认导入/);
    assert.match(ready,/<details[^>]*><summary>查看本机前 5 行预览/);
    assert.doesNotMatch(ready,/local-capability/);
    const imported={stage:'imported',table_id:'table',row_count:8,feature_count:13};
    assert.match(render({...imported,has_target:true,next_intent:'training'}),/draft-primary">用此 CSV 新建训练方案/);
    const unlabeled=render({...imported,has_target:false,next_intent:'inference'});
    assert.match(unlabeled,/draft-primary">用已归档模型预测此表/);
    assert.doesNotMatch(unlabeled,/新建训练方案/);

    const review = {...base, expected_sha256:'a'.repeat(64),
      needs_confirmation_json:JSON.stringify(['target_column','wavelength_unit','values_stage','ordinary_without_complete_batches']),
      target_candidates_json:JSON.stringify([{ref:'C5',name:'Fertility status'}])};
    const options=render(review);
    assert.match(options,/C5 Fertility status/);
    assert.match(options,/此表无标签（用于推理）/);
    assert.match(options,/波长单位/);
    assert.match(options,/物理含义未知/);
    assert.match(options,/无完整批次列，明确按普通数据保存/);
    assert.doesNotMatch(options,/checked=""/);
    assert.match(options,/<option value="" selected="">选择目标列/);
    assert.match(options,/<button type="submit" disabled="">应用选择并核验/);
    assert.doesNotMatch(render({...review,layout_kind:'auxiliary_table'}),/应用选择并核验/);

    const actions=[];
    let choices={};
    const form=canAct=>CsvReviewOptions({card:review,canAct,choices,setChoices:value=>{choices=value;},
      send:action=>{actions.push(action);}});
    function find(node,predicate) {
      if (Array.isArray(node)) return node.map(child=>find(child,predicate)).find(Boolean);
      if (!node?.props) return undefined;
      return predicate(node) ? node : find(node.props.children,predicate);
    }
    const submit = value=>value.props.onSubmit({preventDefault(){}});
    submit(form(true));
    assert.deepEqual(actions,[]);
    find(form(true), node=>node.type==='select').props.onChange({target:{value:'C5'}});
    find(form(true), node=>node.type==='input'&&node.props.value==='um').props.onChange();
    find(form(true), node=>node.type==='input'&&node.props.value==='reflectance').props.onChange();
    find(form(true), node=>node.type==='input'&&node.props.type==='checkbox').props.onChange({target:{checked:true}});
    submit(form(false));
    assert.deepEqual(actions,[]);
    submit(form(true));
    assert.deepEqual(actions,[{kind:'csv_import_update',source_ref:'S1',expected_sha256:review.expected_sha256,
      target_col_ref:'C5',wavelength_unit:'um',values_stage:'reflectance',ordinary_without_complete_batches:true}]);
  } finally {
    await server.close();
  }
});
