import { useCallback, useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { listAgentChatRuns } from '../api-approvals';
import type { ChatRunInfo } from '../types';
import '../../styles/platform-hitl.css';

export interface AgentRunsPanelProps {
  apiBase?: string;
  authFetch?: typeof fetch;
}

export function focusChatThread(threadId: string, agentId: string): void {
  if (threadId) {
    sessionStorage.setItem('pa.chat.focusThread', JSON.stringify({ thread_id: threadId, agent_id: agentId }));
  }
  window.location.hash = agentId ? `#/chat/${encodeURIComponent(agentId)}` : '#/chat';
  window.dispatchEvent(new CustomEvent('pa.chat.focusThread'));
}

export function formatRunDuration(run: ChatRunInfo): string {
  if (!run.started_at || !run.finished_at) return '-';
  const start = Date.parse(run.started_at);
  const end = Date.parse(run.finished_at);
  if (Number.isNaN(start) || Number.isNaN(end)) return '-';
  const ms = Math.max(0, end - start);
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(2)} s`;
}

export function AgentRunsPanel({ apiBase = DEFAULT_API_BASE, authFetch }: AgentRunsPanelProps) {
  const [runs, setRuns] = useState<ChatRunInfo[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    listAgentChatRuns({ limit: 100 }, apiBase, authFetch)
      .then((items) => {
        if (!cancelled) {
          setRuns(items);
          setError(null);
        }
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '加载智能体运行记录失败');
      });
    return () => {
      cancelled = true;
    };
  }, [apiBase, authFetch, tick]);

  const openThread = useCallback((run: ChatRunInfo) => {
    focusChatThread(run.thread_id ?? '', run.agent_id ?? '');
  }, []);

  return (
    <section data-testid="pa.gov.agent-runs" aria-label="智能体对话运行">
      <div className="pa-hitl-card-head">
        <h3>智能体对话运行</h3>
        <button type="button" className="pa-hitl-btn" data-testid="pa.gov.agent-runs-refresh" onClick={() => setTick((n) => n + 1)}>
          刷新
        </button>
      </div>
      {error ? <div className="pa-hitl-error" role="alert">{error}</div> : null}
      {runs.length === 0 ? <div data-testid="pa.gov.agent-runs-empty">暂无智能体对话运行</div> : null}
      {runs.length > 0 ? (
        <table className="pa-hitl-table">
          <thead>
            <tr>
              <th>状态</th>
              <th>智能体</th>
              <th>Token</th>
              <th>耗时</th>
              <th>错误摘要</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((run) => {
              const rid = run.run_id || '';
              return (
                <tr key={rid} data-testid={`pa.gov.run-row.${rid}`}>
                  <td data-testid={`pa.gov.run-status.${rid}`}>{run.status || '-'}</td>
                  <td>{run.agent_id || '-'}</td>
                  <td>{typeof run.total_tokens === 'number' ? run.total_tokens : 0}</td>
                  <td>{formatRunDuration(run)}</td>
                  <td>{run.error ? String(run.error).slice(0, 120) : '-'}</td>
                  <td>
                    <button
                      type="button"
                      className="pa-hitl-btn"
                      data-testid={`pa.gov.run-open.${rid}`}
                      onClick={() => openThread(run)}
                    >
                      打开会话
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      ) : null}
    </section>
  );
}
