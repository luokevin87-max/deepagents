import {
  FlowNodeFormData,
  isFormModelV2,
} from '@flowgram.ai/free-layout-editor';
import { conditionPortsForBranches } from '../nodes';
import {
  buildSubgraphNodeFromModule,
  duplicateNodeJSON,
  nextNodeId,
  nextNodePosition,
} from '../node-library';
import { getWorkflowVersion, DEFAULT_API_BASE } from '../api/workflow-api';
import type { ConditionBranch, IFlowValue, IRNode } from '../types/workflow-ir';
import {
  bindingGroupForType,
  cloneJson,
  getConditionBranches,
  removeNodeConfigKeyInIR,
  updateApprovalConfigInIR,
  updateBindingInIR,
  updateConditionBranchesInIR,
  updateNodeConfigInIR,
} from '../workflow-adapter/adapter';
import type { useCanvasHistory } from './use-canvas-history';
import type { useWorkflowDesignerState } from './use-workflow-designer-state';
import type { useWorkflowDraftPublish } from './use-workflow-draft-publish';

type DesignerBase = ReturnType<typeof useWorkflowDesignerState>;
type CanvasControls = ReturnType<typeof useCanvasHistory>;
type DraftControls = ReturnType<typeof useWorkflowDraftPublish>;

/** Node CRUD, subgraph insertion, and inspector form-to-IR mutation handlers. */
export function useInspectorEditors(
  base: DesignerBase,
  canvas: CanvasControls,
  draft: DraftControls,
) {
  const { readonly, canEdit, selectedNode, setSelectedNodeId, ctxRef, lastSnapshotRef, authFetch, setHighlightedFieldPath, setHighlightedIssueKey } = base;
  const { applyIrMutation, withCanvasSyncSuppressed } = canvas;

  const handleInsertSubgraphFromModule = async () => {
    if (readonly || !canEdit || !draft.subgraphModuleChoice) {
      return;
    }
    const mod = draft.publishedModules.find(
      (item) => item.workflow_id === draft.subgraphModuleChoice,
    );
    if (!mod) {
      return;
    }
    const rawPin = Number(draft.subgraphInsertPin);
    const pin = Number.isInteger(rawPin) && rawPin >= 1 ? rawPin : mod.version;
    let inputSchema = mod.input_schema;
    let outputSchema: Record<string, unknown> | undefined;
    try {
      const versionDetail = await getWorkflowVersion(DEFAULT_API_BASE, mod.workflow_id, pin, authFetch);
      inputSchema = versionDetail.ir_snapshot?.input_schema ?? inputSchema;
      outputSchema = versionDetail.ir_snapshot?.output_schema;
    } catch {
      // Keep module-provided input_schema when snapshot fetch is unavailable.
    }
    const currentIr = lastSnapshotRef.current;
    const nodeId = nextNodeId(currentIr.nodes, 'subgraph');
    const position = nextNodePosition(currentIr, selectedNode?.id ?? null, currentIr.nodes.length);
    const newNode = buildSubgraphNodeFromModule(mod, {
      version: pin,
      nodeId,
      inputSchema,
      ...(outputSchema !== undefined ? { outputSchema } : {}),
    });
    applyIrMutation((prev) => ({
      ...prev,
      nodes: [...prev.nodes, newNode],
      ui: { ...(prev.ui ?? {}), positions: { ...(prev.ui?.positions ?? {}), [nodeId]: position } },
    }));
    const ctx = ctxRef.current;
    if (ctx) {
      const data: Record<string, unknown> = { ...cloneJson(newNode.config) };
      if (newNode.output_schema !== undefined) {
        data.output_schema = cloneJson(newNode.output_schema);
      }
      ctx.document.createWorkflowNodeByType('subgraph', position, { id: nodeId, data }, ctx.document.root.id);
    }
    setSelectedNodeId(nodeId);
    setHighlightedFieldPath(null);
    setHighlightedIssueKey(null);
  };

  const handleDuplicateNode = () => {
    if (readonly || !selectedNode) {
      return;
    }
    const ctx = ctxRef.current;
    const currentIr = lastSnapshotRef.current;
    const nodeId = nextNodeId(currentIr.nodes, selectedNode.type);
    const position = nextNodePosition(currentIr, selectedNode.id, currentIr.nodes.length);
    const nodeJson = duplicateNodeJSON(selectedNode, nodeId, position);
    const newNode: IRNode = { ...cloneJson(selectedNode), id: nodeId };
    applyIrMutation((prev) => ({
      ...prev,
      nodes: [...prev.nodes, newNode],
      ui: { ...(prev.ui ?? {}), positions: { ...(prev.ui?.positions ?? {}), [nodeId]: position } },
    }));
    if (ctx) {
      ctx.document.createWorkflowNodeByType(
        selectedNode.type,
        position,
        { id: nodeId, data: nodeJson.data },
        ctx.document.root.id,
      );
      const entity = ctx.document.getNode(nodeId);
      if (entity && selectedNode.type === 'condition') {
        entity.ports.updateAllPorts(
          conditionPortsForBranches(getConditionBranches(selectedNode)),
        );
      }
    }
    setSelectedNodeId(nodeId);
    setHighlightedFieldPath(null);
    setHighlightedIssueKey(null);
  };

  const handleDeleteNode = () => {
    if (readonly || !selectedNode || selectedNode.type === 'start') {
      return;
    }
    const nodeId = selectedNode.id;
    const ctx = ctxRef.current;
    const entity = ctx?.document.getNode(nodeId);
    const remaining = lastSnapshotRef.current.nodes.filter((node) => node.id !== nodeId);
    applyIrMutation((prev) => ({
      ...prev,
      nodes: prev.nodes.filter((node) => node.id !== nodeId),
      edges: prev.edges.filter((edge) => edge.source !== nodeId && edge.target !== nodeId),
    }));
    if (ctx && entity && ctx.document.canRemove(entity)) {
      entity.dispose();
    }
    setSelectedNodeId(remaining[0]?.id ?? '');
    setHighlightedFieldPath(null);
    setHighlightedIssueKey(null);
  };

  const handleApprovalConfigChange = (configKey: string, value: unknown) => {
    if (readonly || !selectedNode || selectedNode.type !== 'approval') {
      return;
    }
    const nodeId = selectedNode.id;
    applyIrMutation((prev) => updateApprovalConfigInIR(prev, nodeId, { [configKey]: value }));
    const entity = ctxRef.current?.document.getNode(nodeId);
    if (entity) {
      const formModel = entity.getData(FlowNodeFormData).formModel;
      if (isFormModelV2(formModel)) {
        withCanvasSyncSuppressed(() => formModel.setValueIn(configKey, value));
      }
    }
  };

  const handleNodeConfigPatch = (patch: Record<string, unknown>) => {
    if (readonly || !selectedNode) {
      return;
    }
    const nodeId = selectedNode.id;
    const updates = Object.fromEntries(Object.entries(patch).filter(([, value]) => value !== undefined));
    const removals = Object.entries(patch)
      .filter(([, value]) => value === undefined)
      .map(([key]) => key);
    applyIrMutation((prev) => {
      let next = prev;
      if (Object.keys(updates).length > 0) {
        next = updateNodeConfigInIR(next, nodeId, updates);
      }
      for (const key of removals) {
        next = removeNodeConfigKeyInIR(next, nodeId, key);
      }
      return next;
    });
    const entity = ctxRef.current?.document.getNode(nodeId);
    if (entity) {
      const formModel = entity.getData(FlowNodeFormData).formModel;
      if (isFormModelV2(formModel)) {
        withCanvasSyncSuppressed(() => {
          for (const [key, value] of Object.entries(patch)) {
            formModel.setValueIn(key, value);
          }
        });
      }
    }
  };

  const handleNodeOutputSchemaChange = (nextSchema: Record<string, unknown> | undefined) => {
    if (readonly || !selectedNode) {
      return;
    }
    const nodeId = selectedNode.id;
    applyIrMutation((prev) => ({
      ...prev,
      nodes: prev.nodes.map((node) => {
        if (node.id !== nodeId) {
          return node;
        }
        const next = { ...node };
        if (nextSchema === undefined) {
          delete next.output_schema;
        } else {
          next.output_schema = cloneJson(nextSchema);
        }
        return next;
      }),
    }));
    const entity = ctxRef.current?.document.getNode(nodeId);
    if (entity) {
      const formModel = entity.getData(FlowNodeFormData).formModel;
      if (isFormModelV2(formModel)) {
        withCanvasSyncSuppressed(() => {
          formModel.setValueIn('output_schema', nextSchema ? cloneJson(nextSchema) : undefined);
        });
      }
    }
  };

  const handleMappingChange = (key: string, nextValue: IFlowValue) => {
    if (readonly || !selectedNode) {
      return;
    }
    const nodeId = selectedNode.id;
    const group = bindingGroupForType(selectedNode.type);
    if (!group) {
      return;
    }
    applyIrMutation((prev) => updateBindingInIR(prev, nodeId, key, nextValue));
    const entity = ctxRef.current?.document.getNode(nodeId);
    if (!entity) {
      return;
    }
    const formModel = entity.getData(FlowNodeFormData).formModel;
    if (isFormModelV2(formModel)) {
      withCanvasSyncSuppressed(() => formModel.setValueIn(`${group}.${key}`, nextValue));
    }
  };

  const handleBranchesChange = (nextBranches: ConditionBranch[]) => {
    if (readonly || !selectedNode || selectedNode.type !== 'condition') {
      return;
    }
    const nodeId = selectedNode.id;
    const prevBranches = getConditionBranches(selectedNode);
    const nextHandles = new Set(nextBranches.map((b) => b.handle));
    const removedHandles = new Set(
      prevBranches.map((b) => b.handle).filter((h) => h !== 'default' && !nextHandles.has(h)),
    );
    const renamedByIndex = new Map<string, string>();
    for (let i = 0; i < Math.min(prevBranches.length, nextBranches.length); i += 1) {
      const from = prevBranches[i]?.handle;
      const to = nextBranches[i]?.handle;
      if (from && to && from !== to && !nextHandles.has(from)) {
        renamedByIndex.set(from, to);
      }
    }

    applyIrMutation((prev) => {
      const withBranches = updateConditionBranchesInIR(prev, nodeId, nextBranches);
      return {
        ...withBranches,
        edges: withBranches.edges
          .filter(
            (edge) =>
              !(
                edge.source === nodeId &&
                edge.source_handle !== undefined &&
                removedHandles.has(edge.source_handle) &&
                !renamedByIndex.has(edge.source_handle)
              ),
          )
          .map((edge) =>
            edge.source === nodeId && edge.source_handle && renamedByIndex.has(edge.source_handle)
              ? { ...edge, source_handle: renamedByIndex.get(edge.source_handle)! }
              : edge,
          ),
      };
    });

    applyConditionFormAndPorts(ctxRef.current, withCanvasSyncSuppressed, nodeId, nextBranches, removedHandles, renamedByIndex);
  };

  return {
    handleInsertSubgraphFromModule,
    handleDuplicateNode,
    handleDeleteNode,
    handleApprovalConfigChange,
    handleNodeConfigPatch,
    handleNodeOutputSchemaChange,
    handleMappingChange,
    handleBranchesChange,
  };
}

function applyConditionFormAndPorts(
  ctx: ReturnType<typeof useWorkflowDesignerState>['ctxRef']['current'],
  suppressSync: (action: () => void) => void,
  nodeId: string,
  nextBranches: ConditionBranch[],
  removedHandles: Set<string>,
  renamedByIndex: Map<string, string>,
): void {
  const entity = ctx?.document.getNode(nodeId);
  if (!entity) {
    return;
  }
  suppressSync(() => {
    const formModel = entity.getData(FlowNodeFormData).formModel;
    if (isFormModelV2(formModel)) {
      formModel.setValueIn('branches', nextBranches);
    }
    if (ctx) {
      for (const line of ctx.document.linesManager.getAllLines()) {
        if (line.disposed || line.from?.id !== nodeId) {
          continue;
        }
        const portId = String(line.fromPort?.portID ?? '');
        if (removedHandles.has(portId) && !renamedByIndex.has(portId)) {
          line.dispose();
        }
      }
    }
    entity.ports.updateAllPorts(conditionPortsForBranches(nextBranches));
    if (ctx) {
      for (const line of ctx.document.linesManager.getAllLines()) {
        if (line.disposed || line.from?.id !== nodeId || !line.fromPort) {
          continue;
        }
        const portId = String(line.fromPort.portID ?? '');
        const nextHandle = renamedByIndex.get(portId);
        if (nextHandle) {
          try {
            line.info = { ...line.info, fromPort: nextHandle };
          } catch {
            // keep edge editable on canvas even if SDK port rebinding rejects
          }
        }
      }
    }
  });
}
