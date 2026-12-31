import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import type { IdentitySelection } from '../identity';
import { DelegationPage } from '../platform/orchestration/delegation/delegation-page';
import { OrchestrationPage } from '../platform/orchestration/orchestration-page';
import type { AgentSpec, SubAgentSpec } from '../platform/types';

const BASE_SUP_SPEC: AgentSpec = {
  agent_id: 'sup_a',
  title: '主管A原标题',
  description: '主管描述保留字段',
  model: 'offline-demo',
  system_prompt: '主管原始系统提示',
  risk_level: 'low',
  tools: [{ tool_id: 'contract_risk_check', tool_version: 1 }],
  subagents: [],
};

const IDENTITY: IdentitySelection = {
  presetId: 'local',
  userId: '',
  rolesText: '',
  roles: [],
  permissions: ['edit'],
  headers: {},
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

const PUB_B_V1_SPEC: AgentSpec = {
  agent_id: 'pub_b',
  title: '成员B标题',
  description: 'B的职责描述',
  model: 'offline-demo',
  system_prompt: 'B v1 冻结提示词',
  subagents: [],
};

interface MockOptions {
  initialSpec?: AgentSpec;
  initialRevision?: number;
  pubBV1Spec?: AgentSpec;
  nextSaveStatus?: number;
  failVersionDetail?: boolean;
}

function makeMock(options: MockOptions = {}) {
  const state = {
    initialSpec: options.initialSpec ?? BASE_SUP_SPEC,
    initialRevision: options.initialRevision ?? 1,
    pubBV1Spec: options.pubBV1Spec ?? PUB_B_V1_SPEC,
    nextSaveStatus: options.nextSaveStatus ?? 200,
    failVersionDetail: options.failVersionDetail ?? false,
  };
  const writes: Array<{ url: string; method: string; body: Record<string, unknown> }> = [];

  const fetchMock: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
    const method = (init?.method ?? 'GET').toUpperCase();
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
    const u = new URL(url, 'http://127.0.0.1:8000');
    const json = (payload: unknown, status = 200) => new Response(JSON.stringify(payload), { status });

    if (u.pathname === '/api/v1/agents' && method === 'GET') {
      return json({
        agents: [
          { agent_id: 'sup_a', title: '主管A', status: 'draft', draft_revision: state.initialRevision, latest_version: null },
          { agent_id: 'pub_b', title: '成员B', status: 'staging', draft_revision: null, latest_version: 2 },
          { agent_id: 'pub_c', title: '成员C', status: 'production', draft_revision: null, latest_version: 1 },
        ],
      });
    }
    if (u.pathname === '/api/v1/agent-tools' && method === 'GET') {
      return json({
        tools: [
          { tool_id: 'contract_risk_check', version: 1, kind: 'builtin', name: '合同风险核验', available_versions: [1] },
          { tool_id: 'expense_policy_check', version: 1, kind: 'builtin', name: '报销政策核验', available_versions: [1] },
        ],
      });
    }
    if (u.pathname === '/api/v1/agent-skills' && method === 'GET') {
      return json({ skills: [{ skill_id: 'skill_a', version: 1, name: 'skill_a', available_versions: [1] }] });
    }
    if (u.pathname === '/api/v1/agents/sup_a/draft' && method === 'GET') {
      return json({ agent_id: 'sup_a', revision: state.initialRevision, spec: state.initialSpec, spec_sha256: 'sha1' });
    }
    if (u.pathname === '/api/v1/agents/pub_b/versions' && method === 'GET') {
      return json({
        versions: [
          { agent_id: 'pub_b', version: 3, status: 'offline', deprecated: true, spec: state.pubBV1Spec, spec_sha256: 's3' },
          { agent_id: 'pub_b', version: 2, status: 'staging', deprecated: false, spec: { ...state.pubBV1Spec, system_prompt: 'B v2 提示' }, spec_sha256: 's2' },
          { agent_id: 'pub_b', version: 1, status: 'production', deprecated: false, spec: state.pubBV1Spec, spec_sha256: 's1' },
        ],
      });
    }
    if (u.pathname === '/api/v1/agents/pub_c/versions' && method === 'GET') {
      return json({
        versions: [
          { agent_id: 'pub_c', version: 1, status: 'staging', deprecated: false, spec: { ...state.pubBV1Spec, agent_id: 'pub_c', subagents: [] }, spec_sha256: 'c1' },
        ],
      });
    }
    const verMatch = u.pathname.match(/^\/api\/v1\/agents\/([^/]+)\/versions\/(\d+)$/);
    if (verMatch && method === 'GET') {
      if (state.failVersionDetail) {
        return json({ detail: '上游版本服务暂时不可用' }, 500);
      }
      const [, aid, verRaw] = verMatch;
      const ver = Number(verRaw);
      if (aid === 'pub_b') {
        const spec = ver === 1 ? state.pubBV1Spec : { ...state.pubBV1Spec, system_prompt: `B v${ver} 提示` };
        return json({ agent_id: aid, version: ver, status: 'staging', spec, spec_sha256: `sv${ver}` });
      }
      return json({ agent_id: aid, version: ver, status: 'staging', spec: { ...PUB_B_V1_SPEC, agent_id: aid }, spec_sha256: `sv${ver}` });
    }

    if (method === 'PUT' || method === 'POST') {
      writes.push({ url: u.pathname, method, body });
      if (u.pathname.endsWith('/draft') && method === 'PUT') {
        if (state.nextSaveStatus === 422) {
          return json({
            detail: {
              message_zh: '工具或技能引用校验未通过',
              issues: [{ field: 'subagents.0', message_zh: '服务端模拟: 引用成员版本已下线', code: 'subagent_ref_missing' }],
            },
          }, 422);
        }
        return json({ agent_id: 'sup_a', revision: Number(body.expected_revision ?? 1) + 1, spec: body.spec, spec_sha256: 'sha-new' });
      }
      return json({ agent_id: 'sup_a', revision: 1, spec: body.spec, spec_sha256: 'sha-post' });
    }

    return json({ detail: 'not found' }, 404);
  };

  return { fetchMock, writes, state };
}

afterEach(() => cleanup());

describe('委派编排页面成员编辑与星型预览', () => {
  it('OrchestrationPage 挂载委派页并渲染主管下拉与 SVG 预览', async () => {
    const mock = makeMock();
    render(<OrchestrationPage subTab="delegation" demoPresets={false} identity={IDENTITY} authFetch={mock.fetchMock} permissions={['edit']} onNavigate={() => undefined} />);
    await waitFor(() => expect(screen.getByTestId('pa.dlg.supervisor-select')).toBeTruthy());
    await waitFor(() => expect((screen.getByTestId('pa.dlg.supervisor-select') as HTMLSelectElement).value).toBe('draft:sup_a'));
    expect(screen.getByTestId('pa.dlg.svg')).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId('pa.dlg.node-supervisor').textContent).toContain('主管A原标题'));
    expect(screen.getByTestId('pa.orchestration.tab.flow')).toBeTruthy();
    expect(screen.getByTestId('pa.orchestration.tab.dynamic')).toBeTruthy();
  });

  it('添加内联成员、编辑名称与描述后 SVG 立即更新，点击 SVG 节点反向高亮卡片', async () => {
    const mock = makeMock();
    render(<DelegationPage authFetch={mock.fetchMock} permissions={['edit']} />);
    await waitFor(() => expect((screen.getByTestId('pa.dlg.supervisor-select') as HTMLSelectElement).value).toBe('draft:sup_a'));
    await waitFor(() => expect((screen.getByTestId('pa.dlg.add-inline') as HTMLButtonElement).disabled).toBe(false));

    fireEvent.click(screen.getByTestId('pa.dlg.add-inline'));
    const nameInput = screen.getByTestId('pa.dlg.member-name.0') as HTMLInputElement;
    fireEvent.change(nameInput, { target: { value: 'researcher' } });
    expect(screen.getByTestId('pa.dlg.node-member.0').textContent).toContain('researcher');
    expect(screen.getByTestId('pa.dlg.node-member.0').textContent).toContain('内联');
    expect(screen.getByTestId('pa.dlg.node-member.0').textContent).toContain('工具 1'); // inherits supervisor tools count when tools null

    fireEvent.click(screen.getByTestId('pa.dlg.node-member.0'));
    expect(screen.getByTestId('pa.dlg.member.0').getAttribute('data-selected')).toBe('true');

    fireEvent.click(screen.getByTestId('pa.dlg.add-inline'));
    expect(screen.getAllByTestId(/^pa\.dlg\.node-member\./).length).toBe(2);
    fireEvent.click(screen.getByTestId('pa.dlg.member-remove.0'));
    expect(screen.getAllByTestId(/^pa\.dlg\.node-member\./).length).toBe(1);
  });

  it('切换引用模式加载非废弃版本下拉、固定 v1 后预览标注 v1 且无内联输入残留', async () => {
    const mock = makeMock();
    render(<DelegationPage authFetch={mock.fetchMock} permissions={['edit']} />);
    await waitFor(() => expect((screen.getByTestId('pa.dlg.add-inline') as HTMLButtonElement).disabled).toBe(false));

    fireEvent.click(screen.getByTestId('pa.dlg.add-inline'));
    const modeSelect = screen.getByTestId('pa.dlg.member-mode.0') as HTMLSelectElement;
    await waitFor(() => expect(modeSelect.querySelectorAll('option').length).toBe(2));
    fireEvent.change(modeSelect, { target: { value: 'ref' } });

    const refAgentSelect = screen.getByTestId('pa.dlg.member-ref-agent.0') as HTMLSelectElement;
    await waitFor(() => expect(refAgentSelect.querySelector('option[value="pub_b"]')).not.toBeNull());
    fireEvent.change(refAgentSelect, { target: { value: 'pub_b' } });

    await waitFor(() => {
      const sel = screen.getByTestId('pa.dlg.member-ref-version.0') as HTMLSelectElement;
      return expect(sel.querySelector('option[value="1"]')).not.toBeNull();
    });
    expect((screen.getByTestId('pa.dlg.member-ref-version.0') as HTMLSelectElement).value).toBe('2'); // newest non-deprecated

    fireEvent.change(screen.getByTestId('pa.dlg.member-ref-version.0'), { target: { value: '1' } });
    await waitFor(() => expect(screen.getByTestId('pa.dlg.node-member.0').textContent).toContain('v1'));
    expect(screen.getByTestId('pa.dlg.member-routing-hint.0').textContent).toContain('模型委派时使用别名/智能体 ID 作为成员名');
    expect(screen.queryByTestId('pa.dlg.member-name.0')).toBeNull();
    expect(screen.queryByTestId('pa.dlg.member-prompt.0')).toBeNull();

    fireEvent.change(screen.getByTestId('pa.dlg.member-alias.0'), { target: { value: 'team_b' } });
    expect(screen.getByTestId('pa.dlg.node-member.0').textContent).toContain('team_b');

    // Change referenced agent to pub_c -> reload its non-deprecated versions (v1).
    fireEvent.change(refAgentSelect, { target: { value: 'pub_c' } });
    await waitFor(() => expect((screen.getByTestId('pa.dlg.member-ref-version.0') as HTMLSelectElement).value).toBe('1'));
    expect(screen.getByTestId('pa.dlg.member-ref-version.0').textContent).toContain('v1 (staging)');
  });

  it('同名成员本地即时提示并拦截保存不发请求', async () => {
    const mock = makeMock();
    render(<DelegationPage authFetch={mock.fetchMock} permissions={['edit']} />);
    await waitFor(() => expect((screen.getByTestId('pa.dlg.add-inline') as HTMLButtonElement).disabled).toBe(false));

    fireEvent.click(screen.getByTestId('pa.dlg.add-inline'));
    fireEvent.click(screen.getByTestId('pa.dlg.add-inline'));
    fireEvent.change(screen.getByTestId('pa.dlg.member-name.0'), { target: { value: 'dup_worker' } });
    fireEvent.change(screen.getByTestId('pa.dlg.member-name.1'), { target: { value: 'dup_worker' } });

    await waitFor(() => expect(screen.getByTestId('pa.dlg.local-issues').textContent).toContain('成员名称重复'));
    expect(screen.getByTestId('pa.dlg.local-issues').textContent).toContain('dup_worker');
    fireEvent.click(screen.getByTestId('pa.dlg.save'));
    expect(mock.writes).toHaveLength(0);
  });

  it('引用成环时本地提示环路径并拦截保存不发请求', async () => {
    const cyclicBSpec: AgentSpec = {
      ...PUB_B_V1_SPEC,
      subagents: [{ ref_agent_id: 'sup_a', ref_agent_version: 1, mode: 'isolated' }],
    };
    const initialSpec: AgentSpec = {
      ...BASE_SUP_SPEC,
      subagents: [{ ref_agent_id: 'pub_b', ref_agent_version: 1, mode: 'isolated' }],
    };
    const mock = makeMock({ initialSpec, pubBV1Spec: cyclicBSpec });
    render(<DelegationPage authFetch={mock.fetchMock} permissions={['edit']} />);
    await waitFor(() => {
      const box = screen.queryByTestId('pa.dlg.local-issues');
      expect(box && box.textContent.includes('sup_a → pub_b → sup_a')).toBe(true);
    });
    fireEvent.click(screen.getByTestId('pa.dlg.save'));
    expect(mock.writes).toHaveLength(0);
  });

  it('本地通过但后端 422 时展示后端中文 issues；合法保存 payload 互斥干净且带 expected_revision', async () => {
    const initSpec: AgentSpec = {
      ...BASE_SUP_SPEC,
      subagents: [
        { name: 'worker_a', description: '内联成员职责', system_prompt: '内联指令', mode: 'isolated' },
        { ref_agent_id: 'pub_b', ref_agent_version: 1, alias_name: 'b_alias', mode: 'isolated' },
      ],
    };
    const mock422 = makeMock({ initialSpec: initSpec, initialRevision: 3, nextSaveStatus: 422 });
    const first = render(<DelegationPage authFetch={mock422.fetchMock} permissions={['edit']} />);
    await waitFor(() => expect((screen.getByTestId('pa.dlg.save') as HTMLButtonElement).disabled).toBe(false));
    await waitFor(() => expect(screen.queryByTestId('pa.dlg.local-issues')).toBeNull());
    fireEvent.click(screen.getByTestId('pa.dlg.save'));
    await waitFor(() => expect(screen.getByTestId('pa.dlg.save-issues').textContent).toContain('引用成员版本已下线'));
    expect(mock422.writes).toHaveLength(1);
    expect(mock422.writes[0].method).toBe('PUT');
    expect(mock422.writes[0].body.expected_revision).toBe(3);
    first.unmount();

    const mockOk = makeMock({ initialSpec: initSpec, initialRevision: 3 });
    render(<DelegationPage authFetch={mockOk.fetchMock} permissions={['edit']} />);
    await waitFor(() => expect(screen.queryByTestId('pa.dlg.local-issues')).toBeNull());
    await waitFor(() => expect((screen.getByTestId('pa.dlg.save') as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByTestId('pa.dlg.save'));
    await waitFor(() => expect(screen.getByTestId('pa.dlg.save-success').textContent).toContain('4'));

    expect(mockOk.writes).toHaveLength(1);
    const sentSpec = mockOk.writes[0].body.spec as AgentSpec;
    expect(mockOk.writes[0].body.expected_revision).toBe(3);
    expect(sentSpec.title).toBe('主管A原标题'); // non-subagent fields preserved
    expect(sentSpec.tools).toEqual([{ tool_id: 'contract_risk_check', tool_version: 1 }]);
    const sub0 = sentSpec.subagents?.[0] as SubAgentSpec;
    const sub1 = sentSpec.subagents?.[1] as SubAgentSpec;
    expect(sub0.name).toBe('worker_a');
    expect(sub1.ref_agent_id).toBe('pub_b');
    expect(sub1.ref_agent_version).toBe(1);
    expect(sub1.alias_name).toBe('b_alias');
    expect('name' in sub1).toBe(false);
    expect('system_prompt' in sub1).toBe(false);
    expect('tools' in sub1).toBe(false);
  });

  it('无 edit 权限时新增/删除/保存按钮禁用且输入框只读或禁用', async () => {
    const initSpec: AgentSpec = {
      ...BASE_SUP_SPEC,
      subagents: [{ name: 'worker_a', description: '内联职责', system_prompt: '内联指令', mode: 'isolated' }],
    };
    const mock = makeMock({ initialSpec: initSpec });
    render(<DelegationPage authFetch={mock.fetchMock} permissions={[]} />);
    await waitFor(() => expect(screen.getByTestId('pa.dlg.member-name.0')).toBeTruthy());

    expect((screen.getByTestId('pa.dlg.add-inline') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.dlg.add-ref') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.dlg.save') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.dlg.member-remove.0') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId('pa.dlg.member-mode.0') as HTMLSelectElement).disabled).toBe(true);
    const nameInput = screen.getByTestId('pa.dlg.member-name.0') as HTMLInputElement;
    expect(nameInput.disabled || nameInput.readOnly).toBe(true);
  });

  it('内联成员编辑无进展阈值与工具审批 interrupt_on，限额 0 给出中文提示且不落库', async () => {
    const initSpec: AgentSpec = {
      ...BASE_SUP_SPEC,
      subagents: [
        {
          name: 'worker_a',
          description: '内联职责',
          system_prompt: '内联指令',
          tools: [{ tool_id: 'contract_risk_check', tool_version: 1 }],
          mode: 'isolated',
        },
      ],
    };
    const mock = makeMock({ initialSpec: initSpec });
    render(<DelegationPage authFetch={mock.fetchMock} permissions={['edit']} />);
    await waitFor(() => expect((screen.getByTestId('pa.dlg.save') as HTMLButtonElement).disabled).toBe(false));

    const modelLimit = screen.getByTestId('pa.dlg.member-model-limit.0') as HTMLInputElement;
    fireEvent.change(modelLimit, { target: { value: '0' } });
    expect(screen.getByTestId('pa.dlg.member-model-limit-error.0').textContent).toContain('大于等于 1');
    fireEvent.change(modelLimit, { target: { value: '2' } });
    expect(screen.queryByTestId('pa.dlg.member-model-limit-error.0')).toBeNull();

    fireEvent.change(screen.getByTestId('pa.dlg.member-no-progress.0'), { target: { value: '5' } });
    fireEvent.click(screen.getByTestId('pa.dlg.member-tool-approval.0.contract_risk_check'));
    expect((screen.getByTestId('pa.dlg.member-tool-approval.0.contract_risk_check') as HTMLInputElement).checked).toBe(true);

    fireEvent.click(screen.getByTestId('pa.dlg.save'));
    await waitFor(() => expect(mock.writes).toHaveLength(1));
    const saved = (mock.writes[0].body.spec as AgentSpec).subagents?.[0] as SubAgentSpec;
    expect(saved.model_call_run_limit).toBe(2);
    expect(saved.no_progress_threshold).toBe(5);
    expect(saved.interrupt_on).toEqual({ contract_risk_check: true });
    expect(saved.tools).toEqual([{ tool_id: 'contract_risk_check', tool_version: 1 }]);
  });

  it('拓扑/服务端错误高亮对应成员卡并在保存时自动选中', async () => {
    const initSpec: AgentSpec = {
      ...BASE_SUP_SPEC,
      subagents: [
        { name: 'worker_a', description: '职责A', system_prompt: '指令A', mode: 'isolated' },
        { name: 'worker_b', description: '职责B', system_prompt: '指令B', mode: 'isolated' },
      ],
    };
    const mock422 = makeMock({ initialSpec: initSpec, nextSaveStatus: 422 });
    render(<DelegationPage authFetch={mock422.fetchMock} permissions={['edit']} />);
    await waitFor(() => expect(screen.getByTestId('pa.dlg.member.0')).toBeTruthy());
    fireEvent.click(screen.getByTestId('pa.dlg.save'));
    await waitFor(() => expect(screen.getByTestId('pa.dlg.save-issues').textContent).toContain('引用成员版本已下线'));
    expect(screen.getByTestId('pa.dlg.member.0').getAttribute('data-has-error')).toBe('true');
    expect(screen.getByTestId('pa.dlg.member.0').getAttribute('data-selected')).toBe('true');
    expect(screen.getByTestId('pa.dlg.member-errors.0').textContent).toContain('引用成员版本已下线');
    expect(screen.getByTestId('pa.dlg.member.1').getAttribute('data-has-error')).toBe('false');
    // Local duplicate-name error highlights only the offending member and selects it on save.
    cleanup();
    const dupSpec: AgentSpec = {
      ...BASE_SUP_SPEC,
      subagents: [
        { name: 'dup_worker', description: '职责1', system_prompt: '提示1', mode: 'isolated' },
        { name: 'dup_worker', description: '职责2', system_prompt: '提示2', mode: 'isolated' },
      ],
    };
    const mockDup = makeMock({ initialSpec: dupSpec });
    render(<DelegationPage authFetch={mockDup.fetchMock} permissions={['edit']} />);
    await waitFor(() => expect(screen.getByTestId('pa.dlg.local-issues').textContent).toContain('成员名称重复'));
    fireEvent.click(screen.getByTestId('pa.dlg.save'));
    expect(mockDup.writes).toHaveLength(0);
    expect(screen.getByTestId('pa.dlg.member.1').getAttribute('data-has-error')).toBe('true');
    expect(screen.getByTestId('pa.dlg.member.1').getAttribute('data-selected')).toBe('true');
    expect(screen.getByTestId('pa.dlg.member.0').getAttribute('data-has-error')).toBe('false');
  });

  it('引用版本详情接口异常时提示加载失败且不误报版本不存在', async () => {
    const initSpec: AgentSpec = {
      ...BASE_SUP_SPEC,
      subagents: [{ ref_agent_id: 'pub_b', ref_agent_version: 1, mode: 'isolated' }],
    };
    const mock = makeMock({ initialSpec: initSpec, failVersionDetail: true });
    render(<DelegationPage authFetch={mock.fetchMock} permissions={['edit']} />);
    await waitFor(() => expect(screen.getByTestId('pa.dlg.ref-load-warning').textContent).toContain('引用版本信息加载失败'));
    expect(screen.queryByTestId('pa.dlg.local-issues')).toBeNull();
    expect((screen.getByTestId('pa.dlg.save') as HTMLButtonElement).disabled).toBe(false);
  });

  it('快速切换引用智能体时过期慢响应不覆盖新选择且保留别名', async () => {
    const initSpec: AgentSpec = {
      ...BASE_SUP_SPEC,
      subagents: [{ name: 'worker_a', description: '职责A', system_prompt: '指令A', mode: 'isolated' }],
    };
    const base = makeMock({ initialSpec: initSpec });
    const slowB = deferred<Response>();
    const fastC = deferred<Response>();
    const customFetch: typeof fetch = async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const u = new URL(url, 'http://127.0.0.1:8000');
      if (u.pathname === '/api/v1/agents/pub_b/versions') return slowB.promise;
      if (u.pathname === '/api/v1/agents/pub_c/versions') return fastC.promise;
      return base.fetchMock(input, init);
    };
    render(<DelegationPage authFetch={customFetch} permissions={['edit']} />);
    await waitFor(() => expect((screen.getByTestId('pa.dlg.save') as HTMLButtonElement).disabled).toBe(false));

    fireEvent.change(screen.getByTestId('pa.dlg.member-mode.0'), { target: { value: 'ref' } });
    const refSelect = (await screen.findByTestId('pa.dlg.member-ref-agent.0')) as HTMLSelectElement;
    fireEvent.change(refSelect, { target: { value: 'pub_c' } });
    fastC.resolve(
      new Response(JSON.stringify({ versions: [{ version: 1, status: 'staging', deprecated: false, spec: PUB_B_V1_SPEC }] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    await waitFor(() => expect((screen.getByTestId('pa.dlg.member-ref-agent.0') as HTMLSelectElement).value).toBe('pub_c'));
    fireEvent.change(screen.getByTestId('pa.dlg.member-alias.0'), { target: { value: 'keep_alias' } });

    slowB.resolve(
      new Response(JSON.stringify({ versions: [{ version: 2, status: 'staging', deprecated: false, spec: PUB_B_V1_SPEC }] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect((screen.getByTestId('pa.dlg.member-ref-agent.0') as HTMLSelectElement).value).toBe('pub_c');
    expect((screen.getByTestId('pa.dlg.member-alias.0') as HTMLInputElement).value).toBe('keep_alias');

    fireEvent.click(screen.getByTestId('pa.dlg.save'));
    await waitFor(() => expect(base.writes).toHaveLength(1));
    const saved = (base.writes[0].body.spec as AgentSpec).subagents?.[0] as SubAgentSpec;
    expect(saved.ref_agent_id).toBe('pub_c');
    expect(saved.ref_agent_version).toBe(1);
    expect(saved.alias_name).toBe('keep_alias');
  });
});
