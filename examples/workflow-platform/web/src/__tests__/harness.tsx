import { createRef } from 'react';
import { act, render } from '@testing-library/react';
import { FreeLayoutEditor } from '@flowgram.ai/free-layout-editor';
import type {
  FreeLayoutPluginContext,
  WorkflowNodeRegistry,
  WorkflowJSON,
} from '@flowgram.ai/free-layout-editor';
import { createCycleGuardCanAddLine } from '../cycle-guard';
import type { LineRejectInfo } from '../cycle-guard';
import { nodeRegistries, RenderDefaultNode } from '../nodes';

export interface MountedEditor {
  ctx: FreeLayoutPluginContext;
  rejects: LineRejectInfo[];
}

/**
 * 挂载真实 FlowGram 自由布局编辑器（jsdom），返回上下文与连线拒绝记录。
 *
 * 数据必须走 `initialData`（内部是 `document.fromJSON`，会清除
 * `transformer.loading` 并触发渲染）；`ctx.operation.fromJSON` 走
 * `batchAddFromJSON`，不清 loading，画布内容层不会渲染节点。
 */
export function mountEditor(options: {
  initialData?: WorkflowJSON;
  registries?: WorkflowNodeRegistry[];
} = {}): MountedEditor {
  const ctxRef = createRef<FreeLayoutPluginContext>();
  const rejects: LineRejectInfo[] = [];
  render(
    <FreeLayoutEditor
      ref={ctxRef}
      nodeRegistries={options.registries ?? nodeRegistries}
      materials={{ renderDefaultNode: RenderDefaultNode }}
      nodeEngine={{ enable: true }}
      canAddLine={createCycleGuardCanAddLine((info) => rejects.push(info))}
      initialData={options.initialData ?? { nodes: [], edges: [] }}
    />,
  );
  const ctx = ctxRef.current;
  if (!ctx) {
    throw new Error('编辑器上下文未挂载');
  }
  return { ctx, rejects };
}

/** 通过真实 API `ctx.operation.fromJSON` 重载画布数据并刷新 React 树。 */
export async function reloadJSON(ctx: FreeLayoutPluginContext, json: WorkflowJSON): Promise<void> {
  await act(async () => {
    ctx.operation.fromJSON(json);
  });
}
