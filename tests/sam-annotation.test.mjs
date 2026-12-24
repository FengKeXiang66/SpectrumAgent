import test from 'node:test';
import assert from 'node:assert/strict';
import { candidateKey, recoverSelection, selectedCandidate, workingView } from '../src/components/annotation/working.ts';
import { workspaceContext } from '../src/components/assistant/api.ts';
import { selectWorkspace } from '../src/components/assistant/presentation.ts';
import { candidateWarnings } from '../src/components/annotation/candidateWarnings.ts';
import { edgeTrimPreferences, edgeTrimRadius, DEFAULT_EDGE_TRIM } from '../src/components/annotation/samEdgeTrim.ts';
import { annotationClient } from '../src/components/annotation/api.ts';

const cube = '10000000-0000-4000-8000-000000000001';
const view = 'v-' + '1'.repeat(64);
const candidate = n => ({ method: 'sam', candidate_ref: 'c-' + String(n).repeat(32), view_ref: view, revision: 0,
  pixel_count: 20, predicted_iou: .9, model_name: 'sam2.1_hiera_tiny', overlay: {}, group_ref: 'g-1' });

test('SAM alternatives have separate identities without superpixels', () => {
  const a = candidate(1), b = candidate(2);
  const working = { project_id: 'p', queue: [a,b], statistics: { n_pixels: 100 }, overlay: null, params: null, blocks: {}, superpixel_count: 0 };
  assert.notEqual(candidateKey(a), candidateKey(b));
  assert.equal(selectedCandidate(working, candidateKey(b)), b);
  assert.equal(recoverSelection(working, candidateKey(b)), candidateKey(b));
  assert.equal(workingView(working).queue[1].view_ref, view);
});

test('workspace carries only explicit SAM references and drops old image selection', () => {
  const input = { cube_id: cube, candidate_ref: candidate(1).candidate_ref, view_ref: view, annotation_method: 'sam', mask: [1,2,3] };
  assert.deepEqual(workspaceContext(input), { canvas_detached: true, cube_id: cube, candidate_ref: input.candidate_ref, view_ref: view, annotation_method: 'sam' });
  const nextCube = '20000000-0000-4000-8000-000000000002';
  assert.deepEqual(selectWorkspace(input, { cube_id: nextCube }), { cube_id: nextCube });
});

test('SAM review hints flag islands, broad masks and low scores without hiding alternatives', () => {
  assert.deepEqual(candidateWarnings(candidate(1)), []); // Legacy persisted response.
  assert.deepEqual(candidateWarnings({ ...candidate(1), component_count: 1, image_fraction: .1 }), []);
  const warnings = candidateWarnings({ ...candidate(2), component_count: 7, image_fraction: .765, predicted_iou: .7 });
  assert.equal(warnings.length, 3);
  assert.match(warnings.join(' '), /7 个不连通区域/);
  assert.match(warnings.join(' '), /背景/);
});

test('SAM trim is enabled conservatively and corrupt preferences cannot choose invalid widths', () => {
  for (const value of [null, {enabled:true,radius:0}, {enabled:true,radius:11}, {enabled:true,radius:1.5}, {enabled:'false',radius:2}]) {
    assert.deepEqual(edgeTrimPreferences(value), DEFAULT_EDGE_TRIM);
  }
  assert.deepEqual(edgeTrimPreferences({enabled:false,radius:3}), {enabled:false,radius:3});
  assert.equal(edgeTrimRadius({enabled:false,radius:3}), 0);
  assert.equal(edgeTrimRadius({enabled:true,radius:3}), 3);
});

test('SAM trim uses a fixed IPC action and explicit raw-restoration radius', async () => {
  const sent=[];
  const api=annotationClient(async(command,args)=>{sent.push({command,...args});return {};});
  await api.samPredict(cube,{view_ref:view,revision:0,prompt:{points:[[4,7]],point_labels:[1]},edge_trim_radius:2});
  await api.samTrim(cube,{candidate_ref:candidate(1).candidate_ref,revision:0,radius:0});
  assert.equal(sent[0].request.body.edge_trim_radius,2);
  assert.deepEqual(sent[1],{command:'annotations_forward',request:{op:'sam_trim',id:cube,
    body:{candidate_ref:candidate(1).candidate_ref,revision:0,radius:0}}});
});

test('SAM trim warnings distinguish empty candidates and excessive removal', () => {
  const trimmed={...candidate(1),edge_trim:{radius:2,original_pixels:100,retained_pixels:20,removed_pixels:80}};
  assert.match(candidateWarnings(trimmed).join(' '),/25%/);
  assert.match(candidateWarnings({...trimmed,pixel_count:0}).join(' '),/关闭自动去边/);
});
