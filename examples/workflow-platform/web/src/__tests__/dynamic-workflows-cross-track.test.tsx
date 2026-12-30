import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DynamicWorkflowsPanel } from '../dynamic-workflows';

function sseDone(): Response {
  const encoded = new TextEncoder().encode('');
  return {
    ok: true,
    status: 200,
    body: {
      getReader() {
        let sent = false;
        return {
          async read() {
            if (!sent) {
              sent = true;
              return { value: encoded, done: false };
            }
            return { value: undefined, done: true };
          },
        };
      },
    },
  } as unknown as Response;
}

function jsonResponse(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as unknown as Response;
}

function runDetail(runId: string, status: string) {
  return {
    run_id: runId,
    status,
    root_run_id: runId,
    parent_run_id: null,
    asset_name: 'cross_track_asset',
    asset_version: 1,
    node_states: { 准备: { status: status === 'cancelled' ? 'cancelled' : 'completed' } },
    cost_usd: 0.0025,
    total_tokens: 120,
    subagents: [],
  };
}

describe('DynamicWorkflowsPanel cross-track cancel and restore', () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  afterEach(() => {
    cleanup();
    window.sessionStorage.clear();
    vi.unstubAllGlobals();
  });

  it('取消按钮调用 cancel 接口并刷新终态，终态后禁用取消按钮', async () => {
    let status = 'running';
    const calls: Array<{ url: string; method: string }> = [];
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      calls.push({ url, method });
      if (url.includes('/api/v1/dynamic-workflows') && !url.includes('/runs') && method === 'GET') {
        return jsonResponse(200, { assets: [] });
      }
      if (url.endsWith('/api/v1/runs/run-cancel-1/cancel') && method === 'POST') {
        status = 'cancelled';
        return jsonResponse(200, runDetail('run-cancel-1', status));
      }
      if (url.includes('/api/v1/runs/run-cancel-1/stream')) {
        return sseDone();
      }
      if (url.endsWith('/api/v1/runs/run-cancel-1')) {
        return jsonResponse(200, runDetail('run-cancel-1', status));
      }
      return jsonResponse(404, { detail: `unexpected ${method} ${url}` });
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<DynamicWorkflowsPanel apiBase="http://api.test" />);
    await screen.findByText('暂无已登记的动态工作流资产');

    window.sessionStorage.setItem('wf.dynamic.lastRunId', 'run-cancel-1');
    // Mount a fresh panel as a returning user restoring the remembered run.
    cleanup();
    render(<DynamicWorkflowsPanel apiBase="http://api.test" />);

    await screen.findByTestId('dyn.run.detail');
    await waitFor(() => {
      expect(screen.getByTestId('dyn.run.status').textContent).toContain('running');
    });
    const cancelBtn = screen.getByTestId('dyn.cancel.button') as HTMLButtonElement;
    expect(cancelBtn.disabled).toBe(false);

    fireEvent.click(cancelBtn);
    await waitFor(() => {
      expect(screen.getByTestId('dyn.run.status').textContent).toContain('cancelled');
    });
    expect(calls.some((c) => c.method === 'POST' && c.url.endsWith('/api/v1/runs/run-cancel-1/cancel'))).toBe(true);
    expect((screen.getByTestId('dyn.cancel.button') as HTMLButtonElement).disabled).toBe(true);
  });

  it('刷新/重挂载后从 sessionStorage 恢复最近运行动态详情与成本', async () => {
    window.sessionStorage.setItem('wf.dynamic.lastRunId', 'run-restore-9');
    const fetchedUrls: string[] = [];
    const mockFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      fetchedUrls.push(url);
      if (url.includes('/api/v1/dynamic-workflows') && !url.includes('/runs')) {
        return jsonResponse(200, { assets: [] });
      }
      if (url.includes('/api/v1/runs/run-restore-9/stream')) {
        return sseDone();
      }
      if (url.endsWith('/api/v1/runs/run-restore-9')) {
        return jsonResponse(200, runDetail('run-restore-9', 'succeeded'));
      }
      return jsonResponse(404, {});
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<DynamicWorkflowsPanel apiBase="http://api.test" />);
    await screen.findByTestId('dyn.run.detail');
    expect(screen.getByTestId('dyn.run.id').textContent).toContain('run-restore-9');
    await waitFor(() => {
      expect(screen.getByTestId('dyn.run.cost').textContent).toContain('120');
    });
    expect(fetchedUrls.some((u) => u.endsWith('/api/v1/runs/run-restore-9'))).toBe(true);
  });
});
