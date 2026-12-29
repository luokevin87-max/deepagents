import { describe, expect, it } from 'vitest';
import { screen } from '@testing-library/react';
import { getPortEntityIdByNodeId } from '@flowgram.ai/free-layout-editor';
import type { WorkflowNodeRegistry, WorkflowPortEntity } from '@flowgram.ai/free-layout-editor';
import { checkCanAddLine, freeLayoutIsDisabledPort, freeLayoutIsErrorLine } from '../cycle-guard';
import { nodeRegistries, taskFormMeta } from '../nodes';
import { CONDITION_INVOICE_IR } from '../templates/invoice';
import { toCanvasJSON } from '../workflow-adapter/adapter';
import { mountEditor } from './harness';

function fakePort(nodeId: string, portType: 'input' | 'output', portID: string): WorkflowPortEntity {
  return { id: `fake_${nodeId}_${portType}_${portID}`, portID, portType } as unknown as WorkflowPortEntity;
}

describe('票 13：condition 多端口节点与防环/端口守卫', () => {
  it('condition 节点渲染 high/low/default 命名输出端口及中文标签', () => {
    mountEditor({ initialData: toCanvasJSON(CONDITION_INVOICE_IR) });
    for (const handle of ['high', 'low', 'default']) {
      const el = document.querySelector(
        `[data-port-entity-id="port_output_amount_check_${handle}"]`,
      );
      expect(el).not.toBeNull();
      expect(el).toHaveAttribute('data-port-entity-type', 'output');
    }
    expect(screen.getByTestId('wf.port.label.amount_check.high')).toHaveTextContent('大额分支');
    expect(screen.getByTestId('wf.port.label.amount_check.low')).toHaveTextContent('小额分支');
    expect(screen.getByTestId('wf.port.label.amount_check.default')).toHaveTextContent('其他情况');
  });

  it('canAddLine 拒绝重复占用分支端口、回边成环，并给出中文原因', () => {
    const { ctx, rejects } = mountEditor({ initialData: toCanvasJSON(CONDITION_INVOICE_IR) });
    const lm = ctx.document.linesManager;
    const portHigh = lm.getPortById(getPortEntityIdByNodeId('amount_check', 'output', 'high'))!;
    const portEndIn = lm.getPortById(getPortEntityIdByNodeId('end', 'input'))!;
    expect(lm.canAddLine(portHigh, portEndIn)).toBe(false);
    expect(rejects.at(-1)?.reason).toContain('只能连一条线');

    // 已连接 default 端口改连其他下游也拒绝
    const portDefault = lm.getPortById(getPortEntityIdByNodeId('amount_check', 'output', 'default'))!;
    const portHighSummaryIn = lm.getPortById(getPortEntityIdByNodeId('high_summary', 'input'))!;
    expect(lm.canAddLine(portDefault, portHighSummaryIn)).toBe(false);
    expect(rejects.at(-1)?.reason).toContain('只能连一条线');

    // 从下游汇总节点连回 condition 节点形成回边
    const portHighSummaryOut = lm.getPortById(getPortEntityIdByNodeId('high_summary', 'output'))!;
    const portCondIn = lm.getPortById(getPortEntityIdByNodeId('amount_check', 'input'))!;
    expect(lm.canAddLine(portHighSummaryOut, portCondIn)).toBe(false);
    expect(rejects.at(-1)?.reason).toContain('会形成环');
  });

  it('守卫拒绝绕过路由端口、端口方向非法、start 入边、end 出边与非法并行连接', () => {
    const extraRegistries: WorkflowNodeRegistry[] = [
      {
        type: 'parallel_fork',
        meta: { title: '并行开始', defaultPorts: [{ type: 'input' }, { type: 'output', portID: 'b1' }] },
        formMeta: taskFormMeta,
      },
    ];
    const doc = toCanvasJSON(CONDITION_INVOICE_IR);
    doc.nodes.push({ id: 'pf', type: 'parallel_fork', meta: { position: { x: 10, y: 10 } }, data: {} });
    const { ctx } = mountEditor({ initialData: doc, registries: [...nodeRegistries, ...extraRegistries] });
    const lm = ctx.document.linesManager;
    const condNode = ctx.document.getNode('amount_check')!;
    const startNode = ctx.document.getNode('start')!;
    const endNode = ctx.document.getNode('end')!;
    const pfNode = ctx.document.getNode('pf')!;
    const normalOut = lm.getPortById(getPortEntityIdByNodeId('verify_invoice', 'output'))!;
    const condIn = lm.getPortById(getPortEntityIdByNodeId('amount_check', 'input'))!;
    const highSummaryIn = lm.getPortById(getPortEntityIdByNodeId('high_summary', 'input'))!;

    const getNode = (id: string) => ctx.document.getNode(id);
    const bypassReason = checkCanAddLine(
      lm,
      getNode,
      { ...fakePort(condNode.id, 'output', ''), node: condNode } as WorkflowPortEntity,
      highSummaryIn,
    );
    expect(bypassReason).toContain('绕过端口');
    expect(bypassReason).toContain('命名输出端口');

    const dirReason = checkCanAddLine(
      lm,
      getNode,
      { ...fakePort(condNode.id, 'input', ''), node: condNode } as WorkflowPortEntity,
      { ...fakePort(pfNode.id, 'input', ''), node: pfNode } as WorkflowPortEntity,
    );
    expect(dirReason).toContain('端口方向非法');

    const startInReason = checkCanAddLine(
      lm,
      getNode,
      normalOut,
      { ...fakePort(startNode.id, 'input', ''), node: startNode } as WorkflowPortEntity,
    );
    expect(startInReason).toContain('开始节点');

    const endOutReason = checkCanAddLine(
      lm,
      getNode,
      { ...fakePort(endNode.id, 'output', ''), node: endNode } as WorkflowPortEntity,
      condIn,
    );
    expect(endOutReason).toContain('结束节点');

    const pfBranchOut = { ...fakePort(pfNode.id, 'output', 'b1'), node: pfNode } as WorkflowPortEntity;
    const portEndIn = lm.getPortById(getPortEntityIdByNodeId('end', 'input'))!;
    const parallelBypassReason = checkCanAddLine(lm, getNode, pfBranchOut, portEndIn);
    expect(parallelBypassReason).toContain('并行');
    expect(parallelBypassReason).toContain('绕过并行汇合');
    // 合法并行分支连线放行,绕过汇合直连 end 标红
    expect(checkCanAddLine(lm, getNode, pfBranchOut, condIn)).toBeUndefined();
    expect(freeLayoutIsErrorLine(ctx, pfBranchOut, portEndIn, lm)).toBe(true);
    expect(freeLayoutIsErrorLine(ctx, pfBranchOut, condIn, lm)).toBe(false);

    // isErrorLine 对路由节点绕过端口的连线标红，对正常连线不标红
    expect(
      freeLayoutIsErrorLine(
        ctx,
        { ...fakePort(condNode.id, 'output', ''), node: condNode } as WorkflowPortEntity,
        condIn,
        lm,
      ),
    ).toBe(true);
    const portHigh = lm.getPortById(getPortEntityIdByNodeId('amount_check', 'output', 'high'))!;
    const portHighSummaryIn = lm.getPortById(getPortEntityIdByNodeId('high_summary', 'input'))!;
    expect(freeLayoutIsErrorLine(ctx, portHigh, portHighSummaryIn, lm)).toBe(false);

    // isDisabledPort 对并行命名端口开放、普通 agent 输入端口不禁用
    expect(freeLayoutIsDisabledPort(ctx, pfBranchOut)).toBe(false);
    const verifyIn = lm.getPortById(getPortEntityIdByNodeId('verify_invoice', 'input'))!;
    expect(freeLayoutIsDisabledPort(ctx, verifyIn)).toBe(false);
  });
});
