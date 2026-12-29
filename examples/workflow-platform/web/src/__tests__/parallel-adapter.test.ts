import { describe, expect, it } from 'vitest';
import { PARALLEL_INVOICE_IR } from '../templates/invoice';
import { discoverParallelRegionsFromIR } from '../parallel-topology';
import type { WorkflowIR } from '../types/workflow-ir';
import {
  canonicalLogicalIR,
  cloneJson,
  computeUpstreamOptions,
  fromCanvasJSON,
  toCanvasJSON,
} from '../workflow-adapter/adapter';

describe('票 15：并行 fork/join IR 双向转换与变量作用域', () => {
  it('parallel_fork/join 端口 handle、target_handle、config 与 limits round-trip 不丢失，移动坐标不改逻辑结构', () => {
    const base = cloneJson(PARALLEL_INVOICE_IR);
    const canvas = toCanvasJSON(base);

    const forkEdges = canvas.edges.filter((e) => e.sourceNodeID === 'reviews_fork');
    expect(forkEdges.map((e) => e.sourcePortID).sort()).toEqual(['branch_1', 'branch_2']);
    const joinEdges = canvas.edges.filter((e) => e.targetNodeID === 'reviews_join');
    expect(joinEdges.map((e) => (e as { targetPortID?: string }).targetPortID).sort()).toEqual(['in_1', 'in_2']);

    const back = fromCanvasJSON(canvas, base);
    expect(canonicalLogicalIR(back)).toBe(canonicalLogicalIR(base));
    expect(back).toEqual(base);
    expect(back.limits).toEqual(base.limits);

    for (const node of canvas.nodes) {
      node.meta = { position: { x: (node.meta?.position?.x ?? 0) + 150, y: 777 } };
    }
    const moved = fromCanvasJSON(canvas, base);
    expect(moved.ui?.positions?.reviews_fork).not.toEqual(base.ui?.positions?.reviews_fork);
    expect(canonicalLogicalIR(moved)).toBe(canonicalLogicalIR(base));
  });

  it('B3：未汇聚分支内部节点变量选择器排除兄弟分支与汇合下游，汇合后可引用分支产出', () => {
    const branchOpts = computeUpstreamOptions(PARALLEL_INVOICE_IR, 'tax_review');
    const branchSources = new Set(branchOpts.map((o) => o.node_id));
    expect(branchSources.has('start')).toBe(true);
    expect(branchSources.has('extract_invoice')).toBe(true);
    expect(branchSources.has('budget_review')).toBe(false);
    expect(branchSources.has('reviews_join')).toBe(false);
    expect(branchSources.has('summary')).toBe(false);
    expect(branchSources.has('end')).toBe(false);
    expect(branchOpts.every((o) => o.label.includes('.'))).toBe(true);

    const budgetOpts = computeUpstreamOptions(PARALLEL_INVOICE_IR, 'budget_review');
    expect(budgetOpts.some((o) => o.node_id === 'tax_review')).toBe(false);

    const summaryOpts = computeUpstreamOptions(PARALLEL_INVOICE_IR, 'summary');
    const summarySources = new Set(summaryOpts.map((o) => o.node_id));
    expect(summarySources.has('tax_review')).toBe(true);
    expect(summarySources.has('budget_review')).toBe(true);
    expect(summarySources.has('start')).toBe(true);

    // 添加汇合后的未来下游节点，验证 summary 的变量目录不包含未来节点字段
    const withFuture: WorkflowIR = cloneJson(PARALLEL_INVOICE_IR);
    withFuture.nodes.push({
      id: 'future_node',
      type: 'assign',
      config: { title: '后续节点', values: { future_field: { type: 'constant', content: 1 } } },
      output_schema: { type: 'object', properties: { future_field: { type: 'integer' } } },
    });
    withFuture.edges.push({ id: 'future_edge', source: 'end', target: 'future_node' });
    const futureSummarySources = new Set(
      computeUpstreamOptions(withFuture, 'summary').map((o) => o.node_id),
    );
    expect(futureSummarySources.has('future_node')).toBe(false);
    expect(futureSummarySources.has('end')).toBe(false);
  });

  it('发现的分支区域 guaranteed 集合包含必经分支尾且排除互斥内部条件分支', () => {
    const ir = cloneJson(PARALLEL_INVOICE_IR);
    const regions = discoverParallelRegionsFromIR(ir);
    expect(regions).toHaveLength(1);
    expect(regions[0].forkId).toBe('reviews_fork');
    expect(regions[0].joinId).toBe('reviews_join');
    expect(regions[0].regionNodes.has('tax_review')).toBe(true);
    expect(regions[0].guaranteed.has('tax_review')).toBe(true);
    expect(regions[0].guaranteed.has('budget_review')).toBe(true);
  });
});
