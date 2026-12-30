import { useMemo } from 'react';
import { isBusinessTemplateKey } from '../business-templates';
import { GENERIC_APPROVAL_IR } from '../templates/generic';
import {
  GENERIC_TEMPLATE_KEY,
  LEGACY_DEMO_OPTION_LIST,
} from './designer-constants';
import { useCanvasHistory } from './use-canvas-history';
import { useInspectorEditors } from './use-inspector-editors';
import { useWorkflowDesignerState } from './use-workflow-designer-state';
import type { UseWorkflowDesignerOptions } from './use-workflow-designer-state';
import { useWorkflowDraftPublish } from './use-workflow-draft-publish';
import { useWorkflowRun } from './use-workflow-run';

/** Composes designer state, canvas history, draft/publish, and run subscriptions. */
export function useWorkflowDesignerController(options: UseWorkflowDesignerOptions = {}) {
  const base = useWorkflowDesignerState(options);
  const canvas = useCanvasHistory(base);
  const run = useWorkflowRun(base, canvas);
  const draft = useWorkflowDraftPublish(base, canvas, run);
  const editors = useInspectorEditors(base, canvas, draft);

  const nodeStates = run.nodeStates;
  const selectedNode = base.selectedNode;
  const setSelectedNodeId = base.setSelectedNodeId;
  const statusContextValue = useMemo(
    () => ({
      statuses: nodeStates,
      selectedNodeId: selectedNode?.id ?? null,
      onSelectNode: (nodeId: string) => setSelectedNodeId(nodeId),
    }),
    [nodeStates, selectedNode, setSelectedNodeId],
  );

  const { businessTemplates, showDemoPresets } = base;
  const templateOptionList = useMemo(
    () => [
      { value: GENERIC_APPROVAL_IR.workflow_id, label: '通用事项审批' },
      ...(showDemoPresets ? LEGACY_DEMO_OPTION_LIST : []),
      ...businessTemplates
        .filter((item) => isBusinessTemplateKey(item.key))
        .map((item) => ({ value: item.key, label: item.title })),
    ],
    [businessTemplates, showDemoPresets],
  );

  return {
    ...base,
    ...canvas,
    ...run,
    ...draft,
    ...editors,
    statusContextValue,
    templateOptionList,
    selectedNodeState: selectedNode ? nodeStates[selectedNode.id] : undefined,
    genericTemplateKey: GENERIC_TEMPLATE_KEY,
  };
}

export type WorkflowDesignerController = ReturnType<typeof useWorkflowDesignerController>;
export type { UseWorkflowDesignerOptions } from './use-workflow-designer-state';
