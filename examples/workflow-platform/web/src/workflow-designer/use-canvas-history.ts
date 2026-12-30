import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { FreeLayoutPluginContext, WorkflowContentChangeEvent, WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { createCycleGuardCanAddLine, type LineRejectInfo } from '../cycle-guard';
import { buildNodeJSON, isForbiddenNodeType, nextNodeId, nextNodePosition } from '../node-library';
import { isEditableTarget, undoRedoShortcut } from '../undo-redo';
import { forbiddenExpressionIssues, issueIndexIn } from '../validation-helpers';
import type { IRNode, ValidationIssue, WorkflowIR } from '../types/workflow-ir';
import {
  cloneJson,
  computeUpstreamOptions,
  fromCanvasJSON,
  sameIrSnapshot,
  toCanvasJSON,
} from '../workflow-adapter/adapter';
import type { useWorkflowDesignerState } from './use-workflow-designer-state';

type DesignerBase = ReturnType<typeof useWorkflowDesignerState>;

/** Undo/redo stacks, canvas change synchronization, node creation, and issue locating. */
export function useCanvasHistory(base: DesignerBase) {
  const {
    ir,
    setIr,
    selectedNode,
    setSelectedNodeId,
    readonly,
    catalog,
    ctxRef,
    lastSnapshotRef,
    validationIssues,
    serverCatalog,
    setHighlightedFieldPath,
    setHighlightedIssueKey,
  } = base;
  const [rejectInfo, setRejectInfo] = useState<LineRejectInfo | null>(null);
  const [initialCanvas, setInitialCanvas] = useState<WorkflowJSON>(() => toCanvasJSON(base.initialTemplateRef.current));
  const [canvasKey, setCanvasKey] = useState<number>(0);
  const [historyTick, setHistoryTick] = useState<number>(0);
  const [libraryType, setLibraryType] = useState<string>('agent');
  const undoStackRef = useRef<WorkflowIR[]>([]);
  const redoStackRef = useRef<WorkflowIR[]>([]);
  const restoringRef = useRef<boolean>(true);
  const suppressCanvasSyncRef = useRef<boolean>(false);

  useEffect(() => {
    restoringRef.current = false;
  }, [canvasKey]);

  const canAddLine = useMemo(() => createCycleGuardCanAddLine((info) => setRejectInfo(info)), []);

  const withCanvasSyncSuppressed = useCallback((action: () => void) => {
    suppressCanvasSyncRef.current = true;
    try {
      action();
    } finally {
      window.setTimeout(() => {
        suppressCanvasSyncRef.current = false;
      }, 0);
    }
  }, []);

  const resetHistoryFor = useCallback(
    (snapshot: WorkflowIR) => {
      lastSnapshotRef.current = snapshot;
      undoStackRef.current = [];
      redoStackRef.current = [];
      restoringRef.current = true;
      setHistoryTick((tick) => tick + 1);
    },
    [lastSnapshotRef],
  );

  const applyIrMutation = useCallback(
    (mutate: (prev: WorkflowIR) => WorkflowIR) => {
      const previous = lastSnapshotRef.current;
      const next = mutate(previous);
      if (sameIrSnapshot(previous, next)) {
        return;
      }
      undoStackRef.current.push(previous);
      if (undoStackRef.current.length > 50) {
        undoStackRef.current.shift();
      }
      redoStackRef.current = [];
      lastSnapshotRef.current = next;
      setIr(next);
      setHistoryTick((tick) => tick + 1);
    },
    [lastSnapshotRef, setIr],
  );

  const restoreSnapshot = useCallback(
    (snapshot: WorkflowIR) => {
      restoringRef.current = true;
      lastSnapshotRef.current = snapshot;
      setIr(snapshot);
      setInitialCanvas(toCanvasJSON(snapshot));
      setCanvasKey((prev) => prev + 1);
      setSelectedNodeId((prev) =>
        snapshot.nodes.some((node) => node.id === prev) ? prev : (snapshot.nodes[0]?.id ?? ''),
      );
      setHighlightedFieldPath(null);
      setHistoryTick((tick) => tick + 1);
    },
    [lastSnapshotRef, setHighlightedFieldPath, setIr, setSelectedNodeId],
  );

  const performUndo = useCallback(() => {
    if (readonly || undoStackRef.current.length === 0) {
      return;
    }
    const previous = undoStackRef.current.pop() as WorkflowIR;
    redoStackRef.current.push(lastSnapshotRef.current);
    restoreSnapshot(previous);
  }, [readonly, restoreSnapshot, lastSnapshotRef]);

  const performRedo = useCallback(() => {
    if (readonly || redoStackRef.current.length === 0) {
      return;
    }
    const next = redoStackRef.current.pop() as WorkflowIR;
    undoStackRef.current.push(lastSnapshotRef.current);
    restoreSnapshot(next);
  }, [readonly, restoreSnapshot, lastSnapshotRef]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || isEditableTarget(event.target)) {
        return;
      }
      const kind = undoRedoShortcut(event);
      if (!kind || readonly) {
        return;
      }
      event.preventDefault();
      if (kind === 'undo') {
        performUndo();
      } else {
        performRedo();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [performRedo, performUndo, readonly]);

  const handleCanvasContentChange = useCallback(
    (ctx: FreeLayoutPluginContext, event: WorkflowContentChangeEvent) => {
      if (restoringRef.current || suppressCanvasSyncRef.current) {
        return;
      }
      const type = String(event?.type ?? '');
      if (type === 'NODE_DATA_CHANGE' || type === 'META_CHANGE') {
        setHistoryTick((tick) => tick + 1);
        return;
      }
      const doc = ctx.document.toJSON();
      const next = fromCanvasJSON(doc, lastSnapshotRef.current);
      if (sameIrSnapshot(next, lastSnapshotRef.current)) {
        return;
      }
      undoStackRef.current.push(lastSnapshotRef.current);
      if (undoStackRef.current.length > 50) {
        undoStackRef.current.shift();
      }
      redoStackRef.current = [];
      lastSnapshotRef.current = next;
      setIr(next);
      setSelectedNodeId((prev) =>
        next.nodes.some((node) => node.id === prev) ? prev : (next.nodes[0]?.id ?? ''),
      );
      setHistoryTick((tick) => tick + 1);
    },
    [lastSnapshotRef, setIr, setSelectedNodeId],
  );

  const handleAddNode = (type: string) => {
    if (readonly || isForbiddenNodeType(type)) {
      return;
    }
    const ctx = ctxRef.current;
    const currentIr = lastSnapshotRef.current;
    const nodeId = nextNodeId(currentIr.nodes, type);
    const position = nextNodePosition(currentIr, selectedNode?.id ?? null, currentIr.nodes.length);
    const nodeJson = buildNodeJSON(type, nodeId, position, catalog);
    const rawData = { ...(nodeJson.data as Record<string, unknown>) };
    const outputSchema = rawData.output_schema;
    delete rawData.output_schema;
    const newNode: IRNode = {
      id: nodeId,
      type,
      config: rawData,
      ...(outputSchema !== undefined ? { output_schema: cloneJson(outputSchema) as Record<string, unknown> } : {}),
    };
    applyIrMutation((prev) => ({
      ...prev,
      nodes: [...prev.nodes, newNode],
      ui: { ...(prev.ui ?? {}), positions: { ...(prev.ui?.positions ?? {}), [nodeId]: position } },
    }));
    if (ctx) {
      ctx.document.createWorkflowNodeByType(type, position, { id: nodeId, data: nodeJson.data }, ctx.document.root.id);
    }
    setSelectedNodeId(nodeId);
    setHighlightedFieldPath(null);
    setHighlightedIssueKey(null);
  };

  const handleIssueLocate = (issue: ValidationIssue) => {
    if (issue.node_id) {
      setSelectedNodeId(issue.node_id);
    }
    setHighlightedFieldPath(issue.field_path ?? null);
    const index = issueIndexIn(validationIssues, issue);
    setHighlightedIssueKey(index >= 0 ? String(index) : null);
    const ctx = ctxRef.current;
    if (ctx && issue.node_id) {
      try {
        const entity = ctx.document.getNode(issue.node_id);
        if (entity) {
          ctx.document.selectServices.selectNodeAndFocus(entity);
        }
      } catch {
        // jsdom or viewport not ready: inspector selection still locates the node
      }
    }
    if (!issue.node_id) {
      return;
    }
    const card = globalThis.document?.querySelector?.(`[data-testid="wf.node.card.${issue.node_id}"]`);
    if (card && typeof card.scrollIntoView === 'function') {
      try {
        card.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      } catch {
        // ignore unsupported scrollIntoView options in test DOM
      }
    }
  };

  const handleLocateIssueFromField = (issue: ValidationIssue) => {
    if (issue.node_id) {
      setSelectedNodeId(issue.node_id);
    }
    setHighlightedFieldPath(issue.field_path ?? null);
    const index = issueIndexIn(validationIssues, issue);
    setHighlightedIssueKey(index >= 0 ? String(index) : null);
    if (index >= 0) {
      const item = globalThis.document?.querySelector?.(`[data-testid="wf.validation.issue.${index}"]`);
      if (item && typeof item.scrollIntoView === 'function') {
        try {
          item.scrollIntoView({ block: 'nearest', inline: 'nearest' });
        } catch {
          // ignore unsupported scrollIntoView options in test DOM
        }
      }
    }
  };

  const upstreamOptions = useMemo(() => {
    if (!selectedNode) {
      return [];
    }
    return serverCatalog?.[selectedNode.id] ?? computeUpstreamOptions(ir, selectedNode.id);
  }, [ir, selectedNode, serverCatalog]);

  const inspectorIssues = useMemo(() => {
    const baseList = validationIssues ?? [];
    if (!selectedNode) {
      return baseList;
    }
    const extra = forbiddenExpressionIssues(ir).filter(
      (item) =>
        item.node_id === selectedNode.id &&
        !baseList.some((existing) => existing.node_id === item.node_id && existing.field_path === item.field_path),
    );
    return [...baseList, ...extra];
  }, [ir, selectedNode, validationIssues]);

  const canUndo = useMemo(() => undoStackRef.current.length > 0, [historyTick]);
  const canRedo = useMemo(() => redoStackRef.current.length > 0, [historyTick]);
  const canDeleteSelected = Boolean(selectedNode && selectedNode.type !== 'start');

  return {
    initialCanvas,
    setInitialCanvas,
    canvasKey,
    setCanvasKey,
    rejectInfo,
    setRejectInfo,
    historyTick,
    canAddLine,
    withCanvasSyncSuppressed,
    resetHistoryFor,
    applyIrMutation,
    restoreSnapshot,
    performUndo,
    performRedo,
    handleCanvasContentChange,
    handleAddNode,
    handleIssueLocate,
    handleLocateIssueFromField,
    upstreamOptions,
    inspectorIssues,
    canUndo,
    canRedo,
    canDeleteSelected,
    libraryType,
    setLibraryType,
  };
}
