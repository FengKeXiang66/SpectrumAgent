import {fieldValues,schemaValues,type PromptSchema} from './operator-prompt-types';
import type {Entry,Variant} from './sidebar-catalog';
import {validateClassification,type ExperimentStep} from './preprocessing-form';
import type {JsonValue} from '../preprocess/operator-action-types';

export type Field=PromptSchema & {minimum?:number;maximum?:number;exclusiveMinimum?:number;exclusiveMaximum?:number;minItems?:number;maxItems?:number;items?:Field};
export type Values=Record<string,JsonValue>;
export function editable(v:Variant){
  return !!v.destination && v.implementation_version==='1' && (
    v.path==='preprocess.image_run' && ['snv','sg_smooth','sg_derivative'].some(op=>v.adapter===v.path+'.'+op) ||
    v.path==='experiments.pipeline' && ['snv','savgol'].some(op=>v.adapter===v.path+'.'+op));
}
export function configurable(item:Entry){
  if(item.id==='page.results')return true;
  return 'variants' in item?item.variants.some(editable):!!item.task&&item.version===1&&!!item.schema;
}
function valid(field:Field,value:unknown):boolean{
  if(field.anyOf)return field.anyOf.some(f=>valid(f,value));
  if('const' in field)return value===field.const;
  if(field.enum)return field.enum.includes(value);
  switch(field.type){
    case 'null':return value===null;
    case 'boolean':return typeof value==='boolean';
    case 'array':return Array.isArray(value)&&value.length>=(field.minItems??0)&&value.length<=(field.maxItems??0)
      &&!!field.items&&value.every(v=>valid(field.items!,v));
    case 'integer':case 'number':
      return typeof value==='number'&&Number.isFinite(value)&&(field.type!=='integer'||Number.isSafeInteger(value))
        &&value>=(field.minimum??-Infinity)&&value<=(field.maximum??Infinity)
        &&value>(field.exclusiveMinimum??-Infinity)&&value<(field.exclusiveMaximum??Infinity);
    default:return false; // No free text, paths, objects or raw spectra in the composer.
  }
}
export function choices(field:Field){
  if(field.enum)return field.enum;
  if(field.type==='boolean')return [true,false];
  if(field.anyOf?.every(f=>'const' in f||f.type==='null'))return field.anyOf.map(f=>f.const??null);
}
export function parameters(schema:PromptSchema,selector:Record<string,unknown>,edits:Record<string,string>){
  const defaults=schemaValues(schema,selector);
  const fields={...defaults};
  for(const [name,f] of Object.entries(schema.properties??{})){
    if(!(name in selector)&&!('const' in f)&&Object.hasOwn(edits,name)){
      let value=edits[name].trim();
      if(f.anyOf?.some(p=>p.type==='null')&&!value)value='null';
      if(f.anyOf?.some(p=>p.enum?.includes(value)))value=JSON.stringify(value);
      fields[name]=value;
    }
  }
  let values:Values={};
  let error='';
  for(const [key,field] of Object.entries(schema.properties??{})){
    try{
      if(!fields[key]||!valid(field,JSON.parse(fields[key])))throw Error();
    }catch{error='请核对 '+key+' 的必填值、格式和范围。';break;}
  }
  if(!error){
    values=fieldValues(fields) as Values;
    try{
      if(values.op==='savgol'||values.op==='snv')validateClassification([values as ExperimentStep]);
      else if('window' in values&&(Number(values.window)%2!==1||Number(values.window)<=Number(values.polyorder)))
        error='窗口须为正奇数，且大于多项式阶数。';
      if(values.kind==='cnn1d'&&Array.isArray(values.kernel_sizes)&&Array.isArray(values.conv_channels)&&
          (values.kernel_sizes.length!==values.conv_channels.length||values.kernel_sizes.some(k=>Number(k)%2!==1)))
        error='卷积核宽须为奇数，通道与核宽数量须一致。';
    }catch(e){error=(e as Error).message;}
  }
  return {fields,values,error,defaults};
}
