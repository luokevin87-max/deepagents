import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { HitlApprovalCard } from '../platform/chat/hitl-approval-card';
import { ChatWorkbenchPage } from '../platform/chat/chat-workbench-page';
import {
  buildInterruptDecisions,
  buildResumeDecisionsMap,
  resolveAllowedDecisions,
} from '../platform/chat/hitl-decisions';
import type { HitlReviewConfig } from '../platform/chat/hitl-decisions';
import type { InterruptItem } from '../platform/types';

const LID = 'a1b2c3d4e5f60718293a4b5c6d7e8f90';

function makeInterrupt(allowed: Array<'approve' | 'edit' | 'reject' | 'respond'> = ['approve', 'edit', 'reject', 'respond']): InterruptItem {
  return {
    id: LID,
    action_requests: [{ name: 'ops_pay', args: { amount: 100 } }],
    review_configs: [{ action_name: 'ops_pay', allowed_decisions: allowed }],
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function urlOf(input: RequestInfo | URL): string {
  return typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
}

describe('HITL decision pure functions', () => {
  it('builds grouped map for multiple interrupts and multi-action single interrupt', () => {
    const built = buildResumeDecisionsMap([
      {
        lgInterruptId: LID,
        actions: [
          { name: 't1', args: { amount: 10 } },
          { name: 't2', args: { amount: 20 } },
        ],
        reviewConfigs: [
          { action_name: 't1', allowed_decisions: ['approve', 'edit'] },
          { action_name: 't2', allowed_decisions: ['reject', 'respond'] },
        ],
        perActionChoices: [
          { selected: 'edit', editedArgsText: '{"amount": 999}' },
          { selected: 'reject', message: '第二笔驳回原因' },
        ],
      },
      {
        lgInterruptId: 'f'.repeat(32),
        actions: [{ name: 't3' }],
        reviewConfigs: [{ action_name: 't3', allowed_decisions: ['respond'] }],
        choice: { selected: 'respond', message: '人工直接回复文本' },
      },
    ]);
    expect(built.ok).toBe(true);
    if (!built.ok) return;
    expect(Object.keys(built.map)).toEqual([LID, 'f'.repeat(32)]);
    expect(built.map[LID]).toEqual([
      { type: 'edit', edited_action: { name: 't1', args: { amount: 999 } } },
      { type: 'reject', message: '第二笔驳回原因' },
    ]);
    expect(built.map['f'.repeat(32)]).toEqual([{ type: 'respond', message: '人工直接回复文本' }]);
  });

  it('rejects invalid edit JSON, array JSON, blank messages, and disallowed types in Chinese', () => {
    const action = [{ name: 'pay', args: { amount: 1 } }];
    const reviews: HitlReviewConfig[] = [{ allowed_decisions: ['edit', 'reject', 'respond'] }];

    const badJson = buildInterruptDecisions(action, reviews, [{ selected: 'edit', editedArgsText: '{bad json' }]);
    expect(badJson.ok).toBe(false);
    if (!badJson.ok) expect(badJson.messageZh).toContain('JSON');

    const arrJson = buildInterruptDecisions(action, reviews, [{ selected: 'edit', editedArgsText: '[1, 2]' }]);
    expect(arrJson.ok).toBe(false);
    if (!arrJson.ok) expect(arrJson.messageZh).toContain('对象');

    const blankReject = buildInterruptDecisions(action, reviews, [{ selected: 'reject', message: '   ' }]);
    expect(blankReject.ok).toBe(false);

    const blankRespond = buildInterruptDecisions(action, reviews, [{ selected: 'respond', message: '' }]);
    expect(blankRespond.ok).toBe(false);

    const disallowed = buildInterruptDecisions(
      action,
      [{ allowed_decisions: ['approve'] }],
      [{ selected: 'reject', message: 'no' }],
    );
    expect(disallowed.ok).toBe(false);
    if (!disallowed.ok) expect(disallowed.messageZh).toContain('不支持');

    expect(resolveAllowedDecisions(undefined, 'x')).toEqual(['approve', 'edit', 'reject', 'respond']);
  });
});

describe('HitlApprovalCard component', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('renders only allowed buttons, edits args, blocks double-click, and calls onSubmitted with original runId', async () => {
    const postBodies: Array<Record<string, unknown>> = [];
    const gate: { resolve?: () => void } = {};
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const url = urlOf(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (method === 'GET' && url.includes('/api/v1/agent-approvals')) {
        return jsonResponse({ approvals: [] });
      }
      if (method === 'POST' && url.includes(`/api/v1/agent-approvals/${LID}/decision`)) {
        postBodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        await new Promise<void>((resolve) => {
          gate.resolve = resolve;
        });
        return jsonResponse({ run_id: 'run_orig_1', status: 'running', idempotent: false });
      }
      return jsonResponse({});
    });

    const onSubmitted = vi.fn();
    render(
      <HitlApprovalCard
        interrupts={[makeInterrupt(['approve', 'edit'])]}
        runId="run_orig_1"
        threadId="th_1"
        authFetch={fetchMock as unknown as typeof fetch}
        apiBase="http://localhost:8000"
        onSubmitted={onSubmitted}
      />,
    );

    expect(screen.getByTestId(`pa.hitl.card.${LID}`)).toBeTruthy();
    expect(screen.getByTestId(`pa.hitl.btn.${LID}.approve`)).toBeTruthy();
    expect(screen.getByTestId(`pa.hitl.btn.${LID}.edit`)).toBeTruthy();
    expect(screen.queryByTestId(`pa.hitl.btn.${LID}.reject`)).toBeNull();
    expect(screen.queryByTestId(`pa.hitl.btn.${LID}.respond`)).toBeNull();

    fireEvent.click(screen.getByTestId(`pa.hitl.btn.${LID}.edit`));
    const textarea = screen.getByTestId(`pa.hitl.edit-args.${LID}`) as HTMLTextAreaElement;
    expect(textarea.value).toContain('100');
    fireEvent.change(textarea, { target: { value: '{"amount": 888}' } });

    const submitBtn = screen.getByTestId('pa.hitl.submit') as HTMLButtonElement;
    fireEvent.click(submitBtn);
    expect(submitBtn.disabled).toBe(true);
    fireEvent.click(submitBtn);

    await waitFor(() => expect(postBodies.length).toBe(1));
    expect(typeof gate.resolve).toBe('function');
    gate.resolve?.();

    await waitFor(() => expect(onSubmitted).toHaveBeenCalledWith({ runId: 'run_orig_1' }));
    expect(postBodies.length).toBe(1);
    expect(postBodies[0].request_id).toBeTruthy();
    expect(postBodies[0].decisions).toEqual([
      { type: 'edit', edited_action: { name: 'ops_pay', args: { amount: 888 } } },
    ]);
    expect(await screen.findByTestId(`pa.hitl.resolved.${LID}`)).toBeTruthy();
    expect(screen.getByTestId('pa.hitl.history').textContent).toContain('已处理');
    expect(screen.queryByTestId('pa.hitl.submit')).toBeNull();
  });

  it('reuses the same request_id after network/server failure and allows retry', async () => {
    const bodies: Array<Record<string, unknown>> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const url = urlOf(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (method === 'GET' && url.includes('/api/v1/agent-approvals')) return jsonResponse({ approvals: [] });
      if (method === 'POST' && url.includes('/decision')) {
        bodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        if (bodies.length === 1) return jsonResponse({ detail: '数据库暂时不可用' }, 503);
        return jsonResponse({ run_id: 'r_retry', status: 'running', idempotent: false });
      }
      return jsonResponse({});
    });
    render(
      <HitlApprovalCard
        interrupts={[makeInterrupt(['approve'])]}
        runId="r_retry"
        threadId="t"
        authFetch={fetchMock as unknown as typeof fetch}
        onSubmitted={vi.fn()}
      />,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    fireEvent.click(screen.getByTestId('pa.hitl.submit'));
    await waitFor(() => expect(screen.getByTestId('pa.hitl.error').textContent).toContain('数据库暂时不可用'));
    expect((screen.getByTestId('pa.hitl.submit') as HTMLButtonElement).disabled).toBe(false);

    fireEvent.click(screen.getByTestId('pa.hitl.submit'));
    await waitFor(() => expect(bodies.length).toBe(2));
    expect(bodies[0].request_id).toBe(bodies[1].request_id);
    await waitFor(() => expect(screen.queryByTestId('pa.hitl.error')).toBeNull());
  });

  it('shows local validation error without POST and surfaces 409 conflict detail in Chinese', async () => {
    const postCalls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const url = urlOf(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (method === 'POST') {
        postCalls.push(url);
        return jsonResponse({ detail: { message_zh: '当前运行不在待审批状态 (当前状态 running)，无法恢复', code: 'resume_conflict' } }, 409);
      }
      return jsonResponse({ approvals: [] });
    });
    render(
      <HitlApprovalCard
        interrupts={[makeInterrupt(['reject'])]}
        runId="r_conflict"
        threadId="t"
        authFetch={fetchMock as unknown as typeof fetch}
        onSubmitted={vi.fn()}
      />,
    );
    await waitFor(() => expect(screen.getByTestId(`pa.hitl.btn.${LID}.reject`)).toBeTruthy());
    fireEvent.click(screen.getByTestId(`pa.hitl.btn.${LID}.reject`));
    fireEvent.click(screen.getByTestId('pa.hitl.submit'));
    await waitFor(() => expect(screen.getByTestId('pa.hitl.error').textContent).toBeTruthy());
    expect(postCalls.length).toBe(0);

    fireEvent.change(screen.getByTestId(`pa.hitl.message.${LID}`), { target: { value: '风险过高' } });
    fireEvent.click(screen.getByTestId('pa.hitl.submit'));
    await waitFor(() => expect(screen.getByTestId('pa.hitl.error').textContent).toContain('当前运行不在待审批状态'));
    expect(postCalls.length).toBe(1);
  });
  it('renders per-action allowed buttons for multi-action interrupt and submits one decisions list', async () => {
    const postBodies: Array<Record<string, unknown>> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const url = urlOf(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (method === 'GET') return jsonResponse({ approvals: [] });
      if (method === 'POST' && url.includes('/decision')) {
        postBodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        return jsonResponse({ run_id: 'r_multi', status: 'running', idempotent: false });
      }
      return jsonResponse({});
    });
    const multiItem: InterruptItem = {
      id: LID,
      action_requests: [
        { name: 'edit_tool', args: { amount: 10 } },
        { name: 'approve_tool', args: { amount: 20 } },
      ],
      review_configs: [
        { action_name: 'edit_tool', allowed_decisions: ['edit'] },
        { action_name: 'approve_tool', allowed_decisions: ['approve'] },
      ],
    };
    const onSubmitted = vi.fn();
    render(
      <HitlApprovalCard
        interrupts={[multiItem]}
        runId="r_multi"
        threadId="t_multi"
        authFetch={fetchMock as unknown as typeof fetch}
        onSubmitted={onSubmitted}
      />,
    );
    expect(screen.getByTestId(`pa.hitl.btn.${LID}.0.edit`)).toBeTruthy();
    expect(screen.queryByTestId(`pa.hitl.btn.${LID}.0.approve`)).toBeNull();
    expect(screen.getByTestId(`pa.hitl.btn.${LID}.1.approve`)).toBeTruthy();
    expect(screen.queryByTestId(`pa.hitl.btn.${LID}.1.edit`)).toBeNull();

    fireEvent.click(screen.getByTestId(`pa.hitl.btn.${LID}.0.edit`));
    fireEvent.change(screen.getByTestId(`pa.hitl.edit-args.${LID}.0`), { target: { value: '{"amount": 555}' } });
    fireEvent.click(screen.getByTestId(`pa.hitl.btn.${LID}.1.approve`));
    fireEvent.click(screen.getByTestId('pa.hitl.submit'));

    await waitFor(() => expect(onSubmitted).toHaveBeenCalledWith({ runId: 'r_multi' }));
    expect(postBodies.length).toBe(1);
    expect(postBodies[0].decisions).toEqual([
      { type: 'edit', edited_action: { name: 'edit_tool', args: { amount: 555 } } },
      { type: 'approve' },
    ]);
    expect(screen.queryByTestId('pa.hitl.submit')).toBeNull();
  });
});

describe('ChatWorkbenchPage HITL integration', () => {
  beforeEach(() => {
    window.location.hash = '';
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('shows approval card on run.interrupted and resumes via GET run stream to 已完成', async () => {
    const interruptItem = {
      id: LID,
      action_requests: [{ name: 'ops_pay', args: { amount: 10 } }],
      review_configs: [{ action_name: 'ops_pay', allowed_decisions: ['approve'] }],
    };
    let decided = false;
    let subStreamLastEventId = '';
    const sseInitial = [
      `id: 1\nevent: run.started\ndata: ${JSON.stringify({ run_id: 'run_h1', thread_id: 'th_hitl' })}\n\n`,
      `id: 2\nevent: run.interrupted\ndata: ${JSON.stringify({ interrupts: [interruptItem] })}\n\n`,
    ].join('');
    const sseResume = [
      `id: 3\nevent: message.completed\ndata: ${JSON.stringify({ text: '已支付成功', message_id: 'm_after', role: 'main', agent_name: 'main' })}\n\n`,
      `id: 4\nevent: run.completed\ndata: ${JSON.stringify({ output_summary_redacted: '已支付成功', total_tokens: 50, cost_usd: 0.01 })}\n\n`,
    ].join('');

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const url = urlOf(input);
      const path = new URL(url, 'http://localhost:8000').pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path === '/api/v1/me') return jsonResponse({ user_id: 'local-user', roles: [], permissions: ['edit', 'run', 'approve'] });
      if (path === '/api/v1/agents' && method === 'GET') {
        return jsonResponse({ agents: [{ agent_id: 'agent_hitl', title: '审批助手', status: 'draft' }] });
      }
      if (path.endsWith('/model-gateway/status')) {
        return jsonResponse({ configured: false, mode: 'offline', label: '内置离线模型', default_model: 'offline-demo' });
      }
      if (path === '/api/v1/agent-runtime/threads' && method === 'GET') return jsonResponse({ threads: [] });
      if (path === '/api/v1/agent-runtime/threads' && method === 'POST') {
        return jsonResponse({ thread_id: 'th_hitl', agent_id: 'agent_hitl', agent_version: 0, title: '会话', status: 'active' });
      }
      if (path.endsWith('/state')) return jsonResponse({ thread_id: 'th_hitl', messages: [], todos: [], interrupts: [] });
      if (path.endsWith('/active-run')) return jsonResponse({ active_run: null });
      if (path.endsWith('/threads/th_hitl/runs/stream')) {
        return new Response(sseInitial, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
      }
      if (path === '/api/v1/agent-approvals' && method === 'GET') {
        return jsonResponse({
          approvals: decided
            ? [
                {
                  lg_interrupt_id: LID,
                  run_id: 'run_h1',
                  thread_id: 'th_hitl',
                  agent_id: 'agent_hitl',
                  status: 'approved',
                  resolved_by: 'tester',
                  decisions: [{ type: 'approve' }],
                  action_requests: interruptItem.action_requests,
                  review_configs: interruptItem.review_configs,
                },
              ]
            : [],
        });
      }
      if (path.includes(`/api/v1/agent-approvals/${LID}/decision`) && method === 'POST') {
        decided = true;
        return jsonResponse({ run_id: 'run_h1', lg_interrupt_id: LID, status: 'running', idempotent: false });
      }
      if (path === '/api/v1/agent-runtime/runs/run_h1/stream') {
        const headers = (init?.headers ?? {}) as Record<string, string>;
        subStreamLastEventId = String(headers['Last-Event-ID'] ?? '');
        return new Response(sseResume, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<ChatWorkbenchPage apiBase="http://localhost:8000" authFetch={fetchMock as unknown as typeof fetch} />);
    await waitFor(() => {
      const opts = Array.from((screen.getByTestId('pa.chat.agent-select') as HTMLSelectElement).options).map((o) => o.value);
      expect(opts).toContain('draft:agent_hitl');
    });
    fireEvent.change(screen.getByTestId('pa.chat.agent-select'), { target: { value: 'draft:agent_hitl' } });
    fireEvent.change(screen.getByTestId('pa.chat.input'), { target: { value: '执行支付工具' } });
    fireEvent.click(screen.getByTestId('pa.chat.send'));

    await waitFor(() => expect(screen.getByTestId(`pa.hitl.card.${LID}`)).toBeTruthy());
    expect(screen.getByTestId('pa.chat.interrupted-banner')).toBeTruthy();
    expect(screen.queryByTestId(`pa.hitl.btn.${LID}.reject`)).toBeNull();

    fireEvent.click(screen.getByTestId(`pa.hitl.btn.${LID}.approve`));
    fireEvent.click(screen.getByTestId('pa.hitl.submit'));

    await waitFor(() => expect(screen.getByTestId('pa.chat.status').textContent).toBe('已完成'), { timeout: 5000 });
    expect(subStreamLastEventId).toBe('2');
    expect(screen.getByTestId('pa.chat.messages').textContent).toContain('已支付成功');
    expect(decided).toBe(true);
  });

  it('opens focused thread from sessionStorage event and loads its history and pinned version', async () => {
    const stateUrls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const url = urlOf(input);
      const path = new URL(url, 'http://localhost:8000').pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path === '/api/v1/me') return jsonResponse({ user_id: 'local-user', roles: [], permissions: ['edit', 'run', 'approve'] });
      if (path === '/api/v1/agents' && method === 'GET') {
        return jsonResponse({ agents: [{ agent_id: 'agent_hitl', title: '审批助手', status: 'draft' }] });
      }
      if (path.endsWith('/model-gateway/status')) {
        return jsonResponse({ configured: false, mode: 'offline', label: '内置离线模型', default_model: 'offline-demo' });
      }
      if (path === '/api/v1/agent-runtime/threads/th_focus_1') {
        return jsonResponse({ thread_id: 'th_focus_1', agent_id: 'agent_hitl', agent_version: 2, title: '已发布v2会话' });
      }
      if (path === '/api/v1/agent-runtime/threads/th_focus_1/state') {
        stateUrls.push(url);
        return jsonResponse({
          thread_id: 'th_focus_1',
          messages: [{ id: 'm_focus', role: 'assistant', content: '焦点会话历史消息' }],
          todos: [],
          interrupts: [],
        });
      }
      if (path === '/api/v1/agent-runtime/threads/th_focus_1/active-run') return jsonResponse({ active_run: null });
      if (path === '/api/v1/agent-runtime/threads' && method === 'GET') {
        return jsonResponse({ threads: [{ thread_id: 'th_focus_1', agent_id: 'agent_hitl', agent_version: 2, title: '已发布v2会话' }] });
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<ChatWorkbenchPage apiBase="http://localhost:8000" authFetch={fetchMock as unknown as typeof fetch} />);
    await waitFor(() => expect(screen.getByTestId('pa.chat.agent-select')).toBeTruthy());

    sessionStorage.setItem('pa.chat.focusThread', JSON.stringify({ thread_id: 'th_focus_1', agent_id: 'agent_hitl' }));
    fireEvent(window, new CustomEvent('pa.chat.focusThread'));

    await waitFor(() => expect(screen.getByTestId('pa.chat.messages').textContent).toContain('焦点会话历史消息'));
    expect(stateUrls.length).toBeGreaterThan(0);
    expect((screen.getByTestId('pa.chat.agent-select') as HTMLSelectElement).value).toBe('ver:agent_hitl:2');
    expect(sessionStorage.getItem('pa.chat.focusThread')).toBeNull();
  });
});
