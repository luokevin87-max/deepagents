import { useCallback, useEffect, useRef, useState } from 'react';
import {
  ApiRequestError,
  DEFAULT_API_BASE,
  listInterruptTodos,
  resumeApprovalInterrupt,
} from './api/workflow-api';
import { formatApprovalPayloadSummary } from './approval-todo-panel';
import type { ApprovalDecision, ApprovalInterrupt } from './types/workflow-ir';

export type ApprovalStatusFilter = 'pending' | 'resolved' | 'cancelled' | 'all';

export interface ApprovalCenterProps {
  apiBase?: string;
  fetchImpl?: typeof fetch;
  pollIntervalMs?: number;
  permissions?: string[];
}

interface ActionModalState {
  item: ApprovalInterrupt;
  decision: ApprovalDecision;
  requestId: string;
}

function makeRequestId(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === 'function') {
    return c.randomUUID();
  }
  return `req-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function formatFailure(error: unknown): string {
  const status = error instanceof ApiRequestError ? error.status : undefined;
  const detail = error instanceof Error ? error.message : String(error);
  if (status === 403 || (!status && detail.includes('403'))) {
    return `无权限处理该审批（403）：${detail}。请切换到对应审批角色的身份后重试。`;
  }
  if (status === 409 || (!status && detail.includes('409'))) {
    return `审批冲突（409）：${detail}。该待办可能已被他人处理或正在恢复，可刷新列表确认或重试。`;
  }
  return `审批提交失败，可直接重试（将复用同一 request_id）：${detail}`;
}

function shortRunId(runId: string): string {
  return runId.length > 10 ? `${runId.slice(0, 8)}…` : runId;
}

function isHitlPayload(payload: Record<string, unknown>): boolean {
  if (payload.approval_kind === 'workflow_launch') return false;
  return Boolean(payload.is_hitl) || Array.isArray(payload.action_requests) || payload.approval_kind === 'interrupt';
}

export function approvalKindLabel(item: ApprovalInterrupt): { label: string; kind: string } {
  const payload = item.payload || {};
  if (payload.approval_kind === 'workflow_launch') {
    return { label: '启动前计划批准', kind: 'workflow_launch' };
  }
  if (isHitlPayload(payload)) {
    return { label: '运行中工具审批', kind: 'hitl' };
  }
  return { label: '运行中审批', kind: 'other' };
}

function shortArgText(value: unknown): string {
  const raw = typeof value === 'string' ? value : JSON.stringify(value);
  return raw.length > 80 ? `${raw.slice(0, 77)}...` : raw;
}

export function formatInterruptPayload(item: ApprovalInterrupt): string {
  const payload = item.payload || {};
  if (isHitlPayload(payload) && Array.isArray(payload.action_requests) && payload.action_requests.length > 0) {
    const parts = payload.action_requests.map((entry, idx) => {
      const req = (entry ?? {}) as Record<string, unknown>;
      const name = String(req.name ?? `工具${idx + 1}`);
      const args = (req.args ?? {}) as Record<string, unknown>;
      const argPairs = Object.entries(args).map(([k, v]) => `${k}=${shortArgText(v)}`).join(', ');
      return `${name}(${argPairs})`;
    });
    return `待审批工具 (${payload.action_requests.length} 项): ${parts.join('；')}`;
  }
  return formatApprovalPayloadSummary(payload);
}

/** 独立审批中心视图：状态筛选、手动刷新/可配轮询、弹窗审批与 request_id 幂等重试。 */
export function ApprovalCenter({
  apiBase = DEFAULT_API_BASE,
  fetchImpl,
  pollIntervalMs = 15000,
  permissions,
}: ApprovalCenterProps) {
  const [statusFilter, setStatusFilter] = useState<ApprovalStatusFilter>('pending');
  const [intervalMs, setIntervalMs] = useState<number>(pollIntervalMs);
  const [items, setItems] = useState<ApprovalInterrupt[]>([]);
  const [loading, setLoading] = useState<boolean>(false);
  const [errorText, setErrorText] = useState<string>('');
  const [modal, setModal] = useState<ActionModalState | null>(null);
  const [comment, setComment] = useState<string>('');
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [modalError, setModalError] = useState<string>('');
  const refreshGenRef = useRef<number>(0);

  const refresh = useCallback(async () => {
    const gen = ++refreshGenRef.current;
    setLoading(true);
    try {
      const rows = await listInterruptTodos(apiBase, statusFilter, fetchImpl);
      if (gen === refreshGenRef.current) {
        setItems(rows);
        setErrorText('');
      }
    } catch (error) {
      if (gen === refreshGenRef.current) {
        setErrorText(error instanceof Error ? error.message : String(error));
      }
    } finally {
      if (gen === refreshGenRef.current) {
        setLoading(false);
      }
    }
  }, [apiBase, fetchImpl, statusFilter]);

  useEffect(() => {
    void refresh();
    if (intervalMs <= 0) {
      return;
    }
    const timer = window.setInterval(() => {
      void refresh();
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [intervalMs, refresh]);

  const openModal = (item: ApprovalInterrupt, decision: ApprovalDecision) => {
    // Generate once per modal session; retries inside this modal reuse it verbatim.
    setModal({ item, decision, requestId: makeRequestId() });
    setComment('');
    setModalError('');
  };

  const closeModal = () => {
    if (submitting) {
      return;
    }
    setModal(null);
    setModalError('');
  };

  const submitModal = async () => {
    if (!modal || submitting) {
      return;
    }
    setSubmitting(true);
    setModalError('');
    try {
      await resumeApprovalInterrupt(
        apiBase,
        modal.item.run_id,
        modal.item.interrupt_id,
        modal.decision,
        comment,
        modal.requestId,
        fetchImpl,
      );
      setModal(null);
      await refresh();
    } catch (error) {
      setModalError(formatFailure(error));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section className="ac-root" data-testid="approval-center.view">
      <div className="ac-header">
        <div>
          <h2 className="ac-title">审批中心</h2>
          <div className="ac-subtitle">
            仅展示当前身份有权限处理的待办
            {permissions ? `（当前权限: ${permissions.length ? permissions.join(', ') : '无'}）` : ''}
          </div>
        </div>
        <div className="ac-controls">
          <label className="wf-input-item">
            状态筛选
            <select
              aria-label="审批状态筛选"
              data-testid="ac.status.filter"
              value={statusFilter}
              onChange={(event) => setStatusFilter(event.target.value as ApprovalStatusFilter)}
            >
              <option value="pending">待处理 (pending)</option>
              <option value="resolved">已通过/已处理 (resolved)</option>
              <option value="cancelled">已取消 (cancelled)</option>
              <option value="all">全部 (all)</option>
            </select>
          </label>
          <label className="wf-input-item">
            自动刷新
            <select
              aria-label="自动刷新间隔"
              data-testid="ac.poll.interval"
              value={intervalMs}
              onChange={(event) => setIntervalMs(Number(event.target.value))}
            >
              <option value={0}>关闭轮询</option>
              <option value={5000}>每 5 秒</option>
              <option value={15000}>每 15 秒</option>
              <option value={30000}>每 30 秒</option>
            </select>
          </label>
          <button
            type="button"
            className="wf-btn"
            data-testid="ac.refresh"
            disabled={loading}
            onClick={() => void refresh()}
          >
            {loading ? '刷新中…' : '刷新'}
          </button>
        </div>
      </div>

      {errorText ? (
        <div className="wf-run-error" role="alert" data-testid="ac.error">
          加载审批列表失败：{errorText}
        </div>
      ) : null}
      {items.length === 0 ? (
        <div className="wf-scope-tip" data-testid="ac.empty">
          当前筛选条件下暂无审批事项
        </div>
      ) : null}

      <div className="ac-list">
        {items.map((item) => {
          const kindInfo = approvalKindLabel(item);
          return (
          <div key={item.interrupt_id} className="ac-card" data-testid={`ac.item.${item.interrupt_id}`}>
            <div className="ac-card-main">
              <div className="ac-card-title">
                <strong>{item.title}</strong>
                <span className="ac-badge">角色: {item.approver_role}</span>
                <span className="ac-badge ac-badge-status">状态: {item.status}</span>
                <span className="ac-badge" data-testid={`ac.kind.${item.interrupt_id}`} data-approval-kind={kindInfo.kind}>
                  {kindInfo.label}
                </span>
              </div>
              <div className="ac-meta" data-testid={`ac.meta.${item.interrupt_id}`}>
                <span title={item.run_id}>运行: {shortRunId(item.run_id)}</span>
                <span>创建时间: {item.created_at ? new Date(item.created_at).toLocaleString() : '—'}</span>
                {item.resolved_by ? <span>处理人: {item.resolved_by}</span> : null}
              </div>
              <div className="ac-payload" data-testid={`ac.payload.${item.interrupt_id}`}>
                摘要：{formatInterruptPayload(item)}
              </div>
            </div>
            {item.status === 'pending' ? (
              <div className="ac-card-actions">
                <button
                  type="button"
                  className="wf-btn wf-btn-primary wf-btn-small"
                  data-testid={`ac.approve.${item.interrupt_id}`}
                  onClick={() => openModal(item, 'approve')}
                >
                  通过
                </button>
                <button
                  type="button"
                  className="wf-btn wf-btn-small"
                  data-testid={`ac.reject.${item.interrupt_id}`}
                  onClick={() => openModal(item, 'reject')}
                >
                  驳回
                </button>
              </div>
            ) : null}
          </div>
          );
        })}
      </div>

      {modal ? (
        <div className="ac-modal-backdrop">
          <div
            className="ac-modal"
            role="dialog"
            aria-modal="true"
            aria-label="审批操作确认"
            data-testid="ac.modal"
            data-request-id={modal.requestId}
          >
            <div className="ac-modal-title">
              {modal.decision === 'approve' ? '通过审批' : '驳回审批'} · {modal.item.title}
            </div>
            <div className="ac-meta">角色 {modal.item.approver_role} · 运行 {modal.item.run_id}</div>
            <div className="ac-request-id" data-testid="ac.modal.request-id">
              幂等 request_id：{modal.requestId}
            </div>
            <textarea
              className="ac-comment-input"
              aria-label="审批意见"
              data-testid="ac.modal.comment"
              placeholder="填写审批意见（可选）"
              value={comment}
              onChange={(event) => setComment(event.target.value)}
            />
            {modalError ? (
              <div className="wf-run-error" role="alert" data-testid="ac.modal.error">
                {modalError}
              </div>
            ) : null}
            <div className="ac-modal-actions">
              <button
                type="button"
                className="wf-btn wf-btn-primary"
                data-testid="ac.modal.confirm"
                disabled={submitting}
                onClick={() => void submitModal()}
              >
                {submitting ? '提交中…' : '确认提交'}
              </button>
              <button
                type="button"
                className="wf-btn"
                data-testid="ac.modal.cancel"
                disabled={submitting}
                onClick={closeModal}
              >
                取消
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </section>
  );
}
