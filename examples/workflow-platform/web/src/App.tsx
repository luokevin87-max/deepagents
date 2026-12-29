import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  FlowNodeFormData,
  FreeLayoutEditor,
  isFormModelV2,
} from '@flowgram.ai/free-layout-editor';
import type { FreeLayoutPluginContext, WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { ApprovalEditor } from './approval-editor';
import { ApprovalTodoPanel } from './approval-todo-panel';
import { ConditionEditor, fieldPathMatches } from './condition-editor';
import {
  createCycleGuardCanAddLine,
  freeLayoutIsDisabledPort,
  freeLayoutIsErrorLine,
} from './cycle-guard';
import type { LineRejectInfo } from './cycle-guard';
import { appNodeRegistries, conditionPortsForBranches, RenderDefaultNode } from './nodes';
import { NodeStatusContext } from './node-status-context';
import {
  DEFAULT_API_BASE,
  cancelWorkflowRun,
  consumeRunSseWithReconnect,
  getWorkflowDraft,
  getWorkflowVersion,
  listInterruptTodos,
  listWorkflowVersions,
  publishWorkflow,
  resumeApprovalInterrupt,
  saveWorkflowDraft,
  startDraftTrialRun,
  validateWorkflowIr,
} from './api/workflow-api';
import {
  classifyDraftSaveFailure,
  classifyPublishFailure,
  computeLogicalSha256,
  mapVersionOptions,
  pinTrialSnapshot,
  shortSha256,
  trialRunModeLabel,
  versionLabelOf,
} from './versioning';
import { PublishConfirmModal, ValidationReportModal } from './workflow-modals';
import {
  CONDITION_INVOICE_IR,
  DEFAULT_RUN_INPUT_TEXT,
  INVOICE_APPROVAL_IR,
  INVOICE_IR,
  PARALLEL_INVOICE_IR,
} from './templates/invoice';
import {
  bindingGroupForType,
  cloneJson,
  computeUpstreamOptions,
  fromCanvasJSON,
  getConditionBranches,
  getNodeBindings,
  parseConstantInput,
  toCanvasJSON,
  updateApprovalConfigInIR,
  updateBindingInIR,
  updateConditionBranchesInIR,
} from './workflow-adapter/adapter';
import type {
  ApprovalDecision,
  ApprovalInterrupt,
  ConditionBranch,
  IFlowValue,
  IRNode,
  NodeRunState,
  RunEventEnvelope,
  ValidationIssue,
  VariableOption,
  WorkflowIR,
  WorkflowVersion,
} from './types/workflow-ir';
import './styles.css';

const INITIAL_TEMPLATE: WorkflowIR = cloneJson(CONDITION_INVOICE_IR);
const INITIAL_CANVAS: WorkflowJSON = toCanvasJSON(INITIAL_TEMPLATE);

function mergeInterruptTodos(prev: ApprovalInterrupt[], incoming: ApprovalInterrupt[]): ApprovalInterrupt[] {
  const byId = new Map<string, ApprovalInterrupt>();
  for (const item of prev) {
    byId.set(item.interrupt_id, item);
  }
  for (const item of incoming) {
    if (item && typeof item.interrupt_id === 'string' && item.interrupt_id) {
      byId.set(item.interrupt_id, item);
    }
  }
  return Array.from(byId.values());
}
const MAPPING_LABELS: Record<string, string> = {
  invoice_no: '发票号码',
  amount: '发票金额',
  seller: '销售方名称',
  verified: '查验结果',
  risk_level: '风险等级',
  summary: '汇总说明',
  branch: '命中分支',
};

function nodeTitleInIr(node: WorkflowIR['nodes'][number]): string {
  const raw = node.config.title;
  return typeof raw === 'string' && raw ? raw : node.id;
}

/** 工作台首屏：条件分支自由布局 + 支配上游变量选择 + 中文校验定位 + 试运行蓝→绿与路径高亮。 */
export function App() {
  const ctxRef = useRef<FreeLayoutPluginContext | null>(null);
  const [ir, setIr] = useState<WorkflowIR>(() => cloneJson(INITIAL_TEMPLATE));
  const [selectedNodeId, setSelectedNodeId] = useState<string>('verify_invoice');
  const [rejectInfo, setRejectInfo] = useState<LineRejectInfo | null>(null);
  const [inputText, setInputText] = useState<Record<string, string>>(DEFAULT_RUN_INPUT_TEXT);
  const [nodeStates, setNodeStates] = useState<Record<string, NodeRunState>>({});
  const [runStatusText, setRunStatusText] = useState<string>('未运行');
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const [runTerminal, setRunTerminal] = useState<boolean>(true);
  const [cancelPending, setCancelPending] = useState<boolean>(false);
  const [runOutput, setRunOutput] = useState<unknown>(undefined);
  const [runError, setRunError] = useState<string | null>(null);
  const [isRunning, setIsRunning] = useState<boolean>(false);
  const [validationIssues, setValidationIssues] = useState<ValidationIssue[] | null>(null);
  const [validationSummary, setValidationSummary] = useState<string>('');
  const [highlightedFieldPath, setHighlightedFieldPath] = useState<string | null>(null);
  const [serverCatalog, setServerCatalog] = useState<Record<string, VariableOption[]> | undefined>(undefined);
  const [initialCanvas, setInitialCanvas] = useState<WorkflowJSON>(INITIAL_CANVAS);
  const [canvasKey, setCanvasKey] = useState<number>(0);
  const [todos, setTodos] = useState<ApprovalInterrupt[]>([]);
  const [draftStatus, setDraftStatus] = useState<string>('');
  const [draftRevision, setDraftRevision] = useState<number | null>(null);
  const [draftConflict, setDraftConflict] = useState<boolean>(false);
  const [versions, setVersions] = useState<WorkflowVersion[]>([]);
  const [selectedVersion, setSelectedVersion] = useState<string>('');
  const [previewVersion, setPreviewVersion] = useState<WorkflowVersion | null>(null);
  const [versionStatus, setVersionStatus] = useState<string>('');
  const [publishModalOpen, setPublishModalOpen] = useState<boolean>(false);
  const [publishNote, setPublishNote] = useState<string>('');
  const [publishSha, setPublishSha] = useState<string>('');
  const [publishError, setPublishError] = useState<string | null>(null);
  const [publishConflict, setPublishConflict] = useState<boolean>(false);
  const [publishBusy, setPublishBusy] = useState<boolean>(false);
  const [publishResult, setPublishResult] = useState<WorkflowVersion | null>(null);
  const [validationModalOpen, setValidationModalOpen] = useState<boolean>(false);
  const [validationValid, setValidationValid] = useState<boolean>(false);
  const [runModeText, setRunModeText] = useState<string>('');
  const previewReturnRef = useRef<{ ir: WorkflowIR; canvas: WorkflowJSON; selectedNodeId: string } | null>(null);
  const lastSeqRef = useRef<number>(0);
  const sseGenRef = useRef<number>(0);
  const sseOpenRef = useRef<boolean>(false);
  const sseAbortRef = useRef<AbortController | null>(null);
  const waitingApprovalRef = useRef<boolean>(false);

  useEffect(() => {
    return () => {
      sseAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    listInterruptTodos(DEFAULT_API_BASE, 'pending')
      .then((items) => {
        if (!cancelled && items.length > 0) {
          setTodos((prev) => mergeInterruptTodos(prev, items));
        }
      })
      .catch(() => {
        // Ignore initial fetch failure when backend is not running or mocked.
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const refreshVersions = useCallback(async (workflowId: string) => {
    try {
      const items = await listWorkflowVersions(DEFAULT_API_BASE, workflowId);
      setVersions(items);
    } catch {
      setVersions([]);
    }
  }, []);

  useEffect(() => {
    void refreshVersions(ir.workflow_id);
  }, [ir.workflow_id, refreshVersions]);

  const canAddLine = useMemo(
    () => createCycleGuardCanAddLine((info) => setRejectInfo(info)),
    [],
  );

  const selectedNode = useMemo(
    () => ir.nodes.find((node) => node.id === selectedNodeId) ?? ir.nodes[0],
    [ir.nodes, selectedNodeId],
  );

  const exportCurrentIr = useCallback((): WorkflowIR => {
    const ctx = ctxRef.current;
    const doc = ctx ? ctx.document.toJSON() : toCanvasJSON(ir);
    return fromCanvasJSON(doc, ir);
  }, [ir]);

  const handleEvent = useCallback((event: RunEventEnvelope) => {
    if (typeof event.seq === 'number' && event.seq > lastSeqRef.current) {
      lastSeqRef.current = event.seq;
    }
    const data = event.data;
    if (event.type === 'interrupt') {
      waitingApprovalRef.current = true;
      const nodeId = typeof data.node_id === 'string' ? data.node_id : '';
      const interruptId = typeof data.interrupt_id === 'string' ? data.interrupt_id : '';
      if (nodeId && interruptId) {
        setNodeStates((prev) => ({
          ...prev,
          [nodeId]: { ...prev[nodeId], status: 'waiting', interrupt_id: interruptId },
        }));
        const rawPayload = data.payload && typeof data.payload === 'object' ? (data.payload as Record<string, unknown>) : {};
        setTodos((prev) =>
          mergeInterruptTodos(prev, [
            {
              interrupt_id: interruptId,
              run_id: event.run_id,
              node_id: nodeId,
              title: typeof data.title === 'string' ? data.title : nodeId,
              approver_role: typeof data.approver_role === 'string' ? data.approver_role : '',
              payload: rawPayload,
              status: 'pending',
            },
          ]),
        );
      }
      setRunStatusText('等待审批');
      setIsRunning(false);
      return;
    }
    if (event.type === 'run.resumed') {
      waitingApprovalRef.current = false;
      setNodeStates((prev) => {
        const next: Record<string, NodeRunState> = {};
        for (const [nid, st] of Object.entries(prev)) {
          next[nid] = st.status === 'waiting' ? { ...st, status: 'running' } : st;
        }
        return next;
      });
      setRunStatusText('运行中');
      setIsRunning(true);
      return;
    }
    if (
      event.type === 'node.started' ||
      event.type === 'node.completed' ||
      event.type === 'node.failed'
    ) {
      const nodeId = typeof data.node_id === 'string' ? data.node_id : '';
      if (!nodeId) {
        return;
      }
      const nextStatus =
        event.type === 'node.started'
          ? 'running'
          : event.type === 'node.completed'
            ? 'succeeded'
            : 'failed';
      // 画布只高亮实际收到 node.* 事件的节点，未走到的分支保持未运行/非高亮状态。
      setNodeStates((prev) => ({
        ...prev,
        [nodeId]: {
          ...prev[nodeId],
          status: nextStatus,
          ...(data.output !== undefined ? { output: data.output } : {}),
          ...(typeof data.error === 'string' ? { error: data.error } : {}),
          ...(typeof data.duration_ms === 'number' ? { duration_ms: data.duration_ms } : {}),
        },
      }));
      return;
    }
    if (event.type === 'run.completed') {
      waitingApprovalRef.current = false;
      setRunOutput(data.output);
      setRunStatusText('已完成');
      setRunError(null);
      setIsRunning(false);
      setRunTerminal(true);
    } else if (event.type === 'run.failed') {
      waitingApprovalRef.current = false;
      setRunError(typeof data.error === 'string' ? data.error : '工作流运行失败');
      setRunStatusText('运行失败');
      setIsRunning(false);
      setRunTerminal(true);
    } else if (event.type === 'run.cancelled') {
      waitingApprovalRef.current = false;
      setRunStatusText('已取消');
      setRunError(null);
      setIsRunning(false);
      setRunTerminal(true);
      setNodeStates((prev) => {
        const next: Record<string, NodeRunState> = {};
        for (const [nid, st] of Object.entries(prev)) {
          next[nid] =
            st.status === 'running' || st.status === 'waiting' || st.status === 'pending'
              ? { ...st, status: 'cancelled' }
              : st;
        }
        return next;
      });
    } else if (event.type === 'run.started') {
      setRunStatusText('运行中');
    }
  }, []);

  const openRunStream = useCallback(
    async (runId: string, lastEventId?: number): Promise<void> => {
      const generation = ++sseGenRef.current;
      sseAbortRef.current?.abort();
      const controller = new AbortController();
      sseAbortRef.current = controller;
      sseOpenRef.current = true;
      try {
        await consumeRunSseWithReconnect(DEFAULT_API_BASE, runId, handleEvent, {
          lastEventId,
          signal: controller.signal,
          maxReconnectAttempts: 6,
          reconnectDelayMs: 400,
          shouldReconnect: () => !waitingApprovalRef.current && generation === sseGenRef.current,
        });
        if (generation === sseGenRef.current && !waitingApprovalRef.current) {
          setIsRunning(false);
        }
      } catch (error) {
        if (generation === sseGenRef.current && !controller.signal.aborted) {
          const message = error instanceof Error ? error.message : String(error);
          setRunError(message);
          setIsRunning(false);
        }
      } finally {
        if (sseGenRef.current === generation) {
          sseOpenRef.current = false;
        }
      }
    },
    [handleEvent],
  );

  const handleCancelRun = async () => {
    if (!activeRunId || runTerminal || cancelPending) {
      return;
    }
    setCancelPending(true);
    try {
      await cancelWorkflowRun(DEFAULT_API_BASE, activeRunId);
      waitingApprovalRef.current = false;
      sseGenRef.current += 1;
      sseAbortRef.current?.abort();
      sseOpenRef.current = false;
      setRunTerminal(true);
      setIsRunning(false);
      setRunStatusText('已取消');
      setRunError(null);
      setNodeStates((prev) => {
        const next: Record<string, NodeRunState> = {};
        for (const [nid, st] of Object.entries(prev)) {
          next[nid] =
            st.status === 'running' || st.status === 'waiting' || st.status === 'pending'
              ? { ...st, status: 'cancelled' }
              : st;
        }
        return next;
      });
      setTodos((prev) => prev.filter((t) => t.run_id !== activeRunId));
    } catch (error) {
      setRunError(error instanceof Error ? error.message : String(error));
    } finally {
      setCancelPending(false);
    }
  };

  const handleTrialRun = async () => {
    // Pin a deep snapshot at the click moment so later canvas edits never affect this run.
    const currentIr = pinTrialSnapshot(exportCurrentIr());
    setIr(currentIr);
    const amount = Number(inputText.amount);
    if (!inputText.invoice_no.trim() || !Number.isFinite(amount)) {
      setRunError('请填写有效的发票号码，且发票金额必须是数字');
      setRunStatusText('未运行');
      return;
    }
    const inputPayload: Record<string, unknown> = {
      invoice_no: inputText.invoice_no,
      amount,
      seller: inputText.seller,
    };

    sseAbortRef.current?.abort();
    waitingApprovalRef.current = false;
    setIsRunning(true);
    setRunError(null);
    setRunOutput(undefined);
    setValidationIssues(null);
    setHighlightedFieldPath(null);
    setRunStatusText('启动中');
    setRunModeText(trialRunModeLabel('draft'));
    setActiveRunId(null);
    setRunTerminal(false);
    // 未走到的分支不进入 pending 高亮，仅标记实际产生 node.started 的节点。
    setNodeStates({});
    try {
      const handle = await startDraftTrialRun(DEFAULT_API_BASE, currentIr, inputPayload);
      setActiveRunId(handle.run_id);
      setRunStatusText('运行中');
      lastSeqRef.current = 0;
      await openRunStream(handle.run_id);
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      setRunError(message);
      setRunStatusText('运行失败');
      setRunTerminal(true);
    } finally {
      setIsRunning(false);
    }
  };

  const handleValidate = async () => {
    const currentIr = exportCurrentIr();
    setIr(currentIr);
    setValidationSummary('校验中…');
    try {
      const report = await validateWorkflowIr(DEFAULT_API_BASE, currentIr.workflow_id, currentIr);
      setValidationIssues(report.issues);
      setServerCatalog(report.variable_catalog);
      setValidationValid(report.valid);
      setValidationSummary(report.valid ? '校验通过：流程配置有效' : `发现 ${report.issues.length} 个问题`);
      setValidationModalOpen(true);
    } catch (error) {
      setValidationIssues(null);
      setValidationSummary(error instanceof Error ? error.message : String(error));
    }
  };

  const applyTemplateToCanvas = (nextTemplate: WorkflowIR) => {
    sseGenRef.current += 1;
    sseAbortRef.current?.abort();
    sseOpenRef.current = false;
    waitingApprovalRef.current = false;
    setActiveRunId(null);
    setRunTerminal(true);
    setIsRunning(false);
    setIr(nextTemplate);
    setInitialCanvas(toCanvasJSON(nextTemplate));
    setCanvasKey((prev) => prev + 1);
    setSelectedNodeId(
      nextTemplate.nodes.some((node) => node.id === 'verify_invoice')
        ? 'verify_invoice'
        : (nextTemplate.nodes.find((node) => node.type === 'parallel_fork')?.id ??
            nextTemplate.nodes[0]?.id ??
            ''),
    );
    setNodeStates({});
    setRunOutput(undefined);
    setRunStatusText('未运行');
    setRunError(null);
    setValidationIssues(null);
    setValidationSummary('');
    setHighlightedFieldPath(null);
    setServerCatalog(undefined);
    setRejectInfo(null);
    previewReturnRef.current = null;
    setPreviewVersion(null);
    setSelectedVersion('');
    setVersionStatus('');
    setPublishResult(null);
  };

  const handleTemplateChange = (templateId: string) => {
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

  const handleAddParallelNode = (kind: 'parallel_fork' | 'parallel_join') => {
    if (previewVersion) {
      return;
    }
    const currentIr = exportCurrentIr();
    const existingIds = new Set(currentIr.nodes.map((node) => node.id));
    let counter = currentIr.nodes.filter((node) => node.type === kind).length + 1;
    let nodeId = `${kind}_${counter}`;
    while (existingIds.has(nodeId)) {
      counter += 1;
      nodeId = `${kind}_${counter}`;
    }
    const title = kind === 'parallel_fork' ? '并行开始' : '并行汇合';
    const newNode: IRNode = {
      id: nodeId,
      type: kind,
      config: { title },
    };
    const positions = { ...(currentIr.ui?.positions ?? {}) };
    positions[nodeId] = { x: 620, y: 80 + counter * 60 };
    const nextIr: WorkflowIR = {
      ...currentIr,
      nodes: [...currentIr.nodes, newNode],
      ui: { ...(currentIr.ui ?? {}), positions },
    };
    setIr(nextIr);
    setInitialCanvas(toCanvasJSON(nextIr));
    setCanvasKey((prev) => prev + 1);
    setSelectedNodeId(nodeId);
  };

  const handleAddApprovalNode = () => {
    if (previewVersion) {
      return;
    }
    const currentIr = exportCurrentIr();
    const existingIds = new Set(currentIr.nodes.map((node) => node.id));
    let counter = currentIr.nodes.filter((node) => node.type === 'approval').length + 1;
    let nodeId = `approval_${counter}`;
    while (existingIds.has(nodeId)) {
      counter += 1;
      nodeId = `approval_${counter}`;
    }
    const preferred = ['invoice_no', 'amount'];
    const newNode: IRNode = {
      id: nodeId,
      type: 'approval',
      config: {
        title: '人工审批',
        approver_role: 'finance_lead',
        payload_fields: Array.from(new Set(preferred)).slice(0, 4),
      },
      output_schema: {
        type: 'object',
        properties: { decision: { type: 'string' }, comment: { type: 'string' } },
      },
    };
    const positions = { ...(currentIr.ui?.positions ?? {}) };
    positions[nodeId] = { x: 620, y: 60 + counter * 40 };
    const nextIr: WorkflowIR = {
      ...currentIr,
      nodes: [...currentIr.nodes, newNode],
      ui: { ...(currentIr.ui ?? {}), positions },
    };
    setIr(nextIr);
    setInitialCanvas(toCanvasJSON(nextIr));
    setCanvasKey((prev) => prev + 1);
    setSelectedNodeId(nodeId);
  };

  const handleSaveDraft = async () => {
    if (previewVersion) {
      return;
    }
    const currentIr = exportCurrentIr();
    setIr(currentIr);
    setDraftStatus('草稿保存中…');
    try {
      const options: { title?: string; expectedRevision?: number } = { title: currentIr.title };
      if (draftRevision !== null) {
        options.expectedRevision = draftRevision;
      }
      const saved = await saveWorkflowDraft(DEFAULT_API_BASE, currentIr.workflow_id, currentIr, options);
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
      const record = await getWorkflowDraft(DEFAULT_API_BASE, ir.workflow_id);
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
      setIr(backup.ir);
      setInitialCanvas(backup.canvas);
      setCanvasKey((prev) => prev + 1);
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
            : await getWorkflowVersion(DEFAULT_API_BASE, ir.workflow_id, value);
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
        setIr(detail.ir_snapshot);
        setInitialCanvas(toCanvasJSON(detail.ir_snapshot));
        setCanvasKey((prev) => prev + 1);
        if (!detail.ir_snapshot.nodes.some((node) => node.id === selectedNodeId)) {
          setSelectedNodeId(detail.ir_snapshot.nodes[0]?.id ?? '');
        }
        setNodeStates({});
        setVersionStatus(`只读预览 ${versionLabelOf(detail)}`);
      } catch (error) {
        setVersionStatus(error instanceof Error ? error.message : String(error));
      }
    })();
  };

  const handleOpenPublish = () => {
    if (previewVersion) {
      return;
    }
    const currentIr = exportCurrentIr();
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
      const published = await publishWorkflow(DEFAULT_API_BASE, ir.workflow_id, options);
      setPublishModalOpen(false);
      setPublishResult(published);
      await refreshVersions(ir.workflow_id);
    } catch (error) {
      const info = classifyPublishFailure(error);
      setPublishError(info.message);
      setPublishConflict(info.kind === 'conflict');
    } finally {
      setPublishBusy(false);
    }
  };

  const handleResumeTodo = async (
    item: ApprovalInterrupt,
    decision: ApprovalDecision,
    comment: string,
    requestId: string,
  ) => {
    await resumeApprovalInterrupt(
      DEFAULT_API_BASE,
      item.run_id,
      item.interrupt_id,
      decision,
      comment,
      requestId,
    );
    waitingApprovalRef.current = false;
    setTodos((prev) => prev.filter((t) => t.interrupt_id !== item.interrupt_id));
    setNodeStates((prev) => {
      const current = prev[item.node_id];
      return current && current.status === 'waiting'
        ? { ...prev, [item.node_id]: { ...current, status: 'running' } }
        : prev;
    });
    if (!sseOpenRef.current) {
      void openRunStream(item.run_id, lastSeqRef.current);
    }
  };

  const handleApprovalConfigChange = (configKey: string, value: unknown) => {
    if (previewVersion || !selectedNode || selectedNode.type !== 'approval') {
      return;
    }
    const nodeId = selectedNode.id;
    setIr((prev) => updateApprovalConfigInIR(prev, nodeId, { [configKey]: value }));
    const ctx = ctxRef.current;
    const entity = ctx?.document.getNode(nodeId);
    if (entity) {
      const formModel = entity.getData(FlowNodeFormData).formModel;
      if (isFormModelV2(formModel)) {
        formModel.setValueIn(configKey, value);
      }
    }
  };

  const handleMappingChange = (key: string, nextValue: IFlowValue) => {
    if (previewVersion || !selectedNode) {
      return;
    }
    const nodeId = selectedNode.id;
    const group = bindingGroupForType(selectedNode.type);
    setIr((prev) => updateBindingInIR(prev, nodeId, key, nextValue));
    const ctx = ctxRef.current;
    const entity = ctx?.document.getNode(nodeId);
    if (!entity || !group) {
      return;
    }
    const formModel = entity.getData(FlowNodeFormData).formModel;
    if (isFormModelV2(formModel)) {
      formModel.setValueIn(`${group}.${key}`, nextValue);
    }
  };

  const handleBranchesChange = (nextBranches: ConditionBranch[]) => {
    if (previewVersion || !selectedNode || selectedNode.type !== 'condition') {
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

    setIr((prev) => {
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

    const ctx = ctxRef.current;
    const entity = ctx?.document.getNode(nodeId);
    if (!entity) {
      return;
    }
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
  };

  const handleIssueLocate = (issue: ValidationIssue) => {
    if (issue.node_id) {
      setSelectedNodeId(issue.node_id);
    }
    setHighlightedFieldPath(issue.field_path ?? null);
    const ctx = ctxRef.current;
    if (!ctx || !issue.node_id) {
      return;
    }
    try {
      const entity = ctx.document.getNode(issue.node_id);
      if (entity) {
        ctx.document.selectServices.selectNodeAndFocus(entity);
      }
    } catch {
      // jsdom or viewport not ready: inspector selection still locates the node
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

  const upstreamOptions = useMemo(() => {
    if (!selectedNode) {
      return [];
    }
    return serverCatalog?.[selectedNode.id] ?? computeUpstreamOptions(ir, selectedNode.id);
  }, [ir, selectedNode, serverCatalog]);

  const selectedNodeState = selectedNode ? nodeStates[selectedNode.id] : undefined;
  const bindings = selectedNode ? getNodeBindings(selectedNode) : {};
  const selectedGroup = selectedNode ? bindingGroupForType(selectedNode.type) : null;
  const canCancelRun = activeRunId !== null && !runTerminal && !cancelPending;

  const statusContextValue = useMemo(
    () => ({
      statuses: nodeStates,
      selectedNodeId: selectedNode?.id ?? null,
      onSelectNode: (nodeId: string) => setSelectedNodeId(nodeId),
    }),
    [nodeStates, selectedNode],
  );

  const renderBindingRow = (key: string, flowValue: IFlowValue) => {
    const refText = Array.isArray(flowValue.content) ? JSON.stringify(flowValue.content) : '';
    const constantText =
      typeof flowValue.content === 'object' && flowValue.content !== null
        ? JSON.stringify(flowValue.content)
        : String(flowValue.content ?? '');
    const fieldPath = `${selectedGroup ?? 'config'}.${key}`;
    const highlighted =
      fieldPathMatches(highlightedFieldPath, fieldPath) ||
      fieldPathMatches(highlightedFieldPath, `config.${fieldPath}`);
    return (
      <div
        className={`wf-mapping-row${highlighted ? ' wf-field-highlight' : ''}`}
        key={key}
        data-testid={`wf.mapping.row.${selectedNode?.id}.${key}`}
        data-field-path={fieldPath}
        data-highlighted={highlighted ? 'true' : 'false'}
      >
        <div className="wf-mapping-label">{MAPPING_LABELS[key] ?? key}</div>
        <select
          aria-label={`${key}绑定方式`}
          data-testid={`wf.mapping.mode.${selectedNode?.id}.${key}`}
          value={flowValue.type}
          disabled={previewVersion !== null}
          onChange={(event) => {
            if (previewVersion) {
              return;
            }
            const mode = event.target.value;
            if (mode === 'ref') {
              const first = upstreamOptions[0];
              handleMappingChange(
                key,
                first
                  ? { type: 'ref', content: [first.node_id, first.field] }
                  : { type: 'ref', content: [] },
              );
            } else if (mode === 'constant') {
              handleMappingChange(key, { type: 'constant', content: '' });
            } else {
              handleMappingChange(key, { type: 'template', content: '' });
            }
          }}
        >
          <option value="ref">引用上游变量</option>
          <option value="constant">常量</option>
          <option value="template">文本模板</option>
        </select>
        {flowValue.type === 'ref' ? (
          <select
            aria-label={`${key}引用变量`}
            data-testid={`wf.mapping.value.${selectedNode?.id}.${key}`}
            value={refText}
            disabled={previewVersion !== null}
            onChange={(event) => {
              if (previewVersion || !event.target.value) {
                return;
              }
              handleMappingChange(key, {
                type: 'ref',
                content: JSON.parse(event.target.value) as string[],
              });
            }}
          >
            {refText &&
            !upstreamOptions.some(
              (o) => JSON.stringify([o.node_id, o.field]) === refText,
            ) ? (
              <option value={refText}>{refText}（非支配上游）</option>
            ) : null}
            {upstreamOptions.map((option) => (
              <option
                key={`${option.node_id}.${option.field}`}
                value={JSON.stringify([option.node_id, option.field])}
              >
                {option.label}
              </option>
            ))}
          </select>
        ) : flowValue.type === 'constant' ? (
          <input
            aria-label={`${key}常量值`}
            data-testid={`wf.mapping.value.${selectedNode?.id}.${key}`}
            value={constantText}
            disabled={previewVersion !== null}
            onChange={(event) =>
              handleMappingChange(key, {
                type: 'constant',
                content: parseConstantInput(event.target.value),
              })
            }
          />
        ) : (
          <input
            aria-label={`${key}模板文本`}
            data-testid={`wf.mapping.value.${selectedNode?.id}.${key}`}
            value={String(flowValue.content ?? '')}
            disabled={previewVersion !== null}
            onChange={(event) =>
              handleMappingChange(key, { type: 'template', content: event.target.value })
            }
          />
        )}
      </div>
    );
  };

  return (
    <div className="wf-app">
      <div className="wf-toolbar">
        <span className="wf-toolbar-title">工作流工作台 · {ir.title}</span>
        <label className="wf-input-item">
          模板
          <select
            aria-label="选择工作流模板"
            data-testid="wf.template.select"
            value={
              ir.workflow_id === 'invoice_minimal' ||
              ir.workflow_id === 'invoice_condition' ||
              ir.workflow_id === 'invoice_approval' ||
              ir.workflow_id === 'invoice_parallel'
                ? ir.workflow_id
                : 'invoice_condition'
            }
            onChange={(e) => handleTemplateChange(e.target.value)}
          >
            <option value="invoice_condition">条件分支审核（含金额分级）</option>
            <option value="invoice_minimal">最小线性模板</option>
            <option value="invoice_approval">发票人工审批（含通过/驳回）</option>
            <option value="invoice_parallel">并行审核（并行开始/汇合）</option>
          </select>
        </label>
        <button
          type="button"
          className="wf-btn"
          data-testid="wf.approval.template-button"
          onClick={() => handleTemplateChange('invoice_approval')}
        >
          加载发票审批模板
        </button>
        <button
          type="button"
          className="wf-btn"
          data-testid="wf.parallel.template-button"
          onClick={() => handleTemplateChange('invoice_parallel')}
        >
          加载并行审核模板
        </button>
        <button
          type="button"
          className="wf-btn"
          data-testid="wf.parallel.add-fork"
          onClick={() => handleAddParallelNode('parallel_fork')}
        >
          添加并行开始
        </button>
        <button
          type="button"
          className="wf-btn"
          data-testid="wf.parallel.add-join"
          onClick={() => handleAddParallelNode('parallel_join')}
        >
          添加并行汇合
        </button>
        <button
          type="button"
          className="wf-btn"
          data-testid="wf.approval.add-node"
          onClick={handleAddApprovalNode}
        >
          添加审批节点
        </button>
        <button
          type="button"
          className="wf-btn"
          data-testid="wf.draft.save"
          disabled={previewVersion !== null}
          onClick={() => void handleSaveDraft()}
        >
          保存草稿
        </button>
        <span className="wf-draft-revision" data-testid="wf.draft.revision">
          {draftRevision !== null ? `revision ${draftRevision}` : 'revision 未加载'}
        </span>
        <button
          type="button"
          className="wf-btn"
          data-testid="wf.draft.load"
          onClick={() => void handleLoadDraft()}
        >
          加载草稿
        </button>
        <label className="wf-input-item">
          发票号码
          <input
            aria-label="试运行发票号码"
            data-testid="wf.input.invoice_no"
            value={inputText.invoice_no}
            onChange={(e) => setInputText((prev) => ({ ...prev, invoice_no: e.target.value }))}
          />
        </label>
        <label className="wf-input-item">
          金额
          <input
            aria-label="试运行金额"
            data-testid="wf.input.amount"
            value={inputText.amount}
            onChange={(e) => setInputText((prev) => ({ ...prev, amount: e.target.value }))}
          />
        </label>
        <button
          type="button"
          className="wf-btn wf-btn-primary"
          data-testid="wf.run.button"
          disabled={isRunning}
          onClick={() => void handleTrialRun()}
        >
          {isRunning ? '运行中…' : '试运行'}
        </button>
        <button
          type="button"
          className="wf-btn"
          data-testid="wf.cancel.button"
          disabled={!canCancelRun}
          onClick={() => void handleCancelRun()}
        >
          取消运行
        </button>
        <button
          type="button"
          className="wf-btn"
          data-testid="wf.validate.button"
          onClick={() => void handleValidate()}
        >
          检查流程
        </button>
        <span className="wf-run-status" data-testid="wf.run.status">
          {runStatusText}
        </span>
        {runModeText ? (
          <span className="wf-run-mode-badge" data-testid="wf.run.mode-badge">
            {runModeText}
          </span>
        ) : null}
        <span className="wf-reject-reason" data-testid="wf.reject-reason">
          {rejectInfo?.reason ?? ''}
        </span>
        <span className="wf-draft-status" data-testid="wf.draft.status">
          {draftStatus}
        </span>
        <div className="wf-toolbar-publish-group">
          <label className="wf-input-item">
            已发布版本
            <select
              aria-label="选择已发布版本"
              data-testid="wf.version.select"
              value={selectedVersion}
              onChange={(event) => handleVersionChange(event.target.value)}
            >
              <option value="">当前草稿 (revision {draftRevision ?? '-'})</option>
              {mapVersionOptions(versions).map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className="wf-btn wf-btn-small"
            data-testid="wf.version.refresh"
            onClick={() => void refreshVersions(ir.workflow_id)}
          >
            刷新
          </button>
          <button
            type="button"
            className="wf-btn wf-btn-publish"
            data-testid="wf.publish.button"
            disabled={previewVersion !== null}
            onClick={handleOpenPublish}
          >
            发布上线
          </button>
          {versionStatus ? (
            <span className="wf-version-status" data-testid="wf.version.status">
              {versionStatus}
            </span>
          ) : null}
        </div>
      </div>

      {draftConflict ? (
        <div className="wf-conflict-banner" role="alert" data-testid="wf.draft.conflict">
          <span>{draftStatus || '草稿已被他人修改，请刷新合并后再保存'}</span>
          <button
            type="button"
            className="wf-btn wf-btn-small"
            data-testid="wf.draft.reload-latest"
            onClick={() => void handleLoadDraft()}
          >
            加载最新草稿
          </button>
        </div>
      ) : null}
      {previewVersion ? (
        <div className="wf-preview-banner" data-testid="wf.version.preview-banner">
          <span>
            正在只读预览已发布版本 {versionLabelOf(previewVersion)}（不影响当前草稿；ir_sha256: {shortSha256(previewVersion.ir_sha256)}）
          </span>
          <button
            type="button"
            className="wf-btn wf-btn-small"
            data-testid="wf.version.back-to-draft"
            onClick={handleReturnToDraft}
          >
            返回当前草稿
          </button>
        </div>
      ) : null}
      {publishResult ? (
        <div className="wf-publish-result" data-testid="wf.publish.result">
          发布成功：不可变版本 {versionLabelOf(publishResult)}，ir_sha256: {publishResult.ir_sha256}
        </div>
      ) : null}

      <div className="wf-body">
        <div className="wf-main-column">
          <div className="wf-canvas">
            <NodeStatusContext.Provider value={statusContextValue}>
              <FreeLayoutEditor
                key={canvasKey}
                ref={ctxRef}
                nodeRegistries={appNodeRegistries}
                materials={{ renderDefaultNode: RenderDefaultNode }}
                nodeEngine={{ enable: true }}
                canAddLine={canAddLine}
                isErrorLine={freeLayoutIsErrorLine}
                isDisabledPort={freeLayoutIsDisabledPort}
                initialData={initialCanvas}
              />
            </NodeStatusContext.Provider>
          </div>

          <ApprovalTodoPanel todos={todos} onAction={handleResumeTodo} />

          <div className="wf-output-strip" data-testid="wf.output.panel">
            <div className="wf-panel-title">试运行输出</div>
            {runError ? (
              <div className="wf-run-error" role="alert" data-testid="wf.run.error">
                {runError}
              </div>
            ) : null}
            <pre className="wf-output-pre" data-testid="wf.run.output">
              {runOutput !== undefined ? JSON.stringify(runOutput, null, 2) : ''}
            </pre>
          </div>
        </div>

        <aside className="wf-inspector" data-testid="wf.inspector">
          <div className="wf-panel-title">节点配置</div>
          <label className="wf-field">
            <span>选择节点</span>
            <select
              aria-label="选择要配置的节点"
              data-testid="wf.inspector.node-select"
              value={selectedNode?.id ?? ''}
              onChange={(event) => {
                setSelectedNodeId(event.target.value);
                setHighlightedFieldPath(null);
              }}
            >
              {ir.nodes.map((node) => (
                <option key={node.id} value={node.id}>
                  {nodeTitleInIr(node)} ({node.id})
                </option>
              ))}
            </select>
          </label>

          {selectedNode ? (
            <>
              {selectedNode.type === 'condition' ? (
                <ConditionEditor
                  node={selectedNode}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  onChange={handleBranchesChange}
                />
              ) : selectedNode.type === 'approval' ? (
                <ApprovalEditor
                  node={selectedNode}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  onChange={handleApprovalConfigChange}
                />
              ) : selectedNode.type === 'parallel_fork' || selectedNode.type === 'parallel_join' ? (
                <div className="wf-parallel-hint" data-testid="wf.parallel.hint">
                  {selectedNode.type === 'parallel_fork'
                    ? '并行开始：从 branch_1、branch_2 分支端口连出至少 2 条分支，每条分支最终汇入同一个并行汇合节点。'
                    : '并行汇合：接收同一并行开始的全部支路入边，待所有分支完成后执行一次，下游可引用各分支产出。'}
                </div>
              ) : (
                <>
                  <div className="wf-subsection-title">
                    {selectedGroup
                      ? '输入数据映射'
                      : '开始节点（参数来自上方输入表单）'}
                  </div>
                  {Object.entries(bindings).map(([key, value]) => renderBindingRow(key, value))}
                </>
              )}
              {selectedGroup || selectedNode.type === 'condition' ? (
                <div className="wf-scope-tip" data-testid="wf.scope.tip">
                  变量选择器仅列支配上游（所有路径必经的上游）字段，互斥分支内字段不可直接引用。
                </div>
              ) : null}
              <div className="wf-subsection-title">节点运行详情</div>
              <div className="wf-detail-text">
                状态：{selectedNodeState?.status ?? '未运行'}
              </div>
              <pre className="wf-output-pre" data-testid="wf.selected-node.output">
                {selectedNodeState?.output !== undefined
                  ? JSON.stringify(selectedNodeState.output, null, 2)
                  : ''}
              </pre>
            </>
          ) : null}

          <div className="wf-subsection-title">流程检查结果</div>
          <div className="wf-validation-summary" data-testid="wf.validation.summary">
            {validationSummary}
          </div>
          <div className="wf-validation-list" data-testid="wf.validation.panel">
            {(validationIssues ?? []).map((issue, index) => (
              <button
                key={`${issue.code}-${index}`}
                type="button"
                className="wf-validation-item"
                data-testid={`wf.validation.issue.${index}`}
                data-node-id={issue.node_id ?? ''}
                data-field-path={issue.field_path ?? ''}
                onClick={() => handleIssueLocate(issue)}
              >
                <div className="wf-validation-msg">{issue.message_zh}</div>
                {issue.field_path ? (
                  <div className="wf-validation-field">字段位置：{issue.field_path}</div>
                ) : null}
                {issue.suggestion_zh ? (
                  <div className="wf-validation-suggestion">{issue.suggestion_zh}</div>
                ) : null}
              </button>
            ))}
          </div>
        </aside>
      </div>
      {validationModalOpen ? (
        <ValidationReportModal
          valid={validationValid}
          summary={validationSummary}
          issues={validationIssues ?? []}
          onClose={() => setValidationModalOpen(false)}
          onLocate={handleIssueLocate}
        />
      ) : null}
      {publishModalOpen ? (
        <PublishConfirmModal
          revision={draftRevision}
          sha256={publishSha}
          changeNote={publishNote}
          errorMessage={publishError}
          conflict={publishConflict}
          busy={publishBusy}
          onChangeNote={setPublishNote}
          onConfirm={() => void handleConfirmPublish()}
          onCancel={() => setPublishModalOpen(false)}
          onReloadLatest={() => {
            setPublishModalOpen(false);
            void handleLoadDraft();
          }}
        />
      ) : null}
    </div>
  );
}
