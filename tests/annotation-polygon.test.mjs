import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import ts from 'typescript';
import {polygonClick, polygonStartHit} from '../src/components/annotation/canvas/polygon.ts';
import {boxFromPoints, freehandGeometry, imagePoint, rectangle, fitViewport, layoutViewport, zoomAt} from '../src/components/annotation/canvas/viewport.ts';
import {blockAction, isBlockClick} from '../src/components/annotation/canvas/segments.ts';
import {boxRegion, pointRegion} from '../src/components/annotation/display/display.ts';
import {EraserStroke} from '../src/components/annotation/canvas/eraser.ts';

const triangle=[[10,10],[10,40],[40,40]];
const view={scale:4,x:20,y:10};

test('closing snaps to the start without appending or changing source vertices',()=>{
  const result=polygonClick(triangle,{x:65,y:55},view,100,100);
  assert.equal(result.kind,'close');assert.deepEqual(result.vertices,triangle);
  assert.notEqual(result.vertices,triangle);assert.notEqual(result.vertices[0],triangle[0]);
  assert.equal(polygonClick(triangle.slice(0,2),{x:62,y:52},view,100,100).kind,'ignore');
  assert.equal(polygonStartHit([[10,10],[20,20],[30,30]],{x:62,y:52},view),false);
});

test('closure tolerance stays ten screen pixels at different zoom levels',()=>{
  for(const [scale,x,y] of [[.25,22.625,12.625],[1,30.5,20.5],[4,62,52]]){
    const viewport={scale,x:20,y:10};
    assert.equal(polygonStartHit(triangle,{x:x+9,y},viewport),true);
    assert.equal(polygonStartHit(triangle,{x:x+11,y},viewport),false);
  }
});

test('new points preserve row/column coordinates; duplicate and outside points are ignored',()=>{
  assert.deepEqual(polygonClick([],{x:62,y:52},view,100,100),{kind:'append',vertices:[[10,10]]});
  assert.equal(polygonClick([[10,10]],{x:62,y:52},view,100,100).kind,'ignore');
  assert.equal(polygonClick([],{x:19,y:20},view,100,100).kind,'ignore');
  assert.equal(polygonClick([[0,0],[0,20],[20,20]],{x:19,y:11},view,100,100).kind,'close');
});

const source=ts.createSourceFile('AnnotationCanvas.tsx',readFileSync(new URL(
  '../src/components/annotation/canvas/AnnotationCanvas.tsx',import.meta.url),'utf8'),ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
function find(predicate){
  let found;function visit(node){if(found)return;if(predicate(node))found=node;else ts.forEachChild(node,visit);}
  visit(source);assert.ok(found,'Production canvas callback not found');return found;
}
const pointerNames=['onPointerDown','onPointerMove','onPointerUp','onPointerCancel'];
const callbacks=pointerNames.map(name=>`const ${name}=${find(node=>ts.isJsxAttribute(node)&&node.name.text===name)
  .initializer.expression.getText(source)};`).join('\n');
const compiled=ts.transpileModule(callbacks,{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None}}).outputText;

// Execute actual pointer handlers; this harness supplies state and DOM boundaries only.
function canvas({tool='polygon',inspection='edit',samMode=false,candidatePick=false,direct=false,view={scale:1,x:0,y:0}}={}){
  return new Function('helpers','initialTool','inspection','samMode','candidatePick','direct','viewport',`
    const {imagePoint,polygonStartHit,polygonClick,isBlockClick,blockAction,rectangle,freehandGeometry,pointRegion,boxRegion,EraserStroke}=helpers;
    const tool=initialTool,lines=100,samples=100,panHeld=false,prompt='point';
    const erasing=tool==='erase'&&inspection==='edit',eraseVisible=true,combined=true,pendingErase=null,setPendingErase=()=>{};
    const polygonDrawing=tool==='polygon'&&inspection==='edit';let polygon=[],disabled=false,points=[],cursorUpdates=0;
    const events=[],drag={current:null},decoded=null;
    const regionHit=point=>point[1]===20;
    const props={onRegionClick:direct?(point,remove)=>events.push(['region',point,remove]):undefined,inspection,samMode,candidatePick,blockClicksEnabled:false,brushPrompt:false,eraseRadius:0,
      onCandidatePick:point=>events.push(['pick',point]),
      onGeometry:value=>events.push(['geometry',value]),onErase:async value=>{events.push(['erase',value]);return true;},
      onSpectrum:value=>events.push(['spectrum',value]),onSeed:(...args)=>events.push(['seed',...args])};
    const setPoints=value=>{points=value;},setPolygon=value=>{polygon=typeof value==='function'?value(polygon):value;};
    const setPointer=()=>{},setCursorPosition=()=>{cursorUpdates++;},setViewport=()=>{},setError=value=>{if(value)events.push(['error',value]);};
    const location=event=>({x:event.clientX,y:event.clientY});
    const target={setPointerCapture(){},hasPointerCapture(){return false;},releasePointerCapture(){}};
    ${compiled}
    const event=(x,y,button=0)=>({clientX:x,clientY:y,button,shiftKey:false,pointerId:1,isPrimary:true,currentTarget:target});
    return {events,down:(x,y,button)=>onPointerDown(event(x,y,button)),move:(x,y)=>onPointerMove(event(x,y)),
      up:(x,y)=>onPointerUp(event(x,y)),cancel:onPointerCancel,
      click(x,y,button=0){onPointerDown(event(x,y,button));onPointerUp(event(x,y,button));},
      disable(){disabled=true;},get vertices(){return polygon;},get cursorUpdates(){return cursorUpdates;}};
  `)({imagePoint,polygonStartHit,polygonClick,isBlockClick,blockAction,rectangle,freehandGeometry,pointRegion,boxRegion,EraserStroke},tool,inspection,samMode,candidatePick,direct,view);
}

test('direct editing only adds on blank pixels and removes on labeled pixels',()=>{
  const ui=canvas({tool:'diffuse',direct:true});
  for(const x of [10,20]) for(const button of [0,2]) ui.click(x,12,button);
  ui.down(20,12,2);ui.move(40,50);ui.up(40,50);
  ui.disable();ui.click(20,12,2);
  assert.deepEqual(ui.events,[['region',[12,10],false],['region',[12,20],true]]);
  const spectrum=canvas({tool:'diffuse',direct:true,inspection:'point'});
  spectrum.click(10,12);
  assert.equal(spectrum.events[0][0],'spectrum');
});

test('band selection picks on click, drags pan and spectrum stays read-only',()=>{
  const ui=canvas({tool:'diffuse',candidatePick:true});ui.click(10.5,20.5);
  ui.down(10,20);ui.move(40,50);ui.up(40,50);
  assert.deepEqual(ui.events,[['pick',[20,10]]]);
  const spectrum=canvas({tool:'diffuse',candidatePick:true,inspection:'point'});spectrum.click(10.5,20.5);
  assert.deepEqual(spectrum.events,[['spectrum',{l0:20,l1:21,s0:10,s1:11}]]);
});

test('actual canvas closes with one start click and emits geometry exactly once',()=>{
  const ui=canvas();ui.click(10.5,10.5);ui.click(40.5,10.5);ui.click(40.5,40.5);
  assert.deepEqual(ui.vertices,triangle);assert.deepEqual(ui.events,[]);
  ui.click(12,12);
  assert.deepEqual(ui.events,[['geometry',{polygon:triangle}]]);assert.deepEqual(ui.vertices,[]);
  assert.equal(source.text.includes('完成多边形'),false);
});

test('actual canvas can close a boundary vertex from outside the image',()=>{
  const ui=canvas();ui.click(.5,.5);ui.click(30.5,.5);ui.click(30.5,30.5);ui.click(-2,.5);
  assert.deepEqual(ui.events,[['geometry',{polygon:[[0,0],[0,30],[30,30]]}]]);
});

test('dragging, panning, right clicking, cancellation and a disabled release add no vertices',()=>{
  const ui=canvas();ui.down(20,20);ui.move(40,40);ui.up(40,40);
  ui.down(10,10,1);ui.move(30,30);ui.up(30,30);ui.click(10,10,2);
  ui.down(20,20);ui.cancel();ui.up(20,20);
  ui.down(20,20);ui.disable();ui.up(20,20);
  assert.deepEqual(ui.vertices,[]);assert.deepEqual(ui.events,[]);
});

test('freehand, eraser, read-only spectrum and SAM exclusion retain their pointer behavior',()=>{
  const brush=canvas({tool:'brush'});brush.down(1.5,2.5);brush.move(2.5,4.5);brush.move(5.5,6.5);brush.up(5.5,6.5);
  assert.deepEqual(brush.events,[['geometry',{polygon:[[2,1],[4,2],[6,5]]}]]);
  const eraser=canvas({tool:'erase'});eraser.down(1.5,2.5);eraser.move(5.5,6.5);eraser.up(5.5,6.5);
  assert.deepEqual(eraser.events,[['erase',[[2,1,1],[3,2,1],[4,3,1],[5,4,1],[6,5,1]]]]);
  const spectrum=canvas({inspection:'point'});spectrum.click(1.5,2.5);
  assert.deepEqual(spectrum.events,[['spectrum',{l0:2,l1:3,s0:1,s1:2}]]);
  const sam=canvas({tool:'diffuse',samMode:true});sam.click(1.5,2.5,2);
  assert.deepEqual(sam.events,[['seed',{point:[2,1]},true]]);
  for(const ui of [brush,eraser,spectrum,sam])assert.equal(ui.cursorUpdates,0);
});

test('eraser keeps curved strokes open, commits once and cancels cleanly',()=>{
  const ui=canvas({tool:'erase'});
  ui.down(1,1);ui.move(5,1);ui.move(5,3);ui.move(1,3);
  assert.deepEqual(ui.events,[]);
  ui.up(1,3);
  assert.deepEqual(ui.events,[['erase',[[1,1,5],[2,5,1],[3,1,5]]]]);
  ui.down(4,4);ui.move(6,6);ui.cancel();ui.up(8,8);
  assert.equal(ui.events.length,1);
});

test('round eraser clips at edges and never bridges a trip outside the image',()=>{
  const stroke=new EraserStroke(2,20,20);
  stroke.extend([0,0]);stroke.extend(null);stroke.extend([10,10]);stroke.extend([10,10]);
  assert.deepEqual(stroke.runs(),[[0,0,3],[1,0,2],[2,0,1],[8,10,1],[9,9,3],[10,8,5],[11,9,3],[12,10,1]]);
});

test('production drawing uses filled, fixed-screen-size vertex handles and a highlighted start',()=>{
  const render=find(node=>ts.isCallExpression(node)&&node.expression.getText(source)==='useEffect'
    &&node.arguments[0].getText(source).includes('ctx.setTransform')).arguments[0].getText(source);
  const drawing=ts.transpileModule(`const draw=${render};draw();`,{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.None}}).outputText;
  for(const scale of [1,4]){
    const arcs=[],fills=[],target={arc:(...args)=>arcs.push(args),fill(){fills.push(this.fillStyle);}};
    const context=new Proxy(target,{get:(object,key)=>key in object?object[key]:()=>{}});
    new Function('context','polygon','viewport',`
      const canvas={current:{getContext:()=>context}},window={devicePixelRatio:2},size={width:500,height:500};
      const baseImage=null,base=null,frames=[],visible={},lines=100,samples=100,props={draft:null},points=[],tool='polygon',prompt='point';
      const mappedBase={},hoverFrame=null,pendingFrame=null,polygonDrawing=true,closingPolygon=true,erasing=false;
      const cursorPosition={x:0,y:0},panHeld=false,drag={current:null},POLYGON_VERTEX_RADIUS=5;
      const setError=()=>{};${drawing}
    `)(context,triangle,{scale,x:20,y:10});
    assert.equal(arcs.length,3);assert.equal(arcs[0][2],7);assert.equal(arcs[1][2],5);
    assert.deepEqual(fills,['#4ade80','#38bdf8','#38bdf8']);
  }
});

const normal={width:600,height:400,lines:100,samples:100,adjusting:false,overview:false};
const active={...normal,adjusting:true,target:'A'};
const bounds=[15,60,35,80];
const fit=fitViewport(600,400,100,100);
const focus=layoutViewport(fit,normal,active,bounds);

test('only adjustment focuses an object, overview and exit restore fit',()=>{
  assert.deepEqual(layoutViewport(view,null,normal,bounds),fit);
  assert.ok(focus.scale>fit.scale);
  assert.deepEqual(imagePoint(300,200,focus,100,100),[25,70]);
  const other=layoutViewport(focus,active,{...active,target:'B'},[4,1,16,19]);
  assert.deepEqual(imagePoint(300,200,other,100,100),[10,10]);
  assert.deepEqual(layoutViewport(focus,active,normal),fit);
  assert.deepEqual(layoutViewport(focus,active,{...active,overview:true}),fit);
  assert.deepEqual(layoutViewport(fit,normal,{...active,target:undefined}),fit);
});

test('tool resize and refreshed previews preserve panned centre and zoom',()=>{
  const shifted=zoomAt(focus,244,160,1.25);
  const next={...active,width:518,height:332};
  const smaller=layoutViewport(shifted,active,next);
  assert.equal(smaller.scale,shifted.scale);
  assert.deepEqual(imagePoint(259,166,smaller,100,100),imagePoint(300,200,shifted,100,100));
  assert.deepEqual(layoutViewport(smaller,next,next,[...bounds]),smaller);
  assert.deepEqual(layoutViewport(smaller,next,active,bounds),shifted);
});

test('point, polygon, brush and erase events map to source pixels under object zoom',()=>{
  const view=zoomAt(focus,300,200,1.25);
  const xy=([row,col])=>[view.x+(col+.5)*view.scale,view.y+(row+.5)*view.scale];
  const points=[[20,64],[20,74],[30,74]];
  const sam=canvas({tool:'diffuse',samMode:true,view});sam.click(...xy(points[0]));
  assert.deepEqual(sam.events,[['seed',{point:points[0]},false,false]]);
  const polygon=canvas({view});
  for(const pt of [...points,points[0]])polygon.click(...xy(pt));
  assert.deepEqual(polygon.events,[['geometry',{polygon:points}]]);
  const brush=canvas({tool:'brush',view});
  brush.down(...xy(points[0]));brush.move(...xy(points[1]));brush.move(...xy(points[2]));brush.up(...xy(points[2]));
  assert.deepEqual(brush.events,polygon.events);
  const eraser=canvas({tool:'erase',view});
  eraser.down(...xy(points[0]));eraser.move(...xy(points[2]));eraser.up(...xy(points[2]));
  assert.deepEqual(eraser.events,[['erase',Array.from({length:11},(_,i)=>[20+i,64+i,1])]]);
});
