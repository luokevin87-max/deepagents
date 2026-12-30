import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PlatformApp } from '../platform/platform-app';
import type { AgentSpec } from '../platform/types';

interface StoredDraft {
  agent_id: string;
  revision: number;
  spec: AgentSpec;
  spec_sha256: string;
  updated_by: string;
  created_at: string;
  updated_at: string;
}

function makeMockBackend() {
  const drafts = new Map<string, StoredDraft>();
  const calls: Array<{ method: string; path: string }> = [];
  let seq = 0;

  const reply = (payload: unknown, status = 200) =>
    new Response(JSON.stringify(payload), { status, headers: { 'Content-Type': 'application/json' } });

  const fetchMock: typeof fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url, 'http://127.0.0.1:8000');
    const method = (init?.method ?? 'GET').toUpperCase();
    const path = url.pathname;
    calls.push({ method, path });
    const headers = new Headers(init?.headers);
    const role = headers.get('X-User-Role') || '';
    const permissions = role.includes('viewer') ? [] : ['edit', 'publish', 'run', 'approve'];

    if (path === '/api/v1/me') {
      return reply({ user_id: role.includes('viewer') ? 'user_viewer' : 'local-user', roles: role ? [role] : ['local'], permissions });
    }
    if (path === '/api/v1/interrupts') {
      return reply({ interrupts: [], total: 0 });
    }
    if (path === '/api/v1/dynamic-workflows') {
      return reply({ assets: [], items: [] });
    }
    if (!path.startsWith('/api/v1/agents')) {
      return reply({}, 200);
    }

    if (path === '/api/v1/agents' && method === 'GET') {
      const items = Array.from(drafts.values()).map((d) => ({
        agent_id: d.agent_id,
        title: d.spec.title || d.agent_id,
        domain: d.spec.domain ?? '',
        status: 'draft',
        risk_level: d.spec.risk_level ?? 'low',
        model: d.spec.model,
        business_owner: d.spec.business_owner ?? '',
        tech_owner: d.spec.tech_owner ?? '',
        owner: d.spec.business_owner || d.spec.tech_owner || '',
        draft_revision: d.revision,
        latest_version: null,
        has_draft: true,
        tool_count: d.spec.tools?.length ?? 0,
        skill_count: d.spec.skills?.length ?? 0,
        subagent_count: d.spec.subagents?.length ?? 0,
      }));
      return reply({ agents: items });
    }
    if (path === '/api/v1/agents' && method === 'POST') {
      if (permissions.length === 0) return reply({ detail: '无编辑草稿权限 (缺少 edit 权限)' }, 403);
      const body = JSON.parse(String(init?.body ?? '{}')) as { spec?: AgentSpec };
      const spec = (body.spec ?? {}) as AgentSpec;
      if (drafts.has(spec.agent_id)) return reply({ detail: `智能体草稿已存在 (agent_id=${spec.agent_id})` }, 409);
      const issues = validateSpec(spec);
      if (issues.length > 0) return reply({ detail: { message_zh: '智能体配置校验失败', issues } }, 422);
      seq += 1;
      const row: StoredDraft = {
        agent_id: spec.agent_id,
        revision: 1,
        spec: { ...spec },
        spec_sha256: `sha-${seq}`,
        updated_by: 'tester',
        created_at: '2026-12-30T00:00:00Z',
        updated_at: '2026-12-30T00:00:00Z',
      };
      drafts.set(row.agent_id, row);
      return reply({ ...row, status: 'draft' });
    }

    const match = path.match(/^\/api\/v1\/agents\/([^/]+)(\/draft|\/validate)?$/);
    if (match) {
      const agentId = decodeURIComponent(match[1]);
      const suffix = match[2] ?? '';
      const current = drafts.get(agentId);
      if (suffix === '/validate' && method === 'POST') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { spec?: AgentSpec };
        const issues = validateSpec(body.spec ?? {});
        return reply({ valid: issues.length === 0, issues });
      }
      if (method === 'GET' && suffix === '/draft') {
        return current ? reply(current) : reply({ detail: `智能体草稿不存在 (agent_id=${agentId})` }, 404);
      }
      if (method === 'GET' && suffix === '') {
        if (!current) return reply({ detail: '智能体不存在' }, 404);
        return reply({
          agent_id: agentId,
          title: current.spec.title,
          domain: current.spec.domain ?? '',
          status: 'draft',
          risk_level: current.spec.risk_level ?? 'low',
          model: current.spec.model,
          draft_revision: current.revision,
          latest_version: null,
          has_draft: true,
          spec: current.spec,
          draft: current,
          latest_version_info: null,
        });
      }
      if (method === 'PUT' && suffix === '/draft') {
        if (permissions.length === 0) return reply({ detail: '无编辑草稿权限 (缺少 edit 权限)' }, 403);
        if (!current) return reply({ detail: '草稿不存在' }, 404);
        const body = JSON.parse(String(init?.body ?? '{}')) as { spec?: AgentSpec; expected_revision?: number };
        if (body.expected_revision !== current.revision) {
          return reply({ detail: `草稿已被他人修改（当前 revision=${current.revision}，期望 revision=${body.expected_revision}），请刷新后合并修改` }, 409);
        }
        const issues = validateSpec({ ...(body.spec ?? {}), agent_id: agentId });
        if (issues.length > 0) return reply({ detail: { message_zh: '智能体配置校验失败', issues } }, 422);
        seq += 1;
        const updated: StoredDraft = {
          ...current,
          spec: { ...(body.spec ?? {}), agent_id: agentId } as AgentSpec,
          revision: current.revision + 1,
          spec_sha256: `sha-${seq}`,
          updated_at: '2026-12-30T00:01:00Z',
        };
        drafts.set(agentId, updated);
        return reply({ ...updated, status: 'draft' });
      }
    }
    return reply({ detail: 'Not Found' }, 404);
  };

  function validateSpec(spec: Partial<AgentSpec>) {
    const issues: Array<{ field: string; message_zh: string; code: string }> = [];
    if (!spec.agent_id || !/^[a-z][a-z0-9_-]{1,63}$/.test(spec.agent_id)) {
      issues.push({ field: 'agent_id', message_zh: '格式不合法', code: 'string_pattern_mismatch' });
    }
    for (const field of ['title', 'model', 'system_prompt'] as const) {
      if (!spec[field] || !String(spec[field]).trim()) {
        issues.push({ field, message_zh: '该字段不能为空', code: 'missing' });
      }
    }
    return issues;
  }

  return {
    drafts,
    calls,
    fetchMock,
    putCount: () => calls.filter((c) => c.method === 'PUT').length,
    seedDraft(agentId: string, prompt = '初始提示词') {
      drafts.set(agentId, {
        agent_id: agentId,
        revision: 1,
        spec: {
          agent_id: agentId,
          title: `种子智能体 ${agentId}`,
          domain: '法务',
          model: 'offline-demo',
          system_prompt: prompt,
          risk_level: 'medium',
          business_owner: '王业务',
          tech_owner: '赵技术',
        },
        spec_sha256: 'seed-sha',
        updated_by: 'seed',
        created_at: '2026-12-30T00:00:00Z',
        updated_at: '2026-12-30T00:00:00Z',
      });
    },
    externalBump(agentId: string, newPrompt: string) {
      const row = drafts.get(agentId);
      if (!row) throw new Error('missing draft');
      drafts.set(agentId, { ...row, revision: row.revision + 1, spec: { ...row.spec, system_prompt: newPrompt } });
    },
  };
}

type MockBackend = ReturnType<typeof makeMockBackend>;

describe('PlatformApp shell and agent draft pages', () => {
  let backend: MockBackend;

  beforeEach(() => {
    window.history.pushState({}, '', '/');
    backend = makeMockBackend();
    vi.stubGlobal('fetch', backend.fetchMock);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    window.history.pushState({}, '', '/');
  });

  it('defaults to agents list with 6 nav items, real GET request, empty guide, and no invoice text', async () => {
    const { container } = render(<PlatformApp />);
    expect(screen.getByText('DeepAgents 智能体平台')).toBeTruthy();
    for (const id of ['pa.nav.agents', 'pa.nav.chat', 'pa.nav.orchestration', 'pa.nav.tools-skills', 'pa.nav.memory', 'pa.nav.governance']) {
      expect(screen.getByTestId(id)).toBeTruthy();
    }
    expect(screen.queryByTestId('wf.view-tab.designer')).toBeNull();
    await screen.findByTestId('pa.agents.empty');
    expect(screen.getByTestId('pa.view.agents').textContent).toContain('还没有智能体');
    expect(backend.calls.some((c) => c.method === 'GET' && c.path === '/api/v1/agents')).toBe(true);
    expect(container.textContent ?? '').not.toContain('发票');
  });

  it('initializes demo presets toggle from ?demo=1 before hash', async () => {
    window.history.pushState({}, '', '/?demo=1#/agents');
    render(<PlatformApp />);
    const toggle = screen.getByTestId('wf.demo-presets.toggle') as HTMLInputElement;
    expect(toggle.checked).toBe(true);

    cleanup();
    window.history.pushState({}, '', '/#/agents');
    render(<PlatformApp />);
    expect((screen.getByTestId('wf.demo-presets.toggle') as HTMLInputElement).checked).toBe(false);
  });

  it('switches orchestration flow and governance tabs without legacy topbar', async () => {
    render(<PlatformApp />);
    fireEvent.click(screen.getByTestId('pa.nav.orchestration'));
    await waitFor(() => expect(window.location.hash).toContain('#/orchestration'));
    fireEvent.click(screen.getByTestId('pa.orchestration.tab.flow'));
    await screen.findByTestId('wf.designer.view');
    expect(document.querySelector('[data-testid^="wf.view-tab."]')).toBeNull();
    fireEvent.click(screen.getByTestId('pa.orchestration.tab.dynamic'));
    await screen.findByTestId('dyn.panel');
    fireEvent.click(screen.getByTestId('pa.nav.governance'));
    await screen.findByTestId('approval-center.view');
  });

  it('keeps search keyword and designer mounted across navigation (keep-alive)', async () => {
    const { container } = render(<PlatformApp />);
    await screen.findByTestId('pa.agents.empty');
    const search = screen.getByTestId('pa.agents.search') as HTMLInputElement;
    fireEvent.change(search, { target: { value: '保留关键字' } });

    fireEvent.click(screen.getByTestId('pa.nav.memory'));
    expect(screen.getByTestId('pa.view.memory')).toBeTruthy();
    fireEvent.click(screen.getByTestId('pa.nav.agents'));
    expect((screen.getByTestId('pa.agents.search') as HTMLInputElement).value).toBe('保留关键字');

    fireEvent.click(screen.getByTestId('pa.nav.orchestration'));
    fireEvent.click(screen.getByTestId('pa.orchestration.tab.flow'));
    await screen.findByTestId('wf.designer.view');
    fireEvent.click(screen.getByTestId('pa.nav.governance'));
    await screen.findByTestId('approval-center.view');

    const designer = container.querySelector('[data-testid="wf.designer.view"]');
    expect(designer).not.toBeNull();
    expect(designer?.closest('[hidden]')).not.toBeNull();
  });

  it('creates, edits, handles 409 conflict and reloads latest draft', async () => {
    render(<PlatformApp />);
    await screen.findByTestId('pa.agents.empty');

    fireEvent.click(screen.getByTestId('pa.agents.create'));
    const modal = await screen.findByTestId('pa.agents.create-modal');
    fireEvent.change(within(modal).getByTestId('pa.agent.field.agent-id'), { target: { value: 'contract_bot' } });
    fireEvent.change(within(modal).getByTestId('pa.agent.field.title'), { target: { value: '合同助手' } });
    fireEvent.change(within(modal).getByTestId('pa.agent.field.domain'), { target: { value: '法务' } });
    fireEvent.change(within(modal).getByTestId('pa.agent.field.system-prompt'), { target: { value: '第一版提示词' } });
    fireEvent.click(within(modal).getByTestId('pa.agent.save-draft'));

    await screen.findByTestId('pa.agent.field.title');
    expect(window.location.hash).toBe('#/agents/contract_bot');
    await waitFor(() => expect(screen.getByTestId('pa.agent.field.title')).toHaveValue('合同助手'));
    expect(screen.getByTestId('pa.view.agent-detail').textContent).toContain('草稿 revision 1');

    fireEvent.change(screen.getByTestId('pa.agent.field.system-prompt'), { target: { value: '第二版提示词' } });
    fireEvent.click(screen.getByTestId('pa.agent.save-draft'));
    await waitFor(() => expect(screen.getByTestId('pa.view.agent-detail').textContent).toContain('revision 2'));

    backend.externalBump('contract_bot', '外部并发修改提示词');
    fireEvent.click(screen.getByTestId('pa.agent.save-draft'));
    const conflictBox = await screen.findByTestId('pa.agent.conflict');
    expect(conflictBox.textContent).toContain('草稿已被他人修改');

    fireEvent.click(screen.getByTestId('pa.agent.reload-draft'));
    await waitFor(() => expect(screen.getByTestId('pa.agent.field.system-prompt')).toHaveValue('外部并发修改提示词'));
    expect(screen.queryByTestId('pa.agent.conflict')).toBeNull();
    expect(screen.getByTestId('pa.view.agent-detail').textContent).toContain('revision 3');
  });

  it('blocks submit on client validation and preserves list search across detail roundtrip', async () => {
    backend.seedDraft('legal_bot');
    render(<PlatformApp />);
    await screen.findByTestId('pa.agents.card');
    fireEvent.change(screen.getByTestId('pa.agents.search'), { target: { value: 'legal' } });
    fireEvent.click(screen.getByTestId('pa.agents.card'));

    await screen.findByTestId('pa.agent.field.model');
    fireEvent.change(screen.getByTestId('pa.agent.field.model'), { target: { value: '  ' } });
    fireEvent.click(screen.getByTestId('pa.agent.save-draft'));
    expect(screen.getByTestId('pa.agent.error.model')).toBeTruthy();

    fireEvent.change(screen.getByTestId('pa.agent.field.model'), { target: { value: 'offline-demo' } });
    fireEvent.change(screen.getByTestId('pa.agent.field.system-prompt'), { target: { value: '' } });
    fireEvent.click(screen.getByTestId('pa.agent.save-draft'));
    expect(screen.getByTestId('pa.agent.error.system-prompt')).toBeTruthy();
    expect(backend.putCount()).toBe(0);

    fireEvent.click(screen.getByTestId('pa.agent.back'));
    await waitFor(() => expect(window.location.hash).toBe('#/agents'));
    expect((screen.getByTestId('pa.agents.search') as HTMLInputElement).value).toBe('legal');
  });

  it('disables create and makes detail form readonly for viewer without edit permission', async () => {
    backend.seedDraft('viewer_target');
    render(<PlatformApp />);
    fireEvent.change(screen.getByTestId('wf.identity.preset'), { target: { value: 'viewer' } });
    await waitFor(() => expect((screen.getByTestId('pa.agents.create') as HTMLButtonElement).disabled).toBe(true));

    await waitFor(() => expect(screen.getByTestId('pa.agents.card')).toBeTruthy());
    fireEvent.click(screen.getByTestId('pa.agents.card'));
    const titleInput = await screen.findByTestId('pa.agent.field.title');
    await waitFor(() => expect((titleInput as HTMLInputElement).readOnly).toBe(true));
    expect((screen.getByTestId('pa.agent.save-draft') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.agent.field.risk-level') as HTMLSelectElement).disabled).toBe(true);
  });
});
