import { useCallback, useEffect, useRef, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { decideAgentApproval, listAgentApprovals } from '../api-approvals';
import type { AgentApprovalView } from '../api-approvals';
import { PlatformApiError } from '../api-client';
import type { InterruptItem } from '../types';
import {
  ALL_DECISION_TYPES,
  DECISION_LABELS_ZH,
  approvalStatusLabelZh,
  buildResumeDecisionsMap,
  isDecisionType,
  resolveActionAllowed,
} from './hitl-decisions';
import type { ApprovalFormChoice, DecisionType, HitlActionRequest, HitlReviewConfig } from './hitl-decisions';
import '../../styles/platform-hitl.css';

export interface HitlApprovalCardProps {
  interrupts: InterruptItem[];
  runId: string | null;
  threadId: string | null;
  authFetch?: typeof fetch;
  apiBase?: string;
  disabled?: boolean;
  runStatus?: string;
  onSubmitted: (info: { runId: string }) => void | Promise<void>;
  onOpenGovernance?: () => void;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function newRequestId(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === 'function') return `req_${c.randomUUID().replace(/-/g, '')}`;
  return `req_${Date.now()}_${Math.random().toString(36).slice(2, 12)}`;
}

function toActions(item: InterruptItem): HitlActionRequest[] {
  const list = Array.isArray(item.action_requests) ? item.action_requests : [];
  return list.map((raw) => {
    const r = isRecord(raw) ? raw : {};
    return {
      name: typeof r.name === 'string' && r.name ? r.name : '未知工具',
      args: isRecord(r.args) ? r.args : {},
      ...(typeof r.description === 'string' ? { description: r.description } : {}),
    };
  });
}

function toReviewConfigs(item: InterruptItem): HitlReviewConfig[] {
  const list = Array.isArray(item.review_configs) ? item.review_configs : [];
  return list.map((raw) => {
    const r = isRecord(raw) ? raw : {};
    const allowed = Array.isArray(r.allowed_decisions) ? r.allowed_decisions.filter(isDecisionType) : undefined;
    return {
      ...(typeof r.action_name === 'string' ? { action_name: r.action_name } : {}),
      ...(allowed && allowed.length > 0 ? { allowed_decisions: allowed } : {}),
    };
  });
}

function defaultChoicesFor(item: InterruptItem): ApprovalFormChoice[] {
  const actions = toActions(item);
  const reviews = toReviewConfigs(item);
  return actions.map((act, idx) => ({
    selected: resolveActionAllowed(reviews, idx, act.name)[0] ?? 'approve',
    editedArgsText: JSON.stringify(act.args ?? {}, null, 2),
    message: '',
  }));
}

function jsonArgsError(text: string): string | null {
  try {
    const parsed: unknown = JSON.parse(text);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return '参数必须是 JSON 对象（不能是数组或基础类型）';
    }
    return null;
  } catch (err) {
    const reason = err instanceof Error ? err.message : String(err);
    return `参数 JSON 格式错误: ${reason}`;
  }
}

function decisionTypesLabel(decisions: Array<Record<string, unknown>>): string {
  const labels: string[] = [];
  for (const d of decisions) {
    const t = isRecord(d) && isDecisionType(d.type) ? d.type : null;
    if (t && !labels.includes(DECISION_LABELS_ZH[t])) labels.push(DECISION_LABELS_ZH[t]);
  }
  return labels.length > 0 ? labels.join('、') : '已提交决策';
}

interface LocalSubmitRecord {
  typesLabel: string;
  at: string;
}

export function HitlApprovalCard(props: HitlApprovalCardProps) {
  const apiBase = props.apiBase ?? DEFAULT_API_BASE;
  const { authFetch, runId } = props;
  const interrupts = Array.isArray(props.interrupts) ? props.interrupts : [];
  const [choicesByLid, setChoicesByLid] = useState<Record<string, ApprovalFormChoice[]>>(() => {
    const init: Record<string, ApprovalFormChoice[]> = {};
    for (const item of interrupts) init[item.id] = defaultChoicesFor(item);
    return init;
  });
  const [rowsByLid, setRowsByLid] = useState<Record<string, AgentApprovalView>>({});
  const [submittedByLid, setSubmittedByLid] = useState<Record<string, LocalSubmitRecord>>({});
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const reqIdRef = useRef<string>(newRequestId());

  const interruptKey = interrupts.map((i) => i.id).join(',');

  useEffect(() => {
    setChoicesByLid((prev) => {
      const next: Record<string, ApprovalFormChoice[]> = {};
      for (const item of interrupts) {
        const existing = prev[item.id];
        const defaults = defaultChoicesFor(item);
        next[item.id] =
          existing && existing.length === defaults.length
            ? existing.map((c, idx) => ({ ...defaults[idx], ...c, editedArgsText: c.editedArgsText ?? defaults[idx].editedArgsText }))
            : defaults;
      }
      return next;
    });
    reqIdRef.current = newRequestId();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [interruptKey]);

  useEffect(() => {
    let cancelled = false;
    if (!runId) {
      setRowsByLid({});
      return () => {
        cancelled = true;
      };
    }
    listAgentApprovals({ status: 'all', run_id: runId }, apiBase, authFetch)
      .then((rows) => {
        if (cancelled) return;
        const map: Record<string, AgentApprovalView> = {};
        for (const row of rows) {
          if (row && typeof row.lg_interrupt_id === 'string') map[row.lg_interrupt_id] = row;
        }
        setRowsByLid(map);
      })
      .catch(() => {
        // Approval row refresh is best-effort; local submission state still renders resolved summaries.
      });
    return () => {
      cancelled = true;
    };
  }, [runId, apiBase, authFetch, reloadTick, props.runStatus]);

  const updateChoices = useCallback((lid: string, updater: (prev: ApprovalFormChoice[]) => ApprovalFormChoice[]) => {
    setChoicesByLid((prev) => ({ ...prev, [lid]: updater(prev[lid] ?? []) }));
  }, []);

  const isCardResolved = useCallback(
    (item: InterruptItem): boolean => {
      if (submittedByLid[item.id]) return true;
      const row = rowsByLid[item.id];
      if (row && row.status && row.status !== 'pending') return true;
      return false;
    },
    [rowsByLid, submittedByLid],
  );

  const pendingInterrupts = interrupts.filter((item) => !isCardResolved(item));
  const resolvedItems = interrupts.filter((item) => isCardResolved(item));

  const handleSubmit = useCallback(async () => {
    if (submitting || props.disabled) return;
    setError(null);
    if (!runId) {
      setError('缺少运行 ID，无法提交审批决策');
      return;
    }
    if (pendingInterrupts.length === 0) {
      setError('当前没有待提交的审批项');
      return;
    }
    const built = buildResumeDecisionsMap(
      pendingInterrupts.map((item) => ({
        lgInterruptId: item.id,
        actions: toActions(item),
        reviewConfigs: toReviewConfigs(item),
        perActionChoices: choicesByLid[item.id] ?? defaultChoicesFor(item),
      })),
    );
    if (!built.ok) {
      setError(built.messageZh);
      return;
    }
    const lids = Object.keys(built.map);
    const primary = lids[0];
    const otherMap: Record<string, Array<Record<string, unknown>>> = {};
    for (const lid of lids.slice(1)) otherMap[lid] = built.map[lid];

    setSubmitting(true);
    try {
      await decideAgentApproval(
        primary,
        {
          request_id: reqIdRef.current,
          decisions: built.map[primary] ?? [],
          ...(lids.length > 1 ? { other_decisions: otherMap } : {}),
        },
        apiBase,
        authFetch,
      );
      const summary: Record<string, LocalSubmitRecord> = {};
      for (const lid of lids) {
        summary[lid] = { typesLabel: decisionTypesLabel(built.map[lid] ?? []), at: new Date().toISOString() };
      }
      setSubmittedByLid((prev) => ({ ...prev, ...summary }));
      reqIdRef.current = newRequestId();
      setReloadTick((n) => n + 1);
      setSubmitting(false);
      try {
        await props.onSubmitted({ runId });
      } catch {
        // Stream re-subscription errors are surfaced by the chat stream hook itself.
      }
      return;
    } catch (err) {
      const messageZh = err instanceof PlatformApiError ? err.messageZh : err instanceof Error ? err.message : '提交审批失败，请稍后重试';
      setError(messageZh || '提交审批失败，请稍后重试');
      if (err instanceof PlatformApiError && err.status === 409) setReloadTick((n) => n + 1);
      setSubmitting(false);
    }
  }, [submitting, props.disabled, runId, pendingInterrupts, choicesByLid, apiBase, authFetch, props]);

  const renderResolvedCard = (item: InterruptItem) => {
    const lid = item.id;
    const row = rowsByLid[lid];
    const localSubmitted = submittedByLid[lid];
    const storedDecisions = Array.isArray(row?.decisions) ? row.decisions : [];
    return (
      <div key={lid} className="pa-hitl-card" data-testid={`pa.hitl.card.${lid}`}>
        <div className="pa-hitl-card-head">
          <span>审批中断 #{lid.slice(0, 8)}</span>
          <span>已处理</span>
        </div>
        <div className="pa-hitl-resolved" data-testid={`pa.hitl.resolved.${lid}`}>
          <div>状态：{approvalStatusLabelZh(row?.status ?? (localSubmitted ? 'resuming' : 'resolved'))}</div>
          <div>已提交：{localSubmitted?.typesLabel ?? decisionTypesLabel(storedDecisions)}</div>
          <div>处理人：{row?.resolved_by || '当前用户'}</div>
        </div>
      </div>
    );
  };

  const renderPendingCard = (item: InterruptItem) => {
    const lid = item.id;
    const actions = toActions(item);
    const reviews = toReviewConfigs(item);
    const choices = choicesByLid[lid] ?? defaultChoicesFor(item);
    const multi = actions.length > 1;
    return (
      <div key={lid} className="pa-hitl-card" data-testid={`pa.hitl.card.${lid}`}>
        <div className="pa-hitl-card-head">
          <span>审批中断 #{lid.slice(0, 8)}</span>
          <span>待人工决策</span>
        </div>

        {actions.map((act, idx) => {
          const choice = choices[idx] ?? defaultChoicesFor(item)[idx];
          const allowed = resolveActionAllowed(reviews, idx, act.name);
          const editText = choice.editedArgsText ?? JSON.stringify(act.args ?? {}, null, 2);
          const editErr = choice.selected === 'edit' ? jsonArgsError(editText) : null;
          const btnId = (t: DecisionType) => (multi ? `pa.hitl.btn.${lid}.${idx}.${t}` : `pa.hitl.btn.${lid}.${t}`);
          return (
            <div key={`${lid}-${idx}`} className="pa-hitl-action-item" data-testid={`pa.hitl.action.${lid}.${idx}`}>
              <div>待执行工具：{act.name}</div>
              {act.description ? <div className="pa-hitl-action-desc">{act.description}</div> : null}
              <pre className="pa-hitl-args" data-testid={`pa.hitl.args.${lid}.${idx}`}>
                {JSON.stringify(act.args ?? {}, null, 2)}
              </pre>
              <div className="pa-hitl-btn-row" role="group" aria-label={`动作 ${idx + 1} 审批操作`}>
                {ALL_DECISION_TYPES.filter((t) => allowed.includes(t)).map((t) => (
                  <button
                    key={t}
                    type="button"
                    className={`pa-hitl-btn${choice.selected === t ? ' is-active' : ''}`}
                    data-testid={btnId(t)}
                    aria-pressed={choice.selected === t}
                    disabled={submitting || Boolean(props.disabled)}
                    onClick={() =>
                      updateChoices(lid, (prev) => prev.map((c, i) => (i === idx ? { ...c, selected: t } : c)))
                    }
                  >
                    {DECISION_LABELS_ZH[t]}
                  </button>
                ))}
              </div>

              {choice.selected === 'edit' ? (
                <>
                  <textarea
                    className="pa-hitl-textarea"
                    data-testid={multi ? `pa.hitl.edit-args.${lid}.${idx}` : `pa.hitl.edit-args.${lid}`}
                    rows={4}
                    value={editText}
                    onChange={(e) => {
                      const val = e.target.value;
                      updateChoices(lid, (prev) => prev.map((c, i) => (i === idx ? { ...c, editedArgsText: val } : c)));
                    }}
                  />
                  {editErr ? <div className="pa-hitl-error" role="alert">{editErr}</div> : null}
                </>
              ) : null}

              {choice.selected === 'reject' || choice.selected === 'respond' ? (
                <textarea
                  className="pa-hitl-textarea"
                  data-testid={multi ? `pa.hitl.message.${lid}.${idx}` : `pa.hitl.message.${lid}`}
                  rows={2}
                  placeholder={choice.selected === 'reject' ? '请输入驳回原因（必填）' : '请输入直接回复给模型的内容（必填）'}
                  value={choice.message ?? ''}
                  onChange={(e) => {
                    const val = e.target.value;
                    updateChoices(lid, (prev) => prev.map((c, i) => (i === idx ? { ...c, message: val } : c)));
                  }}
                />
              ) : null}
            </div>
          );
        })}
      </div>
    );
  };

  return (
    <div className="pa-hitl-list" data-testid="pa.hitl.list">
      {pendingInterrupts.map(renderPendingCard)}
      {resolvedItems.map(renderResolvedCard)}

      {error ? (
        <div className="pa-hitl-error" data-testid="pa.hitl.error" role="alert">
          {error}
        </div>
      ) : null}

      {resolvedItems.length > 0 ? (
        <div className="pa-hitl-history" data-testid="pa.hitl.history">
          已处理 {resolvedItems.length} 项审批：
          {resolvedItems.map((i) => approvalStatusLabelZh(rowsByLid[i.id]?.status ?? 'resuming')).join('、')}
        </div>
      ) : null}

      {pendingInterrupts.length > 0 ? (
        <button
          type="button"
          className="pa-hitl-submit"
          data-testid="pa.hitl.submit"
          disabled={submitting || Boolean(props.disabled)}
          onClick={() => void handleSubmit()}
        >
          {submitting ? '提交中…' : '提交审批决策'}
        </button>
      ) : null}

      {props.onOpenGovernance ? (
        <button type="button" className="pa-hitl-btn" data-testid="pa.hitl.open-governance" onClick={() => props.onOpenGovernance?.()}>
          前往治理中心处理
        </button>
      ) : null}
    </div>
  );
}
