import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AgentPinInspector } from '../agent-pin-inspector';
import { createAuthFetch } from '../identity';
import { AgentInspector } from '../node-forms';
import { appNodeRegistries } from '../nodes';
import type { RegistryCatalog } from '../registry-catalog';
import type { IRNode, ValidationIssue, WorkflowIR } from '../types/workflow-ir';
import {
  computeUpstreamOptions,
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
      input_schema: { type: 'object', properties: {} },
      output_schema: { type: 'object', properties: { invoice_no: { type: 'string' } } },
      timeout_seconds: 120,
    },
  ],
  tools: [],
  approver_roles: [],
};

const STALE_OUTPUT_SCHEMA = {
  type: 'object',
  properties: { invoice_no: { type: 'string' }, text: { type: 'string' } },
};

function pinWorkflowIr(): WorkflowIR {
  return {
    schema_version: '1.0',
    workflow_id: 'wf_cpin_rework',
    title: 'Pin 返工流程',
    input_schema: { type: 'object', properties: { text: { type: 'string' } } },
    output_schema: { type: 'object' },
    nodes: [
      { id: 'start', type: 'start', config: { title: '开始' } },
      {
        id: 'ai_pin',
        type: 'agent',
        output_schema: STALE_OUTPUT_SCHEMA,
        config: {
          title: 'Pin 节点',
          agent_source: 'agent_pin',
          agent_id: 'a1',
          agent_version: 1,
          agent_ref: 'invoice_extractor',
          inputs: { text: { type: 'ref', content: ['start', 'text'] } },
        },
      },
      {
        id: 'end',
        type: 'end',
        config: { outputs: { answer: { type: 'ref', content: ['ai_pin', 'text'] } } },
      },
    ],
    edges: [
      { id: 'e1', source: 'start', target: 'ai_pin' },
      { id: 'e2', source: 'ai_pin', target: 'end' },
    ],
  };
}

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const appendedDom: HTMLElement[] = [];

afterEach(() => {
  for (const el of appendedDom.splice(0)) {
    el.remove();
  }
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('M4: pin 输出字段与变量目录一致', () => {
  it('忽略残留 output_schema/agent_ref，computeUpstreamOptions 与画布往返输出 text/response', () => {
    const ir = pinWorkflowIr();
    const options = computeUpstreamOptions(ir, 'end').filter((item) => item.node_id === 'ai_pin');
    expect(options.map((o) => o.field).sort()).toEqual(['response', 'text']);
    expect(options.every((o) => o.type === 'string')).toBe(true);

    const roundtrip = fromCanvasJSON(toCanvasJSON(ir), ir);
    const pinNode = roundtrip.nodes.find((n) => n.id === 'ai_pin')!;
    expect(Object.keys((pinNode.output_schema?.properties as Record<string, unknown>) ?? {}).sort()).toEqual(['response', 'text']);
  });

  it('AgentInspector 切到 pin 清理 agent_ref 并禁用限额输入，切回模板恢复默认模板', async () => {
    const mockFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/v1/agents')) {
        return jsonResponse({ agents: [{ agent_id: 'a1', title: '合同助手', latest_version: 2 }] });
      }
      if (url.includes('/versions')) {
        return jsonResponse({ versions: [{ version: 2, status: 'production' }] });
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', mockFetch);

    function Harness() {
      const [ir, setIr] = useState<WorkflowIR>(() => ({
        ...pinWorkflowIr(),
        nodes: [
          {
            id: 'ai_pin',
            type: 'agent',
            output_schema: STALE_OUTPUT_SCHEMA,
            config: { title: 'Pin 节点', agent_ref: 'invoice_extractor', inputs: {} },
          },
        ],
      }));
      const node = ir.nodes[0];
      return (
        <>
          <div data-testid="saved-agent-ref">{String(node.config.agent_ref ?? '')}</div>
          <AgentInspector
            node={node}
            catalog={CATALOG}
            upstreamOptions={[]}
            onConfigChange={(patch) => setIr((prev) => updateNodeConfigInIR(prev, node.id, patch))}
            onMappingChange={() => {}}
          />
        </>
      );
    }

    render(<Harness />);
    fireEvent.change(screen.getByTestId('wf.agent.source.ai_pin'), { target: { value: 'agent_pin' } });
    expect(screen.getByTestId('saved-agent-ref').textContent).toBe('');
    expect(screen.getByTestId('pa.cpin.outputs.ai_pin').textContent).toContain('text, response');
    expect(screen.getByTestId('wf.agent.model-limit.ai_pin')).toBeDisabled();
    expect(screen.getByTestId('wf.agent.tool-limit.ai_pin')).toBeDisabled();

    fireEvent.change(screen.getByTestId('wf.agent.source.ai_pin'), { target: { value: 'template' } });
    expect(screen.getByTestId('saved-agent-ref').textContent).toBe('invoice_extractor');
    expect(screen.getByTestId('wf.agent.model-limit.ai_pin')).toBeEnabled();
  });
});

describe('M5: 检查流程后节点卡片错误描边', () => {
  const pinIssue: ValidationIssue = {
    code: 'agent_pin_inactive',
    severity: 'error',
    node_id: 'ai_pin',
    field_path: 'config.agent_version',
    message_zh: '已下线',
  };

  it('检查列表面板 DOM 与 pin inspector issues 驱动节点卡片描边并在清除后恢复', async () => {
    mountEditor({ initialData: toCanvasJSON(pinWorkflowIr()), registries: appNodeRegistries });
    const card = await screen.findByTestId('wf.node.card.ai_pin');
    expect(card.getAttribute('data-has-error')).toBe('false');

    const { rerender, unmount } = render(
      <AgentPinInspector node={pinWorkflowIr().nodes[1]} issues={[pinIssue]} onConfigChange={() => {}} />,
    );
    await waitFor(() => expect(card.className).toContain('wf-node-card--invalid'));
    expect(card.getAttribute('data-has-error')).toBe('true');
    expect(card.getAttribute('data-status')).toBe('idle');

    rerender(<AgentPinInspector node={pinWorkflowIr().nodes[1]} issues={[]} onConfigChange={() => {}} />);
    await waitFor(() => expect(card.className).not.toContain('wf-node-card--invalid'));
    unmount();

    const btn = document.createElement('button');
    btn.setAttribute('data-testid', 'wf.validation.issue.0');
    btn.setAttribute('data-node-id', 'ai_pin');
    appendedDom.push(btn);
    await act(async () => {
      document.body.appendChild(btn);
    });
    await waitFor(() => expect(card.getAttribute('data-has-error')).toBe('true'));
    expect(card.className).toContain('wf-node-card--invalid');

    await act(async () => {
      btn.remove();
    });
    await waitFor(() => expect(card.getAttribute('data-has-error')).toBe('false'));
    expect(card.className).not.toContain('wf-node-card--invalid');
  });
});

describe('m1/m2: 身份共享与版本竞态', () => {
  it('无 props authFetch 时复用外层 createAuthFetch 最新 headers 且不额外请求 /me', async () => {
    const calls: Array<{ url: string; userId?: string }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const hdrs = (init?.headers ?? {}) as Record<string, string>;
        const url = String(input);
        calls.push({ url, userId: hdrs['X-User-Id'] });
        if (url.endsWith('/api/v1/agents')) {
          return jsonResponse({ agents: [{ agent_id: 'a1', title: '甲', latest_version: 3 }, { agent_id: 'a2', title: '乙', latest_version: 5 }] });
        }
        return jsonResponse({ versions: [{ version: 1, status: 'production' }] });
      }),
    );

    let currentHeaders = { 'X-User-Id': 'user_one', 'X-User-Role': 'publisher' };
    createAuthFetch(() => currentHeaders);
    const node: IRNode = {
      id: 'ai_identity',
      type: 'agent',
      config: { agent_source: 'agent_pin', agent_id: 'a1', agent_version: 1 },
    };
    render(<AgentPinInspector node={node} onConfigChange={() => {}} />);
    await screen.findByTestId('pa.cpin.agent-select.ai_identity');
    await waitFor(() => expect(calls.some((c) => c.url.endsWith('/a1/versions') && c.userId === 'user_one')).toBe(true));
    expect(calls.some((c) => c.url.includes('/api/v1/me'))).toBe(false);

    currentHeaders = { 'X-User-Id': 'user_two', 'X-User-Role': 'admin' };
    await act(async () => {
      fireEvent.change(screen.getByTestId('pa.cpin.agent-select.ai_identity'), { target: { value: 'a2' } });
    });
    await waitFor(() => expect(calls.some((c) => c.url.endsWith('/a2/versions') && c.userId === 'user_two')).toBe(true));
  });

  it('快速切换 agentId 时过期响应不覆盖新版本，加载失败清空旧版本列表', async () => {
    const slowDef = deferred<Response>();
    const fastDef = deferred<Response>();
    const mockFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/v1/agents')) {
        return jsonResponse({
          agents: [
            { agent_id: 'slow', title: '慢智能体', latest_version: 3 },
            { agent_id: 'fast', title: '快智能体', latest_version: 9 },
            { agent_id: 'bad', title: '坏接口', latest_version: 4 },
          ],
        });
      }
      if (url.endsWith('/agents/slow/versions')) {
        return slowDef.promise;
      }
      if (url.endsWith('/agents/fast/versions')) {
        return fastDef.promise;
      }
      return jsonResponse({ detail: '版本接口失败' }, 500);
    });
    vi.stubGlobal('fetch', mockFetch);

    const makeNode = (id: string, version: number): IRNode => ({
      id: 'ai_race',
      type: 'agent',
      config: { agent_source: 'agent_pin', agent_id: id, agent_version: version },
    });
    const view = render(<AgentPinInspector node={makeNode('slow', 1)} onConfigChange={() => {}} />);
    const agentSelect = screen.getByTestId('pa.cpin.agent-select.ai_race');
    await waitFor(() => expect(mockFetch).toHaveBeenCalledWith(expect.stringContaining('/slow/versions'), expect.anything()));

    view.rerender(<AgentPinInspector node={makeNode('fast', 8)} onConfigChange={() => {}} />);
    await act(async () => {
      fastDef.resolve(jsonResponse({ versions: [{ version: 8, status: 'production' }] }));
    });
    await waitFor(() =>
      expect(screen.getByTestId('pa.cpin.version-select.ai_race').querySelector('option[value="8"]')).not.toBeNull(),
    );

    await act(async () => {
      slowDef.resolve(jsonResponse({ versions: [{ version: 1, status: 'production' }] }));
      await slowDef.promise;
    });
    await new Promise((resolve) => setTimeout(resolve, 20));
    const fastVersionSelect = screen.getByTestId('pa.cpin.version-select.ai_race');
    expect(fastVersionSelect.querySelector('option[value="1"]')).toBeNull();
    expect(fastVersionSelect.querySelector('option[value="8"]')).not.toBeNull();

    const badOptionPromise = waitFor(() => {
      expect(agentSelect.querySelector('option[value="bad"]')).not.toBeNull();
    });
    await badOptionPromise;
    expect(Array.from(agentSelect.querySelectorAll('option')).map((o) => o.textContent).join(' ')).toContain('· 最新 v3');

    view.rerender(<AgentPinInspector node={makeNode('bad', 4)} onConfigChange={() => {}} />);
    expect(screen.getByTestId('pa.cpin.version-select.ai_race').querySelector('option[value="8"]')).toBeNull();
    await waitFor(() => expect(screen.getByTestId('pa.cpin.error.ai_race').textContent).toContain('版本接口失败'));
    const failedVersionSelect = screen.getByTestId('pa.cpin.version-select.ai_race');
    expect(Array.from(failedVersionSelect.querySelectorAll('option')).filter((o) => o.value !== '').length).toBe(0);
    expect(agentSelect.querySelector('option[value="bad"]')).not.toBeNull();
    expect(Array.from(agentSelect.querySelectorAll('option')).filter((o) => o.value !== '').length).toBe(3);
  });
});
