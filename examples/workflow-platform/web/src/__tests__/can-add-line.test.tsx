import { describe, expect, it } from 'vitest';
import { getPortEntityIdByNodeId } from '@flowgram.ai/free-layout-editor';
import type {
  FreeLayoutPluginContext,
  WorkflowNodeRegistry,
  WorkflowPortEntity,
} from '@flowgram.ai/free-layout-editor';
import { checkCanAddLine } from '../cycle-guard';
import { taskFormMeta } from '../nodes';
import { mountEditor } from './harness';

/** 三个标题互不相同的节点，让中文拒绝原因可精确断言。 */
const labeledRegistries: WorkflowNodeRegistry[] = [
  { type: 'task-a', meta: { title: '节点甲' }, formMeta: taskFormMeta },
  { type: 'task-b', meta: { title: '节点乙' }, formMeta: taskFormMeta },
  { type: 'task-c', meta: { title: '节点丙' }, formMeta: taskFormMeta },
];

/** 初始只有 A→B 一条边，C 尚未接入。 */
const chainJSON = {
  nodes: [
    { id: 'A', type: 'task-a', meta: { position: { x: 0, y: 0 } }, data: {} },
    { id: 'B', type: 'task-b', meta: { position: { x: 200, y: 0 } }, data: {} },
    { id: 'C', type: 'task-c', meta: { position: { x: 400, y: 0 } }, data: {} },
  ],
  edges: [{ sourceNodeID: 'A', targetNodeID: 'B' }],
};

function getPort(
  ctx: FreeLayoutPluginContext,
  nodeId: string,
  portType: 'input' | 'output',
): WorkflowPortEntity {
  const port = ctx.document.linesManager.getPortById(
    getPortEntityIdByNodeId(nodeId, portType),
  );
  if (!port) {
    throw new Error(`未找到端口：${nodeId} ${portType}`);
  }
  return port;
}

describe('Day-0 报告1：canAddLine 拒绝成环并给中文原因', () => {
  it('链式扩展 A→B→C 允许，且不记录拒绝原因', () => {
    const { ctx, rejects } = mountEditor({
      initialData: chainJSON,
      registries: labeledRegistries,
    });
    const linesManager = ctx.document.linesManager;
    expect(linesManager.canAddLine(getPort(ctx, 'B', 'output'), getPort(ctx, 'C', 'input'))).toBe(true);
    expect(rejects).toHaveLength(0);

    // 真实连上 B→C，形成 A→B→C
    linesManager.createLine({ from: 'B', to: 'C' });
    expect(linesManager.getAllLines()).toHaveLength(2);
  });

  it('C→A 与 B→A 被拒，回调携带中文成环原因', () => {
    const { ctx, rejects } = mountEditor({
      initialData: chainJSON,
      registries: labeledRegistries,
    });
    const linesManager = ctx.document.linesManager;
    linesManager.createLine({ from: 'B', to: 'C' });

    expect(linesManager.canAddLine(getPort(ctx, 'C', 'output'), getPort(ctx, 'A', 'input'))).toBe(false);
    const cycleReason = rejects.at(-1)?.reason ?? '';
    expect(cycleReason).toContain('会形成环');
    expect(cycleReason).toContain('节点甲');
    expect(cycleReason).toContain('节点丙');

    expect(linesManager.canAddLine(getPort(ctx, 'B', 'output'), getPort(ctx, 'A', 'input'))).toBe(false);
    expect(rejects.at(-1)?.reason).toContain('会形成环');
  });

  it('A→A 自环被拒；SDK 在回调前短路，直接用守卫函数取中文原因', () => {
    const { ctx, rejects } = mountEditor({
      initialData: chainJSON,
      registries: labeledRegistries,
    });
    const linesManager = ctx.document.linesManager;

    // SDK 内置规则：同一节点的端口互连直接返回 false，不经过业务回调
    expect(linesManager.canAddLine(getPort(ctx, 'A', 'output'), getPort(ctx, 'A', 'input'))).toBe(false);
    expect(rejects).toHaveLength(0);

    // 守卫函数本身对自环给出中文原因（App 可经 onDragLineEnd 等入口复用）
    const reason = checkCanAddLine(
      linesManager,
      (id) => ctx.document.getNode(id),
      getPort(ctx, 'A', 'output'),
      getPort(ctx, 'A', 'input'),
    );
    expect(reason).toContain('自身');
    expect(reason).toContain('节点甲');
  });
});
