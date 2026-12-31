import { DEFAULT_API_BASE } from '../api/workflow-api';
import { PlatformApiError, platformRequest } from './api-client';
import type {
  AgentEventEnvelope,
  ChatRunInfo,
  InterruptItem,
  ThreadInfo,
} from './types';

const RUNTIME_PREFIX = '/api/v1/agent-runtime';

export interface RuntimeModelOption {
  id: string;
  label: string;
  kind?: string;
  badge?: string;
}

export interface RuntimeModelsResponse {
  models: RuntimeModelOption[];
  gateway_configured: boolean;
  default_model: string;
  gateway_label: string;
}

export interface GatewayStatus {
  configured: boolean;
  mode: string;
  label: string;
  default_model: string;
}

export interface ThreadStateSnapshot {
  thread_id: string;
  messages: Array<Record<string, unknown>>;
  todos: Array<Record<string, unknown>>;
  interrupts: InterruptItem[];
  summary?: string;
}

export interface ParsedSseFrame {
  id?: string;
  event?: string;
  data: string;
}

export interface StreamEventPayload {
  seq: number;
  type: string;
  data: Record<string, unknown>;
}

export interface StreamOptions {
  onEvent: (e: StreamEventPayload) => void;
  lastEventId?: number;
  signal?: AbortSignal;
  apiBase?: string;
  authFetch?: typeof fetch;
}

export async function createRuntimeThread(
  body: { agent_id: string; agent_version?: number; use_draft?: boolean; scene_id?: string; title?: string },
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ThreadInfo> {
  return platformRequest<ThreadInfo>(apiBase, `${RUNTIME_PREFIX}/threads`, { method: 'POST', body }, authFetch);
}

export async function listRuntimeThreads(
  agentId?: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ThreadInfo[]> {
  const res = await platformRequest<{ threads?: ThreadInfo[] }>(
    apiBase,
    `${RUNTIME_PREFIX}/threads`,
    { query: { agent_id: agentId } },
    authFetch,
  );
  return Array.isArray(res.threads) ? res.threads : [];
}

export async function getRuntimeThread(
  threadId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ThreadInfo> {
  return platformRequest<ThreadInfo>(apiBase, `${RUNTIME_PREFIX}/threads/${encodeURIComponent(threadId)}`, {}, authFetch);
}

export async function getThreadState(
  threadId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ThreadStateSnapshot> {
  const res = await platformRequest<Partial<ThreadStateSnapshot>>(
    apiBase,
    `${RUNTIME_PREFIX}/threads/${encodeURIComponent(threadId)}/state`,
    {},
    authFetch,
  );
  return {
    thread_id: res.thread_id ?? threadId,
    messages: Array.isArray(res.messages) ? res.messages : [],
    todos: Array.isArray(res.todos) ? res.todos : [],
    interrupts: Array.isArray(res.interrupts) ? res.interrupts : [],
    summary: typeof res.summary === 'string' ? res.summary : '',
  };
}

export async function getActiveRun(
  threadId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ChatRunInfo | null> {
  const res = await platformRequest<{ active_run?: ChatRunInfo | null }>(
    apiBase,
    `${RUNTIME_PREFIX}/threads/${encodeURIComponent(threadId)}/active-run`,
    {},
    authFetch,
  );
  return res.active_run ?? null;
}

export async function listRunEvents(
  runId: string,
  afterSeq = 0,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<{ events: AgentEventEnvelope[]; run: ChatRunInfo | null }> {
  const res = await platformRequest<{ events?: AgentEventEnvelope[]; run?: ChatRunInfo | null }>(
    apiBase,
    `${RUNTIME_PREFIX}/runs/${encodeURIComponent(runId)}/events`,
    { query: { after_seq: afterSeq } },
    authFetch,
  );
  return { events: Array.isArray(res.events) ? res.events : [], run: res.run ?? null };
}

export async function getChatRun(
  runId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ChatRunInfo> {
  return platformRequest<ChatRunInfo>(apiBase, `${RUNTIME_PREFIX}/runs/${encodeURIComponent(runId)}`, {}, authFetch);
}

export async function cancelAgentRun(
  runId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<{ status: string; run_id?: string; idempotent?: boolean }> {
  return platformRequest<{ status: string; run_id?: string; idempotent?: boolean }>(
    apiBase,
    `${RUNTIME_PREFIX}/runs/${encodeURIComponent(runId)}/cancel`,
    { method: 'POST' },
    authFetch,
  );
}

export async function fetchRuntimeModels(
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<RuntimeModelsResponse> {
  return platformRequest<RuntimeModelsResponse>(apiBase, `${RUNTIME_PREFIX}/models`, {}, authFetch);
}

export async function fetchGatewayStatus(
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<GatewayStatus> {
  return platformRequest<GatewayStatus>(apiBase, `${RUNTIME_PREFIX}/model-gateway/status`, {}, authFetch);
}

function parseOneFrame(block: string): ParsedSseFrame | null {
  let id: string | undefined;
  let event: string | undefined;
  const dataLines: string[] = [];
  let sawField = false;
  for (const line of block.split('\n')) {
    if (!line || line.startsWith(':')) continue;
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);
    if (field === 'id') {
      id = value;
      sawField = true;
    } else if (field === 'event') {
      event = value;
      sawField = true;
    } else if (field === 'data') {
      dataLines.push(value);
      sawField = true;
    }
  }
  if (!sawField) return null;
  return { ...(id !== undefined ? { id } : {}), ...(event !== undefined ? { event } : {}), data: dataLines.join('\n') };
}

export function parseSseBuffer(buffer: string): { events: ParsedSseFrame[]; rest: string } {
  const normalized = buffer.replace(/\r\n/g, '\n');
  const parts = normalized.split('\n\n');
  const rest = parts.pop() ?? '';
  const events: ParsedSseFrame[] = [];
  for (const part of parts) {
    const parsed = parseOneFrame(part);
    if (parsed) events.push(parsed);
  }
  return { events, rest };
}

function errorMessageFromBody(body: unknown, status: number): string {
  if (body && typeof body === 'object' && !Array.isArray(body)) {
    const detail = (body as Record<string, unknown>).detail;
    if (typeof detail === 'string' && detail) return detail;
    if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
      const m = (detail as Record<string, unknown>).message_zh;
      if (typeof m === 'string' && m) return m;
    }
  }
  return `对话流请求失败 (HTTP ${status})`;
}

const STREAM_CLOSE_EVENT_TYPES = new Set(['run.completed', 'run.failed', 'run.cancelled']);

function emitFrame(frame: ParsedSseFrame, onEvent: StreamOptions['onEvent']): string | null {
  if (!frame.data) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(frame.data);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
  const obj = parsed as Record<string, unknown>;
  const eventType = frame.event ?? (typeof obj.type === 'string' ? obj.type : undefined);
  if (!eventType) return null;
  const seqRaw = frame.id !== undefined ? Number(frame.id) : Number(obj.seq ?? 0);
  onEvent({
    seq: Number.isFinite(seqRaw) ? seqRaw : 0,
    type: eventType,
    data: obj,
  });
  return eventType;
}

async function consumeEventStream(response: Response, opts: StreamOptions): Promise<void> {
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    throw new PlatformApiError(response.status, errorMessageFromBody(body, response.status), [], body);
  }
  if (!response.body) {
    throw new PlatformApiError(response.status, '服务端未返回流式响应体');
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  let reachedTerminal = false;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done || opts.signal?.aborted) break;
      buf += decoder.decode(value, { stream: true });
      const parsed = parseSseBuffer(buf);
      for (const frame of parsed.events) {
        const emitted = emitFrame(frame, opts.onEvent);
        if (emitted && STREAM_CLOSE_EVENT_TYPES.has(emitted)) reachedTerminal = true;
      }
      buf = parsed.rest;
      if (reachedTerminal) {
        try {
          await reader.cancel();
        } catch {
          // Server may already have closed the body stream after terminal event.
        }
        break;
      }
    }
    if (!reachedTerminal) {
      buf += decoder.decode();
      if (buf.trim()) {
        const tail = parseSseBuffer(`${buf}\n\n`);
        for (const frame of tail.events) emitFrame(frame, opts.onEvent);
      }
    }
  } catch (err) {
    if (opts.signal?.aborted || (err instanceof Error && err.name === 'AbortError')) {
      return;
    }
    throw err;
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // Reader already released or stream cancelled by local abort.
    }
  }
}

async function openStream(
  url: string,
  method: 'GET' | 'POST',
  body: unknown,
  opts: StreamOptions,
): Promise<void> {
  const fetcher = opts.authFetch ?? fetch;
  const headers: Record<string, string> = { Accept: 'text/event-stream' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (typeof opts.lastEventId === 'number' && opts.lastEventId > 0) {
    headers['Last-Event-ID'] = String(opts.lastEventId);
  }
  let response: Response;
  try {
    response = await fetcher(url, {
      method,
      headers,
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
      ...(opts.signal ? { signal: opts.signal } : {}),
    });
  } catch (err) {
    if (opts.signal?.aborted || (err instanceof Error && err.name === 'AbortError')) return;
    throw new PlatformApiError(0, '无法连接对话服务, 请检查后端是否已启动', [], err);
  }
  await consumeEventStream(response, opts);
}

export async function streamAgentChat(
  threadId: string,
  input: string,
  requestId: string,
  opts: StreamOptions,
): Promise<void> {
  const base = (opts.apiBase ?? DEFAULT_API_BASE).replace(/\/+$/, '');
  const url = `${base}${RUNTIME_PREFIX}/threads/${encodeURIComponent(threadId)}/runs/stream`;
  await openStream(url, 'POST', { input, request_id: requestId }, opts);
}

export async function subscribeRunStream(runId: string, opts: StreamOptions): Promise<void> {
  const base = (opts.apiBase ?? DEFAULT_API_BASE).replace(/\/+$/, '');
  const url = `${base}${RUNTIME_PREFIX}/runs/${encodeURIComponent(runId)}/stream`;
  await openStream(url, 'GET', undefined, opts);
}
