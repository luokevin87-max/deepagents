import { describe, expect, it } from 'vitest';
import { screen } from '@testing-library/react';
import type { WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { mountEditor } from './harness';

const sampleJSON: WorkflowJSON = {
  nodes: [
    {
      id: 'approval-1',
      type: 'approval',
      meta: { position: { x: 0, y: 0 } },
      data: { role: 'manager', comment: '示例审批' },
    },
    {
      id: 'task-1',
      type: 'task',
      meta: { position: { x: 320, y: 0 } },
      data: {},
    },
  ],
  edges: [],
};

function portEntityId(nodeId: string, portType: string, portID: string): string {
  return `port_${portType}_${nodeId}_${portID}`;
}

describe('Day-0 报告1：不引 Semi UI 渲染自定义多输出端口节点', () => {
  it('jsdom 中真实挂载编辑器，渲染中文节点标题', () => {
    mountEditor({ initialData: sampleJSON });
    expect(screen.getByTestId('wf.node.title.approval-1')).toHaveTextContent('审批节点');
    expect(screen.getByTestId('wf.node.title.task-1')).toHaveTextContent('任务节点');
  });

  it('审批节点渲染 approve/reject 两个命名输出端口', () => {
    mountEditor({ initialData: sampleJSON });
    const approvePort = document.querySelector(
      `[data-port-entity-id="${portEntityId('approval-1', 'output', 'approve')}"]`,
    );
    const rejectPort = document.querySelector(
      `[data-port-entity-id="${portEntityId('approval-1', 'output', 'reject')}"]`,
    );
    expect(approvePort).not.toBeNull();
    expect(rejectPort).not.toBeNull();
    expect(approvePort).toHaveAttribute('data-port-entity-type', 'output');
    expect(rejectPort).toHaveAttribute('data-port-entity-type', 'output');
    expect(approvePort).toHaveAttribute('data-testid', 'sdk.workflow.canvas.node.port');
  });

  it('命名输出端口渲染中文标签（通过/驳回）', () => {
    mountEditor({ initialData: sampleJSON });
    expect(screen.getByTestId('wf.port.label.approval-1.approve')).toHaveTextContent('通过');
    expect(screen.getByTestId('wf.port.label.approval-1.reject')).toHaveTextContent('驳回');
  });

  it('渲染路径不含 Semi UI：DOM 中无 semi- 类名', () => {
    mountEditor({ initialData: sampleJSON });
    const semiElements = document.querySelectorAll('[class*="semi-"]');
    expect(semiElements).toHaveLength(0);
  });
});
