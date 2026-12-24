export const MAX_DROPPED_PATHS = 20;

export function sanitizeDroppedPaths(paths: readonly string[]) {
  const unique = new Set<string>();
  let rejected = 0;
  for (const raw of paths) {
    const path = raw.trim();
    if (!path || /["\r\n]/.test(raw)) rejected++;
    else unique.add(path);
  }
  return {
    paths: [...unique].slice(0, MAX_DROPPED_PATHS),
    rejected,
    truncated: Math.max(0, unique.size - MAX_DROPPED_PATHS),
  };
}

export function formatDroppedPaths(existing: string, paths: readonly string[]): string {
  if (!paths.length) return existing;
  const quoted = paths.map(path => `"${path}"`).join(' ');
  if (existing.trim()) return (existing.trimEnd() + ' ' + quoted).trimStart();
  if (paths.every(path => /\.csv$/i.test(path))) return '导入并检查 CSV ' + quoted;
  if (paths.every(path => /\.(npz|mat)$/i.test(path))) return '检查光谱文件 ' + quoted;
  const basename = paths[0].split(/[\\/]/).pop() ?? '';
  if (paths.length === 1 && (/\.(?:hdr|spe)$/i.test(basename) || !basename.includes('.')))
    return '导入路径 ' + quoted + ' 下的数据';
  return quoted;
}

export function isDropInside(
  position: {x: number; y: number},
  rect: {left: number; top: number; right: number; bottom: number},
  scaleFactor = 1,
): boolean {
  const scale = scaleFactor > 0 && Number.isFinite(scaleFactor) ? scaleFactor : 1;
  const x = position.x / scale;
  const y = position.y / scale;
  return x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
}

export type Attachment = {path:string; name:string; kind:'csv'|'mat'|'npz'|'envi'|'dir'|'file'};

function attachment(path:string, directory=false):Attachment {
  const name = path.split(/[\\/]/).filter(Boolean).pop() || path;
  const ext = name.split('.').pop()?.toLowerCase();
  const kind = directory || !name.includes('.') ? 'dir' :
    ext==='csv'||ext==='mat'||ext==='npz' ? ext : ext==='hdr'||ext==='img'||ext==='spe' ? 'envi' : 'file';
  return {path,name,kind};
}

export function mergeAttachments(current:readonly Attachment[], incoming:readonly (string|Attachment)[], directory=false) {
  const unique = new Map<string,Attachment>();
  let rejected=0;
  for(const item of [...current,...incoming]){
    const raw=typeof item==='string'?item:item.path;
    const path=sanitizeDroppedPaths([raw]).paths[0];
    if(!path){rejected++;continue;}
    const key=path.replaceAll('/','\\').toLowerCase();
    if(!unique.has(key))unique.set(key,attachment(path,typeof item==='string'?directory:item.kind==='dir'));
  }
  return {attachments:[...unique.values()].slice(0,MAX_DROPPED_PATHS),rejected,
    truncated:Math.max(0,unique.size-MAX_DROPPED_PATHS)};
}

export function composeOutgoingMessage(text:string, attachments:readonly Attachment[]){
  if(!text.trim() && attachments.length===1 && attachments[0].kind==='dir')
    return '导入路径 "'+attachments[0].path+'" 下的数据';
  return formatDroppedPaths(text,attachments.map(a=>a.path));
}

export function extractDisplayAttachments(userText:string){
  const attachments:Attachment[]=[];
  const text=userText.replace(/"((?:[a-z]:[\\/]|\\\\|\/)[^"\r\n]+)"/gi,(_,path:string)=>{
    attachments.push(attachment(path));
    return '';
  });
  return {text:attachments.length?text.replace(/[ \t]{2,}/g,' ').trim():text,attachments};
}
