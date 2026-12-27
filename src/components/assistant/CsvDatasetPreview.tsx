export type DatasetView={metadata:{matrix:{shape:number[];precision:string};axis:{axis_kind:string;feature_count:number};missing:unknown;targets:{kind:string;missing_count:number;unit?:string|null;classes?:Record<string,string>};rows:{sample_ids?:Array<string|null>;source_ids?:string[];sample_mapping_status:string;batch_ids:(string|null)[]};csv:{feature_columns:string[]}};
 preview:{info:Record<string,string|number|null>;features:string[]}[]};
export function csvMissingSummary(missing:unknown):string {
 if(!missing||typeof missing!=='object')return '缺失与异常统计：待核对。';
 const stats=missing as {rows_with_missing?:number|null;all_missing_columns?:unknown[]|null;infinity_count?:number|null};
 const rows=stats.rows_with_missing, columns=Array.isArray(stats.all_missing_columns)?stats.all_missing_columns.length:null;
 const infinity=stats.infinity_count;
 if(rows===0&&columns===0&&infinity===0)return '缺失与异常统计：无缺失值（0 行缺失，0 列全缺失）';
 const count=(value:number|null|undefined)=>typeof value==='number'?value:'未知';
 return `缺失与异常统计：${count(rows)} 行缺失，${count(columns)} 列全缺失，${count(infinity)} 个无穷值`;
}

const primaryColumns=[['source_id','来源'],['y','目标（y）'],['region_id','区域']] as const;
const otherColumns=[['row_id','观测'],['sample_id','样品'],['batch_id','批次'],['group_id','分组'],['row','行'],['col','列']] as const;
export function CsvDatasetPreview({data,sourceNames}:{data:DatasetView;sourceNames:ReadonlyMap<string,string>}){
 const {targets,rows}=data.metadata;
 const distinct=(ids:Array<string|null>)=>new Set(ids.filter(Boolean)).size;
 function cell(info:DatasetView['preview'][number]['info'],key:string){
  const value=info[key];
  const identifier=typeof value==='string'&&(key==='source_id'||key==='row_id');
  const shown=identifier?(key==='source_id'?sourceNames.get(value)??value:value.length>10?value.slice(0,10)+'…':value):value;
  return <td key={key} title={identifier?value:undefined}>{shown??'未知／空'}</td>;
 }
 return <>
  <p>{targets?.kind==='regression'?'连续目标回归'+(targets.unit?' · '+targets.unit:'')
    :targets?.kind==='classification'?'分类 · '+Object.values(targets.classes??{}).join('、')
    :targets?.kind==='none'?'无目标值':'目标类型未记录'}
   {rows?.sample_ids&&' · '+distinct(rows.sample_ids)+' 个不同样品编号'}
   {rows?.source_ids&&' · '+distinct(rows.source_ids)+' 个来源'}</p>
  <p>{csvMissingSummary(data.metadata.missing)}</p>
  <details className="csv-missing-detail"><summary>查看原始缺失统计明细</summary><pre>{JSON.stringify(data.metadata.missing,null,2)}</pre></details>
  <div className="spectral-preview"><table><caption>实际重读前 {data.preview.length} 条观测（保留数值字符串）</caption>
   <thead><tr>{primaryColumns.map(([key,label])=><th key={key}>{label}</th>)}
    {data.metadata.csv.feature_columns.map((name,i)=><th key={i}>{name}</th>)}
    {otherColumns.map(([key,label])=><th key={key}>{label}</th>)}</tr></thead>
   <tbody>{data.preview.map((row,i)=><tr key={i}>{primaryColumns.map(([key])=>cell(row.info,key))}
    {row.features.map((value,j)=><td key={j}>{value}</td>)}
    {otherColumns.map(([key])=>cell(row.info,key))}</tr>)}</tbody>
  </table></div>
 </>;
}

// Confirmations, reviews and results live in the conversation. Operator choices
// stay in the sidebar; follow-up answers use the single main composer.
