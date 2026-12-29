import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { FlowNodeFormData, isFormModelV2 } from '@flowgram.ai/free-layout-editor';
import type { WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { ADDABLE_NODE_TYPES, buildSubgraphNodeFromModule } from '../node-library';
import { appNodeRegistries, subgraphFormMeta } from '../nodes';
import { SubgraphInspector } from '../subgraph-editor';
import type { ModuleItem, ValidationIssue, WorkflowIR, WorkflowVersion } from '../types/workflow-ir';
import { computeLogicalSha256 } from '../versioning';
import {
  bindingGroupForType,
  canonicalLogicalIR,
  fromCanvasJSON,
  toCanvasJSON,
  updateBindingInIR,
} from '../workflow-adapter/adapter';
import { mountEditor } from './harness';

function jsonResponse(payload: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as unknown as Response;
}

const MODULE_A: ModuleItem = {
  module_id: 'child_published',
  workflow_id: 'child_published',
  title: '已发布发票子流程',
  version: 2,
  version_label: 'v2',
  mode: 'workflow',
  input_schema: {
    type: 'object',
    properties: { amount: { type: 'number', title: '金额' }, note: { type: 'string' } },
    required: ['amount'],
  },
};

function versionItem(version: number, marker: string): WorkflowVersion {
  const ir = subgraphIr(marker);
  ir.workflow_id = 'child_published';
  return {
    workflow_id: 'child_published',
    version,
    version_label: `v${version}`,
    title: `子流程 v${version}`,
    ir_snapshot: ir,
    ir_sha256: `sha-${version}`,
    published_by: 'tester',
    published_at: '2026-12-29T08:00:00Z',
    deprecated: false,
  };
}

function subgraphIr(marker = 'v2'): WorkflowIR {
  return {
    schema_version: '1.0',
    workflow_id: 'outer_canvas_wf',
    title: '含子流程的外层画布',
    input_schema: { type: 'object', properties: { amount: { type: 'number' } }, required: ['amount'] },
    output_schema: { type: 'object', properties: { result: { type: 'string' } } },
    nodes: [
      { id: 'start', type: 'start', config: { title: '开始' } },
      {
        id: 'sub_a',
        type: 'subgraph',
        config: {
          title: '子流程引用A',
          target_workflow_id: 'child_published',
          target_version: 2,
          input_mapping: {
            amount: { type: 'ref', content: ['start', 'amount'] },
            note: { type: 'constant', content: marker },
          },
        },
        output_schema: { type: 'object', properties: { result: { type: 'string' } } },
      },
      {
        id: 'end',
        type: 'end',
        config: { outputs: { result: { type: 'ref', content: ['sub_a', 'result'] } } },
      },
    ],
    edges: [
      { id: 'e_start_sub', source: 'start', target: 'sub_a' },
      { id: 'e_sub_end', source: 'sub_a', target: 'end' },
    ],
    ui: { positions: { start: { x: 10, y: 20 }, sub_a: { x: 280, y: 40 }, end: { x: 560, y: 60 } } },
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('票 19：subgraph IR ↔ 画布双向转换与 pin 契约', () => {
  it('subgraph config/input_mapping/output_schema/边与端口完整 round-trip，坐标变化不改逻辑 hash', () => {
    const ir = subgraphIr();
    const canvas = toCanvasJSON(ir);
    const restored = fromCanvasJSON(canvas, ir);
    expect(restored.nodes).toEqual(ir.nodes);
    expect(restored.edges).toEqual(ir.edges);
    expect(canonicalLogicalIR(restored)).toBe(canonicalLogicalIR(ir));

    const movedCanvas: WorkflowJSON = JSON.parse(JSON.stringify(canvas)) as WorkflowJSON;
    const target = movedCanvas.nodes?.find((node) => node.id === 'sub_a');
    if (!target?.meta?.position) {
      throw new Error('sub_a missing position');
    }
    target.meta.position.x = 1999;
    target.meta.position.y = 777;
    const moved = fromCanvasJSON(movedCanvas, restored);
    expect(moved.ui?.positions?.sub_a).toEqual({ x: 1999, y: 777 });
    expect(computeLogicalSha256(moved)).toBe(computeLogicalSha256(restored));

    expect(bindingGroupForType('subgraph')).toBe('input_mapping');
    const updated = updateBindingInIR(restored, 'sub_a', 'amount', { type: 'constant', content: 500 });
    expect(updated.nodes[1].config.input_mapping).toEqual({ amount: { type: 'constant', content: 500 }, note: { type: 'constant', content: 'v2' } });
  });

  it('节点库与 formMeta 中文契约校验 pin 版本号', () => {
    expect(ADDABLE_NODE_TYPES.some((item) => item.type === 'subgraph' && item.label.includes('子流程'))).toBe(true);
    const validate = subgraphFormMeta.validate as Record<string, (arg: { value: unknown }) => string | undefined>;
    expect(validate.target_workflow_id({ value: '' })).toContain('目标子流程');
    expect(validate.target_version({ value: 'latest' })).toContain('固定版本号');
    expect(validate.target_version({ value: 0 })).toContain('固定版本号');
    expect(validate.target_version({ value: 1.5 })).toContain('固定版本号');
    expect(validate.target_version({ value: 2 })).toBeUndefined();
  });

  it('buildSubgraphNodeFromModule 默认 pin 最新整数版本，也可 pin 选中的旧版本并按 input_schema 初始化映射', () => {
    const fromLatest = buildSubgraphNodeFromModule(MODULE_A, { nodeId: 'sg_x' });
    expect(fromLatest.type).toBe('subgraph');
    expect(fromLatest.config.target_workflow_id).toBe('child_published');
    expect(fromLatest.config.target_version).toBe(2);
    expect(typeof fromLatest.config.target_version).toBe('number');
    const mapping = fromLatest.config.input_mapping as Record<string, { type: string }>;
    expect(Object.keys(mapping).sort()).toEqual(['amount', 'note']);

    const fromOld = buildSubgraphNodeFromModule(MODULE_A, {
      version: 1,
      nodeId: 'sg_old',
      upstreamOptions: [{ node_id: 'start', node_title: '开始', field: 'amount', type: 'number', label: '开始.amount (number)' }],
    });
    expect(fromOld.config.target_version).toBe(1);
    expect((fromOld.config.input_mapping as Record<string, { type: string }>).amount).toEqual({
      type: 'ref',
      content: ['start', 'amount'],
    });
  });

  it('画布节点卡片显示 pin 版本徽标', async () => {
    mountEditor({ initialData: toCanvasJSON(subgraphIr()), registries: appNodeRegistries });
    const badge = await screen.findByTestId('wf.subgraph.pin.sub_a');
    expect(badge.textContent).toContain('pin v2');
    expect(badge.textContent).toContain('已固定版本');
  });

  it('formModel 对非整数 target_version 返回中文校验失败', async () => {
    const canvas = toCanvasJSON(subgraphIr());
    const subNode = canvas.nodes?.find((node) => node.id === 'sub_a');
    if (subNode?.data) {
      subNode.data.target_version = 0;
    }
    const { ctx } = mountEditor({ initialData: canvas, registries: appNodeRegistries });
    const node = ctx.document.getNode('sub_a');
    const formModel = node?.getData(FlowNodeFormData).formModel;
    if (!formModel || !isFormModelV2(formModel)) {
      throw new Error('formModel not v2');
    }
    await act(async () => {
      expect(await formModel.validate()).toBe(false);
      formModel.setValueIn('target_version', 2);
      expect(await formModel.validate()).toBe(true);
    });
  });
});

describe('票 19：SubgraphInspector 内联校验与禁用', () => {
  it('config.target_version 与 config.input_mapping 错误标红并展示中文信息，只读禁用控件', () => {
    const node = buildSubgraphNodeFromModule(MODULE_A, { nodeId: 'sub_edit' });
    const issues: ValidationIssue[] = [
      {
        code: 'subgraph_version_pin_required',
        severity: 'error',
        node_id: 'sub_edit',
        field_path: 'config.target_version',
        message_zh: 'target_version 必须固定为具体已发布版本正整数',
      },
      {
        code: 'subgraph_input_mapping_invalid',
        severity: 'error',
        node_id: 'sub_edit',
        field_path: 'config.input_mapping.amount',
        message_zh: '子流程入参绑定不合法',
      },
    ];
    const { rerender } = render(
      <SubgraphInspector
        node={node}
        modules={[MODULE_A]}
        targetVersions={[versionItem(2, 'v2'), versionItem(1, 'v1')]}
        currentWorkflowId="outer"
        upstreamOptions={[]}
        issues={issues}
        disabled={false}
        onConfigChange={() => {}}
        onMappingChange={() => {}}
      />,
    );
    const versionSelect = screen.getByTestId('wf.subgraph.version.sub_edit');
    expect(versionSelect.closest('label')?.className).toContain('wf-field-invalid');
    expect(screen.getByText('target_version 必须固定为具体已发布版本正整数')).toBeInTheDocument();
    expect(screen.getByTestId('wf.subgraph.mapping-error.sub_edit.0').textContent).toContain('入参绑定不合法');
    expect(screen.getByTestId('wf.subgraph.pin-tip.sub_edit').textContent).toContain('最新版是 v2（本节点固定 v2）');

    rerender(
      <SubgraphInspector
        node={node}
        modules={[MODULE_A]}
        targetVersions={[versionItem(2, 'v2')]}
        currentWorkflowId="outer"
        upstreamOptions={[]}
        disabled={true}
        onConfigChange={() => {}}
        onMappingChange={() => {}}
      />,
    );
    expect(screen.getByTestId('wf.subgraph.target.sub_edit')).toBeDisabled();
    expect(screen.getByTestId('wf.subgraph.version.sub_edit')).toBeDisabled();
  });
});

describe('票 19：App 从已发布子流程插入与只读权限', () => {
  function setupAppFetch() {
    const savedDrafts: Array<Record<string, unknown>> = [];
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (url.includes('/api/v1/me')) {
        const rolesHeader = new Headers(init?.headers).get('X-User-Role') ?? '';
        if (rolesHeader.includes('viewer')) {
          return jsonResponse({ user_id: 'user_viewer', roles: ['viewer'], permissions: [] });
        }
        return jsonResponse({ user_id: 'admin', roles: ['admin'], permissions: ['edit', 'publish', 'run', 'approve'] });
      }
      if (url.includes('/api/v1/interrupts')) {
        return jsonResponse({ interrupts: [] });
      }
      if (url.includes('/api/v1/registries')) {
        return jsonResponse({ agents: [], tools: [], approver_roles: [] });
      }
      if (url.includes('/api/v1/modules')) {
        return jsonResponse({ modules: [MODULE_A] });
      }
      if (url.endsWith('/api/v1/workflows/child_published/versions')) {
        return jsonResponse({ workflow_id: 'child_published', versions: [versionItem(2, 'v2'), versionItem(1, 'v1')], latest_version: 2 });
      }
      if (url.endsWith('/api/v1/workflows/child_published/versions/1')) {
        return jsonResponse(versionItem(1, 'v1'));
      }
      if (url.endsWith('/api/v1/workflows/child_published/versions/2')) {
        return jsonResponse(versionItem(2, 'v2'));
      }
      if (method === 'PUT' && url.includes('/draft')) {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        savedDrafts.push(body);
        return jsonResponse({ workflow_id: body.draft_ir ? (body.draft_ir as WorkflowIR).workflow_id : 'wf', revision: 1, draft_ir: body.draft_ir });
      }
      return jsonResponse({ versions: [], drafts: [] });
    });
    vi.stubGlobal('fetch', mockFetch);
    return { savedDrafts, mockFetch };
  }

  it('从已发布模块列表插入旧版本 v1 再切换 pin v2，保存的 IR target_version 为整数', async () => {
    const { savedDrafts } = setupAppFetch();
    render(<App />);

    const moduleSelect = screen.getByTestId('wf.subgraph.module-select') as HTMLSelectElement;
    await waitFor(() => {
      expect(moduleSelect.querySelectorAll('option').length).toBeGreaterThan(1);
    });
    fireEvent.change(moduleSelect, { target: { value: 'child_published' } });

    const insertVersion = screen.getByTestId('wf.subgraph.insert-version') as HTMLSelectElement;
    await waitFor(() => {
      expect(insertVersion.querySelectorAll('option').length).toBeGreaterThanOrEqual(2);
    });
    fireEvent.change(insertVersion, { target: { value: '1' } });

    const insertBtn = screen.getByTestId('wf.subgraph.insert-button') as HTMLButtonElement;
    await waitFor(() => expect(insertBtn.disabled).toBe(false));
    await act(async () => {
      fireEvent.click(insertBtn);
    });

    const cardPin = await screen.findByTestId('wf.subgraph.pin.subgraph_1');
    await waitFor(() => expect(cardPin.textContent).toContain('pin v1'));
    expect(screen.getByTestId('wf.subgraph.editor.subgraph_1')).toBeInTheDocument();
    expect(screen.getByTestId('wf.subgraph.pin-tip.subgraph_1').textContent).toContain('本节点固定 v1');

    fireEvent.change(screen.getByTestId('wf.subgraph.version.subgraph_1'), { target: { value: '2' } });
    await waitFor(() => {
      expect(screen.getByTestId('wf.subgraph.pin.subgraph_1').textContent).toContain('pin v2');
    });

    await act(async () => {
      fireEvent.click(screen.getByTestId('wf.draft.save'));
    });
    await waitFor(() => expect(savedDrafts.length).toBeGreaterThan(0));
    const savedIr = savedDrafts[savedDrafts.length - 1].draft_ir as WorkflowIR;
    const subNode = savedIr.nodes.find((node) => node.type === 'subgraph');
    expect(subNode?.config.target_workflow_id).toBe('child_published');
    expect(subNode?.config.target_version).toBe(2);
    expect(typeof subNode?.config.target_version).toBe('number');
  });

  it('viewer 无编辑权限时插入入口与节点添加按钮禁用', async () => {
    setupAppFetch();
    render(<App />);
    fireEvent.change(screen.getByTestId('wf.identity.preset'), { target: { value: 'viewer' } });
    await waitFor(() => expect(screen.getByTestId('wf.rbac.readonly-banner')).toBeInTheDocument());
    await waitFor(() => {
      expect((screen.getByTestId('wf.subgraph.module-select') as HTMLSelectElement).disabled).toBe(true);
      expect((screen.getByTestId('wf.subgraph.insert-button') as HTMLButtonElement).disabled).toBe(true);
      expect((screen.getByTestId('wf.node.library.add') as HTMLButtonElement).disabled).toBe(true);
    });
  });
});
