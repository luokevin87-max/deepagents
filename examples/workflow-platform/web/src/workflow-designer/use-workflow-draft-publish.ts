import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  DEFAULT_API_BASE,
  getWorkflowDraft,
  getWorkflowVersion,
  listPublishedModules,
  listWorkflowVersions,
  publishWorkflow,
  saveWorkflowDraft,
} from '../api/workflow-api';
import { isBusinessTemplateKey } from '../business-templates';
import { GENERIC_APPROVAL_IR } from '../templates/generic';
import {
  CONDITION_INVOICE_IR,
  INVOICE_APPROVAL_IR,
  INVOICE_IR,
  PARALLEL_INVOICE_IR,
} from '../templates/invoice';
import type { ModuleItem, WorkflowIR, WorkflowVersion } from '../types/workflow-ir';
import { cloneJson, toCanvasJSON } from '../workflow-adapter/adapter';
import {
  classifyDraftSaveFailure,
  classifyPublishFailure,
  computeLogicalSha256,
  versionLabelOf,
} from '../versioning';
import {
  GENERIC_TEMPLATE_KEY,
} from './designer-constants';
import type { useCanvasHistory } from './use-canvas-history';
import type { useWorkflowDesignerState } from './use-workflow-designer-state';
import type { useWorkflowRun } from './use-workflow-run';

type DesignerBase = ReturnType<typeof useWorkflowDesignerState>;
type CanvasControls = ReturnType<typeof useCanvasHistory>;
type RunControls = ReturnType<typeof useWorkflowRun>;

/** Draft save/load/conflict, version preview, publish modal, and published modules. */
export function useWorkflowDraftPublish(base: DesignerBase, canvas: CanvasControls, run: RunControls) {
  const {
    ir,
    setIr,
    authFetch,
    readonly,
    canPublish,
      businessTemplates,
    previewVersion,
    setPreviewVersion,
    selectedNodeId,
    setSelectedNodeId,
    lastSnapshotRef,
    previewReturnRef,
    exportCurrentIr,
    ctxRef,
    setValidationIssues,
    setValidationSummary,
    setHighlightedFieldPath,
    setHighlightedIssueKey,
    setServerCatalog,
  } = base;
  const [draftStatus, setDraftStatus] = useState<string>('');
  const [draftRevision, setDraftRevision] = useState<number | null>(null);
  const [draftConflict, setDraftConflict] = useState<boolean>(false);
  const [versions, setVersions] = useState<WorkflowVersion[]>([]);
  const [selectedVersion, setSelectedVersion] = useState<string>('');
  const [versionStatus, setVersionStatus] = useState<string>('');
  const [publishModalOpen, setPublishModalOpen] = useState<boolean>(false);
  const [publishNote, setPublishNote] = useState<string>('');
  const [publishSha, setPublishSha] = useState<string>('');
  const [publishError, setPublishError] = useState<string | null>(null);
  const [publishConflict, setPublishConflict] = useState<boolean>(false);
  const [publishBusy, setPublishBusy] = useState<boolean>(false);
  const [publishResult, setPublishResult] = useState<WorkflowVersion | null>(null);
  const [publishedModules, setPublishedModules] = useState<ModuleItem[]>([]);
  const [subgraphModuleChoice, setSubgraphModuleChoice] = useState<string>('');
  const [subgraphInsertPin, setSubgraphInsertPin] = useState<string>('');
  const [insertVersions, setInsertVersions] = useState<WorkflowVersion[]>([]);
  const [subgraphTargetVersions, setSubgraphTargetVersions] = useState<WorkflowVersion[]>([]);

  const refreshVersions = useCallback(
    async (workflowId: string) => {
      try {
        setVersions(await listWorkflowVersions(DEFAULT_API_BASE, workflowId, authFetch));
      } catch {
        setVersions([]);
      }
    },
    [authFetch],
  );

  useEffect(() => {
    void refreshVersions(ir.workflow_id);
  }, [ir.workflow_id, refreshVersions]);

  const refreshPublishedModules = useCallback(async () => {
    try {
      setPublishedModules(await listPublishedModules(DEFAULT_API_BASE, authFetch));
    } catch {
      setPublishedModules([]);
    }
  }, [authFetch]);

  useEffect(() => {
    void refreshPublishedModules();
  }, [refreshPublishedModules]);

  const selectedSubgraphTargetId = useMemo(() => {
    const target = ir.nodes.find((node) => node.id === selectedNodeId) ?? ir.nodes[0];
    return target?.type === 'subgraph' ? String(target.config.target_workflow_id ?? '') : '';
  }, [ir.nodes, selectedNodeId]);

  useEffect(() => {
    if (!selectedSubgraphTargetId) {
      setSubgraphTargetVersions([]);
      return undefined;
    }
    let cancelled = false;
    listWorkflowVersions(DEFAULT_API_BASE, selectedSubgraphTargetId, authFetch)
      .then((items) => {
        if (!cancelled) {
          setSubgraphTargetVersions(items);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setSubgraphTargetVersions([]);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [selectedSubgraphTargetId, authFetch]);

  useEffect(() => {
    const chosen = publishedModules.find((item) => item.workflow_id === subgraphModuleChoice);
    if (!chosen) {
      setInsertVersions([]);
      setSubgraphInsertPin('');
      return undefined;
    }
    setSubgraphInsertPin(String(chosen.version));
    let cancelled = false;
    listWorkflowVersions(DEFAULT_API_BASE, chosen.workflow_id, authFetch)
      .then((items) => {
        if (!cancelled) {
          setInsertVersions(items);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setInsertVersions([]);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [subgraphModuleChoice, publishedModules, authFetch]);

  const applyTemplateToCanvas = (nextTemplate: WorkflowIR) => {
    run.resetRunForTemplate();
    canvas.resetHistoryFor(nextTemplate);
    setIr(nextTemplate);
    canvas.setInitialCanvas(toCanvasJSON(nextTemplate));
    canvas.setCanvasKey((prev) => prev + 1);
    setSelectedNodeId(
      nextTemplate.nodes.some((node) => node.id === 'verify_invoice')
        ? 'verify_invoice'
        : (nextTemplate.nodes.find((node) => node.type === 'parallel_fork')?.id ??
            nextTemplate.nodes[0]?.id ??
            ''),
    );
    setValidationIssues(null);
    setValidationSummary('');
    setHighlightedFieldPath(null);
    setHighlightedIssueKey(null);
    setServerCatalog(undefined);
    canvas.setRejectInfo(null);
    previewReturnRef.current = null;
    setPreviewVersion(null);
    setSelectedVersion('');
    setVersionStatus('');
    setPublishResult(null);
  };

  const handleTemplateChange = (templateId: string) => {
    if (templateId === GENERIC_TEMPLATE_KEY) {
      applyTemplateToCanvas(cloneJson(GENERIC_APPROVAL_IR));
      return;
    }
    if (isBusinessTemplateKey(templateId)) {
      const business = businessTemplates.find(
        (item) => item.key === templateId || item.workflow_id === templateId,
      );
      if (business) {
        applyTemplateToCanvas(cloneJson(business.ir));
        return;
      }
    }
    const source =
      templateId === 'invoice_minimal'
        ? INVOICE_IR
        : templateId === 'invoice_approval'
          ? INVOICE_APPROVAL_IR
          : templateId === 'invoice_parallel'
            ? PARALLEL_INVOICE_IR
            : CONDITION_INVOICE_IR;
    applyTemplateToCanvas(cloneJson(source));
  };

  const handleSaveDraft = async () => {
    if (readonly) {
      return;
    }
    const currentIr = exportCurrentIr();
    lastSnapshotRef.current = currentIr;
    setIr(currentIr);
    setDraftStatus('草稿保存中…');
    try {
      const options: { title?: string; expectedRevision?: number } = { title: currentIr.title };
      if (draftRevision !== null) {
        options.expectedRevision = draftRevision;
      }
      const saved = await saveWorkflowDraft(
        DEFAULT_API_BASE,
        currentIr.workflow_id,
        currentIr,
        options,
        authFetch,
      );
      setDraftRevision(saved.revision);
      setDraftConflict(false);
      setDraftStatus(`草稿已保存 (revision ${saved.revision})`);
    } catch (error) {
      const info = classifyDraftSaveFailure(error);
      setDraftStatus(info.message);
      setDraftConflict(info.kind === 'conflict');
    }
  };

  const handleLoadDraft = async () => {
    setDraftStatus('草稿加载中…');
    try {
      const record = await getWorkflowDraft(DEFAULT_API_BASE, ir.workflow_id, authFetch);
      const loaded = cloneJson(record.draft_ir);
      applyTemplateToCanvas(loaded);
      setDraftRevision(record.revision);
      setDraftConflict(false);
      setDraftStatus(`草稿已加载 (revision ${record.revision})`);
    } catch (error) {
      setDraftStatus(error instanceof Error ? error.message : String(error));
    }
  };

  const handleReturnToDraft = () => {
    const backup = previewReturnRef.current;
    if (backup) {
      canvas.resetHistoryFor(backup.ir);
      setIr(backup.ir);
      canvas.setInitialCanvas(backup.canvas);
      canvas.setCanvasKey((prev) => prev + 1);
      setSelectedNodeId(backup.selectedNodeId);
    }
    previewReturnRef.current = null;
    setPreviewVersion(null);
    setSelectedVersion('');
    setVersionStatus('');
  };

  const handleVersionChange = (value: string) => {
    if (value === '') {
      handleReturnToDraft();
      return;
    }
    void (async () => {
      try {
        const cached = versions.find((item) => String(item.version) === value);
        const detail =
          cached && cached.ir_snapshot
            ? cached
            : await getWorkflowVersion(DEFAULT_API_BASE, ir.workflow_id, value, authFetch);
        if (!previewVersion) {
          const ctx = ctxRef.current;
          const canvasDoc = ctx ? ctx.document.toJSON() : toCanvasJSON(ir);
          previewReturnRef.current = {
            ir: exportCurrentIr(),
            canvas: canvasDoc,
            selectedNodeId,
          };
        }
        setPreviewVersion(detail);
        setSelectedVersion(value);
        canvas.resetHistoryFor(detail.ir_snapshot);
        setIr(detail.ir_snapshot);
        canvas.setInitialCanvas(toCanvasJSON(detail.ir_snapshot));
        canvas.setCanvasKey((prev) => prev + 1);
        if (!detail.ir_snapshot.nodes.some((node) => node.id === selectedNodeId)) {
          setSelectedNodeId(detail.ir_snapshot.nodes[0]?.id ?? '');
        }
        run.setNodeStates({});
        setVersionStatus(`只读预览 ${versionLabelOf(detail)}`);
      } catch (error) {
        setVersionStatus(error instanceof Error ? error.message : String(error));
      }
    })();
  };

  const handleOpenPublish = () => {
    if (readonly || !canPublish) {
      return;
    }
    const currentIr = exportCurrentIr();
    lastSnapshotRef.current = currentIr;
    setIr(currentIr);
    setPublishSha(computeLogicalSha256(currentIr));
    setPublishError(null);
    setPublishConflict(false);
    setPublishNote('');
    setPublishModalOpen(true);
  };

  const handleConfirmPublish = async () => {
    if (publishBusy) {
      return;
    }
    setPublishBusy(true);
    setPublishError(null);
    setPublishConflict(false);
    try {
      const options: { expectedRevision?: number; changeNote?: string } = {};
      if (draftRevision !== null) {
        options.expectedRevision = draftRevision;
      }
      if (publishNote.trim()) {
        options.changeNote = publishNote.trim();
      }
      const published = await publishWorkflow(DEFAULT_API_BASE, ir.workflow_id, options, authFetch);
      setPublishModalOpen(false);
      setPublishResult(published);
      await refreshVersions(ir.workflow_id);
      void refreshPublishedModules();
    } catch (error) {
      const info = classifyPublishFailure(error);
      setPublishError(info.message);
      setPublishConflict(info.kind === 'conflict');
    } finally {
      setPublishBusy(false);
    }
  };

  return {
    draftStatus,
    setDraftStatus,
    draftRevision,
    setDraftRevision,
    draftConflict,
    setDraftConflict,
    versions,
    setVersions,
    selectedVersion,
    setSelectedVersion,
    versionStatus,
    setVersionStatus,
    publishModalOpen,
    setPublishModalOpen,
    publishNote,
    setPublishNote,
    publishSha,
    publishError,
    publishConflict,
    publishBusy,
    publishResult,
    publishedModules,
    subgraphModuleChoice,
    setSubgraphModuleChoice,
    subgraphInsertPin,
    setSubgraphInsertPin,
    insertVersions,
    subgraphTargetVersions,
    refreshVersions,
    refreshPublishedModules,
    applyTemplateToCanvas,
    handleTemplateChange,
    handleSaveDraft,
    handleLoadDraft,
    handleReturnToDraft,
    handleVersionChange,
    handleOpenPublish,
    handleConfirmPublish,
  };
}
