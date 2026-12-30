import { act, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { PlatformApiError, platformRequest } from '../platform/api-client';
import { parseHashRoute, resolveSearchDemoPresets, useHashRoute } from '../platform/use-hash-route';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('platform hash routing and generic API client', () => {
  afterEach(() => {
    window.history.pushState({}, '', '/');
    vi.restoreAllMocks();
  });

  it('parseHashRoute maps known hashes and falls back to #/agents', () => {
    expect(parseHashRoute('')).toEqual({ name: 'agents', canonicalPath: '#/agents' });
    expect(parseHashRoute('#')).toEqual({ name: 'agents', canonicalPath: '#/agents' });
    expect(parseHashRoute('#/')).toEqual({ name: 'agents', canonicalPath: '#/agents' });
    expect(parseHashRoute('#/totally/unknown')).toEqual({ name: 'agents', canonicalPath: '#/agents' });
    expect(parseHashRoute('#/agents')).toEqual({ name: 'agents', canonicalPath: '#/agents' });
    expect(parseHashRoute('#/agents/a1')).toEqual({ name: 'agent-detail', agentId: 'a1', canonicalPath: '#/agents/a1' });
    expect(parseHashRoute('#/agents/%E6%B3%95%E5%8A%A1')).toMatchObject({ name: 'agent-detail', agentId: '法务' });
    expect(parseHashRoute('#/chat')).toEqual({ name: 'chat', canonicalPath: '#/chat' });
    expect(parseHashRoute('#/chat/a1')).toEqual({ name: 'chat', agentId: 'a1', canonicalPath: '#/chat/a1' });
    expect(parseHashRoute('#/orchestration')).toMatchObject({ name: 'orchestration', subTab: 'delegation' });
    expect(parseHashRoute('#/orchestration/flow')).toEqual({ name: 'orchestration', subTab: 'flow', canonicalPath: '#/orchestration/flow' });
    expect(parseHashRoute('#/orchestration/bad')).toEqual({ name: 'orchestration', subTab: 'delegation', canonicalPath: '#/orchestration/delegation' });
    expect(parseHashRoute('#/tools-skills').name).toBe('tools-skills');
    expect(parseHashRoute('#/memory').canonicalPath).toBe('#/memory');
    expect(parseHashRoute('#/governance')).toEqual({ name: 'governance', canonicalPath: '#/governance' });
  });

  it('resolveSearchDemoPresets reads demo=1 before hash', () => {
    expect(resolveSearchDemoPresets('?demo=1')).toBe(true);
    expect(resolveSearchDemoPresets('?demo=1&x=2', false)).toBe(true);
    expect(resolveSearchDemoPresets('?demo=0', true)).toBe(true);
    expect(resolveSearchDemoPresets('?x=2', false)).toBe(false);
    expect(resolveSearchDemoPresets('', true)).toBe(true);
    expect(resolveSearchDemoPresets('')).toBe(false);
  });

  it('useHashRoute navigate normalizes targets and preserves location.search', () => {
    window.history.pushState({}, '', '/?demo=1#/agents');
    function Probe() {
      const { route, navigate } = useHashRoute();
      return (
        <div>
          <span data-testid="route-name">{route.name}</span>
          <span data-testid="route-sub">{route.subTab ?? ''}</span>
          <button type="button" data-testid="go" onClick={() => navigate('orchestration/flow')}>go</button>
          <button type="button" data-testid="go-hash" onClick={() => navigate('#/chat/a1')}>go2</button>
        </div>
      );
    }
    render(<Probe />);
    expect(screen.getByTestId('route-name').textContent).toBe('agents');
    act(() => {
      screen.getByTestId('go').click();
    });
    expect(window.location.hash).toBe('#/orchestration/flow');
    expect(window.location.search).toBe('?demo=1');
    expect(screen.getByTestId('route-name').textContent).toBe('orchestration');
    expect(screen.getByTestId('route-sub').textContent).toBe('flow');
    act(() => {
      screen.getByTestId('go-hash').click();
    });
    expect(window.location.hash).toBe('#/chat/a1');
    expect(screen.getByTestId('route-name').textContent).toBe('chat');
  });

  it('platformRequest extracts Chinese detail, 422 issues, and network failures', async () => {
    const mockFetch = vi.fn();
    vi.stubGlobal('fetch', mockFetch);

    mockFetch.mockResolvedValueOnce(jsonResponse({ detail: '草稿已被他人修改（当前 revision=2，期望 revision=1）' }, 409));
    const conflict = await platformRequest('http://api.test/', '/api/v1/agents/a/draft', { method: 'PUT', body: { a: 1 }, query: { q: 'x', skip: undefined } }, mockFetch).catch((e: unknown) => e);
    expect(conflict).toBeInstanceOf(PlatformApiError);
    expect((conflict as PlatformApiError).status).toBe(409);
    expect((conflict as PlatformApiError).messageZh).toContain('草稿已被他人修改');
    expect(mockFetch.mock.calls[0]?.[0]).toBe('http://api.test/api/v1/agents/a/draft?q=x');

    mockFetch.mockResolvedValueOnce(
      jsonResponse({ detail: { message_zh: '智能体配置校验失败', issues: [{ field: 'model', message_zh: '该字段不能为空', code: 'missing' }] } }, 422),
    );
    const invalid = await platformRequest('http://api.test', '/api/v1/agents', { method: 'POST', body: {} }).catch((e: unknown) => e);
    expect((invalid as PlatformApiError).status).toBe(422);
    expect((invalid as PlatformApiError).messageZh).toBe('智能体配置校验失败');
    expect((invalid as PlatformApiError).issues).toHaveLength(1);

    mockFetch.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    const offline = await platformRequest('http://api.test', '/api/v1/agents').catch((e: unknown) => e);
    expect((offline as PlatformApiError).status).toBe(0);
    expect((offline as PlatformApiError).messageZh).toContain('无法连接平台后端');

    const abortErr = new Error('aborted');
    abortErr.name = 'AbortError';
    mockFetch.mockRejectedValueOnce(abortErr);
    await expect(platformRequest('http://api.test', '/api/v1/agents')).rejects.toBe(abortErr);

    // FastAPI default detail-array shape:
    mockFetch.mockResolvedValueOnce(jsonResponse({ detail: [{ loc: ['body', 'x'], msg: 'Field required' }] }, 422));
    const fastapiErr = await platformRequest('http://api.test', '/api/v1/agents').catch((e: unknown) => e);
    expect((fastapiErr as PlatformApiError).messageZh).toContain('请求参数校验失败');
  });
});
