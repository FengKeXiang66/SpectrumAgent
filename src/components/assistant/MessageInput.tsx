import { useLayoutEffect, type RefObject } from 'react';
import type { AssistantSession } from './useSession';

export default function MessageInput({ id, session, inputRef, attached, placeholder }: {
  attached?:boolean; id: string; session: AssistantSession; inputRef?: RefObject<HTMLTextAreaElement | null>; placeholder?: string;
}) {
  const { enabled, state, content, editComposer } = session;
  const {draft,disarm}=session;
  useLayoutEffect(()=>{
    const field=inputRef?.current;
    if(field&&draft?.selection)field.setSelectionRange(...draft.selection);
    return disarm;
  },[inputRef,draft,disarm]);
  function remember(field:HTMLTextAreaElement){
    if(field.value===draft.text)draft.selection=[field.selectionStart,field.selectionEnd,field.selectionDirection];
  }
  return <textarea id={id} ref={inputRef} rows={2} wrap="soft" disabled={!enabled}
    value={content} onSelect={event=>remember(event.currentTarget)} onBlur={event=>remember(event.currentTarget)}
    onChange={event=>{editComposer(event.target.value);remember(event.currentTarget);}}
    placeholder={session.interrupting ? '插话提问，或说明科研目标的变化' : state.pending ? '可输入批准／拒绝，或直接自由提问' : placeholder ?? '输入需要编排的任务'}
    onKeyDown={event => {
      if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
      event.preventDefault();
      if (!event.repeat && (session.interrupting ? session.interruptReady : session.canSend && !state.busy) && (content.trim() || attached)) event.currentTarget.form?.requestSubmit();
    }} />;
}
