import { invoke } from '@tauri-apps/api/core';
import type { SamView } from './types.ts';

export type Instance = {region_id:string; name:string; label_id:string; pixels:number; origin:string;
  object_id:string; batch:string; purpose:string; allowed:boolean};
export type Sample = {cube:string; name:string; issue?:string; negative:boolean; regions:Instance[]; version?:string};
export type Target = {cube:string; complete:boolean; instances:string[]; unknown:string[]; seconds?:number;
  objects:Record<string,string>; batches:Record<string,string>};
export type Search = {view:SamView; revision:0;
  edge_trim_radius:number; min_pixels:number; points_per_side:number};
export type Scope = {targets:Target[]; selected:string[]; grouping:'object'|'batch';
  purpose:'validation'|'test'; cross_acquisition?:boolean; standard_id?:string; search:Search};
type GroupCounts = {object_id:number;batch:number};
export type Basis = {images:Sample[]; groups?:GroupCounts; scope:Scope; group_missing:boolean; labels:Record<string,string>;
  methods:Record<string,{labels:string[];name?:string;limitation?:string;groups?:GroupCounts;
    params?:{algorithm?:string}; source?:{algorithm?:string;alignment?:string;metadata?:{version?:string}};
    transform?:{excluded?:number[];trim_reason?:string};
    examples?:{key:string;image:string;region_id?:string;label_id:string;object_id:string;batch:string}[]}>;
  segmentation:{generator:string;weights:string}};
export type Preview = {token:string;basis:Basis};
type Counts = Record<string,number>;
type Method = {counts:Counts; classes:{label:string;tp:number;predicted:number;actual:number}[];
  confusion:{truth:string|null;guess:string|null;count:number}[]};
type Finding = {candidate:number|null; box:number[]; issues:string[]; region?:string;label?:string;iou?:number};
type Detail = {cube:string;rows:Finding[];boxes:number[][];shape:number[];status:string;error?:string;
  methods:Record<string,{matches:{region:string;issues:string[]}[];
    predictions:{label_id:string|null;agreement?:number;reason:string;risk:string}[]}>};
export type Report = {run:string; limitations:string[]; status:string;message?:string; processed:number;total:number;created:string;
  history:{run:string;created:string;status:string}[];basis:Basis;index:number;
  summary:{geometry:Counts;methods:Record<string,Method>;effort:Counts;excluded_images:number};
  images:{cube:string;issues:string[];status:string;error?:string;count?:number}[]; detail:Detail|null};
type Body = {action:'catalog';cubes:string[]}|{action:'preview';scope:Scope}|
  {action:'start';scope:Scope;token:string}|{action:'cancel';run:string}|
  {action:'read';run?:string;index?:number}|{action:'locate';run:string;index:number};
export function evaluationClient(send = invoke) {
  function call<T>(id:string, body:Body) {
    return send<T>('annotations_forward',{request:{op:'auto_evaluation',id,body}});
  }
  return {
    catalog:(id:string,cubes:string[])=>call<{images:Sample[]}>(id,{action:'catalog',cubes}),
    preview:(id:string,scope:Scope)=>call<Preview>(id,{action:'preview',scope}),
    start:(id:string,scope:Scope,token:string)=>call<{run:string}>(id,{action:'start',scope,token}),
    cancel:(id:string,run:string)=>call(id,{action:'cancel',run}),
    read:(id:string,run?:string,index=0)=>call<Report|{status:'empty'}>(id,{action:'read',run,index}),
    locate:(id:string,run:string,index:number)=>call<{cube:string;png_base64:string}>(id,{action:'locate',run,index}),
  };
}
export const evaluation = evaluationClient();
export const ratio = (n=0,d=0) => d ? `${n}/${d} · ${(100*n/d).toFixed(1)}%` : '无法计算（0/0）';
export const methodNames:Record<string,string> = {archive:'归档像素投票',project:'项目参考谱',external:'外部标准谱'};
export const reasons:Record<string,string> = {miss:'漏检',zero:'零候选',merge:'粘连',split:'过分割',extra:'多检',
  unmarked:'未标注或排除',background:'背景误检',wrong:'错分',high_vote:'高票错分',reject:'已知类拒判',
  unknown_accept:'未知误接收',unknown_reject:'未知拒判'};
