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

// Exact, local preview requests. Never turn a question or an extra instruction into a write.
export function groupRequest(text:string,kind:Guide['kind']):Selection|undefined{
  const s=text.normalize('NFKC').trim().replace(/\s+/g,'').replace(/[。!]+$/,'')
    .replace(/^(?:请)?(?:帮我|给我|我想)?(?:先)?(?:预览|试试|改成|改为|换成)?/,'');
  if(/^(?:推荐划分|恢复推荐划分|按推荐划分|划分测试集|划分训练集和测试集|划分方案)$/.test(s))return recommended;
  // Ratios name the training side first. Never infer the order from a reversed phrase.
  const split=s.match(/^(?:(?:训练集?|训练)(?:和|与|及|\/)?测试集?)?(?:按|比例|为|占)?(\d{1,2})[:比](\d{1,2})(?:划分|分配|分|划分数据集?)?$/);
  if(split&&Number(split[1])+Number(split[2])>0){
    const percent=100*Number(split[2])/(Number(split[1])+Number(split[2]));
    return {percent:Number(percent.toFixed(2))};
  }
  const words=s.match(/^(?:按)?(九一|八二|七三|六四)(?:分|划分|分配)$/);
  if(words)return {percent:({九一:10,八二:20,七三:30,六四:40} as Record<string,number>)[words[1]]};
  const named=s.match(/^训练集?(?:占)?(\d{1,3})%[,、]?测试集?(?:占)?(\d{1,3})%$/);
  if(named&&Number(named[1])+Number(named[2])===100)return {percent:Number(named[2])};
  const per=s.match(/^每(?:个)?(?:类别?|品种)(?:留出?|选|取)?(最后|后)?(\d{1,4}|一|两|二|三|四|五)(组|张)(?:(?:用作|作为|用于|当作|做|作|来)?测试(?:集)?)?$/);
  if(per){
    if(per[3]==='张'&&kind!=='source')return;
    const words:Record<string,number>={一:1,两:2,二:2,三:3,四:4,五:5};
    return {perClass:words[per[2]]??Number(per[2]),tail:!!per[1]};
  }
  const ratio=s.match(/^(?:将当前项目CSV)?(?:按|留|留出|测试集占)?(\d{1,3})%(?:(?:划分|用于|做|作)测试集?|测试集?)?$/i);
  if(ratio)return {percent:Number(ratio[1])};
  const list=s.match(/^(?:把|将)?第?(\d+(?:[,、和]\d+)*)(组|张)(?:设为|用作|作为|用于|当作|做|作|来)?测试(?:集)?$/)
    ??s.match(/^(?:测试组|测试集|用于测试的分组编号)(?:为|选|:)?第?(\d+(?:[,、和]\d+)*)(组|张)?$/);
  if(list&&list[2]!=='张')return {numbers:list[1].split(/[,、和]/).map(Number)};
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

export function splitConsent(text:string){
  return /^(?:确认划分|确认数据集划分|确认按当前方案划分|就按这个划分)[。！!]*$/.test(text.trim());
}
