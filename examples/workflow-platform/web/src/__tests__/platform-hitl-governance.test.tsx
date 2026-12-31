import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { GovernancePage } from '../platform/governance/governance-page';

const LID = 'b2c3d4e5f60718293a4b5c6d7e8f90ab';
const LID2 = 'c3d4e5f60718293a4b5c6d7e8f90ab1b2';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function urlOf(input: RequestInfo | URL): string {
  return typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
}

function makeApproval(lid: string) {
  return {
    lg_interrupt_id: lid,
    run_id: 'arun_gov_1',
    thread_id: 'th_gov_1',
    agent_id: 'agent_fin',
    approver_role: 'dept_manager',
    action_requests: [{ name: 'fin_pay', args: { amount: 200 } }],
    action_summaries: [{ name: 'fin_pay', args: { amount: 200 } }],
    review_configs: [{ action_name: 'fin_pay', allowed_decisions: ['approve', 'reject'] }],
    status: 'pending',
  };
}

function setupGovMock(options: { twoPending?: boolean } = {}) {
  const decisionPosts: Array<{ url: string; body: Record<string, unknown> }> = [];
  const requests: Array<{ method: string; path: string }> = [];
  let approvalListCalls = 0;
  const rows = options.twoPending ? [makeApproval(LID), makeApproval(LID2)] : [makeApproval(LID)];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = urlOf(input);
    const path = new URL(url, 'http://localhost:8000').pathname;
    const method = (init?.method ?? 'GET').toUpperCase();
    requests.push({ method, path });
    if (path === '/api/v1/me') {
      return jsonResponse({ user_id: 'local-user', roles: [], permissions: ['edit', 'publish', 'run', 'approve', 'audit'] });
    }
    if (path === '/api/v1/interrupts') {
      return jsonResponse({ interrupts: [{ interrupt_id: 'wi_1', run_id: 'wf_run_1', workflow_id: 'wf_x', status: 'resolved' }] });
    }
    if (path.startsWith('/api/v1/interrupts')) {
      return jsonResponse({ interrupts: [] });
    }
    if (path === '/api/v1/runs') {
      return jsonResponse({ detail: 'not found bare collection' }, 404);
    }
    if (path.startsWith('/api/v1/runs/')) {
      const rid = decodeURIComponent(path.slice('/api/v1/runs/'.length));
      if (rid === 'missing_run') return jsonResponse({ detail: '不存在' }, 404);
      return jsonResponse({ run_id: rid, status: 'succeeded', workflow_id: 'wf_x' });
    }
    if (path === '/api/v1/agent-approvals' && method === 'GET') {
      approvalListCalls += 1;
      return jsonResponse({ approvals: rows });
    }
    if (path.startsWith('/api/v1/agent-approvals/') && path.endsWith('/decision') && method === 'POST') {
      decisionPosts.push({ url: path, body: JSON.parse(String(init?.body)) as Record<string, unknown> });
      return jsonResponse({ run_id: 'arun_gov_1', status: 'running', idempotent: false });
    }
    if (path === '/api/v1/agent-runtime/runs') {
      return jsonResponse({
        runs: [
          {
            run_id: 'arun_gov_1',
            thread_id: 'th_gov_1',
            agent_id: 'agent_fin',
            agent_version: 0,
            status: 'failed',
            request_id: 'req_gov_1',
            error: '模型网关超时 ModelTimeoutError',
            total_tokens: 345,
            started_at: '2026-12-30T10:00:00Z',
            finished_at: '2026-12-30T10:00:02Z',
          },
        ],
      });
    }
    if (path === '/api/v1/audit-events') {
      return jsonResponse({
        events: [
          { audit_id: 'a1', ts: '2026-12-30T10:00:01Z', actor_id: 'u1', action: 'approval.resume', target_id: 'arun_gov_1' },
          { audit_id: 'a2', ts: '2026-12-30T10:00:02Z', actor_id: 'u2', action: 'tool.create', target_id: 'tool_x' },
          { audit_id: 'a3', ts: '2026-12-30T10:00:03Z', actor_id: 'u3', action: 'agent.publish', target_id: 'agent_fin' },
        ],
      });
    }
    return jsonResponse({});
  });
  return { fetchMock: fetchMock as unknown as typeof fetch, decisionPosts, requests, getApprovalListCalls: () => approvalListCalls };
}

describe('GovernancePage three sub-tabs with agent approvals/runs/audit', () => {
  beforeEach(() => {
    window.location.hash = '';
    sessionStorage.clear();
  });

  afterEach(() => {
    cleanup();
    sessionStorage.clear();
    vi.restoreAllMocks();
  });

  it('renders original ApprovalCenter alongside agent approvals and approves without page reload', async () => {
    const mock = setupGovMock();
    render(<GovernancePage authFetch={mock.fetchMock} permissions={['edit', 'run', 'approve', 'audit']} />);
    expect(screen.getByTestId('pa.view.governance')).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId(`pa.gov.agent-item.${LID}`)).toBeTruthy());
    expect(screen.getByTestId('approval-center.view')).toBeTruthy();

    const listsBefore = mock.getApprovalListCalls();
    fireEvent.click(screen.getByTestId(`pa.gov.agent-approve.${LID}`));

    await waitFor(() => expect(screen.getByTestId('pa.gov.agent-notice').textContent).toContain('恢复已发起'));
    expect(mock.decisionPosts.length).toBe(1);
    expect(mock.decisionPosts[0].body.decisions).toEqual([{ type: 'approve' }]);
    expect(screen.getByTestId('approval-center.view')).toBeTruthy();
    await waitFor(() => expect(mock.getApprovalListCalls()).toBeGreaterThan(listsBefore));
  });

  it('submits one combined decision map for multi-pending run via approve-all button', async () => {
    const mock = setupGovMock({ twoPending: true });
    render(<GovernancePage authFetch={mock.fetchMock} permissions={['approve']} />);
    await waitFor(() => expect(screen.getByTestId(`pa.gov.agent-item.${LID2}`)).toBeTruthy());
    const batchBtns = screen.getAllByTestId('pa.gov.agent-approve-all.arun_gov_1');
    expect(batchBtns.length).toBe(1);

    fireEvent.click(batchBtns[0]);
    await waitFor(() => expect(screen.getByTestId('pa.gov.agent-notice').textContent).toContain('恢复已发起'));
    expect(mock.decisionPosts.length).toBe(1);
    const body = mock.decisionPosts[0].body;
    expect(mock.decisionPosts[0].url).toBe(`/api/v1/agent-approvals/${LID}/decision`);
    expect(body.decisions).toEqual([{ type: 'approve' }]);
    expect(body.other_decisions).toEqual({ [LID2]: [{ type: 'approve' }] });
  });

  it('requires comment for reject and disables buttons without approve permission', async () => {
    const mock = setupGovMock();
    const { unmount } = render(<GovernancePage authFetch={mock.fetchMock} permissions={['approve']} />);
    await waitFor(() => expect(screen.getByTestId(`pa.gov.agent-reject.${LID}`)).toBeTruthy());
    fireEvent.click(screen.getByTestId(`pa.gov.agent-reject.${LID}`));
    await waitFor(() => expect(screen.getByTestId('pa.gov.agent-error').textContent).toContain('意见'));
    expect(mock.decisionPosts.length).toBe(0);
    unmount();

    render(<GovernancePage authFetch={mock.fetchMock} permissions={['run']} />);
    await waitFor(() => expect(screen.getByTestId(`pa.gov.agent-approve.${LID}`)).toBeTruthy());
    expect((screen.getByTestId(`pa.gov.agent-approve.${LID}`) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId(`pa.gov.agent-noperm.${LID}`).textContent).toContain('无审批权限');
  });

  it('switches to runs tab with real workflow endpoints (no bare GET /api/v1/runs) and focuses thread on open', async () => {
    const mock = setupGovMock();
    render(<GovernancePage authFetch={mock.fetchMock} permissions={['run', 'approve']} />);
    fireEvent.click(screen.getByTestId('pa.gov.tab.runs'));

    await waitFor(() => expect(screen.getByTestId('pa.gov.run-row.arun_gov_1')).toBeTruthy());
    expect(screen.getByTestId('pa.gov.agent-runs').textContent).toContain('2.00 s');
    expect(screen.getByTestId('pa.gov.workflow-runs').textContent).toContain('wf_run_1');

    fireEvent.change(screen.getByTestId('pa.gov.workflow-run-search'), { target: { value: 'wf_run_1' } });
    fireEvent.click(screen.getByTestId('pa.gov.workflow-run-search-btn'));
    await waitFor(() => expect(screen.getByTestId('pa.gov.workflow-run-detail').textContent).toContain('succeeded'));

    fireEvent.change(screen.getByTestId('pa.gov.workflow-run-search'), { target: { value: 'missing_run' } });
    fireEvent.click(screen.getByTestId('pa.gov.workflow-run-search-btn'));
    await waitFor(() => expect(screen.getByTestId('pa.gov.workflow-run-error').textContent).toContain('未找到该工作流运行'));

    expect(mock.requests.some((r) => r.method === 'GET' && r.path === '/api/v1/runs')).toBe(false);

    fireEvent.click(screen.getByTestId('pa.gov.run-open.arun_gov_1'));
    expect(window.location.hash).toBe('#/chat/agent_fin');
    expect(JSON.parse(sessionStorage.getItem('pa.chat.focusThread') ?? '{}')).toEqual({
      thread_id: 'th_gov_1',
      agent_id: 'agent_fin',
    });

    fireEvent.click(screen.getByTestId('pa.gov.tab.approvals'));
    await waitFor(() => expect(screen.getByTestId(`pa.gov.agent-open-chat.${LID}`)).toBeTruthy());
    fireEvent.click(screen.getByTestId(`pa.gov.agent-open-chat.${LID}`));
    expect(JSON.parse(sessionStorage.getItem('pa.chat.focusThread') ?? '{}').thread_id).toBe('th_gov_1');
  });

  it('switches to audit tab and shows approval.resume and tool.create audit actions', async () => {
    const mock = setupGovMock();
    render(<GovernancePage authFetch={mock.fetchMock} permissions={['run', 'approve', 'audit']} />);
    fireEvent.click(screen.getByTestId('pa.gov.tab.audit'));

    await waitFor(() => expect(screen.getByTestId('pa.gov.audit-panel').textContent).toContain('approval.resume'));
    expect(screen.getByTestId('pa.gov.audit-panel').textContent).toContain('tool.create');
  });
});
