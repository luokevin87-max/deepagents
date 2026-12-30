import { useEffect, useRef, useState } from 'react';
import {
  DEFAULT_API_BASE,
  listInterruptTodos,
  resumeApprovalInterrupt,
} from './api/workflow-api';
import type { ApprovalDecision, ApprovalInterrupt } from './types/workflow-ir';

const PAYLOAD_LABELS: Record<string, string> = {
  invoice_no: '发票号码',
  amount: '金额',
  seller: '销售方',
  verified: '查验结果',
};

/** Human-readable key-value payload summary for one approval todo row. */
export function formatApprovalPayloadSummary(payload: Record<string, unknown>): string {
  return Object.entries(payload)
    .map(([key, value]) => {
      const labelText = key === 'amount' && 'invoice_no' in payload ? '发票金额' : PAYLOAD_LABELS[key];
      const label = labelText ? `${labelText}(${key})` : key;
      const text = typeof value === 'object' && value !== null ? JSON.stringify(value) : String(value);
      return `${label}: ${text}`;
    })
    .join('; ');
}

function makeRequestId(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === 'function') {
    return c.randomUUID();
  }
  return `req-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

export interface ApprovalTodoPanelProps {
  todos?: ApprovalInterrupt[];
  onAction?: (
    item: ApprovalInterrupt,
    decision: ApprovalDecision,
    comment: string,
    requestId: string,
  ) => Promise<void>;
  apiBase?: string;
}

/** 工作台内嵌审批待办面板：payload 摘要、意见输入、通过/驳回防双击与 request_id 幂等。 */
export function ApprovalTodoPanel({ todos, onAction, apiBase = DEFAULT_API_BASE }: ApprovalTodoPanelProps) {
  const [localTodos, setLocalTodos] = useState<ApprovalInterrupt[]>([]);
  const [comments, setComments] = useState<Record<string, string>>({});
  const [pendingIds, setPendingIds] = useState<Set<string>>(new Set());
  const [errorText, setErrorText] = useState<string>('');
  const requestIdsRef = useRef<Record<string, string>>({});
  const isControlled = todos !== undefined;
  const items = todos ?? localTodos;

  useEffect(() => {
    if (isControlled) {
      return;
    }
    let cancelled = false;
    listInterruptTodos(apiBase, 'pending')
      .then((rows) => {
        if (!cancelled) {
          setLocalTodos(rows);
        }
      })
      .catch(() => {
        // Backend may be offline in pure editor demos; SSE events can still populate via App.
      });
    return () => {
      cancelled = true;
    };
  }, [apiBase, isControlled]);

  const handleClick = async (item: ApprovalInterrupt, decision: ApprovalDecision) => {
    if (pendingIds.has(item.interrupt_id)) {
      return;
    }
    const requestId =
      requestIdsRef.current[item.interrupt_id] ?? (requestIdsRef.current[item.interrupt_id] = makeRequestId());
    const comment = comments[item.interrupt_id] ?? '';
    setErrorText('');
    setPendingIds((prev) => new Set(prev).add(item.interrupt_id));
    try {
      if (onAction) {
        await onAction(item, decision, comment, requestId);
      } else {
        await resumeApprovalInterrupt(apiBase, item.run_id, item.interrupt_id, decision, comment, requestId);
      }
      setLocalTodos((prev) => prev.filter((t) => t.interrupt_id !== item.interrupt_id));
    } catch (error) {
      setErrorText(error instanceof Error ? error.message : String(error));
    } finally {
      setPendingIds((prev) => {
        const next = new Set(prev);
        next.delete(item.interrupt_id);
        return next;
      });
    }
  };

  return (
    <section className="wf-approval-todo-panel" data-testid="wf.approval-todo-panel">
      <div className="wf-panel-title">审批待办 ({items.length})</div>
      {errorText ? (
        <div className="wf-run-error" role="alert" data-testid="wf.todo.error">
          {errorText}
        </div>
      ) : null}
      {items.length === 0 ? <div className="wf-scope-tip" data-testid="wf.todo.empty">暂无待审批事项</div> : null}
      {items.map((item) => {
        const pending = pendingIds.has(item.interrupt_id);
        return (
          <div key={item.interrupt_id} className="wf-todo-item" data-testid={`wf.todo.item.${item.interrupt_id}`}>
            <div>
              <strong>{item.title}</strong> · 角色 {item.approver_role} · 节点 {item.node_id}
            </div>
            <div className="wf-detail-text">所属运行: {item.run_id}</div>
            <div className="wf-todo-payload" data-testid={`wf.todo.payload.${item.interrupt_id}`}>
              {formatApprovalPayloadSummary(item.payload)}
            </div>
            <input
              aria-label={`审批意见 ${item.interrupt_id}`}
              data-testid={`wf.todo.comment.${item.interrupt_id}`}
              placeholder="填写审批意见(可选)"
              value={comments[item.interrupt_id] ?? ''}
              onChange={(event) => setComments((prev) => ({ ...prev, [item.interrupt_id]: event.target.value }))}
            />
            <div className="wf-todo-actions">
              <button
                type="button"
                className="wf-btn wf-btn-primary wf-btn-small"
                data-testid={`wf.todo.approve.${item.interrupt_id}`}
                disabled={pending}
                onClick={() => void handleClick(item, 'approve')}
              >
                通过
              </button>
              <button
                type="button"
                className="wf-btn wf-btn-small"
                data-testid={`wf.todo.reject.${item.interrupt_id}`}
                disabled={pending}
                onClick={() => void handleClick(item, 'reject')}
              >
                驳回
              </button>
            </div>
          </div>
        );
      })}
    </section>
  );
}
