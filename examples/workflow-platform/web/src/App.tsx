import { useMemo, useState } from 'react';
import { FreeLayoutEditor } from '@flowgram.ai/free-layout-editor';
import type { WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { createCycleGuardCanAddLine } from './cycle-guard';
import type { LineRejectInfo } from './cycle-guard';
import { nodeRegistries, RenderDefaultNode } from './nodes';
import './styles.css';

/** 骨架示例数据：一个审批节点（通过端口）连一个任务节点。 */
const initialData: WorkflowJSON = {
  nodes: [
    {
      id: 'approval-1',
      type: 'approval',
      meta: { position: { x: 80, y: 120 } },
      data: { role: 'manager', comment: '示例审批' },
    },
    {
      id: 'task-1',
      type: 'task',
      meta: { position: { x: 420, y: 120 } },
      data: {},
    },
  ],
  edges: [
    {
      sourceNodeID: 'approval-1',
      targetNodeID: 'task-1',
      sourcePortID: 'approve',
    },
  ],
};

/** 自由布局最小入口：画布 + 连线拒绝原因提示条。 */
export function App() {
  const [rejectInfo, setRejectInfo] = useState<LineRejectInfo | null>(null);
  const canAddLine = useMemo(
    () => createCycleGuardCanAddLine((info) => setRejectInfo(info)),
    [],
  );
  return (
    <div className="wf-app">
      <div className="wf-toolbar">
        <span className="wf-toolbar-title">工作流平台（FlowGram 自由布局骨架）</span>
        <span className="wf-reject-reason" data-testid="wf.reject-reason">
          {rejectInfo?.reason ?? ''}
        </span>
      </div>
      <div className="wf-canvas">
        <FreeLayoutEditor
          nodeRegistries={nodeRegistries}
          materials={{ renderDefaultNode: RenderDefaultNode }}
          nodeEngine={{ enable: true }}
          canAddLine={canAddLine}
          initialData={initialData}
        />
      </div>
    </div>
  );
}
