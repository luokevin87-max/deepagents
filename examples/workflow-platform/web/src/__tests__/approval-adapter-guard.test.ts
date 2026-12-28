import { getPortEntityIdByNodeId } from '@flowgram.ai/free-layout-editor';
import { describe, expect, it } from 'vitest';
import {
  checkCanAddLine,
  freeLayoutIsDisabledPort,
  freeLayoutIsErrorLine,
} from '../cycle-guard';
import { APPROVAL_OUTPUT_HANDLES } from '../nodes';
import { INVOICE_APPROVAL_IR } from '../templates/invoice';
import {
  canonicalLogicalIR,
  computeUpstreamOptions,
  fromCanvasJSON,
  toCanvasJSON,
} from '../workflow-adapter/adapter';
import { mountEditor } from './harness';

describe('票 14：approval IR 双向转换与双端口防呆守卫', () => {
  it('approval 双 handle、config、payload_fields 在 adapter round-trip 后完全一致，坐标变化不改逻辑结构', () => {
    expect(APPROVAL_OUTPUT_HANDLES).toEqual(['approve', 'reject']);
    const canvas = toCanvasJSON(INVOICE_APPROVAL_IR);
    const back = fromCanvasJSON(canvas, INVOICE_APPROVAL_IR);
    expect(canonicalLogicalIR(back)).toBe(canonicalLogicalIR(INVOICE_APPROVAL_IR));

    const approveEdges = back.edges.filter((e) => e.source === 'finance_approval' && e.source_handle === 'approve');
    const rejectEdges = back.edges.filter((e) => e.source === 'finance_approval' && e.source_handle === 'reject');
    expect(approveEdges).toHaveLength(1);
    expect(rejectEdges).toHaveLength(1);

    for (const node of canvas.nodes) {
      node.meta!.position = { x: (node.meta?.position?.x ?? 0) + 37, y: 999 };
    }
    const moved = fromCanvasJSON(canvas, INVOICE_APPROVAL_IR);
    expect(canonicalLogicalIR(moved)).toBe(canonicalLogicalIR(INVOICE_APPROVAL_IR));
    expect(moved.ui?.positions?.finance_approval?.y).toBe(999);
  });

  it('computeUpstreamOptions 只列审批节点支配上游字段，排除互斥分支后续汇总', () => {
    const options = computeUpstreamOptions(INVOICE_APPROVAL_IR, 'finance_approval');
    const sources = new Set(options.map((o) => o.node_id));
    expect(sources.has('extract_invoice')).toBe(true);
    expect(sources.has('verify_invoice')).toBe(true);
    expect(sources.has('approved_summary')).toBe(false);
    expect(sources.has('rejected_summary')).toBe(false);
    expect(sources.has('auto_summary')).toBe(false);
  });

  it('canAddLine 拒绝重复占用 approve、reject 连回上游成环与非命名端口出线，合法双分支放行', () => {
    const baseDoc = toCanvasJSON(INVOICE_APPROVAL_IR);
    baseDoc.edges = (baseDoc.edges ?? []).filter((e) => e.sourcePortID !== 'reject');
    const { ctx, rejects } = mountEditor({ initialData: baseDoc });
    const lm = ctx.document.linesManager;
    const approveOut = lm.getPortById(getPortEntityIdByNodeId('finance_approval', 'output', 'approve'))!;
    const rejectOut = lm.getPortById(getPortEntityIdByNodeId('finance_approval', 'output', 'reject'))!;
    const verifyIn = lm.getPortById(getPortEntityIdByNodeId('verify_invoice', 'input'))!;
    const autoIn = lm.getPortById(getPortEntityIdByNodeId('auto_summary', 'input'))!;

    // approve 已被模板连线占用，再拉一条线被拒绝，且端口本身不能被 isDisabledPort 提前禁用。
    expect(freeLayoutIsDisabledPort(ctx, approveOut)).toBe(false);
    expect(lm.canAddLine(approveOut, autoIn)).toBe(false);
    expect(rejects.at(-1)?.reason).toContain('只能连一条');
    expect(freeLayoutIsErrorLine(ctx, approveOut, autoIn, lm)).toBe(false);

    // reject 连回上游 verify_invoice 形成环，返回明确驳回线中文原因。
    expect(lm.canAddLine(rejectOut, verifyIn)).toBe(false);
    expect(rejects.at(-1)?.reason).toContain('驳回');
    expect(rejects.at(-1)?.reason).toContain('会形成环');

    // 守卫函数层面的命名端口校验与合法双分支放行。
    const approvalNode = ctx.document.getNode('finance_approval')!;
    const namedReason = checkCanAddLine(lm, (id) => ctx.document.getNode(id), approveOut, verifyIn);
    expect(namedReason).toContain('已经连接了下游');

    const clean = mountEditor({
      initialData: {
        nodes: [
          { id: 'start', type: 'start', meta: { position: { x: 0, y: 0 } }, data: { title: '开始' } },
          {
            id: 'ap',
            type: 'approval',
            meta: { position: { x: 200, y: 0 } },
            data: { title: '审批', approver_role: 'finance_lead', payload_fields: [] },
          },
          { id: 'end_a', type: 'end', meta: { position: { x: 420, y: 0 } }, data: { title: '结束A' } },
          { id: 'end_b', type: 'end', meta: { position: { x: 420, y: 180 } }, data: { title: '结束B' } },
        ],
        edges: [{ sourceNodeID: 'start', targetNodeID: 'ap' }],
      },
    });
    const cleanLm = clean.ctx.document.linesManager;
    const apApprove = cleanLm.getPortById(getPortEntityIdByNodeId('ap', 'output', 'approve'))!;
    const apReject = cleanLm.getPortById(getPortEntityIdByNodeId('ap', 'output', 'reject'))!;
    const endAIn = cleanLm.getPortById(getPortEntityIdByNodeId('end_a', 'input'))!;
    const endBIn = cleanLm.getPortById(getPortEntityIdByNodeId('end_b', 'input'))!;
    expect(cleanLm.canAddLine(apApprove, endAIn)).toBe(true);
    cleanLm.createLine({ from: 'ap', to: 'end_a', fromPort: 'approve' });
    expect(cleanLm.canAddLine(apReject, endBIn)).toBe(true);
    expect(checkCanAddLine(cleanLm, (id) => clean.ctx.document.getNode(id), apReject, endBIn)).toBeUndefined();
    expect(approvalNode.id).toBe('finance_approval');
  });
});
