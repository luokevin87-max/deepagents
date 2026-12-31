import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { AgentPinInspector, isUsableAgentVersion } from '../agent-pin-inspector';
import { AgentInspector } from '../node-forms';
import { agentPinBadgeText, appNodeRegistries } from '../nodes';
import type { RegistryCatalog } from '../registry-catalog';
import type { IRNode, ValidationIssue, WorkflowIR } from '../types/workflow-ir';
import {
  fromCanvasJSON,
  toCanvasJSON,
  updateNodeConfigInIR,
} from '../workflow-adapter/adapter';
import { mountEditor } from './harness';

const CATALOG: RegistryCatalog = {
  agents: [
    {
      agent_ref: 'invoice_extractor',
      title: '发票要素提取员',
      input_schema: { type: 'object', properties: { invoice_no: { type: 'string', title: '发票号' } } },
      output_schema: { type: 'object' },
      timeout_seconds: 120,
    },
  ],
  tools: [],
  approver_roles: [],
};

function pinIr(): WorkflowIR {
  return {
    schema_version: '1.0',
    workflow_id: 'wf_cpin_ut',
    title: 'Pin 单测流程',
    input_schema: { type: 'object', properties: { text: { type: 'string' } } },
    output_schema: { type: 'object' },
    nodes: [
      { id: 'start', type: 'start', config: { title: '开始' } },
      {
        id: 'ai_pin',
        type: 'agent',
        config: {
          title: 'AI 节点',
          agent_ref: 'invoice_extractor',
          agent_source: 'agent_pin',
          agent_id: 'ag_contract',
          agent_version: 1,
          agent_title: '合同审查助手',
          inputs: { text: { type: 'ref', content: ['start', 'text'] } },
        },
      },
      {
        id: 'ai_tpl',
        type: 'agent',
        config: { title: '模板 AI 节点', agent_ref: 'invoice_extractor', inputs: {} },
      },
      { id: 'end', type: 'end', config: { outputs: {} } },
    ],
    edges: [
      { id: 'e1', source: 'start', target: 'ai_pin' },
      { id: 'e2', source: 'ai_pin', target: 'ai_tpl' },
      { id: 'e3', source: 'ai_tpl', target: 'end' },
    ],
  };
}

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function setupAgentApiMock() {
  const mockFetch = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes('/api/v1/me')) {
      return jsonResponse({ user_id: 'local', roles: ['admin'], permissions: ['edit', 'publish', 'run'] });
    }
    if (url.endsWith('/api/v1/agents/a1/versions') || url.endsWith('/api/v1/agents/ag_contract/versions')) {
      return jsonResponse({
        versions: [
          { version: 3, status: 'offline', deprecated: true },
          { version: 2, status: 'production', deprecated: false },
          { version: 1, status: 'staging', deprecated: false },
        ],
      });
    }
    if (url.endsWith('/api/v1/agents')) {
      return jsonResponse({
        agents: [
          { agent_id: 'a1', title: '合同助手A', latest_version: 2 },
          { agent_id: 'ag_contract', title: '合同审查助手', latest_version: 1 },
          { agent_id: 'draft_only', title: '未发布草稿', latest_version: null },
        ],
      });
    }
    if (url.includes('/api/v1/registries')) {
      return jsonResponse({ agents: CATALOG.agents, tools: [], approver_roles: [] });
    }
    if (url.includes('/api/v1/business-templates') || url.includes('/api/v1/templates')) {
      return jsonResponse({ templates: [] });
    }
    if (url.includes('/versions')) {
      return jsonResponse({ versions: [], latest_version: null });
    }
    if (url.includes('/interrupts')) {
      return jsonResponse({ interrupts: [] });
    }
    return jsonResponse({ drafts: [], modules: [] });
  });
  vi.stubGlobal('fetch', mockFetch);
  return mockFetch;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('票 09：pin IR 与画布往返及徽标', () => {
  it('toCanvasJSON/fromCanvasJSON/updateNodeConfigInIR 保留 pin 字段且默认模板不变', () => {
    const ir = pinIr();
    const canvas = toCanvasJSON(ir);
    const restored = fromCanvasJSON(canvas, ir);
    expect(restored.nodes[1].config).toMatchObject({
      agent_source: 'agent_pin',
      agent_id: 'ag_contract',
      agent_version: 1,
      agent_title: '合同审查助手',
    });
    expect(restored.nodes[2].config.agent_source).toBeUndefined();

    const patched = updateNodeConfigInIR(restored, 'ai_pin', { agent_version: 2, agent_title: '合同审查助手' });
    expect(patched.nodes[1].config.agent_version).toBe(2);
    expect(patched.nodes[1].config.agent_id).toBe('ag_contract');
    expect(patched.nodes[1].config.inputs).toEqual({ text: { type: 'ref', content: ['start', 'text'] } });
  });

  it('agentPinBadgeText 纯函数兼容顶层/nested config 与非 pin 返回 null', () => {
    const makeNode = (flowNodeType: string, values: Record<string, unknown>) =>
      ({ flowNodeType, getData: () => ({ formModel: { toJSON: () => values } }) }) as unknown as Parameters<typeof agentPinBadgeText>[0];
    expect(agentPinBadgeText(makeNode('agent', { agent_source: 'agent_pin', agent_title: '合同助手', agent_version: 1 }))).toBe('合同助手 · v1');
    expect(agentPinBadgeText(makeNode('agent', { config: { agent_source: 'agent_pin', agent_id: 'ag2', agent_version: 3 } }))).toBe('ag2 · v3');
    expect(agentPinBadgeText(makeNode('agent', { agent_source: 'agent_pin', agent_version: 0 }))).toBe('未固定有效版本');
    expect(agentPinBadgeText(makeNode('agent', { agent_ref: 'invoice_extractor' }))).toBeNull();
    expect(agentPinBadgeText(makeNode('tool', { agent_source: 'agent_pin', agent_version: 1 }))).toBeNull();
  });

  it('真实 FlowGram 画布节点卡渲染 pin 徽标而模板节点不渲染', async () => {
    mountEditor({ initialData: toCanvasJSON(pinIr()), registries: appNodeRegistries });
    const badge = await screen.findByTestId('wf.agent.pin.ai_pin');
    expect(badge.textContent).toBe('合同审查助手 · v1');
    expect(screen.queryByTestId('wf.agent.pin.ai_tpl')).toBeNull();
    expect(screen.getByTestId('wf.node.title.ai_pin').textContent).toBeTruthy();
  });

  it('isUsableAgentVersion 排除下线与废弃状态', () => {
    expect(isUsableAgentVersion({ version: 1, status: 'production' })).toBe(true);
    expect(isUsableAgentVersion({ version: 2, status: 'offline', deprecated: true })).toBe(false);
    expect(isUsableAgentVersion({ version: 3, status: 'deprecated', deprecated: false })).toBe(false);
  });
});

function StatefulInspector({
  initialNode,
  disabled = false,
  issues = null,
  onLatestIr,
}: {
  initialNode: IRNode;
  disabled?: boolean;
  issues?: ValidationIssue[] | null;
  onLatestIr?: (ir: WorkflowIR) => void;
}) {
  const [ir, setIr] = useState<WorkflowIR>(() => ({ ...pinIr(), nodes: [initialNode] }));
  const node = ir.nodes[0];
  return (
    <>
      <AgentInspector
        node={node}
        catalog={CATALOG}
        upstreamOptions={[]}
        issues={issues}
        disabled={disabled}
        onConfigChange={(patch) => {
          setIr((prev) => {
            const next = updateNodeConfigInIR(prev, node.id, patch);
            onLatestIr?.(next);
            return next;
          });
        }}
        onMappingChange={() => {}}
      />
    </>
  );
}

describe('票 09：AgentInspector 来源切换与 pin 配置面板', () => {
  it('默认内置模板模式原样渲染，切到 pin 后过滤版本并支持切回 template', async () => {
    setupAgentApiMock();
    let latest: WorkflowIR | null = null;
    render(
      <StatefulInspector
        initialNode={{ id: 'ai1', type: 'agent', config: { title: '助手', agent_ref: 'invoice_extractor', inputs: {} } }}
        onLatestIr={(next) => {
          latest = next;
        }}
      />,
    );
    expect((screen.getByTestId('wf.agent.source.ai1') as HTMLSelectElement).value).toBe('template');
    expect(screen.getByTestId('wf.agent.template.ai1')).toBeInTheDocument();
    expect(screen.queryByTestId('pa.cpin.agent-select.ai1')).toBeNull();

    fireEvent.change(screen.getByTestId('wf.agent.source.ai1'), { target: { value: 'agent_pin' } });
    expect(screen.queryByTestId('wf.agent.template.ai1')).toBeNull();

    const agentSelect = screen.getByTestId('pa.cpin.agent-select.ai1') as HTMLSelectElement;
    await waitFor(() => expect(agentSelect.querySelector('option[value="a1"]')).not.toBeNull());
    expect(agentSelect.querySelector('option[value="draft_only"]')).toBeNull();

    await act(async () => {
      fireEvent.change(agentSelect, { target: { value: 'a1' } });
    });
    const versionSelect = screen.getByTestId('pa.cpin.version-select.ai1') as HTMLSelectElement;
    await waitFor(() => {
      expect(versionSelect.querySelector('option[value="2"]')).not.toBeNull();
      expect(versionSelect.querySelector('option[value="1"]')).not.toBeNull();
    });
    expect(versionSelect.querySelector('option[value="3"]')).toBeNull();
    await waitFor(() => {
      expect(screen.getByTestId('pa.cpin.lock-hint.ai1').textContent).toContain('已锁定版本 v2，源智能体发新版不影响本流程');
    });

    fireEvent.change(versionSelect, { target: { value: '1' } });
    await waitFor(() => {
      expect(screen.getByTestId('pa.cpin.lock-hint.ai1').textContent).toContain('已锁定版本 v1，源智能体发新版不影响本流程');
    });
    const pinnedNode = (latest as WorkflowIR | null)?.nodes[0];
    expect(pinnedNode?.config.agent_source).toBe('agent_pin');
    expect(pinnedNode?.config.agent_version).toBe(1);
    expect(pinnedNode?.config.agent_id).toBe('a1');
    expect(pinnedNode?.config.agent_title).toBe('合同助手A');
    expect(screen.getByTestId('pa.cpin.goto-agent.ai1').getAttribute('href')).toBe('#/agents/a1');

    fireEvent.change(screen.getByTestId('wf.agent.source.ai1'), { target: { value: 'template' } });
    expect(screen.getByTestId('wf.agent.template.ai1')).toBeInTheDocument();
    expect((screen.getByTestId('wf.agent.template.ai1') as HTMLSelectElement).value).toBe('invoice_extractor');
  });

  it('只读禁用仍能看清当前 pin 版本，已下线 pin 显示告警与后端中文原因', async () => {
    setupAgentApiMock();
    const node: IRNode = {
      id: 'ai_ro',
      type: 'agent',
      config: { agent_source: 'agent_pin', agent_id: 'a1', agent_version: 99, agent_title: '合同助手A' },
    };
    const issues: ValidationIssue[] = [
      {
        code: 'agent_pin_inactive',
        severity: 'error',
        node_id: 'ai_ro',
        field_path: 'config.agent_version',
        message_zh: '绑定的智能体版本 v99 已下线或废弃, 不允许用于新运行',
        suggestion_zh: '',
      },
    ];
    render(<AgentPinInspector node={node} disabled issues={issues} onConfigChange={() => {}} />);

    const agentSel = await screen.findByTestId('pa.cpin.agent-select.ai_ro');
    expect(agentSel).toBeDisabled();
    await waitFor(() => expect((agentSel as HTMLSelectElement).value).toBe('a1'));
    const verSel = screen.getByTestId('pa.cpin.version-select.ai_ro') as HTMLSelectElement;
    expect(verSel).toBeDisabled();
    expect(verSel.value).toBe('99');
    await waitFor(() => {
      expect(screen.getByTestId('pa.cpin.offline.ai_ro').textContent).toContain('当前 pin 的 v99 已下线');
    });
    expect(screen.getByText('绑定的智能体版本 v99 已下线或废弃, 不允许用于新运行')).toBeInTheDocument();
    expect(screen.getByTestId('pa.cpin.goto-agent.ai_ro').getAttribute('href')).toBe('#/agents/a1');

    const validNode: IRNode = { ...node, config: { ...node.config, agent_version: 1 } };
    render(<AgentPinInspector node={validNode} disabled onConfigChange={() => {}} />);
    await waitFor(() => {
      expect((screen.getAllByTestId('pa.cpin.version-select.ai_ro')[1] as HTMLSelectElement).value).toBe('1');
    });
  });
});

describe('票 09：App handleNodeConfigPatch 全链路回写画布与草稿', () => {
  it('在完整设计器中切换来源并选择 pin 版本，画布徽标与保存草稿 IR 同步更新', async () => {
    const baseFetch = setupAgentApiMock();
    const savedBodies: Array<Record<string, unknown>> = [];
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (method === 'PUT' && url.includes('/api/v1/workflows/') && url.endsWith('/draft')) {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        savedBodies.push(body);
        const ir = body.draft_ir as WorkflowIR;
        return jsonResponse({ workflow_id: ir.workflow_id, revision: 1, draft_ir: ir });
      }
      if (method === 'GET' && /\/api\/v1\/workflows\/[^/]+\/draft/.test(url)) {
        return jsonResponse({ detail: 'no draft' }, 404);
      }
      if (url.includes('/api/v1/modules')) {
        return jsonResponse({ modules: [] });
      }
      return baseFetch(input);
    });
    vi.stubGlobal('fetch', mockFetch);
    render(<App />);

    await screen.findByTestId('wf.inspector.node-select');
    await act(async () => {
      fireEvent.change(screen.getByTestId('wf.node.library.select'), { target: { value: 'agent' } });
      fireEvent.click(screen.getByTestId('wf.node.library.add'));
    });
    await waitFor(() => expect(document.querySelector('[data-testid^="wf.agent.source."]')).not.toBeNull());
    const sourceSel = document.querySelector('[data-testid^="wf.agent.source."]') as HTMLElement;
    const agentNodeId = String(sourceSel.getAttribute('data-testid')).replace('wf.agent.source.', '');

    fireEvent.change(screen.getByTestId(`wf.agent.source.${agentNodeId}`), { target: { value: 'agent_pin' } });
    const agentSelect = screen.getByTestId(`pa.cpin.agent-select.${agentNodeId}`) as HTMLSelectElement;
    await waitFor(() => expect(agentSelect.querySelector('option[value="a1"]')).not.toBeNull());
    await act(async () => {
      fireEvent.change(agentSelect, { target: { value: 'a1' } });
    });
    await waitFor(() => {
      expect(screen.getByTestId(`pa.cpin.lock-hint.${agentNodeId}`).textContent).toContain('已锁定版本 v2');
    });

    fireEvent.change(screen.getByTestId(`pa.cpin.version-select.${agentNodeId}`), { target: { value: '1' } });
    const badge = await screen.findByTestId(`wf.agent.pin.${agentNodeId}`);
    await waitFor(() => expect(badge.textContent).toBe('合同助手A · v1'));

    await act(async () => {
      fireEvent.click(screen.getByTestId('wf.draft.save'));
    });
    await waitFor(() => expect(savedBodies.length).toBeGreaterThan(0));
    const savedIr = savedBodies[savedBodies.length - 1].draft_ir as WorkflowIR;
    const savedNode = savedIr.nodes.find((n) => n.id === agentNodeId);
    expect(savedNode?.config.agent_source).toBe('agent_pin');
    expect(savedNode?.config.agent_id).toBe('a1');
    expect(savedNode?.config.agent_version).toBe(1);
  });
});
