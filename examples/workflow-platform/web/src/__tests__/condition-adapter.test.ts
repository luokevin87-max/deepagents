import { describe, expect, it } from 'vitest';
import type { WorkflowIR } from '../types/workflow-ir';
import { CONDITION_INVOICE_IR } from '../templates/invoice';
import {
  canonicalLogicalIR,
  computeDominatorUpstream,
  computeUpstreamOptions,
  fromCanvasJSON,
  getConditionBranches,
  toCanvasJSON,
  updateConditionBranchesInIR,
} from '../workflow-adapter/adapter';

describe('票 13：条件 IR 往返、支配上游变量过滤与逻辑 hash', () => {
  it('条件模板 toCanvas/fromCanvas 往返完全保留 source_handle、branches 与输出结构', () => {
    const round = fromCanvasJSON(toCanvasJSON(CONDITION_INVOICE_IR), CONDITION_INVOICE_IR);
    expect(round).toEqual(CONDITION_INVOICE_IR);
    const condEdges = round.edges.filter((e) => e.source === 'amount_check');
    expect(condEdges.map((e) => e.source_handle).sort()).toEqual(['default', 'high']);
    expect(getConditionBranches(round.nodes.find((n) => n.id === 'amount_check')!)[0].handle).toBe('high');
  });

  it('支配上游集合排除互斥分支内节点，即使它在普通祖先链上', () => {
    const ir: WorkflowIR = {
      schema_version: '1.0',
      workflow_id: 'diamond_fe',
      title: '菱形测试',
      input_schema: { type: 'object', properties: { amount: { type: 'number' } } },
      output_schema: {},
      nodes: [
        { id: 'start', type: 'start', config: {} },
        { id: 'cond', type: 'condition', config: {} },
        {
          id: 'branch_a',
          type: 'assign',
          config: { title: '分支A' },
          output_schema: { type: 'object', properties: { a_out: { type: 'string' } } },
        },
        {
          id: 'branch_b',
          type: 'assign',
          config: { title: '分支B' },
          output_schema: { type: 'object', properties: { b_out: { type: 'string' } } },
        },
        { id: 'merge', type: 'assign', config: {} },
      ],
      edges: [
        { id: 'e1', source: 'start', target: 'cond' },
        { id: 'e2', source: 'cond', target: 'branch_a', source_handle: 'high' },
        { id: 'e3', source: 'cond', target: 'branch_b', source_handle: 'default' },
        { id: 'e4', source: 'branch_a', target: 'merge' },
        { id: 'e5', source: 'branch_b', target: 'merge' },
      ],
    };
    const domUp = computeDominatorUpstream(ir);
    expect(domUp.get('merge')).toEqual(new Set(['start', 'cond']));
    expect(domUp.get('branch_a')).toEqual(new Set(['start', 'cond']));
    expect(computeUpstreamOptions(ir, 'merge').map((o) => o.node_id)).toEqual(['start']);
  });

  it('条件模板 end 变量选择器只列支配上游字段（不列 summary/high_summary）', () => {
    const endOptions = computeUpstreamOptions(CONDITION_INVOICE_IR, 'end');
    const nodeIds = new Set(endOptions.map((o) => o.node_id));
    expect(nodeIds.has('summary')).toBe(false);
    expect(nodeIds.has('high_summary')).toBe(false);
    expect(nodeIds.has('extract_invoice')).toBe(true);
    expect(nodeIds.has('verify_invoice')).toBe(true);
    expect(endOptions.some((o) => o.node_id === 'amount_check' && o.field === 'branch')).toBe(true);
  });

  it('canonicalLogicalIR 忽略拖动坐标与数组顺序，但保留 branches 评估顺序语义', () => {
    const movedDoc = toCanvasJSON(CONDITION_INVOICE_IR);
    movedDoc.nodes = movedDoc.nodes.map((n) => ({
      ...n,
      meta: { ...(n.meta ?? {}), position: { x: (n.meta?.position?.x ?? 0) + 500, y: 1234 } },
    }));
    movedDoc.nodes.reverse();
    movedDoc.edges?.reverse();
    const movedIr = fromCanvasJSON(movedDoc, CONDITION_INVOICE_IR);
    expect(canonicalLogicalIR(movedIr)).toBe(canonicalLogicalIR(CONDITION_INVOICE_IR));

    const twoBranches = updateConditionBranchesInIR(CONDITION_INVOICE_IR, 'amount_check', [
      {
        handle: 'high',
        conditions: [
          { left: { type: 'ref', content: ['extract_invoice', 'amount'] }, op: 'gte', right: { type: 'constant', content: 50000 } },
        ],
      },
      {
        handle: 'low',
        conditions: [
          { left: { type: 'ref', content: ['extract_invoice', 'amount'] }, op: 'lt', right: { type: 'constant', content: 50000 } },
        ],
      },
    ]);
    const swapped = updateConditionBranchesInIR(CONDITION_INVOICE_IR, 'amount_check', [
      ...getConditionBranches(twoBranches.nodes.find((n) => n.id === 'amount_check')!).slice().reverse(),
    ]);
    expect(canonicalLogicalIR(twoBranches)).not.toBe(canonicalLogicalIR(swapped));

    const thresholdChanged = JSON.parse(JSON.stringify(twoBranches)) as WorkflowIR;
    const cond = thresholdChanged.nodes.find((n) => n.id === 'amount_check')!;
    ((cond.config.branches as Array<Record<string, unknown>>)[0].conditions as Array<Record<string, unknown>>)[0].right = {
      type: 'constant',
      content: 88888,
    };
    expect(canonicalLogicalIR(thresholdChanged)).not.toBe(canonicalLogicalIR(twoBranches));
  });
});
