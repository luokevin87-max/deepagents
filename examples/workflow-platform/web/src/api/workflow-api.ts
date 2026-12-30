import { normalizeRegistryCatalog } from '../registry-catalog';
import type { RegistryCatalog } from '../registry-catalog';
import type {
  ApprovalDecision,
  ApprovalInterrupt,
  DraftRecord,
  MeInfo,
  ModuleItem,
  RunEventEnvelope,
  ValidationReport,
  WorkflowIR,
  WorkflowVersion,
} from '../types/workflow-ir';

export const DEFAULT_API_BASE =
  (import.meta.env.VITE_API_BASE_URL as string | undefined) ?? 'http://127.0.0.1:8000';

export interface RunHandle {
  run_id: string;
  thread_id: string;
  status: string;
  workflow_id?: string;
  mode?: 'draft' | 'published';
  version?: number | null;
  version_label?: string | null;
  ir_sha256?: string;
}

/** HTTP failure carrying `status` so callers can distinguish 409/403/422 handling. */
export class ApiRequestError extends Error {
  status: number;
  detail: string;
  payload: unknown;

  constructor(status: number, detail: string, payload: unknown) {
    super(detail);
    this.name = 'ApiRequestError';
    this.status = status;
    this.detail = detail;
    this.payload = payload;
    Object.setPrototypeOf(this, new.target.prototype);
  }
}

function detailMessage(body: unknown, status: number): string {
  if (body && typeof body === 'object') {
    const record = body as Record<string, unknown>;
    if (typeof record.detail === 'string') {
      return record.detail;
    }
  }
  return `后端请求失败 (HTTP ${status})`;
}

async function throwApiError(response: Response): Promise<never> {
  const payload = (await response.json().catch(() => ({}))) as unknown;
  throw new ApiRequestError(response.status, detailMessage(payload, response.status), payload);
}

export interface StartRunExtraOptions {
  mode?: 'draft' | 'published';
  version?: number | string;
}

export async function startWorkflowRun(
  baseUrl: string,
  workflowId: string,
  ir: WorkflowIR,
  input: Record<string, unknown>,
  fetchImpl: typeof fetch = fetch,
  options: StartRunExtraOptions = {},
): Promise<RunHandle> {
  const body: Record<string, unknown> = { ir, input, mode: options.mode ?? 'draft' };
  if (options.version !== undefined) {
    body.version = options.version;
  }
  const response = await fetchImpl(
    `${baseUrl.replace(/\/$/, '')}/api/v1/workflows/${encodeURIComponent(workflowId)}/runs`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    },
  );
  if (!response.ok) {
    const payload = (await response.json().catch(() => ({}))) as unknown;
    let message = detailMessage(payload, response.status);
    const report = (payload as Record<string, unknown>)?.validation_report as
      | ValidationReport
      | undefined;
    if (report?.issues?.length) {
      message = `${message}: ${report.issues[0].message_zh}`;
    }
    throw new ApiRequestError(response.status, message, payload);
  }
  return (await response.json()) as RunHandle;
}

/** Start a draft trial run pinned to the given IR snapshot (`mode: "draft"`). */
export function startDraftTrialRun(
  baseUrl: string,
  ir: WorkflowIR,
  input: Record<string, unknown>,
  fetchImpl: typeof fetch = fetch,
): Promise<RunHandle> {
  return startWorkflowRun(baseUrl, ir.workflow_id, ir, input, fetchImpl, { mode: 'draft' });
}

export async function validateWorkflowIr(
  baseUrl: string,
  workflowId: string,
  ir: WorkflowIR,
  fetchImpl: typeof fetch = fetch,
): Promise<ValidationReport> {
  const response = await fetchImpl(
    `${baseUrl.replace(/\/$/, '')}/api/v1/workflows/${encodeURIComponent(workflowId)}/validate`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ir }),
    },
  );
  const payload = (await response.json().catch(() => ({}))) as unknown;
  if (!response.ok) {
    throw new Error(detailMessage(payload, response.status));
  }
  return payload as ValidationReport;
}

export interface ConsumeSseOptions {
  lastEventId?: number;
  signal?: AbortSignal;
  fetchImpl?: typeof fetch;
}

/** Consume SSE `run.*`/`node.*` frames from fetch ReadableStream and invoke `onEvent`. */
export async function consumeRunSse(
  baseUrl: string,
  runId: string,
  onEvent: (event: RunEventEnvelope) => void,
  options: ConsumeSseOptions = {},
): Promise<RunEventEnvelope[]> {
  const headers: Record<string, string> = { Accept: 'text/event-stream' };
  if (options.lastEventId !== undefined) {
    headers['Last-Event-ID'] = String(options.lastEventId);
  }
  const fetchFn = options.fetchImpl ?? fetch;
  const response = await fetchFn(
    `${baseUrl.replace(/\/$/, '')}/api/v1/runs/${encodeURIComponent(runId)}/stream`,
    { headers, signal: options.signal },
  );
  if (!response.ok || !response.body) {
    let detail = `SSE 连接失败 (HTTP ${response.status})`;
    try {
      detail = detailMessage(await response.json(), response.status);
    } catch {
      // keep default message
    }
    throw new Error(detail);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  const events: RunEventEnvelope[] = [];
  let buffer = '';

  const handleBlock = (block: string): void => {
    const lines = block.split('\n');
    const dataLines = lines
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice('data:'.length).replace(/^ /, ''));
    if (dataLines.length === 0) {
      return;
    }
    const parsed = JSON.parse(dataLines.join('\n')) as RunEventEnvelope;
    events.push(parsed);
    onEvent(parsed);
  };

  for (;;) {
    const { value, done } = await reader.read();
    if (done) {
      buffer += decoder.decode();
      break;
    }
    buffer += decoder.decode(value, { stream: true });
    buffer = buffer.replace(/\r\n/g, '\n');
    let boundary = buffer.indexOf('\n\n');
    while (boundary >= 0) {
      const block = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      if (block.trim()) {
        handleBlock(block);
      }
      boundary = buffer.indexOf('\n\n');
    }
  }
  const tail = buffer.trim();
  if (tail) {
    handleBlock(tail);
  }
  return events;
}

function rootUrl(baseUrl: string): string {
  return baseUrl.replace(/\/$/, '');
}

const TERMINAL_SSE_TYPES = new Set(['run.completed', 'run.failed', 'run.cancelled']);

export interface ConsumeRunSseReconnectOptions {
  lastEventId?: number;
  signal?: AbortSignal;
  fetchImpl?: typeof fetch;
  maxReconnectAttempts?: number;
  reconnectDelayMs?: number;
  maxReconnectDelayMs?: number;
  shouldReconnect?: () => boolean;
  onReconnect?: (attempt: number, lastSeq: number) => void;
}

function sleepWithAbort(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal?.aborted) {
      resolve();
      return;
    }
    const finish = (): void => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', finish);
      resolve();
    };
    const timer = setTimeout(finish, ms);
    signal?.addEventListener('abort', finish, { once: true });
  });
}

/**
 * Consume SSE with automatic reconnect using `Last-Event-ID` after unexpected close.
 * Ignores heartbeat comment frames (handled by `consumeRunSse`) and skips replayed
 * business envelopes with `seq <= lastSeq` so overlapping reconnects never duplicate
 * node status callbacks. Stops once a terminal event arrives or `signal` aborts.
 */
export async function consumeRunSseWithReconnect(
  baseUrl: string,
  runId: string,
  onEvent: (event: RunEventEnvelope) => void,
  options: ConsumeRunSseReconnectOptions = {},
): Promise<RunEventEnvelope[]> {
  const maxAttempts = options.maxReconnectAttempts ?? 5;
  const baseDelay = options.reconnectDelayMs ?? 500;
  const maxDelay = options.maxReconnectDelayMs ?? 3000;
  const delivered: RunEventEnvelope[] = [];
  let lastSeq = options.lastEventId ?? 0;
  let sawTerminal = false;
  let attempt = 0;

  while (!options.signal?.aborted) {
    let streamFailed = false;
    let lastError: unknown;
    try {
      await consumeRunSse(
        baseUrl,
        runId,
        (event) => {
          if (sawTerminal) {
            return;
          }
          if (typeof event.seq === 'number') {
            if (event.seq <= lastSeq) {
              return;
            }
            lastSeq = event.seq;
          }
          delivered.push(event);
          if (TERMINAL_SSE_TYPES.has(event.type)) {
            sawTerminal = true;
          }
          onEvent(event);
        },
        {
          lastEventId: lastSeq > 0 ? lastSeq : undefined,
          signal: options.signal,
          fetchImpl: options.fetchImpl,
        },
      );
    } catch (error) {
      if (options.signal?.aborted) {
        break;
      }
      streamFailed = true;
      lastError = error;
    }

    if (sawTerminal || options.signal?.aborted) {
      break;
    }
    if (options.shouldReconnect && !options.shouldReconnect()) {
      break;
    }
    if (attempt >= maxAttempts) {
      if (streamFailed && lastError !== undefined) {
        throw lastError;
      }
      break;
    }
    attempt += 1;
    options.onReconnect?.(attempt, lastSeq);
    const delayMs = Math.min(maxDelay, baseDelay * 2 ** (attempt - 1));
    await sleepWithAbort(delayMs, options.signal);
  }
  return delivered;
}

/** Cancel a running or approval-paused workflow run (`POST /api/v1/runs/{run_id}/cancel`). */
export async function cancelWorkflowRun(
  baseUrl: string,
  runId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<Record<string, unknown>> {
  const response = await fetchImpl(`${rootUrl(baseUrl)}/api/v1/runs/${encodeURIComponent(runId)}/cancel`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
  });
  const payload = (await response.json().catch(() => ({}))) as unknown;
  if (!response.ok) {
    throw new Error(detailMessage(payload, response.status));
  }
  return (payload && typeof payload === 'object' ? payload : {}) as Record<string, unknown>;
}

/** Save workflow draft IR via `PUT /api/v1/workflows/{id}/draft`. */
export async function saveWorkflowDraft(
  baseUrl: string,
  workflowId: string,
  draftIr: WorkflowIR,
  options: { title?: string; expectedRevision?: number } = {},
  fetchImpl: typeof fetch = fetch,
): Promise<DraftRecord> {
  const body: Record<string, unknown> = { draft_ir: draftIr };
  if (options.title !== undefined) {
    body.title = options.title;
  }
  if (options.expectedRevision !== undefined) {
    body.expected_revision = options.expectedRevision;
  }
  const response = await fetchImpl(`${rootUrl(baseUrl)}/api/v1/workflows/${encodeURIComponent(workflowId)}/draft`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    await throwApiError(response);
  }
  return (await response.json()) as DraftRecord;
}

/** Publish an immutable workflow version (`POST /api/v1/workflows/{id}/publish`). */
export async function publishWorkflow(
  baseUrl: string,
  workflowId: string,
  options: { expectedRevision?: number; changeNote?: string } = {},
  fetchImpl: typeof fetch = fetch,
): Promise<WorkflowVersion> {
  const body: Record<string, unknown> = {};
  if (options.expectedRevision !== undefined) {
    body.expected_revision = options.expectedRevision;
  }
  if (options.changeNote !== undefined && options.changeNote !== '') {
    body.change_note = options.changeNote;
  }
  const response = await fetchImpl(
    `${rootUrl(baseUrl)}/api/v1/workflows/${encodeURIComponent(workflowId)}/publish`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    },
  );
  if (!response.ok) {
    await throwApiError(response);
  }
  return (await response.json()) as WorkflowVersion;
}

/** List published versions (`GET /api/v1/workflows/{id}/versions`), newest-first. */
export async function listWorkflowVersions(
  baseUrl: string,
  workflowId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<WorkflowVersion[]> {
  const response = await fetchImpl(
    `${rootUrl(baseUrl)}/api/v1/workflows/${encodeURIComponent(workflowId)}/versions`,
  );
  if (!response.ok) {
    await throwApiError(response);
  }
  const payload = (await response.json()) as unknown;
  if (Array.isArray(payload)) {
    return payload as WorkflowVersion[];
  }
  if (payload && typeof payload === 'object' && Array.isArray((payload as { versions?: unknown }).versions)) {
    return (payload as { versions: WorkflowVersion[] }).versions;
  }
  return [];
}

/** Read one immutable version snapshot (`GET /api/v1/workflows/{id}/versions/{version}`). */
export async function getWorkflowVersion(
  baseUrl: string,
  workflowId: string,
  version: number | string,
  fetchImpl: typeof fetch = fetch,
): Promise<WorkflowVersion> {
  const response = await fetchImpl(
    `${rootUrl(baseUrl)}/api/v1/workflows/${encodeURIComponent(workflowId)}/versions/${encodeURIComponent(String(version))}`,
  );
  if (!response.ok) {
    await throwApiError(response);
  }
  return (await response.json()) as WorkflowVersion;
}

/** List published business modules (`GET /api/v1/modules`). */
export async function listPublishedModules(
  baseUrl: string,
  fetchImpl: typeof fetch = fetch,
): Promise<ModuleItem[]> {
  const response = await fetchImpl(`${rootUrl(baseUrl)}/api/v1/modules`);
  if (!response.ok) {
    await throwApiError(response);
  }
  const payload = (await response.json()) as unknown;
  if (Array.isArray(payload)) {
    return payload as ModuleItem[];
  }
  if (payload && typeof payload === 'object' && Array.isArray((payload as { modules?: unknown }).modules)) {
    return (payload as { modules: ModuleItem[] }).modules;
  }
  return [];
}

/** Run a published module version (`POST /api/v1/modules/{module_id}/runs`). */
export async function startModuleRun(
  baseUrl: string,
  moduleId: string,
  input: Record<string, unknown>,
  version?: number | string,
  fetchImpl: typeof fetch = fetch,
): Promise<RunHandle> {
  const body: Record<string, unknown> = { input };
  if (version !== undefined) {
    body.version = version;
  }
  const response = await fetchImpl(
    `${rootUrl(baseUrl)}/api/v1/modules/${encodeURIComponent(moduleId)}/runs`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    },
  );
  if (!response.ok) {
    await throwApiError(response);
  }
  return (await response.json()) as RunHandle;
}

/** Load pre-registered agent templates, tools, and approver roles (`GET /api/v1/registries`). */
export async function fetchRegistryCatalog(
  baseUrl: string,
  fetchImpl: typeof fetch = fetch,
): Promise<RegistryCatalog> {
  const response = await fetchImpl(`${rootUrl(baseUrl)}/api/v1/registries`);
  if (!response.ok) {
    throw new ApiRequestError(response.status, `加载注册目录失败 (HTTP ${response.status})`, null);
  }
  const payload = (await response.json().catch(() => ({}))) as unknown;
  return normalizeRegistryCatalog(payload);
}

/** Load the Chinese business template catalog (`GET /api/v1/templates`). */
export async function fetchBusinessTemplates(
  baseUrl: string,
  fetchImpl: typeof fetch = fetch,
): Promise<import('../business-templates').BusinessTemplateItem[]> {
  const response = await fetchImpl(`${rootUrl(baseUrl)}/api/v1/templates`);
  if (!response.ok) {
    throw new ApiRequestError(response.status, `加载模板目录失败 (HTTP ${response.status})`, null);
  }
  const payload = (await response.json().catch(() => ({}))) as { templates?: unknown };
  if (!Array.isArray(payload.templates)) {
    throw new Error('模板目录响应格式不正确');
  }
  return payload.templates as import('../business-templates').BusinessTemplateItem[];
}

/** Load workflow draft IR via `GET /api/v1/workflows/{id}/draft`. */
export async function getWorkflowDraft(
  baseUrl: string,
  workflowId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<DraftRecord> {
  const response = await fetchImpl(`${rootUrl(baseUrl)}/api/v1/workflows/${encodeURIComponent(workflowId)}/draft`);
  const payload = (await response.json().catch(() => ({}))) as unknown;
  if (!response.ok) {
    throw new Error(detailMessage(payload, response.status));
  }
  return payload as DraftRecord;
}

function extractInterruptList(payload: unknown): ApprovalInterrupt[] {
  if (Array.isArray(payload)) {
    return payload as ApprovalInterrupt[];
  }
  if (payload && typeof payload === 'object' && Array.isArray((payload as { interrupts?: unknown }).interrupts)) {
    return (payload as { interrupts: ApprovalInterrupt[] }).interrupts;
  }
  return [];
}

/** Fetch interrupt todos (defaults to `status=pending`). */
export async function listInterruptTodos(
  baseUrl: string,
  status: string = 'pending',
  fetchImpl: typeof fetch = fetch,
): Promise<ApprovalInterrupt[]> {
  const response = await fetchImpl(
    `${rootUrl(baseUrl)}/api/v1/interrupts?status=${encodeURIComponent(status)}`,
  );
  const payload = (await response.json().catch(() => ({}))) as unknown;
  if (!response.ok) {
    throw new ApiRequestError(response.status, detailMessage(payload, response.status), payload);
  }
  return extractInterruptList(payload);
}

/** Resume one pending interrupt with decision, comment, and idempotency `request_id`. */
export async function resumeApprovalInterrupt(
  baseUrl: string,
  runId: string,
  interruptId: string,
  decision: ApprovalDecision,
  comment: string,
  requestId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<Record<string, unknown>> {
  const url = `${rootUrl(baseUrl)}/api/v1/runs/${encodeURIComponent(runId)}/interrupts/${encodeURIComponent(interruptId)}/resume`;
  const response = await fetchImpl(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision, comment, request_id: requestId }),
  });
  const payload = (await response.json().catch(() => ({}))) as unknown;
  if (!response.ok) {
    throw new ApiRequestError(response.status, detailMessage(payload, response.status), payload);
  }
  return (payload && typeof payload === 'object' ? payload : {}) as Record<string, unknown>;
}

/** Fetch current caller identity and granted permissions (`GET /api/v1/me`). */
export async function fetchMe(
  baseUrl: string,
  fetchImpl: typeof fetch = fetch,
): Promise<MeInfo> {
  const response = await fetchImpl(`${rootUrl(baseUrl)}/api/v1/me`);
  const payload = (await response.json().catch(() => ({}))) as unknown;
  if (!response.ok) {
    throw new ApiRequestError(response.status, detailMessage(payload, response.status), payload);
  }
  if (
    !payload ||
    typeof payload !== 'object' ||
    !Array.isArray((payload as { permissions?: unknown }).permissions)
  ) {
    throw new ApiRequestError(response.status, '身份接口返回格式无效', payload);
  }
  return payload as MeInfo;
}
