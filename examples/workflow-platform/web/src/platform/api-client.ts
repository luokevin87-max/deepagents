import type { SpecIssue } from './types';

export class PlatformApiError extends Error {
  status: number;
  messageZh: string;
  issues: SpecIssue[];
  payload: unknown;

  constructor(status: number, messageZh: string, issues: SpecIssue[] = [], payload: unknown = null) {
    super(messageZh);
    this.name = 'PlatformApiError';
    this.status = status;
    this.messageZh = messageZh;
    this.issues = issues;
    this.payload = payload;
    Object.setPrototypeOf(this, new.target.prototype);
  }
}

export interface PlatformRequestOptions {
  method?: string;
  body?: unknown;
  query?: Record<string, string | number | boolean | undefined | null>;
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

function buildUrl(baseUrl: string, path: string, query?: PlatformRequestOptions['query']): string {
  const base = baseUrl.replace(/\/+$/, '');
  const suffix = path.startsWith('/') ? path : `/${path}`;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value !== undefined && value !== null && value !== '') {
      params.set(key, String(value));
    }
  }
  const qs = params.toString();
  return `${base}${suffix}${qs ? `?${qs}` : ''}`;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function normalizeIssues(raw: unknown): SpecIssue[] {
  if (!Array.isArray(raw)) {
    return [];
  }
  const issues: SpecIssue[] = [];
  for (const item of raw) {
    if (isRecord(item) && typeof item.message_zh === 'string') {
      issues.push({
        field: typeof item.field === 'string' ? item.field : '',
        message_zh: item.message_zh,
        code: typeof item.code === 'string' ? item.code : 'validation_error',
      });
    }
  }
  return issues;
}

function errorInfo(body: unknown, status: number): { messageZh: string; issues: SpecIssue[] } {
  if (!isRecord(body)) {
    return { messageZh: `后端请求失败 (HTTP ${status})`, issues: [] };
  }
  const detail = body.detail;
  if (typeof detail === 'string' && detail) {
    return { messageZh: detail, issues: [] };
  }
  if (isRecord(detail)) {
    const messageZh = typeof detail.message_zh === 'string' && detail.message_zh ? detail.message_zh : `后端请求失败 (HTTP ${status})`;
    return { messageZh, issues: normalizeIssues(detail.issues) };
  }
  if (Array.isArray(detail)) {
    const parts = detail.slice(0, 3).map((item) => (isRecord(item) ? `${String(item.loc ?? '参数')}: ${String(item.msg ?? '格式错误')}` : String(item)));
    return { messageZh: `请求参数校验失败：${parts.join('；')}`, issues: [] };
  }
  if (typeof body.message === 'string' && body.message) {
    return { messageZh: body.message, issues: [] };
  }
  return { messageZh: `后端请求失败 (HTTP ${status})`, issues: [] };
}

/** Generic JSON fetch wrapper with Chinese error extraction and optional auth fetch injection. */
export async function platformRequest<T>(
  baseUrl: string,
  path: string,
  options: PlatformRequestOptions = {},
  authFetch?: typeof fetch,
): Promise<T> {
  const url = buildUrl(baseUrl, path, options.query);
  const headers: Record<string, string> = { ...(options.headers ?? {}) };
  const init: RequestInit = { method: options.method ?? 'GET', headers };
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(options.body);
  }
  if (options.signal) {
    init.signal = options.signal;
  }
  const fetcher = authFetch ?? fetch;
  let response: Response;
  try {
    response = await fetcher(url, init);
  } catch (err) {
    if (err instanceof Error && err.name === 'AbortError') {
      throw err;
    }
    throw new PlatformApiError(0, '无法连接平台后端，请检查服务是否已启动', [], null);
  }
  if (response.status === 204) {
    return {} as T;
  }
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    const { messageZh, issues } = errorInfo(body, response.status);
    throw new PlatformApiError(response.status, messageZh, issues, body);
  }
  return body as T;
}
