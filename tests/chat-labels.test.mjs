import assert from 'node:assert/strict';
import test from 'node:test';
import { parseLabelNames, createLabelsCommand, labelCommandText } from '../src/components/assistant/label-names.ts';

test('chat forms parse names, preserve names with spaces, and send a batch-bound command', () => {
  const names = parseLabelNames('PE、PET，PP; PE\n"hard plastic"');
  assert.deepEqual(names, ['PE', 'PET', 'PP', 'hard plastic']);
  const id = '10000000-0000-4000-8000-000000000001';
  const command = createLabelsCommand(id, 'PE、PET、PP');
  assert.equal(command, `创建导入标签 ${id} ["PE","PET","PP"]`);
  assert.equal(labelCommandText(command), '创建标签：PE、PET、PP');
  assert.equal(labelCommandText('你好'), '你好');
  assert.equal(labelCommandText(`创建导入标签 ${id} invalid`), `创建导入标签 ${id} invalid`);
});

test('invalid names cannot be submitted by the form', () => {
  for (const input of ['', '、，;\n', 'x'.repeat(101), 'bad\tname', Array(101).fill('PE').join(',')])
    assert.throws(() => parseLabelNames(input));
});


test('label rows support add, paste and remove while slash splitting is explicit', async () => {
  const {replaceLabelRows, splitLabelInput, slashLabelParts}=await import('../src/components/assistant/label-names.ts');
  const {actionLabel}=await import('../src/components/assistant/ui-actions.ts');
  const pasted=splitLabelInput('PE、PA/PE, PET，PP; ABS； PC\nPVC');
  assert.deepEqual(pasted, ['PE','PA/PE','PET','PP','ABS','PC','PVC']);
  const rows=replaceLabelRows([''],0,1,pasted);
  assert.deepEqual(replaceLabelRows(rows,2,0,['']), ['PE','PA/PE','','PET','PP','ABS','PC','PVC']);
  assert.deepEqual(replaceLabelRows(rows,3,1,[]), ['PE','PA/PE','PET','ABS','PC','PVC']);
  assert.deepEqual(replaceLabelRows(rows,1,1,slashLabelParts(rows[1])), ['PE','PA','PE','PET','PP','ABS','PC','PVC']);
  assert.equal(actionLabel({kind:'intake_create_labels',names:rows}), '创建标签：PE、PA/PE、PET、PP、ABS、PC、PVC');
  assert.match(actionLabel({kind:'intake_create_labels',names:Array.from({length:11}, (_,i)=>'L'+i)}), /L9 等 11 个$/);
});
