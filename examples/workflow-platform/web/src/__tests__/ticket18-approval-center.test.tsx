import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { ApprovalCenter } from '../approval-center';
import type { ApprovalInterrupt } from '../types/workflow-ir';

function jsonResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as unknown as Response;
}

function sseResponse(frames: string): Response {
  const encoder = new TextEncoder();
  let sent = false;
  return {
    ok: true,
    status: 200,
    body: {
      getReader: () => ({
        async read(): Promise<{ value: Uint8Array | undefined; done: boolean }> {
          if (!sent) {
            sent = true;
            return { value: encoder.encode(frames), done: false };
          }
          return { value: undefined, done: true };
        },
      }),
    },
  } as unknown as Response;
}

function makeTodo(id: string, overrides: Partial<ApprovalInterrupt> = {}): ApprovalInterrupt {
  return {
    interrupt_id: id,
    run_id: `run-${id}-123456`,
    node_id: 'finance_approval',
    title: `财务审批 ${id}`,
    approver_role: 'finance_lead',
    payload: { invoice_no: 'INV-T18-001', amount: 12000 },
    status: 'pending',
    created_at: '2026-12-29T08:00:00Z',
    ...overrides,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('票 18 E：独立审批中心视图', () => {
  it('App 默认激活流程编排，可切换到审批中心并切回（保留内嵌待办面板）', async () => {
    const mockFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/v1/interrupts')) {
        return jsonResponse({ interrupts: [makeTodo('int-app-1')] });
      }
      return jsonResponse({ interrupts: [], versions: [] });
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<App initialDemoPresets />);
    const designerTab = screen.getByTestId('wf.view-tab.designer');
    const acTab = screen.getByTestId('wf.view-tab.approval-center');
    expect(designerTab.getAttribute('aria-selected')).toBe('true');
    expect(screen.getByTestId('wf.designer.view')).toBeInTheDocument();
    expect(screen.queryByTestId('approval-center.view')).not.toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByTestId('wf.todo.item.int-app-1')).toBeInTheDocument();
    });

    fireEvent.click(acTab);
    expect(acTab.getAttribute('aria-selected')).toBe('true');
    expect(screen.getByTestId('approval-center.view')).toBeInTheDocument();
    expect(screen.queryByTestId('wf.designer.view')).not.toBeInTheDocument();
    expect(screen.queryByTestId('wf.identity.preset')).toBeInTheDocument();

    fireEvent.click(designerTab);
    expect(screen.getByTestId('wf.designer.view')).toBeInTheDocument();
    expect(screen.queryByTestId('approval-center.view')).not.toBeInTheDocument();
  });

  it('状态筛选、手动刷新与弹窗审批：失败重试复用同一 request_id，403/409 中文提示', async () => {
    const uuidSpy = vi
      .spyOn(globalThis.crypto, 'randomUUID')
      .mockReturnValueOnce('11111111-1111-4111-8111-111111111111')
      .mockReturnValueOnce('22222222-2222-4222-8222-222222222222');

    const resumeBodies: Array<{ request_id: string; comment: string; decision: string }> = [];
    const todoUrls: string[] = [];
    let resumeAttempts = 0;
    let mode: 'fail409_then_ok' | 'fail403' = 'fail409_then_ok';

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'GET' && url.includes('/api/v1/interrupts')) {
        todoUrls.push(url);
        const statusParam = new URL(url).searchParams.get('status');
        if (statusParam === 'resolved') {
          return jsonResponse({ interrupts: [makeTodo('int-done', { status: 'resolved', resolved_by: 'user_finance_zhang' })] });
        }
        return jsonResponse({ interrupts: [makeTodo('int-1')] });
      }
      if (method === 'POST' && url.includes('/resume')) {
        const body = JSON.parse(String(init?.body)) as { request_id: string; comment: string; decision: string };
        resumeBodies.push(body);
        resumeAttempts += 1;
        if (mode === 'fail403') {
          return jsonResponse({ detail: '当前角色无审批权限' }, 403);
        }
        if (resumeAttempts === 1) {
          return jsonResponse({ detail: '该待办正在由其他用户处理' }, 409);
        }
        return jsonResponse({ run: { status: 'running' } });
      }
      return jsonResponse({}, 404);
    });
    vi.stubGlobal('fetch', mockFetch);

    render(<ApprovalCenter apiBase="http://127.0.0.1:8000" />);
    await waitFor(() => {
      expect(screen.getByTestId('ac.item.int-1')).toBeInTheDocument();
    });
    expect(screen.getByTestId('ac.payload.int-1').textContent).toContain('INV-T18-001');
    expect(todoUrls[0]).toContain('status=pending');

    // 弹窗打开一次生成 request_id，失败后重试保持不变。
    fireEvent.click(screen.getByTestId('ac.approve.int-1'));
    expect(screen.getByTestId('ac.modal.request-id').textContent).toContain('11111111-1111-4111-8111-111111111111');
    fireEvent.change(screen.getByTestId('ac.modal.comment'), { target: { value: '核对无误' } });
    fireEvent.click(screen.getByTestId('ac.modal.confirm'));

    await waitFor(() => {
      expect(screen.getByTestId('ac.modal.error').textContent).toContain('409');
    });
    expect(screen.getByTestId('ac.modal.error').textContent).toContain('该待办正在由其他用户处理');
    expect(screen.getByTestId('ac.modal')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('ac.modal.confirm'));
    await waitFor(() => {
      expect(screen.queryByTestId('ac.modal')).not.toBeInTheDocument();
    });
    expect(resumeBodies).toHaveLength(2);
    expect(resumeBodies[0].request_id).toBe('11111111-1111-4111-8111-111111111111');
    expect(resumeBodies[1].request_id).toBe('11111111-1111-4111-8111-111111111111');
    expect(resumeBodies[1].comment).toBe('核对无误');

    // 重新打开生成新的 request_id，并验证 403 提示与筛选切换。
    fireEvent.change(screen.getByTestId('ac.status.filter'), { target: { value: 'resolved' } });
    await waitFor(() => {
      expect(screen.getByTestId('ac.item.int-done')).toBeInTheDocument();
    });
    expect(todoUrls.some((u) => u.includes('status=resolved'))).toBe(true);
    expect(screen.queryByTestId('ac.approve.int-done')).not.toBeInTheDocument();

    fireEvent.change(screen.getByTestId('ac.status.filter'), { target: { value: 'pending' } });
    await waitFor(() => {
      expect(screen.getByTestId('ac.approve.int-1')).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId('ac.reject.int-1'));
    expect(screen.getByTestId('ac.modal.request-id').textContent).toContain('22222222-2222-4222-8222-222222222222');
    uuidSpy.mockRestore();

    mode = 'fail403';
    fireEvent.click(screen.getByTestId('ac.modal.confirm'));
    await waitFor(() => {
      expect(screen.getByTestId('ac.modal.error').textContent).toContain('403');
    });
    expect(screen.getByTestId('ac.modal.error').textContent).toContain('无权限');
  });
});

interface RecordedCall {
  method: string;
  url: string;
  headers: Headers;
  body?: Record<string, unknown>;
}

function setupRbacFetchMock(options: { forbidSave?: boolean; forbidRun?: boolean } = {}) {
  const calls: RecordedCall[] = [];
  const permissionsByUser: Record<string, { roles: string[]; permissions: string[] }> = {
    local: { roles: [], permissions: ['edit', 'publish', 'run', 'approve'] },
    user_finance_zhang: { roles: ['finance_lead'], permissions: ['run', 'approve'] },
    user_viewer: { roles: ['viewer'], permissions: [] },
    user_editor: { roles: ['editor'], permissions: ['edit', 'run'] },
    custom_boss: { roles: ['dept_manager'], permissions: ['run', 'approve'] },
  };

  const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const headers = new Headers(init?.headers);
    const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
    calls.push({ method, url, headers, body });

    if (url.includes('/api/v1/me')) {
      const uid = headers.get('X-User-Id') ?? 'local';
      const info = permissionsByUser[uid] ?? { roles: [], permissions: ['edit', 'publish', 'run', 'approve'] };
      return jsonResponse({ user_id: uid === 'local' ? 'local-user' : uid, ...info });
    }
    if (url.includes('/api/v1/interrupts')) {
      return jsonResponse({ interrupts: [] });
    }
    if (url.includes('/api/v1/registries')) {
      return jsonResponse({}, 503);
    }
    if (url.endsWith('/draft') && method !== 'GET') {
      if (options.forbidSave) {
        return jsonResponse({ detail: '当前角色无编辑权限，无法保存草稿' }, 403);
      }
      return jsonResponse({ revision: 2, draft_ir: body?.ir });
    }
    if (url.endsWith('/runs') && method === 'POST') {
      if (options.forbidRun) {
        return jsonResponse({ detail: '当前角色无试运行权限' }, 403);
      }
      return jsonResponse({ run_id: 'run-rbac-1', thread_id: 'th-rbac-1', status: 'pending' });
    }
    if (url.includes('/runs/run-rbac-1/stream')) {
      const frame = `id: 1\nevent: run.completed\ndata: ${JSON.stringify({
        seq: 1,
        run_id: 'run-rbac-1',
        ts: '2026-12-29T00:00:00Z',
        type: 'run.completed',
        data: { output: { ok: true } },
      })}\n\n`;
      return sseResponse(frame);
    }
    if (url.includes('/validate')) {
      return jsonResponse({ valid: true, issues: [], variable_catalog: {} });
    }
    return jsonResponse({ versions: [] });
  });
  vi.stubGlobal('fetch', mockFetch);
  return calls;
}

describe('票 18 E：RBAC 只读控制与统一身份头', () => {
  it('finance_lead 无 edit 只读、所有后端请求（含 SSE、保存/运行、validate）携带身份头', async () => {
    const calls = setupRbacFetchMock();
    render(<App initialDemoPresets />);

    fireEvent.change(screen.getByTestId('wf.identity.preset'), { target: { value: 'finance_lead' } });

    await waitFor(() => {
      expect(screen.getByTestId('wf.rbac.readonly-banner')).toHaveTextContent('当前角色无编辑权限，画布为只读模式');
    });
    expect(screen.getByTestId('wf.draft.save')).toBeDisabled();
    expect(screen.getByTestId('wf.publish.button')).toBeDisabled();
    expect(screen.getByTestId('wf.node.library.add')).toBeDisabled();
    expect(screen.getByTestId('wf.undo.button')).toBeDisabled();
    // finance_lead 具备 run 权限，试运行仍可用。
    expect(screen.getByTestId('wf.run.button')).toBeEnabled();

    // 切换前 local 身份触发的异步请求不算，检查当前身份生效后发出的请求。
    const mark = calls.length;
    fireEvent.click(screen.getByTestId('wf.validate.button'));
    await waitFor(() => {
      expect(calls.slice(mark).some((c) => c.url.includes('/validate'))).toBe(true);
    });
    fireEvent.click(screen.getByTestId('wf.run.button'));
    await waitFor(() => {
      expect(calls.some((c) => c.url.includes('/runs/run-rbac-1/stream'))).toBe(true);
    });

    const afterSwitch = calls.slice(mark);
    expect(afterSwitch.length).toBeGreaterThan(0);
    for (const call of afterSwitch) {
      expect(call.headers.get('X-User-Id')).toBe('user_finance_zhang');
      expect(call.headers.get('X-User-Role')).toBe('finance_lead');
    }
    expect(afterSwitch.some((c) => c.url.includes('/stream'))).toBe(true);
  });

  it('viewer 全禁用试运行/编辑/发布，editor 可编辑试运行但禁发布，403 中文错误可见，自定义身份生效', async () => {
    const calls = setupRbacFetchMock({ forbidSave: true });
    render(<App initialDemoPresets />);

    fireEvent.change(screen.getByTestId('wf.identity.preset'), { target: { value: 'viewer' } });
    await waitFor(() => {
      expect(screen.getByTestId('wf.rbac.readonly-banner')).toBeInTheDocument();
    });
    expect(screen.getByTestId('wf.draft.save')).toBeDisabled();
    expect(screen.getByTestId('wf.publish.button')).toBeDisabled();
    expect(screen.getByTestId('wf.run.button')).toBeDisabled();

    fireEvent.change(screen.getByTestId('wf.identity.preset'), { target: { value: 'editor' } });
    await waitFor(() => {
      expect(screen.getByTestId('wf.rbac.no-publish-hint')).toBeInTheDocument();
    });
    expect(screen.getByTestId('wf.draft.save')).toBeEnabled();
    expect(screen.getByTestId('wf.run.button')).toBeEnabled();
    expect(screen.getByTestId('wf.publish.button')).toBeDisabled();

    // 后端 403 中文提示展示（此处让保存请求返回 403）。
    fireEvent.click(screen.getByTestId('wf.draft.save'));
    await waitFor(() => {
      expect(screen.getByTestId('wf.draft.status').textContent).toContain('当前账号无编辑权限，无法保存草稿');
    });

    // 自定义身份 user_id + roles 写入请求头。
    fireEvent.change(screen.getByTestId('wf.identity.preset'), { target: { value: 'custom' } });
    fireEvent.change(screen.getByTestId('wf.identity.user-id'), { target: { value: 'custom_boss' } });
    fireEvent.change(screen.getByTestId('wf.identity.roles'), { target: { value: 'dept_manager' } });
    await waitFor(() => {
      const meCalls = calls.filter((c) => c.url.includes('/api/v1/me') && c.headers.get('X-User-Id') === 'custom_boss');
      expect(meCalls.length).toBeGreaterThan(0);
      expect(meCalls[meCalls.length - 1].headers.get('X-User-Role')).toBe('dept_manager');
    });
    await waitFor(() => {
      expect(screen.getByTestId('wf.identity.current').textContent).toContain('custom_boss');
    });
  });

  it('无 run/edit 权限角色试运行被禁用；后端 403 在试运行错误区显示中文', async () => {
    setupRbacFetchMock({ forbidRun: true });
    render(<App initialDemoPresets />);

    fireEvent.change(screen.getByTestId('wf.identity.preset'), { target: { value: 'viewer' } });
    await waitFor(() => {
      expect(screen.getByTestId('wf.run.button')).toBeDisabled();
    });

    // finance_lead 本地推导具备 run，但后端 /me 未返回前可点击，后端返回 403 时 UI 展示中文 detail。
    fireEvent.change(screen.getByTestId('wf.identity.preset'), { target: { value: 'finance_lead' } });
    await waitFor(() => {
      expect(screen.getByTestId('wf.run.button')).toBeEnabled();
    });
    fireEvent.click(screen.getByTestId('wf.run.button'));
    await waitFor(() => {
      expect(screen.getByTestId('wf.run.error').textContent).toContain('当前角色无试运行权限');
    });
  });
});
