import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { buildIdentitySelection } from '../identity';
import { PlatformApp } from '../platform/platform-app';
import { MemoryCenterPage } from '../platform/memory/memory-center-page';

interface RecordedCall {
  path: string;
  method: string;
  body: Record<string, unknown> | null;
}

function makeBackend(options: { heavyStatus?: number; replayForbidden?: boolean } = {}) {
  const calls: RecordedCall[] = [];
  const entries: Array<{
    memory_id: string;
    content: string;
    status: string;
    runs: string[];
    revision_history: Array<{ reason: string; content: string }>;
    suspect_reason?: string;
  }> = [
    {
      memory_id: 'm_act',
      content: '条目一：先核对库存',
      status: 'active',
      runs: ['run_1'],
      revision_history: [{ reason: '初始录入', content: '条目一' }],
    },
    {
      memory_id: 'm_sus',
      content: '条目二：存疑规则',
      status: 'suspect',
      runs: [],
      revision_history: [],
      suspect_reason: '待人工复核',
    },
    {
      memory_id: 'm_stale',
      content: '条目三：旧版流程',
      status: 'stale',
      runs: [],
      revision_history: [],
    },
  ];

  const reply = (payload: unknown, status = 200) =>
    new Response(JSON.stringify(payload), { status, headers: { 'Content-Type': 'application/json' } });

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url, 'http://127.0.0.1:8000');
    const path = decodeURIComponent(url.pathname);
    const method = (init?.method ?? 'GET').toUpperCase();
    const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : null;
    calls.push({ path, method, body });

    if (path === '/api/v1/me') {
      return reply({ user_id: 'u_alice', roles: ['editor'], permissions: ['edit', 'run'] });
    }
    if (path === '/api/v1/agent-memory/overview' && method === 'GET') {
      return reply({
        sessions: [
          { thread_id: 'th_1', title: '库存核对会话', agent_id: 'agent_a', scene_id: '场景甲', updated_at: '2026-12-30T10:00:00Z' },
        ],
        user_ids: ['u_alice', 'u_bob'],
        scene_ids: ['场景甲', 'sales-ops'],
      });
    }
    if (path === '/api/v1/agent-memory/sessions/th_1' && method === 'GET') {
      return reply({
        thread_id: 'th_1',
        title: '库存核对会话',
        agent_id: 'agent_a',
        scene_id: '场景甲',
        user_id: 'u_alice',
        messages: [
          { id: 'm1', role: 'user', content: '用户提问内容', tool_calls: [] },
          { id: 'm2', role: 'assistant', content: '助手回复内容', tool_calls: [{ name: 'read_file', id: 'tc1' }] },
        ],
        summary: '已压缩的早期对话摘要',
        todos: [
          { id: 't1', content: '收集数据', status: 'completed' },
          { id: 't2', content: '分析差异', status: 'in_progress' },
          { id: 't3', content: '输出报告', status: 'pending' },
        ],
        interrupts: [{ id: 'int_1', action_names: ['bash'], action_summaries: [] }],
      });
    }
    if (path === '/api/v1/agent-memory/users/u_alice' && method === 'GET') {
      return reply({
        user_id: 'u_alice',
        files: [
          { path: '/memories/AGENTS.md', key: '/AGENTS.md', content: '- 偏好蓝色\n- 使用简体中文\n', lines: 2, chars: 18 },
          { path: '/memories/profile.md', key: '/profile.md', content: '角色：运营', lines: 1, chars: 5 },
        ],
        count: 2,
      });
    }
    if (path === '/api/v1/agent-memory/users/u_bob' && method === 'GET') {
      return reply({ user_id: 'u_bob', files: [], count: 0 });
    }
    if (path.startsWith('/api/v1/agent-memory/scenes/') && method === 'GET') {
      return reply({
        scene_id: path.split('/').pop(),
        playbook_markdown: '# 场景手册\n标准流程与红线',
        playbook: null,
        memory_index_markdown: '- 条目一',
        entries,
        runs: [{ run_id: 'run_1', outcome: 'success', finished_at: '2026-12-30T09:00:00Z' }],
        inbox: [{ entry_id: 'in_1', kind: 'path', content: '/memories/AGENTS.md' }],
        inbox_stats: { total_entries: 1, unmerged_entries: 1 },
        entry_stats: [],
        pending_review: [],
        injection: { index_bytes: 512, playbook_bytes: 1024, budget_bytes: 4096 },
      });
    }
    if (path.endsWith('/consolidate') && method === 'POST') {
      if (body?.mode === 'heavy') {
        return reply({ detail: '未配置 distill_model（蒸馏模型），无法执行重档巩固' }, options.heavyStatus ?? 400);
      }
      return reply({ ok: true, mode: 'light', result: { added: 2 } });
    }
    if (path.endsWith('/revise') && method === 'POST') {
      const entry = entries.find((e) => path.endsWith(`/${e.memory_id}/revise`));
      if (!entry) return reply({ detail: '记忆条目不存在' }, 404);
      entry.content = String(body?.content ?? '');
      entry.revision_history.push({ reason: String(body?.reason ?? ''), content: entry.content });
      return reply({ ok: true, entry, status: entry.status });
    }
    if (path.endsWith('/suspect') && method === 'POST') {
      const entry = entries.find((e) => path.endsWith(`/${e.memory_id}/suspect`));
      if (!entry) return reply({ detail: '记忆条目不存在' }, 404);
      entry.status = 'suspect';
      return reply({ ok: true, entry, status: 'suspect' });
    }
    if (path.startsWith('/api/v1/scenes/') && path.endsWith('/replay') && method === 'GET') {
      if (options.replayForbidden) return reply({ detail: '当前身份无权查看场景记忆 (需要 run/edit/approve 权限)' }, 403);
      return reply({
        plan: [{ content: '检查库存快照', status: 'completed' }],
        tool_calls: [{ name: 'read_file', args: { file_path: '/data/stock.md' } }, { name: 'search', args: {} }],
        outcome: 'success',
      });
    }
    return reply({});
  });

  return { fetchMock: fetchMock as unknown as typeof fetch, calls };
}

const identity = buildIdentitySelection('custom', 'u_alice', 'editor');

function postCalls(calls: RecordedCall[], suffix?: string): RecordedCall[] {
  return calls.filter((c) => c.method === 'POST' && (!suffix || c.path.endsWith(suffix)));
}

beforeEach(() => {
  window.sessionStorage.clear();
  window.location.hash = '';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.sessionStorage.clear();
  window.location.hash = '';
});

describe('记忆中心三栏树与详情视图', () => {
  it('渲染三层分组、默认会话详情，并切换个人与场景视图展示三态色标', async () => {
    const { fetchMock } = makeBackend();
    vi.stubGlobal('fetch', fetchMock);
    render(<MemoryCenterPage identity={identity} authFetch={fetchMock} permissions={['edit']} />);

    await screen.findByTestId('pa.mem.node.session.th_1');
    expect(within(screen.getByTestId('pa.mem.tree')).getByText('会话记忆')).toBeTruthy();
    expect(within(screen.getByTestId('pa.mem.tree')).getByText('个人记忆')).toBeTruthy();
    expect(within(screen.getByTestId('pa.mem.tree')).getByText('场景共享记忆')).toBeTruthy();
    expect(screen.getByText('（我）')).toBeTruthy();

    const sessionView = await screen.findByTestId('pa.mem.view.session');
    await within(sessionView).findByText('用户提问内容');
    expect(within(sessionView).getByText('助手回复内容')).toBeTruthy();
    expect(screen.getByTestId('pa.mem.summary').textContent).toContain('已压缩的早期对话摘要');
    const todos = screen.getByTestId('pa.mem.todos');
    expect(todos.textContent).toContain('已完成');
    expect(todos.textContent).toContain('进行中');
    expect(todos.textContent).toContain('待办');
    expect(todos.textContent).toContain('✓');
    expect(screen.getByTestId('pa.mem.interrupts').textContent).toContain('bash');

    fireEvent.click(screen.getByTestId('pa.mem.node.user.u_alice'));
    await waitFor(() => expect(screen.getByTestId('pa.mem.file-content').textContent).toContain('偏好蓝色'));
    expect(screen.getByTestId('pa.mem.file-stats').textContent).toContain('字符');
    expect(screen.getByTestId('pa.mem.file-stats').textContent).toContain('行');
    fireEvent.click(screen.getByTestId('pa.mem.file.1'));
    expect(screen.getByTestId('pa.mem.file-content').textContent).toBe('角色：运营');

    fireEvent.click(screen.getByTestId('pa.mem.node.scene.场景甲'));
    await screen.findByTestId('pa.mem.view.scene');
    await waitFor(() => expect(screen.getByTestId('pa.mem.playbook').textContent).toContain('场景手册'));
    expect(screen.getByTestId('pa.mem.status.m_act').textContent).toBe('有效');
    expect(screen.getByTestId('pa.mem.status.m_sus').textContent).toBe('存疑');
    expect(screen.getByTestId('pa.mem.status.m_stale').textContent).toBe('过期');
    expect(screen.getByTestId('pa.mem.status.m_act').className).toContain('pa-mem-status-active');
    expect(screen.getByTestId('pa.mem.status.m_sus').className).toContain('pa-mem-status-suspect');
    expect(screen.getByTestId('pa.mem.status.m_stale').className).toContain('pa-mem-status-stale');
    expect(screen.getByTestId('pa.mem.budget').textContent).toContain('512 / 4096');
    expect(screen.getByTestId('pa.mem.inbox').textContent).toContain('/memories/AGENTS.md');
    expect(screen.getByText('修订历史（1）')).toBeTruthy();
    fireEvent.click(screen.getByTestId('pa.mem.run-replay.run_1'));
    await screen.findByText('检查库存快照', { exact: false });
    expect(screen.getByTestId('pa.mem.replay-box').textContent).toContain('read_file');
  });

  it('修订与标存疑需二次确认且原因非空后才发 POST', async () => {
    const { fetchMock, calls } = makeBackend();
    vi.stubGlobal('fetch', fetchMock);
    render(<MemoryCenterPage identity={identity} authFetch={fetchMock} permissions={['edit']} />);

    fireEvent.click(await screen.findByTestId('pa.mem.node.scene.场景甲'));
    await screen.findByTestId('pa.mem.entry.m_act');

    fireEvent.click(screen.getByTestId('pa.mem.revise.m_act'));
    expect(screen.getByTestId('pa.mem.confirm-modal')).toBeTruthy();
    expect(postCalls(calls, '/revise')).toHaveLength(0);
    fireEvent.click(screen.getByTestId('pa.mem.modal-cancel'));
    expect(screen.queryByTestId('pa.mem.confirm-modal')).toBeNull();
    expect(postCalls(calls, '/revise')).toHaveLength(0);

    fireEvent.click(screen.getByTestId('pa.mem.revise.m_act'));
    fireEvent.change(screen.getByTestId('pa.mem.modal-reason'), { target: { value: '   ' } });
    fireEvent.click(screen.getByTestId('pa.mem.modal-ok'));
    expect(screen.getByTestId('pa.mem.modal-error').textContent).toContain('原因');
    expect(postCalls(calls, '/revise')).toHaveLength(0);

    fireEvent.change(screen.getByTestId('pa.mem.modal-content'), { target: { value: '修订后的团队经验' } });
    fireEvent.change(screen.getByTestId('pa.mem.modal-reason'), { target: { value: '人工复核修正' } });
    fireEvent.click(screen.getByTestId('pa.mem.modal-ok'));
    await waitFor(() => expect(postCalls(calls, '/revise')).toHaveLength(1));
    expect(postCalls(calls, '/revise')[0].body).toEqual({ content: '修订后的团队经验', reason: '人工复核修正' });
    await waitFor(() => expect(screen.queryByTestId('pa.mem.confirm-modal')).toBeNull());
    await screen.findByText('修订后的团队经验');
    expect(screen.getByTestId('pa.mem.notice').textContent).toContain('修订成功');

    fireEvent.click(screen.getByTestId('pa.mem.suspect.m_act'));
    expect(screen.getByTestId('pa.mem.confirm-modal')).toBeTruthy();
    expect(postCalls(calls, '/suspect')).toHaveLength(0);
    fireEvent.click(screen.getByTestId('pa.mem.modal-ok'));
    expect(screen.getByTestId('pa.mem.modal-error')).toBeTruthy();
    expect(postCalls(calls, '/suspect')).toHaveLength(0);
    fireEvent.change(screen.getByTestId('pa.mem.modal-reason'), { target: { value: '误伤规则' } });
    fireEvent.click(screen.getByTestId('pa.mem.modal-ok'));
    await waitFor(() => expect(postCalls(calls, '/suspect')).toHaveLength(1));
    expect(postCalls(calls, '/suspect')[0].body).toEqual({ reason: '误伤规则' });
    await waitFor(() => expect(screen.getByTestId('pa.mem.status.m_act').textContent).toBe('存疑'));
  });

  it('无 edit 权限时治理按钮全部禁用且点击不发 POST', async () => {
    const { fetchMock, calls } = makeBackend();
    vi.stubGlobal('fetch', fetchMock);
    render(<MemoryCenterPage identity={identity} authFetch={fetchMock} permissions={[]} />);
    fireEvent.click(await screen.findByTestId('pa.mem.node.scene.场景甲'));
    await screen.findByTestId('pa.mem.entry.m_act');

    for (const id of ['pa.mem.revise.m_act', 'pa.mem.suspect.m_act', 'pa.mem.consolidate.light', 'pa.mem.consolidate.heavy']) {
      const btn = screen.getByTestId(id) as HTMLButtonElement;
      expect(btn.disabled).toBe(true);
      fireEvent.click(btn);
    }
    expect(postCalls(calls)).toHaveLength(0);
    expect(screen.queryByTestId('pa.mem.confirm-modal')).toBeNull();
  });

  it('重档无蒸馏模型返回 400 时原样展示中文提示，轻档成功展示提示', async () => {
    const { fetchMock, calls } = makeBackend();
    vi.stubGlobal('fetch', fetchMock);
    render(<MemoryCenterPage identity={identity} authFetch={fetchMock} permissions={['edit']} />);
    fireEvent.click(await screen.findByTestId('pa.mem.node.scene.场景甲'));
    await screen.findByTestId('pa.mem.consolidate.heavy');

    fireEvent.click(screen.getByTestId('pa.mem.consolidate.heavy'));
    await waitFor(() => expect(screen.getByTestId('pa.mem.error').textContent).toContain('未配置 distill_model（蒸馏模型）'));
    expect(screen.getByTestId('pa.mem.error').textContent).not.toContain('Traceback');

    fireEvent.click(screen.getByTestId('pa.mem.consolidate.light'));
    await waitFor(() => expect(screen.getByTestId('pa.mem.notice').textContent).toContain('轻档巩固完成'));
    expect(postCalls(calls, '/consolidate')).toHaveLength(2);
  });
});

describe('外壳 PlatformApp 身份切换与记忆中心 RBAC 联动', () => {
  it('切换 viewer / finance_lead 时请求带对应身份 headers，清空旧数据且无写权限', async () => {
    const reqLog: Array<{ path: string; headers: Record<string, string>; method: string }> = [];
    const reply = (payload: unknown, status = 200) =>
      new Response(JSON.stringify(payload), { status, headers: { 'Content-Type': 'application/json' } });

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url, 'http://127.0.0.1:8000');
      const path = url.pathname;
      const method = (init?.method ?? 'GET').toUpperCase();
      const h = new Headers(init?.headers);
      const headers: Record<string, string> = {};
      h.forEach((v, k) => { headers[k] = v; });
      reqLog.push({ path, headers, method });
      const uid = headers['x-user-id'] || 'local-user';
      const role = headers['x-user-role'] || '';

      if (path === '/api/v1/me') {
        const permissions = role === 'viewer' ? [] : role === 'finance_lead' ? ['run', 'approve'] : ['edit', 'publish', 'run', 'approve'];
        return reply({ user_id: uid, roles: role ? [role] : [], permissions });
      }
      if (path === '/api/v1/agent-memory/overview') {
        if (role === 'viewer') {
          return reply({ sessions: [{ thread_id: 'th_viewer_only', title: 'viewer 自己的会话', user_id: 'user_viewer' }], user_ids: ['user_viewer'], scene_ids: ['viewer场景'] });
        }
        if (role === 'finance_lead') {
          return reply({ sessions: [{ thread_id: 'th_fin_only', title: '财务主管会话', user_id: 'user_finance_zhang' }], user_ids: ['user_finance_zhang'], scene_ids: ['财务场景'] });
        }
        return reply({ sessions: [{ thread_id: 'th_local_admin_secret', title: '本地默认可见会话', user_id: 'local-user' }], user_ids: ['local-user'], scene_ids: ['本地场景'] });
      }
      if (path.startsWith('/api/v1/agent-memory/sessions/')) {
        return reply({ thread_id: path.split('/').pop(), messages: [], todos: [], interrupts: [], summary: '' });
      }
      if (path.startsWith('/api/v1/agent-memory/scenes/')) {
        return reply({
          scene_id: path.split('/').pop(),
          playbook_markdown: '场景手册',
          entries: [{ memory_id: 'm_shell', content: '场景条目', status: 'active', runs: [], revision_history: [] }],
          runs: [], inbox: [], inbox_stats: {}, injection: { index_bytes: 0, budget_bytes: 4096 },
        });
      }
      if (path === '/api/v1/agents') return reply({ agents: [] });
      return reply({});
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<PlatformApp />);
    fireEvent.click(screen.getByTestId('pa.nav.memory'));
    await screen.findByTestId('pa.mem.node.session.th_local_admin_secret');
    await waitFor(() =>
      expect(reqLog.some((r) => r.path === '/api/v1/agent-memory/sessions/th_local_admin_secret')).toBe(true),
    );

    const startViewer = reqLog.length;
    fireEvent.change(screen.getByTestId('wf.identity.preset'), { target: { value: 'viewer' } });
    await screen.findByTestId('pa.mem.node.session.th_viewer_only');
    await waitFor(() => expect(screen.queryByTestId('pa.mem.node.session.th_local_admin_secret')).toBeNull());

    const viewerMemReqs = reqLog.slice(startViewer).filter((r) => r.path.startsWith('/api/v1/agent-memory/'));
    expect(viewerMemReqs.length).toBeGreaterThan(0);
    for (const r of viewerMemReqs) {
      expect(r.headers['x-user-id']).toBe('user_viewer');
      expect(r.headers['x-user-role']).toBe('viewer');
    }

    fireEvent.click(screen.getByTestId('pa.mem.node.scene.viewer场景'));
    await screen.findByTestId('pa.mem.entry.m_shell');
    expect((screen.getByTestId('pa.mem.revise.m_shell') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.mem.suspect.m_shell') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.mem.consolidate.light') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.mem.consolidate.heavy') as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByTestId('pa.mem.revise.m_shell'));
    expect(screen.queryByTestId('pa.mem.confirm-modal')).toBeNull();

    const startFin = reqLog.length;
    fireEvent.change(screen.getByTestId('wf.identity.preset'), { target: { value: 'finance_lead' } });
    await screen.findByTestId('pa.mem.node.session.th_fin_only');
    await waitFor(() => expect(screen.queryByTestId('pa.mem.node.session.th_viewer_only')).toBeNull());
    const finMemReqs = reqLog.slice(startFin).filter((r) => r.path.startsWith('/api/v1/agent-memory/'));
    expect(finMemReqs.length).toBeGreaterThan(0);
    for (const r of finMemReqs) {
      expect(r.headers['x-user-id']).toBe('user_finance_zhang');
      expect(r.headers['x-user-role']).toBe('finance_lead');
    }
  });
});
