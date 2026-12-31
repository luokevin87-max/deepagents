import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { AgentDetailPage } from '../platform/agents/agent-detail-page';
import { AgentBindingsEditor } from '../platform/agents/agent-bindings-editor';
import type { AgentSpec } from '../platform/types';

const INITIAL_SPEC: AgentSpec = {
  agent_id: 'a1',
  title: '合同智能体',
  domain: '法务',
  model: 'offline-demo',
  system_prompt: '你是合同审核助手',
  tools: [{ tool_id: 't1', tool_version: 1 }],
  skills: [],
};

const TOOL_ITEM = {
  tool_id: 't1',
  version: 2,
  kind: 'http',
  origin: 'http',
  name: '天气工具 T1',
  input_schema: { type: 'object', properties: {} },
  available_versions: [2, 1],
  spec: { method: 'GET', url: 'https://api.example.test' },
};

const SKILL_ITEM = {
  skill_id: 's1',
  version: 1,
  name: 'my-skill',
  description: '技能 S1',
  files: { 'SKILL.md': '---\nname: my-skill\ndescription: 技能 S1\n---\n' },
  sha256: 'abc',
  available_versions: [1],
};

function makeBackendMock(options?: { conflict?: boolean }) {
  const calls: Array<{ url: string; method: string; body: Record<string, unknown> | null }> = [];
  const fetchMock: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
    const method = (init?.method ?? 'GET').toUpperCase();
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : null;
    calls.push({ url, method, body });
    const u = new URL(url, 'http://127.0.0.1:8000');
    const json = (payload: unknown, status = 200) => new Response(JSON.stringify(payload), { status });

    if (u.pathname === '/api/v1/agents/a1' && method === 'GET') {
      return json({
        agent_id: 'a1',
        title: '合同智能体',
        status: 'draft',
        risk_level: 'low',
        spec: INITIAL_SPEC,
        draft: { agent_id: 'a1', revision: 3, spec: INITIAL_SPEC, spec_sha256: 's3' },
        latest_version_info: null,
      });
    }
    if (u.pathname === '/api/v1/agents/a1/draft' && method === 'GET') {
      return json({ agent_id: 'a1', revision: 3, spec: INITIAL_SPEC, spec_sha256: 's3' });
    }
    if (u.pathname === '/api/v1/agents/a1/draft' && method === 'PUT') {
      if (options?.conflict) return json({ detail: '草稿已被他人修改，请刷新后合并修改' }, 409);
      return json({ agent_id: 'a1', revision: 4, spec: body?.spec, spec_sha256: 's4' });
    }
    if (u.pathname === '/api/v1/agent-tools') {
      return json({ tools: [TOOL_ITEM, { ...TOOL_ITEM, tool_id: 't2', name: '合同工具 T2', version: 1, available_versions: [1] }] });
    }
    if (u.pathname === '/api/v1/agent-skills') {
      return json({ skills: [SKILL_ITEM] });
    }
    return json({ detail: 'not found' }, 404);
  };
  return { fetchMock, calls };
}

afterEach(() => {
  cleanup();
});

describe('智能体挂载绑定', () => {
  it('配置表单中勾选工具与技能 pin 并随草稿保存进 PUT 请求体', async () => {
    const { fetchMock, calls } = makeBackendMock();
    render(
      <AgentDetailPage
        agentId="a1"
        authFetch={fetchMock}
        permissions={['edit', 'run']}
        onBack={() => undefined}
        onNavigateChat={() => undefined}
      />,
    );
    await screen.findByTestId('pa.agent.save-draft');
    // 等待可绑定资产加载完成，且初始 pin 不被异步加载清空。
    await waitFor(() => expect(screen.getByTestId('pa.bindings.tool.t1').getAttribute('checked') !== null || (screen.getByTestId('pa.bindings.tool.t1') as HTMLInputElement).checked).toBe(true));
    expect((screen.getByTestId('pa.bindings.tool.t1') as HTMLInputElement).checked).toBe(true);

    await waitFor(() => {
      const sel = screen.getByTestId('pa.bindings.tool-version.t1') as HTMLSelectElement;
      expect(Array.from(sel.options).map((o) => o.value)).toContain('2');
    });
    fireEvent.change(screen.getByTestId('pa.bindings.tool-version.t1'), { target: { value: '2' } });
    fireEvent.click(screen.getByTestId('pa.bindings.skill.s1'));
    fireEvent.click(screen.getByTestId('pa.agent.save-draft'));

    await waitFor(() => {
      const put = calls.find((c) => c.method === 'PUT' && c.url.includes('/api/v1/agents/a1/draft'));
      expect(put).toBeTruthy();
      const spec = put?.body?.spec as AgentSpec;
      expect(spec.tools).toEqual([{ tool_id: 't1', tool_version: 2 }]);
      expect(spec.skills).toEqual([{ skill_id: 's1', skill_version: 1 }]);
      expect(put?.body?.expected_revision).toBe(3);
    });
  });

  it('readonly 模式下绑定 checkbox 与版本下拉均禁用', async () => {
    const { fetchMock } = makeBackendMock();
    render(<AgentBindingsEditor tools={[{ tool_id: 't1', tool_version: 1 }]} skills={[]} onChange={() => undefined} readonly authFetch={fetchMock} />);
    await screen.findByTestId('pa.bindings.tool.t1');
    expect((screen.getByTestId('pa.bindings.tool.t1') as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.bindings.tool-version.t1') as HTMLSelectElement).disabled).toBe(true);
  });

  it('工具与技能标签页可直接调整绑定并保存，409 冲突给出中文提示', async () => {
    const { fetchMock } = makeBackendMock({ conflict: true });
    render(
      <AgentDetailPage
        agentId="a1"
        authFetch={fetchMock}
        permissions={['edit', 'run']}
        onBack={() => undefined}
        onNavigateChat={() => undefined}
      />,
    );
    await screen.findByTestId('pa.agent.tab.bindings');
    fireEvent.click(screen.getByTestId('pa.agent.tab.bindings'));
    await screen.findByTestId('pa.bindings.skill.s1');
    await waitFor(() => expect((screen.getByTestId('pa.bindings.skill.s1') as HTMLInputElement).disabled).toBe(false));
    fireEvent.click(screen.getByTestId('pa.bindings.skill.s1'));
    fireEvent.click(screen.getByTestId('pa.agent.bindings.save'));
    await waitFor(() => expect(screen.getByTestId('pa.agent.bindings.error').textContent).toContain('草稿已被他人修改'));
  });
});
