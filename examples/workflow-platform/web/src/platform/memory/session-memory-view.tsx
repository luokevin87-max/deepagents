import { useEffect, useState } from 'react';
import { PlatformApiError } from '../api-client';
import { fetchSessionMemory } from './api-memory';
import type { SessionMemoryDetail } from './api-memory';
import { asText, recordOf, todoMeta } from './memory-utils';

export interface SessionMemoryViewProps {
  threadId: string;
  apiBase: string;
  authFetch?: typeof fetch;
  refreshToken?: number;
}

export function SessionMemoryView({ threadId, apiBase, authFetch, refreshToken = 0 }: SessionMemoryViewProps) {
  const [detail, setDetail] = useState<SessionMemoryDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchSessionMemory(apiBase, threadId, authFetch)
      .then((data) => {
        if (!cancelled) setDetail(data);
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof PlatformApiError ? err.messageZh : '会话记忆加载失败');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [apiBase, threadId, authFetch, refreshToken]);

  const messages = detail?.messages ?? [];
  const todos = detail?.todos ?? [];
  const interrupts = detail?.interrupts ?? [];
  const summary = detail?.summary ?? '';

  return (
    <div className="pa-mem-view" data-testid="pa.mem.view.session">
      <div className="pa-mem-view-head">
        <h3 className="pa-mem-title">{detail?.title || '会话记忆详情'}</h3>
        <div className="pa-mem-meta">
          <span>会话 ID：{detail?.thread_id ?? threadId}</span>
          <span>智能体：{detail?.agent_id || '-'}</span>
          <span>场景：{detail?.scene_id || '未绑定场景'}</span>
          <span className="pa-mem-version-tag">锁定版本：会话绑定快照</span>
        </div>
      </div>

      {loading ? <p className="pa-mem-muted">正在加载会话记忆…</p> : null}
      {error ? <div className="pa-mem-error" data-testid="pa.mem.error">{error}</div> : null}

      <section className="pa-mem-card">
        <h4 className="pa-mem-card-title">对话消息（时间顺序）</h4>
        {messages.length === 0 && !loading ? <p className="pa-mem-muted">暂无对话消息</p> : null}
        <div className="pa-mem-messages">
          {messages.map((msg, idx) => {
            const isUser = msg.role === 'user';
            const cls = isUser ? 'pa-mem-msg pa-mem-msg-user' : 'pa-mem-msg pa-mem-msg-assistant';
            const calls = Array.isArray(msg.tool_calls) ? msg.tool_calls : [];
            return (
              <div key={msg.id || `${threadId}-${idx}`} className={cls}>
                <div className="pa-mem-bubble-role">{isUser ? '用户' : msg.role === 'assistant' ? '助手' : msg.role}</div>
                <div className="pa-mem-bubble-text">{asText(msg.content)}</div>
                {calls.length > 0 ? (
                  <div className="pa-mem-tool-calls">
                    工具调用：{calls.map((c) => c.name).filter(Boolean).join('、')}
                  </div>
                ) : null}
              </div>
            );
          })}
        </div>
      </section>

      <div className={`pa-mem-summary ${summary ? 'pa-mem-summary-filled' : ''}`} data-testid="pa.mem.summary">
        <strong>压缩摘要：</strong>
        {summary || '暂无压缩摘要'}
      </div>

      <section className="pa-mem-card" data-testid="pa.mem.todos">
        <h4 className="pa-mem-card-title">任务清单（todos）</h4>
        {todos.length === 0 ? <p className="pa-mem-muted">暂无待办事项</p> : null}
        <ul className="pa-mem-todo-list">
          {todos.map((todo, idx) => {
            const meta = todoMeta(todo.status);
            return (
              <li key={todo.id || `todo-${idx}`} className="pa-mem-todo-item">
                <span className="pa-mem-todo-mark">{meta.mark}</span>
                <span className="pa-mem-todo-status">{meta.label}</span>
                <span>{asText(todo.content)}</span>
              </li>
            );
          })}
        </ul>
      </section>

      <section className="pa-mem-card" data-testid="pa.mem.interrupts">
        <h4 className="pa-mem-card-title">未决中断</h4>
        {interrupts.length === 0 ? <p className="pa-mem-muted">当前无未决中断</p> : null}
        <ul className="pa-mem-interrupt-list">
          {interrupts.map((intr, idx) => {
            const rec = recordOf(intr);
            const actions = Array.isArray(rec.action_names) ? rec.action_names.map((a) => asText(a)) : [];
            const summaries = Array.isArray(rec.action_summaries) ? rec.action_summaries.map((a) => asText(a)) : [];
            return (
              <li key={intr.id || `int-${idx}`}>
                中断 {intr.id}：{(actions.length > 0 ? actions : summaries).join('、') || '待人工处理动作'}
              </li>
            );
          })}
        </ul>
      </section>
    </div>
  );
}
