import assert from 'node:assert/strict';
import test from 'node:test';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {createServer} from 'vite';
import {formatDroppedPaths, isDropInside, MAX_DROPPED_PATHS, sanitizeDroppedPaths} from '../src/components/assistant/chat-drop.ts';

test('drop sanitization preserves order and counts invalid and excess paths separately', () => {
  const paths = Array.from({length: 22}, (_, i) => '批次 ' + i + '.csv');
  const raw = ['  ' + paths[0] + ' ', '', 'a"b', 'a\nb', '\rc', ...paths, paths[21]];
  assert.equal(MAX_DROPPED_PATHS, 20);
  assert.deepEqual(sanitizeDroppedPaths(raw), {paths: paths.slice(0, 20), rejected: 4, truncated: 2});
});

test('extensions format an empty draft while nonempty text only gets quoted paths appended', () => {
  const csv = 'D:\\中文 目录\\光谱.CSV', csv2 = 'D:\\B.csv';
  const npz = 'D:\\A.NpZ', npz2 = 'D:\\B.npz';
  const mat = 'D:\\样品.MAT';
  const hdr = 'D:\\A.HDR', spe = 'D:\\黄芪.SPE', dir = 'D:\\项目.v2\\批次 1', json = 'D:\\A.json';
  for (const [input, paths, output] of [
    ['', [csv], '导入并检查 CSV "' + csv + '"'],
    ['  ', [csv, csv2], '导入并检查 CSV "' + csv + '" "' + csv2 + '"'],
    ['', [npz], '检查光谱文件 "' + npz + '"'],
    ['', [npz, npz2], '检查光谱文件 "' + npz + '" "' + npz2 + '"'],
    ['', [mat], '检查光谱文件 "' + mat + '"'],
    ['', [npz, mat], '检查光谱文件 "' + npz + '" "' + mat + '"'],
    ['', [hdr], '导入路径 "' + hdr + '" 下的数据'],
    ['', [spe], '导入路径 "' + spe + '" 下的数据'],
    ['', [dir], '导入路径 "' + dir + '" 下的数据'],
    ['', [json], '"' + json + '"'],
    ['', [csv, npz], '"' + csv + '" "' + npz + '"'],
    ['', [hdr, dir], '"' + hdr + '" "' + dir + '"'],
    ['  指定数据\n保持顺序  ', [csv, json], '指定数据\n保持顺序 "' + csv + '" "' + json + '"'],
    [' 原文 ', [], ' 原文 '],
  ]) assert.equal(formatDroppedPaths(input, paths), output);
});

test('drop hit testing uses physical pixels and includes the chat edges', () => {
  const rect = {left: 40, top: 20, right: 300, bottom: 180};
  for (const scale of [1, 1.5, 2]) {
    for (const [x, y, inside] of [[40,20,true], [300,180,true], [160,90,true], [39,90,false], [41,181,false], [301,20,false]]) {
      assert.equal(isDropInside({x:x*scale, y:y*scale}, rect, scale), inside);
    }
  }
  for (const scale of [0,-1,Infinity,NaN]) assert.ok(isDropInside({x:300,y:180}, rect, scale));
});

test('welcome offers multi-format file selection and describes dropping paths into chat', async () => {
  const vite = await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
  try {
    const {default: Welcome} = await vite.ssrLoadModule('/src/components/assistant/ProjectWelcome.tsx');
    const session = {projectId:'one',records:[],projects:[{id:'one',name:'测试项目'}],canSend:true,state:{pending:null}};
    const html = renderToStaticMarkup(createElement(Welcome,{session,onImportFile(){}}));
    assert.match(html,/选择文件导入（ENVI \/ CSV \/ NPZ \/ MAT）/);
    assert.match(html,/CSV \/ ENVI \/ NPZ \/ MAT 文件或目录拖入对话区，核对路径后点击发送/);
  } finally { await vite.close(); }
});

import {mergeAttachments,composeOutgoingMessage,extractDisplayAttachments} from '../src/components/assistant/chat-drop.ts';

test('multiple attachment sources share limits, deletion and quoted display',()=>{
  const first=mergeAttachments([],['D:\\one file.csv','d:/one file.csv','bad\npath']);
  assert.equal(first.rejected,1);
  assert.equal(first.attachments.length,1);
  assert.equal(composeOutgoingMessage('',first.attachments),'导入并检查 CSV "D:\\one file.csv"');
  const more=mergeAttachments(first.attachments,Array.from({length:21},(_,i)=>'D:/'+i+'.mat'));
  assert.equal(more.truncated,2);
  const remaining=more.attachments.filter(a=>a.kind!=='csv');
  assert.equal(remaining.length,19);
  assert.match(composeOutgoingMessage('',remaining),/^检查光谱文件 /);
  const items=mergeAttachments([],['D:/A.hdr','D:/B.spe','\\\\server\\share\\数据.npz','D:/dir','D:/a.json']).attachments;
  assert.deepEqual(items.map(i=>i.kind),['envi','envi','npz','dir','file']);
  assert.deepEqual(extractDisplayAttachments(composeOutgoingMessage('使用 "PE"',items)),{text:'使用 "PE"',attachments:items});
  assert.equal(composeOutgoingMessage('',mergeAttachments([],['D:/v.2'],true).attachments),'导入路径 "D:/v.2" 下的数据');
});
