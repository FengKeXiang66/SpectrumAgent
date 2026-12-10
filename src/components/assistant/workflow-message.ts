import type {ChatEntry} from './sse';
import {replyPosition} from './annotation-timeline.ts';

// Keep the live configuration next to the request that owns it. Loading older
// history or sending an unrelated message must not pin it above the transcript.
export function workflowMessageAnchor(entries:ChatEntry[],draftId?:string):number {
  if(draftId){
    for(let i=entries.length-1;i>=0;i--){
      const entry=entries[i];
      if(entry.event==='user'&&entry.data.content.startsWith(`草稿 ${draftId} 修订 `))return replyPosition(entries,i);
    }
  }
  return entries.length-1;
}
