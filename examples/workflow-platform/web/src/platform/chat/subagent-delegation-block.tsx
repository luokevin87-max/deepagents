import type { ChatMessageItem, ChatStreamState } from './chat-events';
import '../../styles/platform-delegation.css';

export interface SubagentDelegationBlockProps {
  subagents: ChatStreamState['subagents'];
  messages: ChatMessageItem[];
}

function statusBadge(status: string): { label: string; cls: string } {
  switch (status) {
    case 'succeeded':
      return { label: '已完成', cls: 'pa-dlg-sub-status-ok' };
    case 'failed':
      return { label: '失败', cls: 'pa-dlg-sub-status-failed' };
    case 'interrupted':
      return { label: '已中断', cls: '' };
    case 'cancelled':
      return { label: '已取消', cls: '' };
    case 'running':
      return { label: '委派中…', cls: '' };
    default:
      return { label: String(status || '未知状态'), cls: '' };
  }
}

/** Member delegation cards grouping member process replies by `agentName` (not main bubbles). */
export function SubagentDelegationBlock({ subagents, messages }: SubagentDelegationBlockProps) {
  const entries = Object.entries(subagents ?? {});
  if (entries.length === 0) return null;
  const list = Array.isArray(messages) ? messages : [];

  return (
    <div className="pa-dlg-sub-list" data-testid="pa.chat.subagents">
      {entries.map(([subId, info]) => {
        const badge = statusBadge(info.status);
        const memberMsgs = list.filter((m) =>
          m.role === 'subagent' &&
          (m.subagentId !== undefined && m.subagentId !== '' ? m.subagentId === subId : m.agentName === info.name),
        );
        const durationText = info.status === 'running'
          ? '进行中'
          : info.durationMs !== undefined
            ? `${Math.round(info.durationMs)} ms`
            : '';
        return (
          <section
            key={subId}
            className={info.status === 'failed' ? 'pa-dlg-sub-card pa-dlg-sub-failed' : 'pa-dlg-sub-card'}
            data-status={info.status}
            data-testid={`pa.chat.subagent.${subId}`}
          >
            <div className="pa-dlg-sub-head">
              <span className="pa-dlg-sub-name">{info.name}</span>
              <span className={`pa-dlg-sub-badge ${badge.cls}`.trim()} data-testid={`pa.chat.subagent-status.${subId}`}>
                {info.status === 'running' ? <span className="pa-dlg-sub-dot-running" aria-hidden="true" /> : null}
                {badge.label}
              </span>
              <span className="pa-dlg-sub-duration">{durationText}</span>
            </div>
            <div className="pa-dlg-sub-msgs" data-testid={`pa.chat.subagent-msgs.${subId}`}>
              {memberMsgs.map((m) => (
                <div key={m.id} className="pa-dlg-sub-msg">{m.text}</div>
              ))}
            </div>
          </section>
        );
      })}
    </div>
  );
}
