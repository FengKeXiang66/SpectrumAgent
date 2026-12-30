export type ChatImage = {id:string; name:string; ref?:string};
export type ChatScope = { items:ChatImage[]; batch?:string; start?:number; saved?:boolean };
export type EditMode = 'move'|'brush'|'polygon'|'erase'|'remove';
export const tools: Record<EditMode,string> = {
  move:'查看', brush:'手绘补标', polygon:'多边形', erase:'橡皮', remove:'删除区域',
};
const shortcuts:Record<string,EditMode|'next'|'prev'|'undo'|'single'|'batch'|'close'|'original'|'overlay'|'cancel'|'check'> = {
  '取消选区':'cancel','取消修改':'cancel','核查本图':'check','上一张':'prev','下一张':'next','上一幅':'prev','下一幅':'next',
  '用画笔补标':'brush','用画笔':'brush','画笔补标':'brush','补画':'brush','手动增加标注':'brush','手动补标':'brush','增加标注':'brush','添加标注':'brush','补标':'brush','画笔':'brush','手绘':'brush','手绘补标':'brush',
  '多边形':'polygon','多边形标注':'polygon','橡皮':'erase','擦除':'erase','橡皮擦':'erase','修正边缘':'erase',
  '删除区域':'remove','删除标注':'remove','删除整块':'remove','撤销':'undo','撤销上一步':'undo',
  '查看原图':'original','显示原图':'original','显示标注':'overlay','查看标注':'overlay',
  '核对并保存本批':'batch','核对并保存':'batch','保存本批标注':'batch','保存本批自动标注':'batch','批量保存':'batch',
  '保存本图':'single','保存当前图片':'single','保存标注':'single','完成标注':'batch',
  '关闭标注':'close','退出标注':'close','退出手动标注':'close','结束核对':'close'
};
type EditCommand = (typeof shortcuts)[string] | number | {radius:number} | {label:string};
export function editCommand(text:string): EditCommand | null {
  const key=text.trim().replace(/[。！!]$/,'').replace(/^(?:请帮我|请|帮我|麻烦你|我想要|我想|我要)\s*/,'').trim();
  const radius=/^(?:把)?橡皮(?:擦)?(?:的?半径)?\s*(?:调到|设为|调成|改为|改成|设置为)?\s*(\d{1,3})\s*(?:像素|px)?$/i.exec(key);
  if (radius) return {radius:Number(radius[1])};
  const label=/^(?:把)?(?:当前图片|本图|这张图)?(?:的)?(?:类别|标签)(?:切换到|改成|改为|设为|换成|设置为)\s*([^？，,。！？?!；;、\n]{1,80})$/.exec(key);
  if (label) {
    const name=label[1].trim().replace(/^[“「"](.+)[”」"]$/,'$1').trim();
    if (name) return {label:name};
  }
  if(Object.hasOwn(shortcuts,key)) return shortcuts[key];
  const tool=/^(?:用|切换到|换成|打开)(橡皮|橡皮擦|手绘补标|多边形|画笔|删除区域)$/.exec(key);
  if(tool) return shortcuts[tool[1]];
  const step=/^(?:切换到|切到|看|查看|打开|跳到)?(上一张|下一张)(?:图片|图)?(?:吧)?$/.exec(key);
  if(step) return shortcuts[step[1]];
  const number=/^(?:切换到|切到|打开|查看|跳到)?第\s*(\d{1,4})\s*张(?:图片)?$/.exec(key);
  return number ? Number(number[1])-1 : null;
}
export const manualRequest=/^(?:请帮我|请|帮我|我想|我要)?(?:打开|进入|开始)?(?:手动|人工)(?:标注|修正|补标)(?:本批图片|本批|图片)?[！!。]?$/;
