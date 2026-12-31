import type { ChatMessageItem } from './chat-events';

export interface MessageListProps {
  messages: ChatMessageItem[];
}

export function MessageList({ messages }: MessageListProps) {
  if (messages.length === 0) {
    return <div className="pa-chat-empty-hint">选择左侧会话或输入消息开始流式对话。支持离线回复、工具调用与「记住：...」个人记忆演示。</div>;
  }
  // Member process paragraphs are rendered in SubagentDelegationBlock, not main bubbles.
  const mainMessages = messages.filter((msg) => msg.role !== 'subagent');
  return (
    <>
      {mainMessages.map((msg) => {
        const cls = msg.role === 'user' ? 'pa-bubble pa-bubble-user' : 'pa-bubble pa-bubble-main';
        const label = msg.role === 'user' ? '你' : msg.agentName || '主智能体';
        return (
          <article key={msg.id} data-testid={`pa.chat.msg.${msg.id}`} className={cls}>
            <div className="pa-bubble-meta">{label}{msg.completed ? '' : ' · 生成中…'}</div>
            <div className="pa-bubble-text">{msg.text}</div>
          </article>
        );
      })}
    </>
  );
}
