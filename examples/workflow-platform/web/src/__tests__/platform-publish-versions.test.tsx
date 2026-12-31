import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AgentDetailPage } from '../platform/agents/agent-detail-page';
import { ChatWorkbenchPage } from '../platform/chat/chat-workbench-page';

const AGENT_ID = 'agent_ver_ui';
const SPEC_V1 = { agent_id: AGENT_ID, title: '版本助手', model: 'offline-demo', system_prompt: 'v1冻结配置提示词' };
const SPEC_V2 = { agent_id: AGENT_ID, title: '版本助手', model: 'offline-demo', system_prompt: 'v2最新配置提示词' };
const SHA_V2 = 'aabbccddee00112233445566778899aabbccddee';
const SHA_V1 = '11223344556677889900aabbccddee1122334455';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
});

describe('versions tab, publish approvals panel and chat version binding', () => {
  it('renders versions, read-only frozen spec, SHA copy, and approves ticket refreshing versions', async () => {
    let versionListCalls = 0;
    const decisionBodies: Array<Record<string, unknown>> = [];
    let approvalsPending = true;

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const path = new URL(String(input)).pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path === `/api/v1/agents/${AGENT_ID}`) {
        return jsonResponse({
          agent_id: AGENT_ID,
          title: '版本助手',
          status: 'production',
          risk_level: 'low',
          model: 'offline-demo',
          spec: SPEC_V2,
          draft: { agent_id: AGENT_ID, revision: 3, spec: SPEC_V2, spec_sha256: 's2' },
          latest_version: 2,
        });
      }
      if (path === `/api/v1/agents/${AGENT_ID}/versions` && method === 'GET') {
        versionListCalls += 1;
        return jsonResponse({
          versions: [
            {
              agent_id: AGENT_ID,
              version: 2,
              spec: SPEC_V2,
              spec_sha256: 'f'.repeat(64),
              status: 'production',
              risk_level: 'low',
              change_note: '二版上线',
              published_by: 'alice',
              yaml_commit_sha: SHA_V2,
              created_at: '2026-12-31T01:00:00Z',
            },
            {
              agent_id: AGENT_ID,
              version: 1,
              spec: SPEC_V1,
              spec_sha256: 'e'.repeat(64),
              status: 'staging',
              risk_level: 'low',
              change_note: '灰度首发',
              published_by: 'bob',
              yaml_commit_sha: SHA_V1,
              created_at: '2026-12-30T01:00:00Z',
            },
          ],
        });
      }
      if (path === `/api/v1/agents/${AGENT_ID}/versions/1`) {
        return jsonResponse({
          agent_id: AGENT_ID,
          version: 1,
          spec: SPEC_V1,
          spec_sha256: 'e'.repeat(64),
          status: 'staging',
          yaml_commit_sha: SHA_V1,
        });
      }
      if (path === '/api/v1/agent-publish-approvals' && method === 'GET') {
        const items = approvalsPending
          ? [{
              publish_approval_id: 'pa_pending_1',
              agent_id: AGENT_ID,
              target_status: 'production',
              status: 'pending',
              spec: SPEC_V1,
              change_note: '申请生产上线',
              requested_by: 'carol',
            }]
          : [];
        return jsonResponse({ publish_approvals: items });
      }
      if (path === '/api/v1/agent-publish-approvals/pa_pending_1/decision' && method === 'POST') {
        decisionBodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        approvalsPending = false;
        return jsonResponse({ ok: true, published: true, status: 'approved', version: 3 });
      }
      if (path.includes('/tools') || path.includes('/skills') || path.includes('/models')) {
        return jsonResponse({ tools: [], skills: [], models: [] });
      }
      return jsonResponse({}, 200);
    });

    render(
      <AgentDetailPage
        agentId={AGENT_ID}
        authFetch={fetchMock as unknown as typeof fetch}
        permissions={['edit', 'publish']}
        onBack={() => undefined}
        onNavigateChat={() => undefined}
      />,
    );

    await screen.findByTestId('pa.agent.save-draft');
    fireEvent.click(screen.getByTestId('pa.agent.tab.versions'));

    const list = await screen.findByTestId('pa.versions.list');
    await waitFor(() => expect(list.textContent).toContain('二版上线'));
    expect(list.textContent).toContain('灰度首发');
    expect(list.textContent).toContain('alice');
    expect(list.textContent).toContain(SHA_V2.slice(0, 12));
    expect(list.textContent).toContain('ffffffffffff');

    fireEvent.click(screen.getByTestId('pa.versions.copy-sha.2'));
    await waitFor(() => expect(screen.getByTestId('pa.versions.copy-sha.2').textContent).toContain('已复制'));

    fireEvent.click(screen.getByTestId('pa.versions.view.1'));
    const viewer = await screen.findByTestId('pa.versions.spec-viewer');
    await waitFor(() => expect(viewer.textContent).toContain('v1冻结配置提示词'));

    const panel = await screen.findByTestId('pa.publish-approvals.panel');
    await waitFor(() => expect(panel.textContent).toContain('pa_pending_1'));
    fireEvent.change(screen.getByTestId('pa.publish-approvals.comment.pa_pending_1'), { target: { value: '同意批准' } });
    fireEvent.click(screen.getByTestId('pa.publish-approvals.approve.pa_pending_1'));

    await screen.findByText(/批准成功，版本已生效/);
    expect(decisionBodies).toHaveLength(1);
    expect(decisionBodies[0].decision).toBe('approve');
    expect(typeof decisionBodies[0].request_id).toBe('string');
    await waitFor(() => expect(versionListCalls).toBeGreaterThanOrEqual(2));
  });

  it('chat workbench offers draft revision and published version options and posts selected binding', async () => {
    const threadBodies: Array<Record<string, unknown>> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const path = new URL(String(input)).pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path === '/api/v1/me') {
        return jsonResponse({ user_id: 'u1', roles: ['local'], permissions: ['edit', 'publish', 'run'] });
      }
      if (path === '/api/v1/agents' && method === 'GET') {
        return jsonResponse({
          agents: [{ agent_id: AGENT_ID, title: '版本选择助手', status: 'production', model: 'offline-demo', latest_version: 2, draft_revision: 5 }],
        });
      }
      if (path === '/api/v1/agent-runtime/model-gateway/status') {
        return jsonResponse({ configured: false, mode: 'offline-demo', label: '内置离线演示模型', default_model: 'offline-demo' });
      }
      if (path === '/api/v1/agent-runtime/threads' && method === 'GET') {
        return jsonResponse({ threads: [] });
      }
      if (path === '/api/v1/agent-runtime/threads' && method === 'POST') {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        threadBodies.push(body);
        return jsonResponse({ thread_id: `th_${threadBodies.length}`, agent_id: AGENT_ID, agent_version: body.agent_version ?? 0, status: 'active', title: '新会话' });
      }
      if (path.endsWith('/state')) {
        return jsonResponse({ thread_id: 'th_1', messages: [], todos: [], interrupts: [] });
      }
      if (path.endsWith('/active-run')) {
        return jsonResponse({ active_run: null });
      }
      return jsonResponse({}, 200);
    });

    render(<ChatWorkbenchPage authFetch={fetchMock as unknown as typeof fetch} permissions={['edit', 'run', 'publish']} />);

    const select = await screen.findByTestId('pa.chat.agent-select') as HTMLSelectElement;
    await waitFor(() => {
      const values = Array.from(select.options).map((o) => o.value);
      expect(values).toContain('ver:agent_ver_ui:2');
      expect(values).toContain(`draft:${AGENT_ID}`);
    });
    const labels = Array.from(select.options).map((o) => o.label).join(' | ');
    expect(labels).toContain('当前草稿（revision 5）');
    expect(labels).toContain('已发布 v2');

    fireEvent.change(select, { target: { value: `ver:${AGENT_ID}:2` } });
    fireEvent.click(screen.getByTestId('pa.chat.new-thread'));
    await waitFor(() => expect(threadBodies).toHaveLength(1));
    expect(threadBodies[0].use_draft).toBe(false);
    expect(threadBodies[0].agent_version).toBe(2);

    fireEvent.change(select, { target: { value: `draft:${AGENT_ID}` } });
    fireEvent.click(screen.getByTestId('pa.chat.new-thread'));
    await waitFor(() => expect(threadBodies).toHaveLength(2));
    expect(threadBodies[1].use_draft).toBe(true);
  });

  it('detail chat tab selects published version into sessionStorage and workbench consumes binding', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const path = new URL(String(input)).pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path === `/api/v1/agents/${AGENT_ID}`) {
        return jsonResponse({
          agent_id: AGENT_ID,
          title: '版本助手',
          status: 'production',
          risk_level: 'low',
          model: 'offline-demo',
          spec: SPEC_V2,
          draft: { agent_id: AGENT_ID, revision: 3, spec: SPEC_V2, spec_sha256: 's2' },
          latest_version: 2,
        });
      }
      if (path === `/api/v1/agents/${AGENT_ID}/versions` && method === 'GET') {
        return jsonResponse({
          versions: [
            { agent_id: AGENT_ID, version: 2, spec: SPEC_V2, spec_sha256: 's2', status: 'production', yaml_commit_sha: SHA_V2 },
            { agent_id: AGENT_ID, version: 1, spec: SPEC_V1, spec_sha256: 's1', status: 'staging', yaml_commit_sha: SHA_V1 },
          ],
        });
      }
      if (path === '/api/v1/me') {
        return jsonResponse({ user_id: 'u1', roles: ['local'], permissions: ['run'] });
      }
      if (path === '/api/v1/agents' && method === 'GET') {
        return jsonResponse({ agents: [{ agent_id: AGENT_ID, title: '版本助手', status: 'production', model: 'offline-demo', latest_version: 2, draft_revision: 3 }] });
      }
      if (path === '/api/v1/agent-runtime/model-gateway/status') {
        return jsonResponse({ configured: false, mode: 'offline-demo', label: '内置离线演示模型', default_model: 'offline-demo' });
      }
      if (path === '/api/v1/agent-runtime/threads' && method === 'GET') {
        return jsonResponse({ threads: [] });
      }
      return jsonResponse({}, 200);
    });
    const onNavigateChat = vi.fn();
    render(
      <AgentDetailPage
        agentId={AGENT_ID}
        authFetch={fetchMock as unknown as typeof fetch}
        permissions={['edit', 'publish', 'run']}
        onBack={() => undefined}
        onNavigateChat={onNavigateChat}
      />,
    );
    await screen.findByTestId('pa.agent.save-draft');
    fireEvent.click(screen.getByTestId('pa.agent.tab.chat'));
    const select = await screen.findByTestId('pa.agent.chat-version-select') as HTMLSelectElement;
    await waitFor(() => expect(Array.from(select.options).map((o) => o.value)).toContain('ver:2'));
    expect(select.value).toBe('ver:2'); // default latest published

    fireEvent.change(select, { target: { value: 'ver:1' } });
    fireEvent.click(screen.getByTestId('pa.agent.go-chat'));
    expect(onNavigateChat).toHaveBeenCalledWith(AGENT_ID);
    expect(JSON.parse(sessionStorage.getItem('pa.chat.focusAgentBinding') || '{}')).toEqual({
      agent_id: AGENT_ID,
      use_draft: false,
      agent_version: 1,
    });

    // Workbench consumes stored focus binding (choose v1, not default draft/latest) and posts it on create.
    cleanup();
    const threadBodies: Array<Record<string, unknown>> = [];
    const workbenchFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const path = new URL(String(input)).pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path === '/api/v1/me') return jsonResponse({ user_id: 'u1', roles: ['local'], permissions: ['run'] });
      if (path === '/api/v1/agents' && method === 'GET') {
        return jsonResponse({ agents: [{ agent_id: AGENT_ID, title: '版本助手', status: 'production', model: 'offline-demo', latest_version: 2, draft_revision: 3 }] });
      }
      if (path === '/api/v1/agent-runtime/model-gateway/status') return jsonResponse({ configured: false, mode: 'offline-demo', label: '离线' });
      if (path === '/api/v1/agent-runtime/threads' && method === 'GET') return jsonResponse({ threads: [] });
      if (path === '/api/v1/agent-runtime/threads' && method === 'POST') {
        threadBodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
        return jsonResponse({ thread_id: 'th_w1', agent_id: AGENT_ID, agent_version: 1, status: 'active', title: 't' });
      }
      if (path.endsWith('/state')) return jsonResponse({ thread_id: 'th_w1', messages: [], todos: [], interrupts: [] });
      return jsonResponse({}, 200);
    });
    sessionStorage.setItem('pa.chat.focusAgentBinding', JSON.stringify({ agent_id: AGENT_ID, use_draft: false, agent_version: 1 }));
    render(<ChatWorkbenchPage authFetch={workbenchFetch as unknown as typeof fetch} agentId={AGENT_ID} />);
    await waitFor(() => expect((screen.getByTestId('pa.chat.agent-select') as HTMLSelectElement).value).toBe(`ver:${AGENT_ID}:1`));
    fireEvent.click(screen.getByTestId('pa.chat.new-thread'));
    await waitFor(() => expect(threadBodies.length).toBe(1));
    expect(threadBodies[0]).toMatchObject({ agent_id: AGENT_ID, use_draft: false, agent_version: 1 });
  });
});
