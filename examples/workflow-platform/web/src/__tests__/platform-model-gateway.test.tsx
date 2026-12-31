import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ChatWorkbenchPage } from '../platform/chat/chat-workbench-page';
import { PlatformApp } from '../platform/platform-app';
import type { GatewayConfig } from '../platform/settings/model-gateway-api';
import { ModelGatewayPage } from '../platform/settings/model-gateway-page';
import { parseHashRoute } from '../platform/use-hash-route';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function makeConfig(overrides: Partial<GatewayConfig> = {}): GatewayConfig {
  return {
    source: 'none',
    stored: false,
    env_configured: false,
    base_url: '',
    default_model: '',
    models: [],
    has_api_key: false,
    api_key_masked: '',
    updated_at: null,
    updated_by: null,
    effective: {
      configured: false,
      mode: 'offline-demo',
      label: '内置离线演示模型',
      default_model: 'offline-demo',
    },
    can_manage: true,
    ...overrides,
  };
}

interface GatewayMockState {
  config: GatewayConfig;
  calls: Array<{ method: string; path: string; body: unknown }>;
}

function makeGatewayBackend(initial: GatewayConfig = makeConfig()) {
  const state: GatewayMockState = { config: initial, calls: [] };
  const fetchMock: typeof fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url, 'http://127.0.0.1:8000');
    const method = (init?.method ?? 'GET').toUpperCase();
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    state.calls.push({ method, path: url.pathname, body });
    if (url.pathname === '/api/v1/agent-runtime/model-gateway/config' && method === 'GET') {
      return jsonResponse(state.config);
    }
    if (url.pathname === '/api/v1/agent-runtime/model-gateway/config' && method === 'PUT') {
      const payload = body as { base_url: string; api_key?: string; default_model?: string; models?: string[] };
      const models = [payload.default_model ?? '', ...(payload.models ?? [])].map((item) => item.trim()).filter(Boolean);
      const deduped = Array.from(new Set(models));
      const defaultModel = deduped[0] ?? '';
      const key = payload.api_key || (state.config.stored ? 'kept-secret-3456' : '');
      state.config = makeConfig({
        source: 'store',
        stored: true,
        base_url: payload.base_url,
        default_model: defaultModel,
        models: deduped,
        has_api_key: Boolean(key),
        api_key_masked: key ? `****${key.slice(-4)}` : '',
        updated_at: '2026-12-31T06:00:00Z',
        updated_by: 'local-user',
        effective: {
          configured: Boolean(key),
          mode: key ? 'gateway' : 'offline-demo',
          label: key ? '已连接网关' : '内置离线演示模型',
          default_model: key ? defaultModel || 'intranet-model' : 'offline-demo',
        },
      });
      return jsonResponse(state.config);
    }
    if (url.pathname === '/api/v1/agent-runtime/model-gateway/config' && method === 'DELETE') {
      state.config = makeConfig();
      return jsonResponse(state.config);
    }
    if (url.pathname === '/api/v1/agent-runtime/model-gateway/test' && method === 'POST') {
      return jsonResponse({ ok: true, model: 'qwen-72b', latency_ms: 12.3, message: '连接成功', reply: 'pong' });
    }
    return jsonResponse({ detail: `unexpected ${method} ${url.pathname}` }, 404);
  };
  return { state, fetchMock };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('model gateway settings page', () => {
  it('parses #/model-gateway hash route', () => {
    expect(parseHashRoute('#/model-gateway')).toEqual({ name: 'model-gateway', canonicalPath: '#/model-gateway' });
  });

  it('saves gateway config, masks the key, tests connection, and resets', async () => {
    const mock = makeGatewayBackend();
    render(<ModelGatewayPage authFetch={mock.fetchMock} />);
    await screen.findByTestId('pa.gateway.status-card');
    expect(screen.getByTestId('pa.gateway.effective-label').textContent).toContain('内置离线演示模型');
    expect(screen.getByTestId('pa.gateway.source').textContent).toContain('未配置');
    expect((screen.getByTestId('pa.gateway.reset') as HTMLButtonElement).disabled).toBe(true);

    fireEvent.change(screen.getByTestId('pa.gateway.base-url'), { target: { value: 'https://gw.example/v1' } });
    fireEvent.change(screen.getByTestId('pa.gateway.api-key'), { target: { value: 'sk-secret-1234' } });
    fireEvent.change(screen.getByTestId('pa.gateway.default-model'), { target: { value: 'qwen-72b' } });
    fireEvent.change(screen.getByTestId('pa.gateway.models'), { target: { value: 'deepseek-r1, qwen-72b' } });
    fireEvent.click(screen.getByTestId('pa.gateway.save'));

    await waitFor(() => expect(screen.getByTestId('pa.gateway.message').textContent).toContain('配置已保存并立即生效'));
    const putCall = mock.state.calls.find((c) => c.method === 'PUT');
    expect(putCall?.body).toEqual({
      base_url: 'https://gw.example/v1',
      api_key: 'sk-secret-1234',
      default_model: 'qwen-72b',
      models: ['deepseek-r1', 'qwen-72b'],
    });
    expect(screen.getByTestId('pa.gateway.effective-label').textContent).toContain('已连接网关');
    expect(screen.getByTestId('pa.gateway.source').textContent).toContain('页面配置');
    expect((screen.getByTestId('pa.gateway.api-key') as HTMLInputElement).value).toBe('');
    expect(screen.getByTestId('pa.gateway.api-key-hint').textContent).toContain('****1234');
    expect((screen.getByTestId('pa.gateway.reset') as HTMLButtonElement).disabled).toBe(false);

    fireEvent.click(screen.getByTestId('pa.gateway.test'));
    await waitFor(() => expect(screen.getByTestId('pa.gateway.test-result').textContent).toContain('连接成功'));
    const testCall = mock.state.calls.find((c) => c.method === 'POST' && c.path.endsWith('/test'));
    expect(testCall?.body).toEqual({ model: 'qwen-72b' });

    fireEvent.click(screen.getByTestId('pa.gateway.reset'));
    await waitFor(() => expect(screen.getByTestId('pa.gateway.message').textContent).toContain('已清除页面配置'));
    expect(mock.state.calls.some((c) => c.method === 'DELETE')).toBe(true);
    expect(screen.getByTestId('pa.gateway.effective-label').textContent).toContain('内置离线演示模型');
  });

  it('validates base_url and required key locally before sending PUT', async () => {
    const mock = makeGatewayBackend();
    render(<ModelGatewayPage authFetch={mock.fetchMock} />);
    await screen.findByTestId('pa.gateway.status-card');

    fireEvent.change(screen.getByTestId('pa.gateway.base-url'), { target: { value: 'ftp://bad' } });
    fireEvent.click(screen.getByTestId('pa.gateway.save'));
    expect(screen.getByTestId('pa.gateway.message').textContent).toContain('http:// 或 https://');

    fireEvent.change(screen.getByTestId('pa.gateway.base-url'), { target: { value: 'https://gw.example/v1' } });
    fireEvent.click(screen.getByTestId('pa.gateway.save'));
    expect(screen.getByTestId('pa.gateway.message').textContent).toContain('API Key');
    expect(mock.state.calls.filter((c) => c.method === 'PUT')).toHaveLength(0);
  });

  it('renders read-only mode when caller cannot manage gateway config', async () => {
    const mock = makeGatewayBackend(
      makeConfig({
        source: 'env',
        env_configured: true,
        base_url: 'https://env-gw.internal/v1',
        default_model: 'env-model',
        models: ['env-model'],
        has_api_key: true,
        api_key_masked: '已由环境变量提供',
        can_manage: false,
        effective: { configured: true, mode: 'gateway', label: '已连接网关', default_model: 'env-model' },
      }),
    );
    render(<ModelGatewayPage authFetch={mock.fetchMock} />);
    await screen.findByTestId('pa.gateway.status-card');
    expect(screen.getByTestId('pa.gateway.readonly').textContent).toContain('仅管理员');
    expect((screen.getByTestId('pa.gateway.base-url') as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.gateway.save') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.gateway.api-key-hint').textContent ?? '')).toContain('环境变量');
  });

  it('exposes 模型网关 nav entry and route in PlatformApp', async () => {
    const mock = makeGatewayBackend();
    const fetchMock: typeof fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url, 'http://127.0.0.1:8000');
      const path = url.pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path === '/api/v1/me') return jsonResponse({ user_id: 'local-user', roles: ['admin'], permissions: ['edit', 'publish', 'run', 'approve', 'audit'] });
      if (path === '/api/v1/agents' && method === 'GET') return jsonResponse({ agents: [] });
      if (path === '/api/v1/interrupts') return jsonResponse({ interrupts: [], total: 0 });
      if (path === '/api/v1/dynamic-workflows') return jsonResponse({ assets: [], items: [] });
      if (path.startsWith('/api/v1/agent-runtime/model-gateway')) return mock.fetchMock(input, init);
      return jsonResponse({});
    };
    vi.stubGlobal('fetch', fetchMock);
    window.history.pushState({}, '', '/#/agents');
    render(<PlatformApp />);
    await screen.findByTestId('pa.nav.model-gateway');
    fireEvent.click(screen.getByTestId('pa.nav.model-gateway'));
    await waitFor(() => expect(window.location.hash).toBe('#/model-gateway'));
    await screen.findByTestId('pa.view.model-gateway');
    await screen.findByTestId('pa.gateway.status-card');
    expect(screen.getByText('模型网关配置')).toBeTruthy();
    expect(screen.getByTestId('pa.gateway.effective-label').textContent).toContain('内置离线演示模型');
  });

  it('links chat workbench gateway badge to gateway settings', async () => {
    const onNavigate = vi.fn();
    const fetchMock: typeof fetch = async (input: RequestInfo | URL) => {
      const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url, 'http://127.0.0.1:8000');
      if (url.pathname === '/api/v1/agents') return jsonResponse({ agents: [] });
      if (url.pathname === '/api/v1/agent-runtime/model-gateway/status') {
        return jsonResponse({ configured: false, mode: 'offline-demo', label: '内置离线演示模型', default_model: 'offline-demo' });
      }
      if (url.pathname === '/api/v1/agent-runtime/threads') return jsonResponse({ threads: [] });
      return jsonResponse({});
    };
    render(<ChatWorkbenchPage authFetch={fetchMock} onNavigate={onNavigate} permissions={['edit']} />);
    await waitFor(() => expect(screen.getByTestId('pa.chat.gateway-badge').textContent).toContain('内置离线演示模型'));
    fireEvent.click(screen.getByTestId('pa.chat.gateway-config-link'));
    expect(onNavigate).toHaveBeenCalledWith('/model-gateway');
  });
});
