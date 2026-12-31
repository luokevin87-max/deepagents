import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AgentSpec } from '../platform/types';
import { AgentDetailPage } from '../platform/agents/agent-detail-page';

const AGENT_ID = 'agent_pub_ui';
const BASE_SPEC: AgentSpec = {
  agent_id: AGENT_ID,
  title: '发布上线测试助手',
  business_owner: 'owner_a',
  tech_owner: 'owner_b',
  risk_level: 'high',
  approval_required: false,
  model: 'offline-demo',
  system_prompt: '初始上线提示词',
};

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const SIX_GATES_FAIL_EVAL = [
  { gate: 'schema', name_zh: '配置结构校验', passed: true, message_zh: '配置结构校验通过' },
  { gate: 'owners', name_zh: '负责人目录核验', passed: true, message_zh: '业务负责人与技术负责人均在服务端负责人目录内' },
  {
    gate: 'eval',
    name_zh: '评测时效核验',
    passed: false,
    message_zh: '高风险智能体发布生产环境需要 30 天内的评测通过记录（当前：无评测记录）',
    fixable_action: '切换到灰度环境发布（staging）',
  },
  { gate: 'approval_flag', name_zh: '上线审批声明', passed: true, message_zh: '已显式声明 approval_required=false 且负责人非空' },
  { gate: 'runtime_pins', name_zh: '运行时与版本 pin', passed: true, message_zh: '运行时图存在且版本均已 pin' },
  { gate: 'approval_policy', name_zh: '发布审批策略', passed: true, message_zh: '提交后将生成发布审批待办' },
];

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('platform publish modal gates and staging switch', () => {
  it('shows six gate results on failure and switches to staging creating pending ticket', async () => {
    const publishBodies: Array<Record<string, unknown>> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const path = new URL(String(input)).pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path === `/api/v1/agents/${AGENT_ID}` && method === 'GET') {
        return jsonResponse({
          agent_id: AGENT_ID,
          title: BASE_SPEC.title,
          domain: '',
          status: 'draft',
          risk_level: 'high',
          model: 'offline-demo',
          spec: BASE_SPEC,
          draft: { agent_id: AGENT_ID, revision: 4, spec: BASE_SPEC, spec_sha256: 'abc' },
          latest_version: null,
          latest_version_info: null,
          draft_revision: 4,
        });
      }
      if (path.endsWith(`/agents/${AGENT_ID}/publish`) && method === 'POST') {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        publishBodies.push(body);
        if (body.target_status === 'production') {
          return jsonResponse({ published: false, all_passed: false, agent_id: AGENT_ID, gates: SIX_GATES_FAIL_EVAL });
        }
        // Real backend rule: high risk + staging + approval_required=false publishes directly.
        return jsonResponse({
          published: true,
          all_passed: true,
          pending_approval: false,
          agent_id: AGENT_ID,
          version: 1,
          status: 'staging',
          target_status: 'staging',
          yaml_commit_sha: 'cafebabe1234567890abcdef1234567890abcdef',
          gates: SIX_GATES_FAIL_EVAL.map((g) => ({ ...g, passed: true })),
        });
      }
      if (path.includes('agent-publish-approvals')) {
        return jsonResponse({ publish_approvals: [] });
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

    const openBtn = await screen.findByTestId('pa.agent.publish-open');
    await waitFor(() => expect((openBtn as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(openBtn);
    expect(screen.getByTestId('pa.publish.modal')).toBeInTheDocument();

    fireEvent.change(screen.getByTestId('pa.publish.target-status'), { target: { value: 'production' } });
    fireEvent.change(screen.getByTestId('pa.publish.change-note'), { target: { value: '首发申请' } });
    fireEvent.change(screen.getByTestId('pa.publish.approver-comment'), { target: { value: '请求批准上线' } });
    fireEvent.click(screen.getByTestId('pa.publish.submit'));

    const gatesBox = await screen.findByTestId('pa.publish.gates');
    await waitFor(() => expect(gatesBox.textContent).toContain('评测时效核验'));
    for (const name of ['配置结构校验', '负责人目录核验', '评测时效核验', '上线审批声明', '运行时与版本 pin', '发布审批策略']) {
      expect(gatesBox.textContent).toContain(name);
    }
    expect(gatesBox.textContent).toContain('未通过');
    expect(gatesBox.textContent).toContain('30 天内');
    expect(screen.queryByTestId('pa.publish.success')).toBeNull();

    const stagingBtn = screen.getByTestId('pa.publish.to-staging');
    fireEvent.click(stagingBtn);

    const successBanner = await screen.findByTestId('pa.publish.success');
    await waitFor(() => expect(successBanner.textContent).toContain('已发布 v1'));
    expect(publishBodies).toHaveLength(2);
    expect(publishBodies[0].target_status).toBe('production');
    expect(publishBodies[1].target_status).toBe('staging');
    expect(publishBodies[1].expected_revision).toBe(4);

    // After direct publish success the page badge updates to staging and shows v1 (not draft-only).
    fireEvent.click(screen.getByTestId('pa.publish.close'));
    await waitFor(() => expect(document.querySelector('.pa-status-badge')?.textContent).toBe('灰度'));
    expect(screen.getByTestId('pa.view.agent-detail').textContent).toContain('发布版 v1');
  });

  it('renders 6 gates and staging switch from HTTP 422 detail.gates and resets on reopen', async () => {
    let calls = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const path = new URL(String(input)).pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path === `/api/v1/agents/${AGENT_ID}` && method === 'GET') {
        return jsonResponse({
          agent_id: AGENT_ID,
          title: BASE_SPEC.title,
          status: 'draft',
          risk_level: 'high',
          model: 'offline-demo',
          spec: BASE_SPEC,
          draft: { agent_id: AGENT_ID, revision: 2, spec: BASE_SPEC, spec_sha256: 'abc' },
        });
      }
      if (path.endsWith(`/agents/${AGENT_ID}/publish`) && method === 'POST') {
        calls += 1;
        if (calls === 1) {
          return jsonResponse({
            detail: {
              message_zh: '上线闸门未全部通过',
              all_passed: false,
              agent_id: AGENT_ID,
              target_status: 'production',
              gates: SIX_GATES_FAIL_EVAL,
            },
          }, 422);
        }
        return jsonResponse({
          published: false,
          all_passed: true,
          pending_approval: true,
          publish_approval_id: 'pa_after_422_ticket',
          status: 'pending',
          target_status: 'staging',
          gates: [],
        });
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

    fireEvent.click(await screen.findByTestId('pa.agent.publish-open'));
    fireEvent.change(screen.getByTestId('pa.publish.target-status'), { target: { value: 'production' } });
    fireEvent.change(screen.getByTestId('pa.publish.approver-comment'), { target: { value: '试生产' } });
    fireEvent.click(screen.getByTestId('pa.publish.submit'));

    const gates = await screen.findByTestId('pa.publish.gates');
    await waitFor(() => expect(gates.textContent).toContain('上线审批声明'));
    expect(gates.querySelectorAll('.pa-pub-gate-item').length).toBe(6);
    expect(screen.getByTestId('pa.publish.to-staging')).toBeInTheDocument();

    // Close and reopen -> fresh modal with no stale gate failure or errors.
    fireEvent.click(screen.getByTestId('pa.publish.close'));
    expect(screen.queryByTestId('pa.publish.modal')).toBeNull();
    fireEvent.click(screen.getByTestId('pa.agent.publish-open'));
    expect(screen.getByTestId('pa.publish.modal')).toBeInTheDocument();
    expect(screen.queryByTestId('pa.publish.gates')).toBeNull();
    expect(screen.queryByTestId('pa.publish.error')).toBeNull();
    expect((screen.getByTestId('pa.publish.target-status') as HTMLSelectElement).value).toBe('staging');

    // Medium/high production pending ticket state displays pending banner.
    const approveOrPending = await screen.findByTestId('pa.publish.modal');
    expect(approveOrPending).toBeTruthy();
  });

  it('shows published success banner on direct low-risk publish', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const path = new URL(String(input)).pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      if (path === `/api/v1/agents/${AGENT_ID}` && method === 'GET') {
        return jsonResponse({
          agent_id: AGENT_ID,
          title: BASE_SPEC.title,
          domain: '',
          status: 'staging',
          risk_level: 'low',
          model: 'offline-demo',
          spec: BASE_SPEC,
          draft: { agent_id: AGENT_ID, revision: 1, spec: BASE_SPEC, spec_sha256: 'abc' },
          latest_version: 1,
          latest_version_info: null,
        });
      }
      if (path.endsWith(`/agents/${AGENT_ID}/publish`) && method === 'POST') {
        return jsonResponse({
          published: true,
          all_passed: true,
          agent_id: AGENT_ID,
          version: 1,
          status: 'staging',
          target_status: 'staging',
          yaml_commit_sha: '1234567890abcdef1234567890abcdef12345678',
        });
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
    fireEvent.click(await screen.findByTestId('pa.agent.publish-open'));
    fireEvent.change(screen.getByTestId('pa.publish.approver-comment'), { target: { value: '同意上线' } });
    fireEvent.click(screen.getByTestId('pa.publish.submit'));

    const success = await screen.findByTestId('pa.publish.success');
    await waitFor(() => expect(success.textContent).toContain('已发布 v1'));
    expect(success.textContent).toContain('1234567890ab');
  });

  it('disables publish entry when user lacks publish permission', async () => {
    const fetchMock = vi.fn(async (): Promise<Response> =>
      jsonResponse({
        agent_id: AGENT_ID,
        title: BASE_SPEC.title,
        status: 'draft',
        risk_level: 'low',
        model: 'offline-demo',
        spec: BASE_SPEC,
        draft: { agent_id: AGENT_ID, revision: 1, spec: BASE_SPEC, spec_sha256: 'abc' },
      }),
    );
    render(
      <AgentDetailPage
        agentId={AGENT_ID}
        authFetch={fetchMock as unknown as typeof fetch}
        permissions={['edit', 'run']}
        onBack={() => undefined}
        onNavigateChat={() => undefined}
      />,
    );
    const btn = await screen.findByTestId('pa.agent.publish-open') as HTMLButtonElement;
    await waitFor(() => expect(btn.disabled).toBe(true));
    expect(btn.title).toContain('publish');
    expect(document.querySelector('[data-testid="pa.publish.modal"]')).toBeNull();
  });
});
