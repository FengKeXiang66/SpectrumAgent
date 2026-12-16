import {invoke} from '@tauri-apps/api/core';

export const extractions={call:<T>(action:'prepare'|'current',body:Record<string,unknown>)=>
  invoke<T>('agent_forward',{request:{op:'extractions',action,body}})};
