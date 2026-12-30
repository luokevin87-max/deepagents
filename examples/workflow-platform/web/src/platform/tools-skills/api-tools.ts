import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { PlatformApiError, platformRequest } from '../api-client';
import type { SpecIssue, ToolDefinition } from '../types';

export interface ToolListItem extends ToolDefinition {
  available_versions?: number[];
}

export interface CreateHttpToolPayload {
  tool_id?: string;
  name?: string;
  description?: string;
  method: string;
  url: string;
  timeout_seconds?: number;
  input_schema: Record<string, unknown>;
  credential_ref?: string;
  credential_header?: string;
  credential_prefix?: string;
}

export interface ToolTestResponse {
  ok: boolean;
  result: unknown;
  version?: number;
}

export async function listTools(
  kind?: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ToolListItem[]> {
  const res = await platformRequest<{ tools: ToolListItem[] }>(
    apiBase,
    '/api/v1/agent-tools',
    { query: { kind } },
    authFetch,
  );
  return Array.isArray(res?.tools) ? res.tools : [];
}

export async function createHttpTool(
  payload: CreateHttpToolPayload,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ToolListItem> {
  const body: Record<string, unknown> = {
    kind: 'http',
    spec: {
      name: payload.name,
      description: payload.description,
      method: payload.method,
      url: payload.url,
      timeout_seconds: payload.timeout_seconds ?? 30,
      input_schema: payload.input_schema,
      credential_ref: payload.credential_ref ?? '',
      credential_header: payload.credential_header ?? 'Authorization',
      credential_prefix: payload.credential_prefix ?? 'Bearer ',
    },
  };
  if (payload.tool_id && payload.tool_id.trim()) {
    body.tool_id = payload.tool_id.trim();
  }
  return platformRequest<ToolListItem>(apiBase, '/api/v1/agent-tools', { method: 'POST', body }, authFetch);
}

export async function getTool(
  toolId: string,
  version?: number,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ToolListItem> {
  return platformRequest<ToolListItem>(
    apiBase,
    `/api/v1/agent-tools/${encodeURIComponent(toolId)}`,
    { query: { version } },
    authFetch,
  );
}

export async function listToolVersions(
  toolId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ToolListItem[]> {
  const res = await platformRequest<{ versions: ToolListItem[] }>(
    apiBase,
    `/api/v1/agent-tools/${encodeURIComponent(toolId)}/versions`,
    {},
    authFetch,
  );
  return Array.isArray(res?.versions) ? res.versions : [];
}

export async function testTool(
  toolId: string,
  args: Record<string, unknown>,
  version?: number,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<ToolTestResponse> {
  return platformRequest<ToolTestResponse>(
    apiBase,
    `/api/v1/agent-tools/${encodeURIComponent(toolId)}/test`,
    { method: 'POST', body: version !== undefined ? { args, version } : { args } },
    authFetch,
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function normalizeRawIssues(raw: unknown): SpecIssue[] {
  if (!Array.isArray(raw)) return [];
  const out: SpecIssue[] = [];
  for (const item of raw) {
    if (isRecord(item) && typeof item.message_zh === 'string') {
      out.push({
        field: typeof item.field === 'string' ? item.field : '',
        message_zh: item.message_zh,
        code: typeof item.code === 'string' ? item.code : 'validation_error',
      });
    }
  }
  return out;
}

/** Extract messageZh and issues from PlatformApiError tolerating both detail and flat mock bodies. */
export function extractApiErrorInfo(err: unknown): { messageZh: string | null; issues: SpecIssue[] } {
  if (err instanceof PlatformApiError) {
    let issues = err.issues.length ? err.issues : [];
    let fallbackMsg: string | null = null;
    if (isRecord(err.payload)) {
      const raw = err.payload;
      if (!issues.length && isRecord(raw.detail) && Array.isArray(raw.detail.issues)) {
        issues = normalizeRawIssues(raw.detail.issues);
      }
      if (!issues.length && Array.isArray(raw.issues)) issues = normalizeRawIssues(raw.issues);
      if (typeof raw.message_zh === 'string') fallbackMsg = raw.message_zh;
    }
    const genericDefault = err.status >= 400 && err.messageZh === `后端请求失败 (HTTP ${err.status})`;
    return { messageZh: fallbackMsg && (genericDefault || issues.length === 0) ? fallbackMsg : err.messageZh, issues };
  }
  return { messageZh: err instanceof Error ? err.message : null, issues: [] };
}
