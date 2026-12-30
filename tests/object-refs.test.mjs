import test from 'node:test';
import assert from 'node:assert/strict';
import {insertObject,occurrences,pinsFor,resolveMentions,withoutObject} from '../src/components/assistant/object-refs.ts';

const model={alias:'模型1',kind:'model',id:'a',version:'aa'};
const images={alias:'影像组3',kind:'group',id:'b',version:'bb'};

test('caret insertion preserves text and Python code point offsets',()=>{
 const {text,caret}=insertObject('🔎用处理 @影像组3',model,3,3);
 assert.equal(text,'🔎用@模型1 处理 @影像组3');
 assert.equal(text.slice(caret),'处理 @影像组3');
 assert.deepEqual(pinsFor(text,[images,model]),[{...model,position:2},{...images,position:10}]);
 assert.equal(pinsFor(text,[model]),undefined);
 assert.deepEqual(pinsFor('@模型1，@模型1',[model]),[{...model,position:0},{...model,position:5}]);
});
test('does not capture mail or earlier scopes, does not remove longer aliases',()=>{
 assert.deepEqual(occurrences('abc@模型1.com @F1 @C1 D1 S1 I1'),[]);
 assert.equal(withoutObject('@模型10 和 @模型1','模型1'),'@模型10 和 ');
 assert.equal(insertObject('@模型1 @模',model,5,7).text,'@模型1 ');
 assert.equal(insertObject('A',model,1,1).text,'A @模型1 ');
});

test('mixed input keeps the picked version, resolves typed aliases exactly once and pins all positions',async()=>{
 const text='🔎 @模型1 @影像组3 和 @模型1 @F1 @C1 x@模型2.com';
 const requested=[];
 const rows=await resolveMentions(text,[images],async alias=>{
   requested.push(alias);return [model,{...model,alias:'模型10'}];
 });
 assert.deepEqual(requested,['模型1']);
 assert.deepEqual(pinsFor(text,rows),[{...model,position:2},{...images,position:7},{...model,position:15}]);
 await assert.rejects(resolveMentions(text,[images],async()=>[]));
});
