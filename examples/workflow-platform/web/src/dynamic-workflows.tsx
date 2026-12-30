import { useCallback, useEffect, useRef, useState } from 'react';
import { DEFAULT_API_BASE, consumeRunSse } from './api/workflow-api';
import type { RunEventEnvelope } from './types/workflow-ir';

export interface DynamicWorkflowsPanelProps {
  apiBase?: string;
  headers?: Record<string, string>;
  onOpenApprovalCenter?: () => void;
}

interface WorkflowMeta {
  name?: string;
  description?: string;
  phases?: string[];
  [key: string]: unknown;
}

interface DynamicAsset {
  asset_id?: string;
  name: string;
  version: number;
  version_label?: string;
  sha256: string;
  meta: WorkflowMeta;
  roster?: string[];
  phases?: string[];
  owner: string;
  risk: string;
  approval_required?: boolean;
}

interface DryRunSummary {
  phases?: string[];
  duration_ms?: number;
  task_count?: number;
}

interface DraftPayload {
  script: string;
  meta: WorkflowMeta;
  sha256: string;
  roster?: string[];
  dry_run_summary?: DryRunSummary | null;
  attempts?: number;
  approved?: boolean;
}

interface DraftIssue {
  line?: number;
  rule?: string;
  message?: string;
  expected?: unknown;
}

interface SubagentRow {
  id: string;
  subagent_type?: string;
  label?: string;
  status?: string;
  duration_ms?: number;
  error?: string;
}

interface NodeState {
  status?: string;
  title?: string;
}

interface RunDetail {
  run_id: string;
  status: string;
  root_run_id?: string | null;
  parent_run_id?: string | null;
  asset_name?: string;
  asset_version?: number;
  node_states?: Record<string, NodeState>;
  cost_usd?: number;
  total_tokens?: number;
  subagents?: SubagentRow[];
}

interface InterruptNotice {
  interrupt_id: string;
  node_id?: string;
  title?: string;
  approver_role?: string;
  payload?: { approval_kind?: string } & Record<string, unknown>;
}

function extractErrorDetail(body: unknown, fallback: string): string {
  if (body && typeof body === 'object') {
    const record = body as Record<string, unknown>;
    if (typeof record.detail === 'string') {
      return record.detail;
    }
  }
  return fallback;
}

function extractIssues(body: unknown): DraftIssue[] {
  if (body && typeof body === 'object') {
    const record = body as Record<string, unknown>;
    if (Array.isArray(record.issues)) {
      return record.issues as DraftIssue[];
    }
  }
  return [];
}

function upsertSubagent(rows: SubagentRow[], incoming: SubagentRow): SubagentRow[] {
  const index = rows.findIndex((r) => r.id === incoming.id);
  if (index < 0) {
    return [...rows, incoming];
  }
  const next = rows.slice();
  next[index] = { ...next[index], ...incoming };
  return next;
}

const LAST_DYNAMIC_RUN_STORAGE_KEY = 'wf.dynamic.lastRunId';
const CANCELLABLE_RUN_STATUSES = new Set(['pending', 'running', 'interrupted']);

function rememberLastRunId(runId: string): void {
  try {
    window.sessionStorage.setItem(LAST_DYNAMIC_RUN_STORAGE_KEY, runId);
  } catch {
    // sessionStorage may be unavailable in restricted browser contexts
  }
}

function recallLastRunId(): string | null {
  try {
    return window.sessionStorage.getItem(LAST_DYNAMIC_RUN_STORAGE_KEY);
  } catch {
    return null;
  }
}

function statusLabel(status: string): string {
  const map: Record<string, string> = {
    pending: '待执行',
    running: '运行中',
    interrupted: '等待审批',
    succeeded: '已成功',
    failed: '已失败',
    cancelled: '已取消',
    completed: '已完成',
  };
  return map[status] ?? status;
}

export function DynamicWorkflowsPanel(props: DynamicWorkflowsPanelProps) {
  const base = (props.apiBase ?? DEFAULT_API_BASE).replace(/\/$/, '');
  const extraHeaders = props.headers;
  const { onOpenApprovalCenter } = props;

  const [goal, setGoal] = useState('');
  const [drafting, setDrafting] = useState(false);
  const [draft, setDraft] = useState<DraftPayload | null>(null);
  const [draftError, setDraftError] = useState<string | null>(null);
  const [draftIssues, setDraftIssues] = useState<DraftIssue[]>([]);

  const [owner, setOwner] = useState('本地负责人');
  const [risk, setRisk] = useState('medium');
  const [saving, setSaving] = useState(false);
  const [saveNotice, setSaveNotice] = useState<string | null>(null);

  const [assets, setAssets] = useState<DynamicAsset[]>([]);
  const [listError, setListError] = useState<string | null>(null);
  const [runInputs, setRunInputs] = useState<Record<string, string>>({});

  const [run, setRun] = useState<RunDetail | null>(null);
  const [runError, setRunError] = useState<string | null>(null);
  const [phaseStatus, setPhaseStatus] = useState<Record<string, string>>({});
  const [phaseOrder, setPhaseOrder] = useState<string[]>([]);
  const [subagents, setSubagents] = useState<SubagentRow[]>([]);
  const [cost, setCost] = useState<{ cost_usd: number; total_tokens: number } | null>(null);
  const [interruptNotice, setInterruptNotice] = useState<InterruptNotice | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const activeRunIdRef = useRef<string | null>(null);

  const buildHeaders = useCallback(
    (jsonBody: boolean): Record<string, string> => ({
      ...(jsonBody ? { 'Content-Type': 'application/json' } : {}),
      Accept: 'application/json',
      ...(extraHeaders ?? {}),
    }),
    [extraHeaders],
  );

  const loadAssets = useCallback(async () => {
    try {
      const resp = await fetch(`${base}/api/v1/dynamic-workflows`, { headers: buildHeaders(false) });
      const body = (await resp.json()) as { assets?: DynamicAsset[]; items?: DynamicAsset[] };
      if (resp.ok) {
        setAssets(body.assets ?? body.items ?? []);
        setListError(null);
      } else {
        setListError(extractErrorDetail(body, `资产列表加载失败 (HTTP ${resp.status})`));
      }
    } catch (err) {
      setListError(err instanceof Error ? err.message : '资产列表加载失败');
    }
  }, [base, buildHeaders]);

  useEffect(() => {
    void loadAssets();
    return () => {
      abortRef.current?.abort();
    };
  }, [loadAssets]);

  const applyRunDetail = useCallback((detail: RunDetail) => {
    setRun(detail);
    if (detail.node_states) {
      const nextStatus: Record<string, string> = {};
      const keys = Object.keys(detail.node_states);
      for (const key of keys) {
        nextStatus[key] = detail.node_states[key]?.status ?? 'pending';
      }
      setPhaseStatus((prev) => ({ ...prev, ...nextStatus }));
      setPhaseOrder((prev) => (prev.length > 0 ? prev : keys));
    }
    if (Array.isArray(detail.subagents) && detail.subagents.length > 0) {
      setSubagents((prev) => detail.subagents!.reduce((acc, item) => upsertSubagent(acc, item), prev));
    }
    if (typeof detail.cost_usd === 'number' || typeof detail.total_tokens === 'number') {
      setCost({ cost_usd: detail.cost_usd ?? 0, total_tokens: detail.total_tokens ?? 0 });
    }
  }, []);

  const refreshRun = useCallback(
    async (runId: string, signal?: AbortSignal) => {
      try {
        const resp = await fetch(`${base}/api/v1/runs/${encodeURIComponent(runId)}`, {
          headers: buildHeaders(false),
          signal,
        });
        if (resp.ok) {
          applyRunDetail((await resp.json()) as RunDetail);
        }
      } catch {
        // ignore aborted/failed background refresh
      }
    },
    [applyRunDetail, base, buildHeaders],
  );

  const handleSseEvent = useCallback(
    (event: RunEventEnvelope) => {
      const data = event.data ?? {};
      if (event.type === 'phase.started' || event.type === 'phase.completed') {
        const phase = String(data.phase ?? '');
        if (phase) {
          const status = event.type === 'phase.started' ? 'running' : 'succeeded';
          setPhaseStatus((prev) => ({ ...prev, [phase]: status }));
          setPhaseOrder((prev) => (prev.includes(phase) ? prev : [...prev, phase]));
        }
      } else if (event.type === 'subagent.started' || event.type === 'subagent.completed' || event.type === 'subagent.failed') {
        const id = String(data.id ?? '');
        if (id) {
          const status = event.type === 'subagent.started' ? 'running' : event.type === 'subagent.completed' ? 'completed' : 'failed';
          setSubagents((prev) =>
            upsertSubagent(prev, {
              id,
              subagent_type: typeof data.subagent_type === 'string' ? data.subagent_type : undefined,
              label: typeof data.label === 'string' ? data.label : undefined,
              status,
              duration_ms: typeof data.duration_ms === 'number' ? data.duration_ms : undefined,
            }),
          );
        }
      } else if (event.type === 'interrupt') {
        setInterruptNotice({
          interrupt_id: String(data.interrupt_id ?? ''),
          node_id: typeof data.node_id === 'string' ? data.node_id : undefined,
          title: typeof data.title === 'string' ? data.title : undefined,
          approver_role: typeof data.approver_role === 'string' ? data.approver_role : undefined,
          payload: (data.payload as InterruptNotice['payload']) ?? undefined,
        });
      } else if (event.type === 'cost.settled') {
        setCost({
          cost_usd: typeof data.cost_usd === 'number' ? data.cost_usd : 0,
          total_tokens: typeof data.total_tokens === 'number' ? data.total_tokens : 0,
        });
      } else if (event.type === 'run.started' || event.type === 'run.resumed') {
        setRun((prev) => (prev ? { ...prev, status: 'running' } : prev));
      } else if (event.type === 'run.completed' || event.type === 'run.failed' || event.type === 'run.cancelled') {
        const nextStatus = event.type === 'run.completed' ? 'succeeded' : event.type === 'run.failed' ? 'failed' : 'cancelled';
        setRun((prev) => (prev ? { ...prev, status: nextStatus } : prev));
        if (activeRunIdRef.current) {
          void refreshRun(activeRunIdRef.current);
        }
      }
    },
    [refreshRun],
  );

  const watchRun = useCallback(
    async (runId: string) => {
      activeRunIdRef.current = runId;
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      try {
        await consumeRunSse(base, runId, handleSseEvent, { lastEventId: 0, signal: controller.signal });
      } catch {
        // fall back to detail refresh below when SSE is unavailable
      }
      if (!controller.signal.aborted) {
        await refreshRun(runId, controller.signal);
      }
    },
    [base, handleSseEvent, refreshRun],
  );

  const restoredRunIdRef = useRef<string | null>(null);
  useEffect(() => {
    const lastRunId = recallLastRunId();
    if (!lastRunId || restoredRunIdRef.current === lastRunId) {
      return;
    }
    restoredRunIdRef.current = lastRunId;
    void refreshRun(lastRunId).then(() => watchRun(lastRunId));
  }, [refreshRun, watchRun]);

  const handleCancelRun = async () => {
    if (!run) {
      return;
    }
    setRunError(null);
    try {
      const resp = await fetch(`${base}/api/v1/runs/${encodeURIComponent(run.run_id)}/cancel`, {
        method: 'POST',
        headers: buildHeaders(true),
      });
      const body = (await resp.json()) as { status?: string; detail?: string };
      if (!resp.ok) {
        setRunError(extractErrorDetail(body, `取消运行失败 (HTTP ${resp.status})`));
        return;
      }
      setRun((prev) => (prev ? { ...prev, status: body.status ?? 'cancelled' } : prev));
      await refreshRun(run.run_id);
    } catch (err) {
      setRunError(err instanceof Error ? err.message : '取消运行请求失败');
    }
  };

  const handleDraft = async () => {
    if (!goal.trim()) {
      setDraftError('请先填写业务目标');
      return;
    }
    setDrafting(true);
    setDraftError(null);
    setDraftIssues([]);
    setSaveNotice(null);
    try {
      const resp = await fetch(`${base}/api/v1/dynamic-workflows/draft`, {
        method: 'POST',
        headers: buildHeaders(true),
        body: JSON.stringify({ goal: goal.trim(), max_rounds: 3 }),
      });
      const body = (await resp.json()) as DraftPayload & Record<string, unknown>;
      if (!resp.ok) {
        setDraft(null);
        setDraftError(extractErrorDetail(body, `起草失败 (HTTP ${resp.status})`));
        setDraftIssues(extractIssues(body));
      } else {
        setDraft(body);
      }
    } catch (err) {
      setDraftError(err instanceof Error ? err.message : '起草请求失败');
    } finally {
      setDrafting(false);
    }
  };

  const handleSaveAsset = async () => {
    if (!draft) {
      return;
    }
    setSaving(true);
    setDraftError(null);
    setSaveNotice(null);
    try {
      const resp = await fetch(`${base}/api/v1/dynamic-workflows`, {
        method: 'POST',
        headers: buildHeaders(true),
        body: JSON.stringify({
          approved: true,
          script: draft.script,
          name: draft.meta?.name,
          owner,
          risk,
        }),
      });
      const body = (await resp.json()) as DynamicAsset & { detail?: string };
      if (!resp.ok) {
        setDraftError(extractErrorDetail(body, `资产保存失败 (HTTP ${resp.status})`));
        setDraftIssues(extractIssues(body));
      } else {
        setSaveNotice(`已批准并保存资产 ${body.name} v${body.version}`);
        await loadAssets();
      }
    } catch (err) {
      setDraftError(err instanceof Error ? err.message : '资产保存请求失败');
    } finally {
      setSaving(false);
    }
  };

  const handleRunAsset = async (asset: DynamicAsset) => {
    const key = `${asset.name}@${asset.version}`;
    const rawInput = runInputs[key] ?? '{}';
    let parsedInput: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(rawInput || '{}');
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        setRunError('运行输入必须是 JSON 对象');
        return;
      }
      parsedInput = parsed as Record<string, unknown>;
    } catch {
      setRunError('运行输入不是合法 JSON');
      return;
    }
    setRunError(null);
    setInterruptNotice(null);
    setCost(null);
    setSubagents([]);
    const phases = asset.phases ?? asset.meta.phases ?? [];
    setPhaseOrder(phases);
    const initialStatus: Record<string, string> = {};
    for (const phase of phases) {
      initialStatus[phase] = 'pending';
    }
    setPhaseStatus(initialStatus);
    try {
      const resp = await fetch(`${base}/api/v1/dynamic-workflows/${encodeURIComponent(asset.name)}/runs`, {
        method: 'POST',
        headers: buildHeaders(true),
        body: JSON.stringify({ input: parsedInput, version: asset.version }),
      });
      const body = (await resp.json()) as RunDetail & { detail?: string };
      if (!resp.ok) {
        setRunError(extractErrorDetail(body, `启动动态工作流失败 (HTTP ${resp.status})`));
        return;
      }
      activeRunIdRef.current = body.run_id;
      rememberLastRunId(body.run_id);
      applyRunDetail(body);
      void watchRun(body.run_id);
    } catch (err) {
      setRunError(err instanceof Error ? err.message : '启动动态工作流失败');
    }
  };

  const effectivePhases = phaseOrder.length > 0 ? phaseOrder : (run?.asset_name ? Object.keys(run.node_states ?? {}) : []);

  return (
    <section className="wf-dynamic-panel" data-testid="dyn.panel" aria-label="动态工作流">
      <h2>动态工作流</h2>

      <div className="wf-dynamic-block" data-testid="dyn.draft.block">
        <h3>模型起草动态脚本</h3>
        <textarea
          aria-label="业务目标"
          data-testid="dyn.goal.input"
          placeholder="描述需要模型起草的动态工作流目标"
          value={goal}
          onChange={(e) => setGoal(e.target.value)}
          rows={3}
        />
        <div>
          <button type="button" data-testid="dyn.draft.button" onClick={() => void handleDraft()} disabled={drafting}>
            {drafting ? '起草校验中...' : '起草并校验干跑'}
          </button>
          <span> 未批准前草稿不会落库（草稿不写资产表）。</span>
        </div>
        {draftError ? <div role="alert" data-testid="dyn.draft.error">{draftError}</div> : null}
        {draftIssues.length > 0 ? (
          <ul data-testid="dyn.draft.issues">
            {draftIssues.map((issue, idx) => (
              <li key={idx}>
                第 {issue.line ?? '?'} 行 [{issue.rule ?? 'rule'}]: {issue.message ?? ''}
              </li>
            ))}
          </ul>
        ) : null}
        {draft ? (
          <div data-testid="dyn.draft.result">
            <div>脚本 sha256: {draft.sha256}</div>
            <div>起草轮次: {draft.attempts ?? 1}</div>
            <textarea aria-label="起草脚本预览" readOnly value={draft.script} rows={8} />
            <div data-testid="dyn.draft.phases">
              meta.phases: {(draft.meta?.phases ?? []).join(' -> ')}
            </div>
            <div data-testid="dyn.draft.roster">子代理名册: {(draft.roster ?? []).join(', ') || '无'}</div>
            <div data-testid="dyn.draft.dry-run">
              干跑摘要: 阶段 {((draft.dry_run_summary?.phases) ?? []).join(' / ') || (draft.meta?.phases ?? []).join(' / ')}; 耗时{' '}
              {draft.dry_run_summary?.duration_ms ?? 0} ms; 实际派发 task_count={draft.dry_run_summary?.task_count ?? 0}
            </div>
          </div>
        ) : null}
        <div>
          <label>
            负责人 owner
            <input aria-label="资产负责人" data-testid="dyn.owner.input" value={owner} onChange={(e) => setOwner(e.target.value)} />
          </label>
          <label>
            风险等级 risk
            <select aria-label="资产风险等级" data-testid="dyn.risk.select" value={risk} onChange={(e) => setRisk(e.target.value)}>
              <option value="low">low</option>
              <option value="medium">medium</option>
              <option value="high">high</option>
            </select>
          </label>
          <button type="button" data-testid="dyn.save.button" disabled={!draft || saving} onClick={() => void handleSaveAsset()}>
            人工批准并保存资产
          </button>
        </div>
        {saveNotice ? <div data-testid="dyn.save.notice">{saveNotice}</div> : null}
      </div>

      <div className="wf-dynamic-block" data-testid="dyn.assets.block">
        <h3>动态工作流资产</h3>
        {listError ? <div role="alert">{listError}</div> : null}
        {assets.length === 0 ? <div>暂无已登记的动态工作流资产</div> : null}
        <ul>
          {assets.map((asset) => {
            const key = `${asset.name}@${asset.version}`;
            return (
              <li key={key} data-testid={`dyn.asset.${asset.name}.v${asset.version}`}>
                <strong>{asset.name}</strong> v{asset.version} · sha256 {asset.sha256.slice(0, 12)} · 负责人 {asset.owner} · 风险 {asset.risk}
                <div>阶段: {(asset.phases ?? asset.meta?.phases ?? []).join(' -> ')}</div>
                <label>
                  运行输入 JSON
                  <textarea
                    aria-label={`${asset.name} 运行输入`}
                    data-testid={`dyn.run-input.${key}`}
                    value={runInputs[key] ?? '{}'}
                    onChange={(e) => setRunInputs((prev) => ({ ...prev, [key]: e.target.value }))}
                    rows={2}
                  />
                </label>
                <button type="button" data-testid={`dyn.run.${key}`} onClick={() => void handleRunAsset(asset)}>
                  运行
                </button>
              </li>
            );
          })}
        </ul>
      </div>

      {runError ? <div role="alert" data-testid="dyn.run.error">{runError}</div> : null}
      {run ? (
        <div className="wf-dynamic-block" data-testid="dyn.run.detail">
          <h3>运行进度</h3>
          <div data-testid="dyn.run.id">run_id: {run.run_id}</div>
          <div data-testid="dyn.run.status">status: {run.status} ({statusLabel(run.status)})</div>
          <div>
            <button
              type="button"
              data-testid="dyn.cancel.button"
              disabled={!CANCELLABLE_RUN_STATUSES.has(run.status)}
              onClick={() => void handleCancelRun()}
            >
              取消运行
            </button>
          </div>
          <div data-testid="dyn.run.root">root_run_id: {run.root_run_id ?? run.run_id}</div>
          <div data-testid="dyn.run.parent">parent_run_id: {run.parent_run_id ?? '无'}</div>
          <div data-testid="dyn.run.cost">
            cost_usd: {(cost?.cost_usd ?? run.cost_usd ?? 0).toFixed(6)} · total_tokens: {cost?.total_tokens ?? run.total_tokens ?? 0}
          </div>
          <ul data-testid="dyn.run.phases">
            {effectivePhases.map((phase) => (
              <li key={phase} data-testid={`dyn.phase.${phase}`}>
                {phase}: {phaseStatus[phase] ?? run.node_states?.[phase]?.status ?? 'pending'}
              </li>
            ))}
          </ul>
          <ul data-testid="dyn.run.subagents">
            {subagents.map((item) => (
              <li key={item.id} data-testid={`dyn.subagent.${item.id}`}>
                {item.subagent_type ?? '子代理'}: {item.status ?? 'running'}
                {typeof item.duration_ms === 'number' ? ` (${item.duration_ms} ms)` : ''}
              </li>
            ))}
          </ul>
          {run.status === 'interrupted' ? (
            <div data-testid="dyn.run.interrupted-hint">
              <div>
                {interruptNotice?.payload?.approval_kind === 'workflow_launch' || !interruptNotice
                  ? '当前运行处于审批暂停（启动审批 workflow_launch 或待确认审批）。'
                  : `当前等待运行中工具审批（approval_kind=${interruptNotice.payload?.approval_kind ?? 'interrupt'}）：${interruptNotice.title ?? ''}`}
              </div>
              <button type="button" data-testid="dyn.open-approval.button" onClick={() => onOpenApprovalCenter?.()}>
                前往审批中心处理
              </button>
            </div>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
