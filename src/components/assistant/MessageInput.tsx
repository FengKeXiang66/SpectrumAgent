import type { RefObject } from 'react';
import type { AssistantSession } from './useSession';

export default function MessageInput({ id, session, inputRef, attached, placeholder }: {
  attached?:boolean; id: string; session: AssistantSession; inputRef?: RefObject<HTMLTextAreaElement | null>; placeholder?: string;
}) {
  const { enabled, state, content, editComposer } = session;
  return <textarea id={id} ref={inputRef} rows={2} wrap="soft" disabled={!enabled}
    value={content} onChange={event => editComposer(event.target.value)}
    placeholder={state.busy ? '可先编辑下一条消息，停止后发送' : state.pending ? '可输入批准／拒绝，或直接自由提问' : placeholder ?? '输入需要编排的任务'}
    onKeyDown={event => {
      if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
      event.preventDefault();
      if (!event.repeat && session.canSend && !state.busy && (content.trim() || attached)) event.currentTarget.form?.requestSubmit();
    }} />;
}
