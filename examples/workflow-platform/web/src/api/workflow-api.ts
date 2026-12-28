import type { RunEventEnvelope, ValidationReport, WorkflowIR } from '../types/workflow-ir';

export const DEFAULT_API_BASE =
  (import.meta.env.VITE_API_BASE_URL as string | undefined) ?? 'http://127.0.0.1:8000';

export interface RunHandle {
  run_id: string;
  thread_id: string;
  status: string;
  workflow_id?: string;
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

export async function startWorkflowRun(
  baseUrl: string,
  workflowId: string,
  ir: WorkflowIR,
  input: Record<string, unknown>,
  fetchImpl: typeof fetch = fetch,
): Promise<RunHandle> {
  const response = await fetchImpl(
    `${baseUrl.replace(/\/$/, '')}/api/v1/workflows/${encodeURIComponent(workflowId)}/runs`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ir, input }),
    },
  );
  const payload = (await response.json().catch(() => ({}))) as unknown;
  if (!response.ok) {
    let message = detailMessage(payload, response.status);
    const report = (payload as Record<string, unknown>)?.validation_report as
      | ValidationReport
      | undefined;
    if (report?.issues?.length) {
      message = `${message}: ${report.issues[0].message_zh}`;
    }
    throw new Error(message);
  }
  return payload as RunHandle;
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
