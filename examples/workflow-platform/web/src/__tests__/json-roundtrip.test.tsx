import { describe, expect, it } from 'vitest';
import type { WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { mountEditor, reloadJSON } from './harness';

/** 含 sourcePortID 的多端口边：审批节点 approve/reject 两个输出端口各连一条边。 */
const multiPortJSON: WorkflowJSON = {
  nodes: [
    {
      id: 'approval-1',
      type: 'approval',
      meta: { position: { x: 0, y: 0 } },
      data: { role: 'manager', comment: '同意' },
    },
    {
      id: 'task-1',
      type: 'task',
      meta: { position: { x: 320, y: 0 } },
      data: {},
    },
    {
      id: 'task-2',
      type: 'task',
      meta: { position: { x: 320, y: 160 } },
      data: {},
    },
  ],
  edges: [
    {
      sourceNodeID: 'approval-1',
      targetNodeID: 'task-1',
      sourcePortID: 'approve',
    },
    {
      sourceNodeID: 'approval-1',
      targetNodeID: 'task-2',
      sourcePortID: 'reject',
    },
  ],
};

describe('Day-0 报告1：toJSON / fromJSON 往返不丢数据', () => {
  it('含 sourcePortID 的多端口边加载后 toJSON 保留端口信息', () => {
    const { ctx } = mountEditor({ initialData: multiPortJSON });
    const json = ctx.document.toJSON();
    const approveEdge = json.edges.find((edge) => edge.sourcePortID === 'approve');
    const rejectEdge = json.edges.find((edge) => edge.sourcePortID === 'reject');
    expect(approveEdge).toMatchObject({
      sourceNodeID: 'approval-1',
      targetNodeID: 'task-1',
    });
    expect(rejectEdge).toMatchObject({
      sourceNodeID: 'approval-1',
      targetNodeID: 'task-2',
    });
  });

  it('toJSON → ctx.operation.fromJSON → 再 toJSON，节点与边关键字段不变', async () => {
    const { ctx } = mountEditor({ initialData: multiPortJSON });
    const first = ctx.document.toJSON();
    await reloadJSON(ctx, first);
    const second = ctx.document.toJSON();

    // 节点 id/type/data 不丢不变
    expect(second.nodes).toHaveLength(3);
    const approval = second.nodes.find((node) => node.id === 'approval-1');
    expect(approval?.type).toBe('approval');
    expect(approval?.data).toMatchObject({ role: 'manager', comment: '同意' });
    expect(second.nodes.map((node) => node.id).sort()).toEqual([
      'approval-1',
      'task-1',
      'task-2',
    ]);

    // 边 sourceNodeID/targetNodeID/sourcePortID 不丢不变
    expect(second.edges).toHaveLength(first.edges.length);
    for (const edge of first.edges) {
      const matched = second.edges.find(
        (candidate) =>
          candidate.sourceNodeID === edge.sourceNodeID &&
          candidate.targetNodeID === edge.targetNodeID &&
          candidate.sourcePortID === edge.sourcePortID,
      );
      expect(matched).toBeDefined();
    }
    expect(second.edges.some((edge) => edge.sourcePortID === 'approve')).toBe(true);
    expect(second.edges.some((edge) => edge.sourcePortID === 'reject')).toBe(true);
  });
});
