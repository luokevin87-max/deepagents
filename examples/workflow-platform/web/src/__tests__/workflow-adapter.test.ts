import { describe, expect, it } from 'vitest';
import {
  canonicalLogicalIR,
  computeUpstreamOptions,
  fromCanvasJSON,
  getNodeBindings,
  parseConstantInput,
  toCanvasJSON,
  updateBindingInIR,
} from '../workflow-adapter/adapter';
import { INVOICE_IR } from '../templates/invoice';

describe('Workflow IR ↔ FlowGram adapter (纯函数)', () => {
  it('模板 IR 往返完全保留节点 config、IFlowValue、边与坐标', () => {
    const canvas = toCanvasJSON(INVOICE_IR);
    expect(canvas.nodes.map((n) => n.id)).toEqual([
      'start',
      'extract_invoice',
      'verify_invoice',
      'summary',
      'end',
    ]);
    const roundTripped = fromCanvasJSON(canvas, INVOICE_IR);
    expect(roundTripped).toEqual(INVOICE_IR);
  });

  it('拖动位置只改 ui.positions，不改变逻辑规范化结果', () => {
    const doc = toCanvasJSON(INVOICE_IR);
    const movedNode = doc.nodes.find((n) => n.id === 'verify_invoice');
    if (!movedNode) {
      throw new Error('verify_invoice missing');
    }
    movedNode.meta = { ...(movedNode.meta ?? {}), position: { x: 999, y: 456 } };
    const afterMove = fromCanvasJSON(doc, INVOICE_IR);
    expect(afterMove.ui?.positions?.verify_invoice).toEqual({ x: 999, y: 456 });
    expect(canonicalLogicalIR(afterMove)).toBe(canonicalLogicalIR(INVOICE_IR));
  });

  it('编辑输入映射不可变更新并保持 ref/constant/template 结构', () => {
    const next = updateBindingInIR(INVOICE_IR, 'verify_invoice', 'amount', {
      type: 'constant',
      content: 888,
    });
    expect(INVOICE_IR.nodes[2].config.inputs).not.toEqual(next.nodes[2].config.inputs);
    const bindings = getNodeBindings(next.nodes[2]);
    expect(bindings.amount).toEqual({ type: 'constant', content: 888 });
    expect(bindings.invoice_no).toEqual({
      type: 'ref',
      content: ['extract_invoice', 'invoice_no'],
    });
    expect(canonicalLogicalIR(next)).not.toBe(canonicalLogicalIR(INVOICE_IR));
  });

  it('上游变量候选只列祖先节点字段，常量输入解析类型', () => {
    const extractOptions = computeUpstreamOptions(INVOICE_IR, 'extract_invoice');
    expect(extractOptions.every((o) => o.node_id === 'start')).toBe(true);
    expect(extractOptions.map((o) => o.field)).toEqual(['invoice_no', 'amount', 'seller']);

    const verifyOptions = computeUpstreamOptions(INVOICE_IR, 'verify_invoice');
    expect(verifyOptions.some((o) => o.node_id === 'summary')).toBe(false);
    expect(verifyOptions.some((o) => o.node_id === 'end')).toBe(false);
    expect(verifyOptions.some((o) => o.node_id === 'extract_invoice' && o.field === 'invoice_no')).toBe(true);

    expect(parseConstantInput('42')).toBe(42);
    expect(parseConstantInput('true')).toBe(true);
    expect(parseConstantInput('{"a":1}')).toEqual({ a: 1 });
    expect(parseConstantInput('普通文本')).toBe('普通文本');
  });
});
