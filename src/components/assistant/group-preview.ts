export type Group={number:number;label:string;rows:number};
export type Guide={table_id:string;exploratory?:boolean;kind:'source'|'confirmed_sample'|'batch';items:Group[]};
export type Selection={percent:number}|{perClass:number;tail?:boolean}|{numbers:number[]};
export const recommended={percent:25};

export function readGroupGuide(value:unknown):Guide|undefined{
  const g=value as Guide|undefined;
  if(!g||typeof g.table_id!=='string'||!g.table_id||!['source','confirmed_sample','batch'].includes(g.kind)
    ||!Array.isArray(g.items)||g.items.length<2||g.items.length>1000)return;
  if(g.items.every((v,i)=>v&&v.number===i+1&&typeof v.label==='string'&&v.label&&
    Number.isSafeInteger(v.rows)&&v.rows>0)&&new Set(g.items.map(v=>v.label)).size>=2)return g;
}

export function groupPreview(guide:Guide,selection:Selection){
  const byClass=new Map<string,Group[]>();
  for(const item of guide.items){
    if(!byClass.has(item.label))byClass.set(item.label,[]);
    byClass.get(item.label)!.push(item);
  }
  const chosen=new Set<number>();
  let error='';
  if('numbers' in selection){
    for(const n of selection.numbers){
      if(!Number.isSafeInteger(n)||n<1||n>guide.items.length)error='组号超出范围，请按当前表的分组编号选择。';
      else if(chosen.has(n))error='测试组编号重复了，请核对后再选。';
      else chosen.add(n);
    }
  }else if('percent' in selection&&!(selection.percent>0&&selection.percent<100)){
    error='测试比例请填 1% 到 99%。';
  }else{
    for(const [label,items] of byClass){
      const count='perClass' in selection?selection.perClass:
        Math.max(1,Math.min(items.length-1,Math.round(items.length*selection.percent/100)));
      if(count<1||count>=items.length){
        error=label+' 有 '+items.length+' 组。训练和测试各需至少 1 组。';
        chosen.clear();
        break;
      }
      // Select whole groups evenly along the current class roster, never by spectrum or score.
      for(let i=0;i<count;i++){
        const index='tail' in selection&&selection.tail?items.length-count+i:Math.floor((i+0.5)*items.length/count);
        chosen.add(items[index].number);
      }
    }
  }
  let testRows=0,trainRows=0;
  const classes=Array.from(byClass,([label,items])=>{
    let test=0;
    for(const item of items){
      if(chosen.has(item.number)){test++;testRows+=item.rows;}
      else trainRows+=item.rows;
    }
    if(!test||test===items.length)error ||= label+' 还需要至少 1 组用于'+(test?'训练':'测试')+'。';
    return {label,items,test,train:items.length-test};
  });
  const testNumbers=[...chosen].sort((a,b)=>a-b);
  const minimum=Math.min(...classes.map(c=>c.train));
  const folds=error||minimum<2?0:Math.min(3,minimum);
  return {classes,testNumbers,trainRows,testRows,error,folds};
}
