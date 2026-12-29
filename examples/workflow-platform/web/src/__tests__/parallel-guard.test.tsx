import { describe, expect, it } from 'vitest';
import { screen } from '@testing-library/react';
import { getPortEntityIdByNodeId } from '@flowgram.ai/free-layout-editor';
import type { WorkflowNodeRegistry, WorkflowPortEntity, WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { checkCanAddLine, freeLayoutIsDisabledPort, freeLayoutIsErrorLine, isErrorLineEntity } from '../cycle-guard';
import { taskFormMeta } from '../nodes';
import { PARALLEL_INVOICE_IR } from '../templates/invoice';
import { canonicalLogicalIR, fromCanvasJSON, toCanvasJSON } from '../workflow-adapter/adapter';
import { mountEditor } from './harness';

const parallelRegistries: WorkflowNodeRegistry[] = [
  {
    type: 'parallel_fork',
    meta: {
      title: '并行开始',
      defaultPorts: [
        { type: 'input' },
        { type: 'output', portID: 'branch_1' },
        { type: 'output', portID: 'branch_2' },
      ],
    },
    formMeta: taskFormMeta,
  },
  {
    type: 'parallel_join',
    meta: {
      title: '并行汇合',
      defaultPorts: [
        { type: 'input', portID: 'in_1' },
        { type: 'input', portID: 'in_2' },
      ],
    },
    formMeta: taskFormMeta,
  },
  { type: 'work', meta: { title: '工作节点' }, formMeta: taskFormMeta },
];

function getPort(
  ctx: ReturnType<typeof mountEditor>['ctx'],
  nodeId: string,
  type: 'input' | 'output',
  portId?: string,
): WorkflowPortEntity {
  const id =
    portId === undefined
      ? getPortEntityIdByNodeId(nodeId, type)
      : `port_${type}_${nodeId}_${portId}`;
  const port = ctx.document.linesManager.getPortById(id);
  if (!port) {
    throw new Error(`port missing: ${id}`);
  }
  return port;
}

function baseParallelJSON(): WorkflowJSON {
  return {
    nodes: [
      { id: 'start', type: 'start', meta: { position: { x: 0, y: 0 } }, data: { title: '开始' } },
      { id: 'fork', type: 'parallel_fork', meta: { position: { x: 100, y: 0 } }, data: { title: '并行开始甲' } },
      { id: 'a', type: 'work', meta: { position: { x: 200, y: -50 } }, data: { title: '分支A' } },
      { id: 'b', type: 'work', meta: { position: { x: 200, y: 50 } }, data: { title: '分支B' } },
      { id: 'j', type: 'parallel_join', meta: { position: { x: 300, y: 0 } }, data: { title: '并行汇合甲' } },
      { id: 's', type: 'work', meta: { position: { x: 400, y: 0 } }, data: { title: '汇合后汇总' } },
      { id: 'end', type: 'end', meta: { position: { x: 500, y: 0 } }, data: { title: '结束' } },
      { id: 'fork2', type: 'parallel_fork', meta: { position: { x: 100, y: 300 } }, data: { title: '并行开始乙' } },
      { id: 'c', type: 'work', meta: { position: { x: 200, y: 300 } }, data: { title: '乙分支C' } },
    ],
    edges: [{ sourceNodeID: 'start', targetNodeID: 'fork' }],
  };
}

const registries: WorkflowNodeRegistry[] = [
  ...parallelRegistries,
  {
    type: 'start',
    meta: { title: '开始', isStart: true, defaultPorts: [{ type: 'output' }] },
    formMeta: taskFormMeta,
  },
  {
    type: 'end',
    meta: { title: '结束', isNodeEnd: true, defaultPorts: [{ type: 'input' }] },
    formMeta: taskFormMeta,
  },
];

describe('票 15：并行节点端口渲染与连线守卫', () => {
  it('内置并行模板渲染 fork/join 中文节点、命名端口与中文端口标签，真实编辑器 toJSON round-trip 保持端口 handle', () => {
    const { ctx } = mountEditor({ initialData: toCanvasJSON(PARALLEL_INVOICE_IR) });
    const roundTripped = fromCanvasJSON(ctx.document.toJSON(), PARALLEL_INVOICE_IR);
    expect(canonicalLogicalIR(roundTripped)).toBe(canonicalLogicalIR(PARALLEL_INVOICE_IR));
    expect(roundTripped.edges.filter((e) => e.source === 'reviews_fork').map((e) => e.source_handle).sort()).toEqual([
      'branch_1',
      'branch_2',
    ]);
    expect(roundTripped.edges.filter((e) => e.target === 'reviews_join').map((e) => e.target_handle).sort()).toEqual([
      'in_1',
      'in_2',
    ]);
    expect(screen.getByTestId('wf.node.title.reviews_fork')).toHaveTextContent('并行审核开始');
    expect(screen.getByTestId('wf.node.title.reviews_join')).toHaveTextContent('并行审核汇合');
    expect(document.querySelector('[data-port-entity-id="port_output_reviews_fork_branch_1"]')).not.toBeNull();
    expect(document.querySelector('[data-port-entity-id="port_output_reviews_fork_branch_2"]')).not.toBeNull();
    expect(document.querySelector('[data-port-entity-id="port_input_reviews_join_in_1"]')).not.toBeNull();
    expect(document.querySelector('[data-port-entity-id="port_input_reviews_join_in_2"]')).not.toBeNull();
    expect(screen.getByTestId('wf.port.label.reviews_fork.branch_1')).toHaveTextContent('分支1');
  });

  it('canAddLine 允许合法分支连线，拒绝占用端口重复拉线、fork 直连 end/join 绕过与成环', () => {
    const { ctx, rejects } = mountEditor({ initialData: baseParallelJSON(), registries });
    const lm = ctx.document.linesManager;
    const get = (id: string) => ctx.document.getNode(id)!;

    const b1Out = getPort(ctx, 'fork', 'output', 'branch_1');
    const b2Out = getPort(ctx, 'fork', 'output', 'branch_2');
    const aIn = getPort(ctx, 'a', 'input');
    const jIn = getPort(ctx, 'j', 'input', 'in_1');
    const endIn = getPort(ctx, 'end', 'input');

    expect(freeLayoutIsDisabledPort(ctx, b1Out)).toBe(false);
    expect(freeLayoutIsDisabledPort(ctx, jIn)).toBe(false);

    expect(lm.canAddLine(b1Out, aIn)).toBe(true);
    expect(checkCanAddLine(lm, get, b1Out, aIn)).toBeUndefined();
    lm.createLine({ from: 'fork', to: 'a', fromPort: 'branch_1' });

    // 同一 fork 分支端口重复占用拒绝
    expect(lm.canAddLine(b1Out, getPort(ctx, 'b', 'input'))).toBe(false);
    expect(rejects.at(-1)?.reason).toContain('只能连一条线');

    // fork 直连 end / join 绕过并行分支拒绝
    const forkEndReason = checkCanAddLine(lm, get, b2Out, endIn);
    expect(forkEndReason).toContain('绕过并行汇合');
    const forkJoinReason = checkCanAddLine(lm, get, b2Out, jIn);
    expect(forkJoinReason).toContain('绕过并行分支');

    // 未占用的合法分支端口 isErrorLine 为 false
    expect(freeLayoutIsErrorLine(ctx, b2Out, getPort(ctx, 'b', 'input'), lm)).toBe(false);

    // 分支回连成环拒绝
    lm.createLine({ from: 'fork', to: 'b', fromPort: 'branch_2' });
    lm.createLine({ from: 'a', to: 'b' });
    const bOut = getPort(ctx, 'b', 'output');
    expect(checkCanAddLine(lm, get, bOut, aIn)).toContain('会形成环');
    // 分支直连 end 绕过汇合拒绝
    expect(checkCanAddLine(lm, get, bOut, endIn)).toContain('绕过并行汇合');
    expect(freeLayoutIsErrorLine(ctx, b2Out, endIn, lm)).toBe(true);
  });

  it('isErrorLine 对已存在的绕过汇合/跨 fork 并行线标红，canAddLine 拒绝新跨 fork 与绕过线', () => {
    const invalidDoc = baseParallelJSON();
    invalidDoc.edges = [
      { sourceNodeID: 'start', targetNodeID: 'fork' },
      { sourceNodeID: 'fork', targetNodeID: 'a', sourcePortID: 'branch_1' },
      { sourceNodeID: 'fork', targetNodeID: 'b', sourcePortID: 'branch_2' },
      { sourceNodeID: 'a', targetNodeID: 'j', targetPortID: 'in_1' },
      { sourceNodeID: 'b', targetNodeID: 'j', targetPortID: 'in_2' },
      { sourceNodeID: 'j', targetNodeID: 's' },
      { sourceNodeID: 's', targetNodeID: 'end' },
      { sourceNodeID: 'a', targetNodeID: 's' }, // 绕过 j 直连下游 s
      { sourceNodeID: 'start', targetNodeID: 'fork2' },
      { sourceNodeID: 'fork2', targetNodeID: 'c', sourcePortID: 'branch_1' },
      { sourceNodeID: 'c', targetNodeID: 'j', targetPortID: 'in_1' }, // 跨 fork 连入 j
    ];
    const { ctx } = mountEditor({ initialData: invalidDoc, registries });
    const lm = ctx.document.linesManager;
    const get = (id: string) => ctx.document.getNode(id)!;

    expect(checkCanAddLine(lm, get, getPort(ctx, 'b', 'output'), getPort(ctx, 's', 'input'))).toContain('绕过并行汇合');

    const aToSLine = lm.getAllLines().find(
      (l) => (l.from?.id ?? l.fromPort?.node.id) === 'a' && (l.to?.id ?? l.toPort?.node.id) === 's',
    );
    expect(aToSLine).toBeDefined();
    expect(isErrorLineEntity(aToSLine!, lm)).toBe(true);

    const cToJLine = lm.getAllLines().find(
      (l) => (l.from?.id ?? l.fromPort?.node.id) === 'c' && (l.to?.id ?? l.toPort?.node.id) === 'j',
    );
    expect(cToJLine).toBeDefined();
    expect(isErrorLineEntity(cToJLine!, lm)).toBe(true);
  });

  it('canAddLine 拒绝来自另一 fork 的分支连入已有 fork 分支的 join', () => {
    const cleanDoc = baseParallelJSON();
    cleanDoc.edges = [
      { sourceNodeID: 'start', targetNodeID: 'fork' },
      { sourceNodeID: 'fork', targetNodeID: 'a', sourcePortID: 'branch_1' },
      { sourceNodeID: 'a', targetNodeID: 'j', targetPortID: 'in_1' },
      { sourceNodeID: 'start', targetNodeID: 'fork2' },
      { sourceNodeID: 'fork2', targetNodeID: 'c', sourcePortID: 'branch_1' },
    ];
    const { ctx, rejects } = mountEditor({ initialData: cleanDoc, registries });
    const lm = ctx.document.linesManager;
    const cOut = getPort(ctx, 'c', 'output');
    const jIn2 = getPort(ctx, 'j', 'input', 'in_2');
    expect(lm.canAddLine(cOut, jIn2)).toBe(false);
    expect(rejects.at(-1)?.reason).toContain('同一个并行开始');
  });
});

