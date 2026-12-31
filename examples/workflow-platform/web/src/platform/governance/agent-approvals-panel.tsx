import { useCallback, useEffect, useRef, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { PlatformApiError } from '../api-client';
import { decideAgentApproval, listAgentApprovals } from '../api-approvals';
import type { AgentApprovalView } from '../api-approvals';
import { resolveActionAllowed } from '../chat/hitl-decisions';
import type { DecisionType, HitlReviewConfig } from '../chat/hitl-decisions';
import { focusChatThread } from './agent-runs-panel';
import '../../styles/platform-hitl.css';

export interface AgentApprovalsPanelProps {
  apiBase?: string;
  authFetch?: typeof fetch;
  permissions?: string[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function newRequestId(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === 'function') return `gov_${c.randomUUID().replace(/-/g, '')}`;
  return `gov_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}

function actionSummariesOf(item: AgentApprovalView): Array<{ name: string; args: Record<string, unknown> }> {
  if (Array.isArray(item.action_summaries) && item.action_summaries.length > 0) {
    return item.action_summaries.map((s) => ({ name: String(s?.name ?? '未知工具'), args: isRecord(s?.args) ? s.args : {} }));
  }
  const raw = Array.isArray(item.action_requests) ? item.action_requests : [];
  return raw.map((r, idx) => {
    const obj = isRecord(r) ? r : {};
    return {
      name: typeof obj.name === 'string' && obj.name ? obj.name : `动作${idx + 1}`,
      args: isRecord(obj.args) ? obj.args : {},
    };
  });
}

function buildGovernanceDecisions(
  item: AgentApprovalView,
  dtype: 'approve' | 'reject',
  comment: string,
): { ok: true; decisions: Array<Record<string, unknown>> } | { ok: false; messageZh: string } {
  const actions = Array.isArray(item.action_requests) && item.action_requests.length > 0 ? item.action_requests : [{ name: 'action' }];
  const reviews: HitlReviewConfig[] = (Array.isArray(item.review_configs) ? item.review_configs : []).map((rc) => {
    const obj = isRecord(rc) ? rc : {};
    return {
      ...(typeof obj.action_name === 'string' ? { action_name: obj.action_name } : {}),
      ...(Array.isArray(obj.allowed_decisions) ? { allowed_decisions: obj.allowed_decisions as DecisionType[] } : {}),
    };
  });
  const decisions: Array<Record<string, unknown>> = [];
  for (let i = 0; i < actions.length; i += 1) {
    const act = isRecord(actions[i]) ? actions[i] : {};
    const name = typeof act.name === 'string' && act.name ? act.name : `动作${i + 1}`;
    const allowed = resolveActionAllowed(reviews, i, name);
    if (!allowed.includes(dtype)) {
      return { ok: false, messageZh: `工具「${name}」未允许「${dtype === 'approve' ? '通过' : '驳回'}」操作` };
    }
    if (dtype === 'approve') decisions.push({ type: 'approve' });
    else decisions.push({ type: 'reject', message: comment });
  }
  return { ok: true, decisions };
}

export function AgentApprovalsPanel({ apiBase = DEFAULT_API_BASE, authFetch, permissions }: AgentApprovalsPanelProps) {
  const perms = permissions ?? ['approve'];
  const canApprove = perms.includes('approve');
  const [statusFilter, setStatusFilter] = useState<string>('pending');
  const [rows, setRows] = useState<AgentApprovalView[]>([]);
  const [comments, setComments] = useState<Record<string, string>>({});
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const reqIdsRef = useRef<Record<string, string>>({});

  useEffect(() => {
    let cancelled = false;
    listAgentApprovals({ status: statusFilter }, apiBase, authFetch)
      .then((items) => {
        if (!cancelled) setRows(items);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : '加载智能体审批待办失败');
      });
    return () => {
      cancelled = true;
    };
  }, [statusFilter, reloadTick, apiBase, authFetch]);

  const submitSingle = useCallback(
    async (item: AgentApprovalView, kind: 'approve' | 'reject') => {
      const lid = item.lg_interrupt_id;
      setNotice(null);
      setError(null);
      if (!canApprove) {
        setError('当前身份无审批权限 (approve)，无法处理该待办');
        return;
      }
      const comment = (comments[lid] ?? '').trim();
      if (kind === 'reject' && !comment) {
        setError('驳回必须填写非空审批意见，请先在意见框中填写原因');
        return;
      }
      const built = buildGovernanceDecisions(item, kind, comment);
      if (!built.ok) {
        setError(built.messageZh);
        return;
      }
      const requestId = reqIdsRef.current[lid] ?? newRequestId();
      reqIdsRef.current[lid] = requestId;
      setBusyKey(lid);
      try {
        await decideAgentApproval(
          lid,
          { request_id: requestId, decisions: built.decisions, ...(comment ? { comment } : {}) },
          apiBase,
          authFetch,
        );
        delete reqIdsRef.current[lid];
        setComments((prev) => ({ ...prev, [lid]: '' }));
        setNotice(`恢复已发起：审批 ${lid.slice(0, 8)} 已提交，原运行将继续执行`);
        setReloadTick((n) => n + 1);
      } catch (err) {
        const text = err instanceof PlatformApiError ? err.messageZh : err instanceof Error ? err.message : '提交审批决策失败';
        setError(text || '提交审批决策失败');
      } finally {
        setBusyKey(null);
      }
    },
    [canApprove, comments, apiBase, authFetch],
  );

  const submitBatchApprove = useCallback(
    async (runId: string) => {
      const batchKey = `batch:${runId}`;
      setNotice(null);
      setError(null);
      if (!canApprove) {
        setError('当前身份无审批权限 (approve)，无法处理该批待办');
        return;
      }
      setBusyKey(batchKey);
      try {
        const fetched = await listAgentApprovals({ status: 'pending', run_id: runId }, apiBase, authFetch);
        const source = fetched.length > 0 ? fetched : rows.filter((r) => r.run_id === runId && (!r.status || r.status === 'pending'));
        const map: Record<string, Array<Record<string, unknown>>> = {};
        for (const row of source) {
          const built = buildGovernanceDecisions(row, 'approve', '');
          if (!built.ok) {
            setError(built.messageZh);
            setBusyKey(null);
            return;
          }
          map[row.lg_interrupt_id] = built.decisions;
        }
        const lids = Object.keys(map);
        if (lids.length === 0) {
          setError('该运行下没有可批量批准的待处理审批');
          setBusyKey(null);
          return;
        }
        const primary = lids[0];
        const other: Record<string, Array<Record<string, unknown>>> = {};
        for (const lid of lids.slice(1)) other[lid] = map[lid] ?? [];
        const requestId = reqIdsRef.current[batchKey] ?? newRequestId();
        reqIdsRef.current[batchKey] = requestId;
        await decideAgentApproval(
          primary,
          {
            request_id: requestId,
            decisions: map[primary] ?? [],
            ...(lids.length > 1 ? { other_decisions: other } : {}),
          },
          apiBase,
          authFetch,
        );
        delete reqIdsRef.current[batchKey];
        setNotice(`恢复已发起：一次提交该运行 ${lids.length} 项待办审批决策`);
        setReloadTick((n) => n + 1);
      } catch (err) {
        const text = err instanceof PlatformApiError ? err.messageZh : err instanceof Error ? err.message : '批量批准失败';
        setError(text || '批量批准失败');
      } finally {
        setBusyKey(null);
      }
    },
    [canApprove, rows, apiBase, authFetch],
  );

  const pendingRows = rows.filter((r) => !r.status || r.status === 'pending');
  const shownBatchRuns = new Set<string>();

  return (
    <section className="pa-hitl-agent-panel" data-testid="pa.gov.agent-approvals" aria-label="智能体审批待办">
      <div className="pa-hitl-card-head">
        <h3>智能体审批待办</h3>
        <label>
          状态筛选
          <select
            className="pa-chat-select"
            data-testid="pa.gov.agent-status-filter"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
          >
            <option value="pending">待处理 (pending)</option>
            <option value="all">全部 (all)</option>
            <option value="approved">已通过 (approved)</option>
            <option value="rejected">已驳回 (rejected)</option>
            <option value="resolved">已处理 (resolved)</option>
            <option value="cancelled">已取消 (cancelled)</option>
          </select>
        </label>
      </div>

      {notice ? (
        <div className="pa-hitl-resolved" data-testid="pa.gov.agent-notice" role="status">
          {notice}
        </div>
      ) : null}
      {error ? (
        <div className="pa-hitl-error" data-testid="pa.gov.agent-error" role="alert">
          {error}
        </div>
      ) : null}
      {rows.length === 0 ? <div data-testid="pa.gov.agent-empty">暂无符合条件的智能体审批待办</div> : null}

      {rows.map((item) => {
        const lid = item.lg_interrupt_id;
        const summaries = actionSummariesOf(item);
        const isPending = !item.status || item.status === 'pending';
        const sameRunPending = pendingRows.filter((r) => r.run_id === item.run_id);
        const runPendingCount = sameRunPending.length;
        let showBatch = false;
        if (isPending && item.run_id && runPendingCount > 1 && !shownBatchRuns.has(item.run_id)) {
          shownBatchRuns.add(item.run_id);
          showBatch = true;
        }
        return (
          <div key={lid} className="pa-hitl-panel-card" data-testid={`pa.gov.agent-item.${lid}`}>
            <div className="pa-hitl-card-head">
              <strong>智能体：{item.agent_id || '未知智能体'}</strong>
              <span>状态：{item.status || 'pending'} · 审批角色：{item.approver_role || 'dept_manager'}</span>
            </div>
            <div className="pa-hitl-card-head">
              <span>运行 ID：{item.run_id || '-'}</span>
              <button
                type="button"
                className="pa-hitl-btn"
                data-testid={`pa.gov.agent-open-chat.${lid}`}
                onClick={() => focusChatThread(item.thread_id ?? '', item.agent_id ?? '')}
              >
                查看会话
              </button>
            </div>
            {summaries.map((s, idx) => (
              <div key={`${lid}-sum-${idx}`}>
                <div>工具：{s.name}</div>
                <pre className="pa-hitl-args">{JSON.stringify(s.args, null, 2)}</pre>
              </div>
            ))}
            <input
              type="text"
              className="pa-chat-input"
              data-testid={`pa.gov.comment.${lid}`}
              placeholder="审批意见（驳回时必填）"
              value={comments[lid] ?? ''}
              onChange={(e) => setComments((prev) => ({ ...prev, [lid]: e.target.value }))}
            />
            <div className="pa-hitl-btn-row">
              <button
                type="button"
                className="pa-hitl-btn"
                data-testid={`pa.gov.agent-approve.${lid}`}
                disabled={!canApprove || !isPending || busyKey !== null}
                onClick={() => void submitSingle(item, 'approve')}
              >
                批准
              </button>
              <button
                type="button"
                className="pa-hitl-btn"
                data-testid={`pa.gov.agent-reject.${lid}`}
                disabled={!canApprove || !isPending || busyKey !== null}
                onClick={() => void submitSingle(item, 'reject')}
              >
                驳回
              </button>
              {showBatch ? (
                <button
                  type="button"
                  className="pa-hitl-btn"
                  data-testid={`pa.gov.agent-approve-all.${item.run_id}`}
                  disabled={!canApprove || busyKey !== null}
                  onClick={() => void submitBatchApprove(item.run_id)}
                >
                  一次批准该运行全部 {runPendingCount} 项待办
                </button>
              ) : null}
            </div>
            {!canApprove ? (
              <div className="pa-hitl-error" data-testid={`pa.gov.agent-noperm.${lid}`}>
                当前身份无审批权限 (approve)，批准与驳回按钮已禁用
              </div>
            ) : null}
          </div>
        );
      })}
    </section>
  );
}
