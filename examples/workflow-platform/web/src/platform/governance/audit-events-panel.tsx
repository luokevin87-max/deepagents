import { useCallback, useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { platformRequest } from '../api-client';
import '../../styles/platform-hitl.css';

export interface AuditEventsPanelProps {
  apiBase?: string;
  authFetch?: typeof fetch;
}

interface AuditEventRow {
  audit_id?: string;
  ts?: string;
  actor_id?: string;
  action?: string;
  target_id?: string;
  target_type?: string;
}

export function AuditEventsPanel({ apiBase = DEFAULT_API_BASE, authFetch }: AuditEventsPanelProps) {
  const [actionInput, setActionInput] = useState('');
  const [appliedAction, setAppliedAction] = useState('');
  const [events, setEvents] = useState<AuditEventRow[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    platformRequest<{ events?: AuditEventRow[] }>(
      apiBase,
      '/api/v1/audit-events',
      { query: { action: appliedAction || undefined, limit: 100 } },
      authFetch,
    )
      .then((res) => {
        if (cancelled) return;
        setEvents(Array.isArray(res?.events) ? res.events : []);
        setError(null);
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '加载审计日志失败');
      });
    return () => {
      cancelled = true;
    };
  }, [apiBase, authFetch, appliedAction]);

  const applyFilter = useCallback(() => setAppliedAction(actionInput.trim()), [actionInput]);

  return (
    <section data-testid="pa.gov.audit-panel" aria-label="审计日志查询">
      <div className="pa-hitl-btn-row">
        <input
          type="text"
          className="pa-chat-input"
          data-testid="pa.gov.audit-action-filter"
          placeholder="按动作筛选，如 approval.resume / tool.create"
          value={actionInput}
          onChange={(e) => setActionInput(e.target.value)}
        />
        <button type="button" className="pa-hitl-btn" data-testid="pa.gov.audit-search" onClick={applyFilter}>
          查询审计
        </button>
      </div>
      {error ? <div className="pa-hitl-error" role="alert">{error}</div> : null}
      {events.length === 0 && !error ? <div data-testid="pa.gov.audit-empty">暂无审计记录</div> : null}
      {events.length > 0 ? (
        <table className="pa-hitl-table">
          <thead>
            <tr>
              <th>时间</th>
              <th>操作人</th>
              <th>动作</th>
              <th>目标</th>
            </tr>
          </thead>
          <tbody>
            {events.map((ev, idx) => (
              <tr key={ev.audit_id || `audit-${idx}`} data-testid={`pa.gov.audit-row.${ev.audit_id || idx}`}>
                <td>{ev.ts || '-'}</td>
                <td>{ev.actor_id || '-'}</td>
                <td>
                  <code>{ev.action || '-'}</code>
                </td>
                <td>{ev.target_id || '-'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
    </section>
  );
}
