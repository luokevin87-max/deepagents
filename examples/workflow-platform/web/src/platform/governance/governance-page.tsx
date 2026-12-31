import { useCallback, useEffect, useState } from 'react';
import { ApprovalCenter } from '../../approval-center';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import type { IdentitySelection } from '../../identity';
import { useIdentityState } from '../../workflow-designer/use-identity-state';
import { PlatformApiError, platformRequest } from '../api-client';
import { AgentApprovalsPanel } from './agent-approvals-panel';
import { AgentRunsPanel } from './agent-runs-panel';
import { AuditEventsPanel } from './audit-events-panel';
import '../../styles/platform-hitl.css';

export interface GovernancePageProps {
  identity?: IdentitySelection;
  authFetch?: typeof fetch;
  permissions?: string[];
  apiBase?: string;
}

type GovTabKey = 'approvals' | 'runs' | 'audit';

function WorkflowRunsBlock({ apiBase, authFetch }: { apiBase: string; authFetch: typeof fetch }) {
  const [recentRuns, setRecentRuns] = useState<Array<Record<string, unknown>>>([]);
  const [runIdInput, setRunIdInput] = useState('');
  const [detail, setDetail] = useState<Record<string, unknown> | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    platformRequest<{ interrupts?: Array<Record<string, unknown>> }>(
      apiBase,
      '/api/v1/interrupts',
      { query: { status: 'all' } },
      authFetch,
    )
      .then((res) => {
        if (cancelled) return;
        const list = Array.isArray(res?.interrupts) ? res.interrupts : [];
        const seen = new Set<string>();
        const dedup: Array<Record<string, unknown>> = [];
        for (const item of list) {
          if (!item || typeof item !== 'object') continue;
          const rid = typeof item.run_id === 'string' ? item.run_id : '';
          if (!rid || seen.has(rid)) continue;
          seen.add(rid);
          dedup.push(item);
        }
        setRecentRuns(dedup.slice(0, 30));
      })
      .catch(() => {
        if (!cancelled) setRecentRuns([]);
      });
    return () => {
      cancelled = true;
    };
  }, [apiBase, authFetch]);

  const searchRun = useCallback(async () => {
    const rid = runIdInput.trim();
    setDetail(null);
    setError(null);
    if (!rid) {
      setError('请输入要查询的工作流运行 ID');
      return;
    }
    try {
      const res = await platformRequest<Record<string, unknown>>(
        apiBase,
        `/api/v1/runs/${encodeURIComponent(rid)}`,
        {},
        authFetch,
      );
      setDetail(res && typeof res === 'object' ? res : {});
    } catch (err) {
      if (err instanceof PlatformApiError && err.status === 404) setError('未找到该工作流运行');
      else setError(err instanceof Error ? err.message : '查询工作流运行失败');
    }
  }, [apiBase, authFetch, runIdInput]);

  return (
    <section data-testid="pa.gov.workflow-runs" aria-label="工作流运行">
      <h3>工作流运行</h3>
      <div className="pa-hitl-btn-row">
        <input
          type="text"
          className="pa-chat-input"
          data-testid="pa.gov.workflow-run-search"
          placeholder="按运行 ID 查询工作流运行"
          value={runIdInput}
          onChange={(e) => setRunIdInput(e.target.value)}
        />
        <button type="button" className="pa-hitl-btn" data-testid="pa.gov.workflow-run-search-btn" onClick={() => void searchRun()}>
          查询运行
        </button>
      </div>
      {error ? <div className="pa-hitl-error" data-testid="pa.gov.workflow-run-error" role="alert">{error}</div> : null}
      {detail ? (
        <pre className="pa-hitl-args" data-testid="pa.gov.workflow-run-detail">
          {JSON.stringify({ run_id: detail.run_id, status: detail.status, workflow_id: detail.workflow_id, title: detail.title }, null, 2)}
        </pre>
      ) : null}
      <div className="pa-hitl-card-head">近期有审批流转的工作流运行</div>
      {recentRuns.length === 0 ? (
        <div className="pa-hitl-card-head">暂无近期工作流审批记录，可通过上方运行 ID 精确查询。</div>
      ) : (
        <ul>
          {recentRuns.map((r, idx) => (
            <li key={String(r.run_id ?? idx)}>{`${String(r.run_id ?? '')} · ${String(r.workflow_id ?? '')} · ${String(r.status ?? '-')}`}</li>
          ))}
        </ul>
      )}
    </section>
  );
}

export function GovernancePage(props: GovernancePageProps) {
  const identityState = useIdentityState();
  const apiBase = props.apiBase ?? DEFAULT_API_BASE;
  const authFetch = props.authFetch ?? identityState.authFetch;
  const permissions = props.permissions ?? props.identity?.permissions ?? identityState.permissions;
  const [activeTab, setActiveTab] = useState<GovTabKey>('approvals');

  return (
    <div className="pa-governance-page" data-testid="pa.view.governance">
      <div className="pa-hitl-tabs" role="tablist" aria-label="治理与运行中心子标签">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'approvals'}
          className={`pa-hitl-tab-btn${activeTab === 'approvals' ? ' is-active' : ''}`}
          data-testid="pa.gov.tab.approvals"
          onClick={() => setActiveTab('approvals')}
        >
          审批中心
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'runs'}
          className={`pa-hitl-tab-btn${activeTab === 'runs' ? ' is-active' : ''}`}
          data-testid="pa.gov.tab.runs"
          onClick={() => setActiveTab('runs')}
        >
          运行记录
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'audit'}
          className={`pa-hitl-tab-btn${activeTab === 'audit' ? ' is-active' : ''}`}
          data-testid="pa.gov.tab.audit"
          onClick={() => setActiveTab('audit')}
        >
          审计日志
        </button>
      </div>

      {activeTab === 'approvals' ? (
        <div data-testid="pa.gov.panel.approvals">
          <ApprovalCenter apiBase={apiBase} fetchImpl={authFetch} permissions={permissions} />
          <AgentApprovalsPanel apiBase={apiBase} authFetch={authFetch} permissions={permissions} />
        </div>
      ) : null}

      {activeTab === 'runs' ? (
        <div data-testid="pa.gov.panel.runs">
          <WorkflowRunsBlock apiBase={apiBase} authFetch={authFetch} />
          <AgentRunsPanel apiBase={apiBase} authFetch={authFetch} />
        </div>
      ) : null}

      {activeTab === 'audit' ? (
        <div data-testid="pa.gov.panel.audit">
          <AuditEventsPanel apiBase={apiBase} authFetch={authFetch} />
        </div>
      ) : null}
    </div>
  );
}
