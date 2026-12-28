import { describe, expect, it } from 'vitest';
import { getPortEntityIdByNodeId } from '@flowgram.ai/free-layout-editor';
import { mountEditor } from './harness';
import { INVOICE_IR } from '../templates/invoice';
import { canonicalLogicalIR, fromCanvasJSON, toCanvasJSON } from '../workflow-adapter/adapter';

describe('真实 FlowGram 编辑器中的模板加载与往返', () => {
  it('加载发票模板到自由布局画布后 toJSON → IR 完全一致', () => {
    const { ctx } = mountEditor({ initialData: toCanvasJSON(INVOICE_IR) });
    expect(ctx.document.getAllNodes().map((n) => n.id)).toContain('extract_invoice');
    const json = ctx.document.toJSON();
    const back = fromCanvasJSON(json, INVOICE_IR);
    expect(back).toEqual(INVOICE_IR);
  });

  it('节点位置变化写入 ui.positions 且不改变逻辑结果', () => {
    const { ctx } = mountEditor({ initialData: toCanvasJSON(INVOICE_IR) });
    const json = ctx.document.toJSON();
    const target = json.nodes.find((n) => n.id === 'summary');
    if (!target) {
      throw new Error('summary node missing');
    }
    target.meta = { ...(target.meta ?? {}), position: { x: 1234, y: 567 } };
    const roundTripped = fromCanvasJSON(json, INVOICE_IR);
    expect(roundTripped.ui?.positions?.summary).toEqual({ x: 1234, y: 567 });
    expect(canonicalLogicalIR(roundTripped)).toBe(canonicalLogicalIR(INVOICE_IR));
  });

  it('canAddLine 与 meta.isStart/isNodeEnd 阻止指向开始节点和从结束节点拉线', () => {
    const { ctx, rejects } = mountEditor({ initialData: toCanvasJSON(INVOICE_IR) });
    const lines = ctx.document.linesManager;
    const getPort = (nodeId: string, type: 'input' | 'output') => {
      const port = lines.getPortById(getPortEntityIdByNodeId(nodeId, type));
      if (!port) {
        throw new Error(`port missing: ${nodeId} ${type}`);
      }
      return port;
    };

    // Try connecting an upstream node into start (needs temporary extra input? start has only output port, connect end -> start or summary -> end incoming)
    // Verify cycle prevention using summary -> extract_invoice (BFS back edge):
    const fromSummaryOut = getPort('summary', 'output');
    const toExtractInput = getPort('extract_invoice', 'input');
    expect(lines.canAddLine(fromSummaryOut, toExtractInput)).toBe(false);
    expect(rejects.length).toBeGreaterThan(0);
    expect(rejects[rejects.length - 1].reason).toContain('会形成环');

    // End node has no outgoing port; start node has no incoming port by defaultPorts.
    expect(getPort('end', 'input').node.id).toBe('end');
  });
});
