import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {agentClient} from '../src/components/assistant/api.ts';

test('data profile summary and plots use session-scoped local forwarding', async () => {
  const requests = [];
  const agent = agentClient(async (command, {request}) => {requests.push([command,request]);});
  await agent.dataProfile('session','profile');
  await agent.dataProfilePlot('session','profile','band_separability.png');
  await agent.dataProfilePlot('session','profile','annotation_001.png');
  await agent.dataProfileExport('session','profile','C:\\exports\\profile.html');
  assert.deepEqual(requests,[
    ['agent_forward',{op:'data_profile',id:'session',profile_id:'profile'}],
    ['agent_forward',{op:'data_profile_plot',id:'session',profile_id:'profile',name:'band_separability.png'}],
    ['agent_forward',{op:'data_profile_plot',id:'session',profile_id:'profile',name:'annotation_001.png'}],
    ['agent_forward',{op:'data_profile_export',id:'session',profile_id:'profile',destination:'C:\\exports\\profile.html'}],
  ]);
});

test('profile renders matrices, switches selected metric, and gracefully handles unlabelled rows', async () => {
  const vite = await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try {
    const {default:Card,ProfileDetails,ProfileMetricButtons,AnalysisBrief} = await vite.ssrLoadModule('/src/components/assistant/DataProfileCard.tsx');
    const stat = {
      explanation:'角度反映形状',within:[{name:'PE',n:7,mean:1,std:2,median:1},{name:'PET',n:7,mean:2,std:3,median:2}],
      between:[[0,4],[4,0]],separability:[[null,1.6],[1.6,null]],closest:{first:'PE',second:'PET',ratio:1.6},note:null,
    };
    const profile = {source_name:'试样',source_kind:'project_csv',source_note:'仅查看原表',notice:'探索性体检',
      total_count:35,valid_count:31,feature_count:2,wavelength_range_nm:[1100,1105],equidistant:true,sg_ready:false,
      sampled:true,cap_per_class:7,seed:42,imbalanced:true,imbalance_ratio:3.5,classes:[],
      quality:{nan_rows:4,inf_rows:0,zero_variance_rows:0,all_zero_rows:0,small_norm_rows:0},
      distances:{sam_deg:stat,euclidean:{...stat,explanation:'受亮度影响'},cosine:stat},distance_note:null,band_note:null,
      top_bands:[{band:1,position:1100,score:83}],high_score_ranges:[],plots:['mean_curves.png','band_separability.png']};
    const brief=renderToStaticMarkup(createElement(AnalysisBrief,{profile:{...profile,
      ai_advice:'请先复核 <b>异常</b>',analysis:{status:'review',kind:'classification',group_count:3,
        findings:'光谱条数不是样品数',plan:'确认来源',cautions:['确认来源','检查重复拍摄']}}}));
    assert.match(brief,/仅训练集.*3 组.*请先复核.*确认来源.*检查重复拍摄.*AI 解读.*&lt;b&gt;异常/);
    assert.equal(brief.match(/确认来源/g).length,1);
    const regression=renderToStaticMarkup(createElement(ProfileDetails,{metric:'sam_deg',
      profile:{...profile,target_distribution:{n:31},distances:{},imbalanced:false,top_bands:[],
        source_table_id:'a1234567-89ab',source_note:'连续目标单位 %'}}));
    assert.match(regression,/a1234567.*连续目标单位 %.*连续目标分布.*整体光谱曲线/s);
    assert.doesNotMatch(regression,/每类|按类|类间/);
    const full = renderToStaticMarkup(createElement(ProfileDetails,{
      profile:{...profile,sampled:false,cap_per_class:100000},metric:'sam_deg'}));
    assert.match(full,/每类上限 100,?000 条.*使用全部有效观测/);
    const render = metric=>renderToStaticMarkup(createElement(ProfileDetails,{profile,metric}));
    assert.match(render('sam_deg'),/光谱角 SAM.*角度反映形状.*类内样本到本类中心的距离.*类间中心距离.*可分性比值/s);
    assert.match(render('sam_deg'),/class="profile-nearest">1\.6/);
    assert.match(render('sam_deg'),/随机种子 42.*样本分布不平衡.*含 NaN 4 行/s);
    let selected='sam_deg';
    const available=['sam_deg','cosine','euclidean'];
    const controls=(direction)=>ProfileMetricButtons({metric:selected,select:value=>{selected=value;},available,direction}).props.children;
    assert.equal(controls().filter(item=>item.type==='button').length,2);
    assert.equal(controls()[0].props.children,'光谱角（方向距离）');
    assert.equal(controls()[2].props.children[0].props.children,'角度 (°)');
    assert.equal(controls()[2].props.children[1].props.children,'余弦距离 (1 - cos)');
    controls()[2].props.children[1].props.onClick();
    assert.equal(selected,'cosine');
    controls()[1].props.onClick();
    assert.equal(controls()[2],false);
    controls('cosine')[0].props.onClick();
    assert.equal(selected,'cosine');
    controls()[1].props.onClick();
    assert.equal(selected,'euclidean');
    assert.match(render(selected),/欧氏距离.*受亮度影响/s);
    const buttons=renderToStaticMarkup(createElement(ProfileMetricButtons,{metric:selected,select(){},available}));
    assert.match(buttons,/aria-pressed="true">欧氏距离/);
    const details=renderToStaticMarkup(createElement(ProfileDetails,{profile,metric:selected,onSelectMetric(){}}));
    assert.match(details,/aria-label="距离指标".*aria-pressed="true">欧氏距离.*<section aria-label="欧氏距离">.*类间中心距离.*Top 差异波段/s);
    const plain=renderToStaticMarkup(createElement(ProfileDetails,{metric:'sam_deg',onSelectMetric(){},
      profile:{...profile,distances:{},distance_note:'暂无分类标签',top_bands:[],band_note:'无法计算 F 值'}}));
    assert.match(plain,/暂无分类标签.*无法计算 F 值/s);
    assert.doesNotMatch(plain,/距离指标|类内样本到本类中心的距离|类间中心距离|Top 差异波段/);
    const pair={first:'PE',second:'PET',before_distance:4,after_distance:5,before_ratio:1.6,after_ratio:2,delta_ratio:.4,relative_change:.25};
    const metric={before_closest:stat.closest,after_closest:{...stat.closest,ratio:2},pairs:[pair],
      mean_separability_before:1.6,mean_separability_after:2,delta_mean_separability:.4};
    const comparison={available:true,pipeline_label:'PCA (2 分量)',training_only_note:'仅在训练侧拟合',
      output_feature_count:2,output_axis_kind:'component',output_wavelength_range_nm:null,metrics:{sam_deg:metric},
      processed:{...profile,top_bands:[{band:2,position:2,score:99}]}};
    const show=(view,c=comparison)=>renderToStaticMarkup(createElement(ProfileDetails,{
      profile:{...profile,preprocessing_comparison:c},view,metric:'sam_deg',onView(){},onSelectMetric(){}}));
    assert.match(show(),/PCA.*仅在训练侧拟合.*aria-pressed="true">前后对比.*平均可分性 S.*1.6.*成对可分性对照.*处理后距离/s);
    assert.match(show('processed'),/aria-pressed="true">预处理后.*类间中心距离.*Top 差异分量.*特征 2 · F 99/s);
    assert.doesNotMatch(show('processed'),/1,100 nm|成对可分性对照/);
    assert.match(show('raw'),/aria-pressed="true">原始输入.*Top 差异波段.*1,100 nm/s);
    for (const view of ['compare','raw','processed']) {
      const html=renderToStaticMarkup(createElement(ProfileDetails,{
        profile:{...profile,preprocessing_comparison:comparison},view,metric:'cosine',onSelectMetric(){}}));
      assert.match(html,/方向距离单位/);
      if (view==='compare') assert.match(html,/disabled="" aria-pressed="false">余弦距离.*成对可分性对照/s);
      else assert.match(html,/aria-pressed="true">余弦距离.*类间中心距离/s);
    }
    const {bandAction}=await vite.ssrLoadModule('/src/components/assistant/BandReuse.tsx');
    assert.deepEqual(bandAction([1200,1100],'diff_bands'),{
      kind:'apply_explicit_bands',source_label:'diff_bands',wavelengths_nm:[1200,1100],tolerance_nm:1});
    const ranked=Array.from({length:32},(_,i)=>({band:i+1,position:1100+i,score:50-i}));
    const reuse=(view,range)=>renderToStaticMarkup(createElement(ProfileDetails,{
      profile:{...profile,top_bands:ranked,wavelength_range_nm:range,preprocessing_comparison:{
        ...comparison,output_wavelength_range_nm:range,processed:{...profile,top_bands:ranked}}},
      view,metric:'sam_deg',onAction(){}}));
    const raw=reuse('raw',[1100,1131]);
    assert.match(raw,/展开其余排名（共 32 个）.*取前 .*min="2" max="32".*用前 8 个差异波段建方案/s);
    assert.equal(raw.split('展开其余排名')[0].match(/ · F /g).length,15);
    assert.doesNotMatch(reuse('raw',null),/差异波段建方案/);
    assert.doesNotMatch(reuse('processed',null),/差异波段建方案/);
    assert.doesNotMatch(reuse('processed',[1100,1131]),/差异波段建方案/);
    const degraded=show('compare',{available:false,pipeline_label:'SNV',reason:'零方差光谱'});
    assert.match(degraded,/draft-unapplied.*SNV.*零方差光谱.*类间中心距离/s);
    assert.doesNotMatch(degraded,/体检视角|成对可分性对照/);
    assert.match(renderToStaticMarkup(createElement(Card,{sessionId:'one',profileId:'another',enabled:true})),/正在读取体检结果/);
  } finally {await vite.close();}
});
