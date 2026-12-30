import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  FlowNodeFormData,
  FreeLayoutEditor,
  isFormModelV2,
} from '@flowgram.ai/free-layout-editor';
import type { FreeLayoutPluginContext, WorkflowContentChangeEvent, WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { ApprovalCenter } from './approval-center';
import { ApprovalEditor } from './approval-editor';
import { ApprovalTodoPanel } from './approval-todo-panel';
import { DynamicWorkflowsPanel } from './dynamic-workflows';
import { ConditionEditor } from './condition-editor';
import {
  createCycleGuardCanAddLine,
  freeLayoutIsDisabledPort,
  freeLayoutIsErrorLine,
} from './cycle-guard';
import type { LineRejectInfo } from './cycle-guard';
import { appNodeRegistries, conditionPortsForBranches, RenderDefaultNode } from './nodes';
import { NodeStatusContext } from './node-status-context';
import {
  AgentInspector,
  MappingInspector,
  ParallelInspector,
  StartInspector,
  ToolInspector,
} from './node-forms';
import {
  ADDABLE_NODE_TYPES,
  buildNodeJSON,
  buildSubgraphNodeFromModule,
  duplicateNodeJSON,
  isForbiddenNodeType,
  nextNodeId,
  nextNodePosition,
} from './node-library';
import { SubgraphInspector } from './subgraph-editor';
import { IDENTITY_PRESETS, buildIdentitySelection, createAuthFetch } from './identity';
import { ALL_PERMISSION_NAMES } from './identity';
import { defaultRegistryCatalog, filterNonInvoicePresets, roleOptionsFromCatalog } from './registry-catalog';
import {
  FALLBACK_BUSINESS_TEMPLATES,
  isBusinessTemplateKey,
  mergeBusinessTemplates,
} from './business-templates';
import type { BusinessTemplateItem } from './business-templates';
import type { JsonSchema, RegistryCatalog } from './registry-catalog';
import { isEditableTarget, undoRedoShortcut } from './undo-redo';
import { forbiddenExpressionIssues, issueIndexIn } from './validation-helpers';
import {
  DEFAULT_API_BASE,
  cancelWorkflowRun,
  consumeRunSseWithReconnect,
  fetchBusinessTemplates,
  fetchMe,
  fetchRegistryCatalog,
  getWorkflowDraft,
  getWorkflowVersion,
  listInterruptTodos,
  listPublishedModules,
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
import { GENERIC_APPROVAL_IR } from './templates/generic';
import {
  bindingGroupForType,
  cloneJson,
  computeUpstreamOptions,
  fromCanvasJSON,
  getConditionBranches,
  removeNodeConfigKeyInIR,
  sameIrSnapshot,
  toCanvasJSON,
  updateApprovalConfigInIR,
  updateBindingInIR,
  updateConditionBranchesInIR,
  updateNodeConfigInIR,
} from './workflow-adapter/adapter';
import type {
  ApprovalDecision,
  ApprovalInterrupt,
  ConditionBranch,
  IFlowValue,
  IRNode,
  ModuleItem,
  NodeRunState,
  RunEventEnvelope,
  ValidationIssue,
  VariableOption,
  WorkflowIR,
  WorkflowVersion,
} from './types/workflow-ir';
import '@flowgram.ai/free-layout-editor/index.css';
import './styles.css';

const INITIAL_TEMPLATE: WorkflowIR = cloneJson(CONDITION_INVOICE_IR);
const GENERIC_TEMPLATE_KEY = GENERIC_APPROVAL_IR.workflow_id;
const GENERIC_GUIDE_TEXT =
  '通用起步模板：填写「事项标题」与「涉及金额」后点试运行。金额 ≥ 10000 时进入「负责人审批」（部门经理 dept_manager），低于 1 万自动通过；可在画布上增删或替换任意节点。';
const LEGACY_DEMO_OPTION_LIST: Array<{ value: string; label: string }> = [
  { value: 'invoice_condition', label: '条件分支审核（含金额分级）' },
  { value: 'invoice_minimal', label: '最小线性模板' },
  { value: 'invoice_approval', label: '发票人工审批（含通过/驳回）' },
  { value: 'invoice_parallel', label: '并行审核（并行开始/汇合）' },
];

const PALETTE_SHORT_LABEL: Record<string, string> = {
  subgraph: '子流程引用',
};

const PALETTE_SHORT_DESC: Record<string, string> = {
  agent: '大模型处理任务',
  tool: '调用业务接口',
  assign: '拼装输出字段',
  condition: '按条件分流',
  approval: '等人审批放行',
  parallel_fork: '扇出并行分支',
  parallel_join: '等待分支汇合',
  subgraph: '引用已发布流程',
  end: '输出最终结果',
};

const PALETTE_ICONS: Record<string, string> = {
  agent: 'M12 3v3M8 6h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2ZM9 12h.01M15 12h.01M9 16h6',
  tool: 'M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.5 2.5-2.4-.6-.6-2.4 2.5-2.5Z',
  assign: 'M4 7h6M4 12h6M4 17h6M14 7h6M14 12h6M14 17h4',
  condition: 'M6 3v12M6 7h7l4 4-4 4H6',
  approval: 'M12 3l7 3v5c0 4.5-3 8-7 10-4-2-7-5.5-7-10V6l7-3ZM9 12l2 2 4-4',
  parallel_fork: 'M4 12h4m0 0c4 0 4-7 8-7h4m-12 7c4 0 4 7 8 7h4m-6-10 3-3-3-3m3 13 3 3-3 3',
  parallel_join: 'M20 12h-4m0 0c-4 0-4-7-8-7H4m12 7c-4 0-4 7-8 7H4m6-13L7 5l3-3M7 16l-3 3 3 3',
  subgraph: 'M4 5h6v6H4zM14 13h6v6h-6zM10 8h4a3 3 0 0 1 3 3v2M7 11v5a3 3 0 0 0 3 3h4',
  end: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18ZM9 9h6v6H9z',
};

function resolveInitialDemoPresets(prop?: boolean): boolean {
  if (typeof prop === 'boolean') {
    return prop;
  }
  try {
    return new URLSearchParams(window.location.search).get('demo') === '1';
  } catch {
    return false;
  }
}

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
function nodeTitleInIr(node: WorkflowIR['nodes'][number]): string {
  const raw = node.config.title;
  return typeof raw === 'string' && raw ? raw : node.id;
}

interface TrialInputField {
  name: string;
  title: string;
  type: string;
  required: boolean;
}

const TRIAL_FIELD_DEFAULT_TEXT: Record<string, string> = {
  ...DEFAULT_RUN_INPUT_TEXT,
  contract_no: 'HT-2026-001',
  expense_no: 'BX-2026-001',
  applicant: '张三',
  request_title: '团队办公用品采购申请',
};

function trialInputFields(schema: Record<string, unknown> | undefined): TrialInputField[] {
  const rawProps =
    schema && schema.properties && typeof schema.properties === 'object'
      ? (schema.properties as Record<string, Record<string, unknown>>)
      : {};
  const rawRequired = schema && Array.isArray(schema.required) ? (schema.required as unknown[]).map(String) : [];
  const requiredSet = new Set(rawRequired);
  return Object.entries(rawProps).map(([name, spec]) => ({
    name,
    title: spec && typeof spec.title === 'string' && spec.title ? spec.title : name,
    type: spec && typeof spec.type === 'string' ? spec.type : 'string',
    required: requiredSet.has(name),
  }));
}

function defaultTrialFieldText(field: TrialInputField): string {
  if (field.name in TRIAL_FIELD_DEFAULT_TEXT) {
    return TRIAL_FIELD_DEFAULT_TEXT[field.name];
  }
  return field.type === 'number' || field.type === 'integer' ? '0' : '';
}

export interface AppProps {
  /** 开启内置演示样例（包含历史发票演示模板/助手/工具），默认关闭。 */
  initialDemoPresets?: boolean;
}

/** 工作台首屏：通用起步流程 + 左侧可视化节点库 + 右侧属性配置 + 试运行与发布。 */
export function App({ initialDemoPresets }: AppProps = {}) {
  const ctxRef = useRef<FreeLayoutPluginContext | null>(null);
  const initialDemoRef = useRef<boolean>(resolveInitialDemoPresets(initialDemoPresets));
  const initialTemplateRef = useRef<WorkflowIR>(cloneJson(initialDemoRef.current ? INITIAL_TEMPLATE : GENERIC_APPROVAL_IR));
  const [showDemoPresets, setShowDemoPresets] = useState<boolean>(initialDemoRef.current);
  const [ir, setIr] = useState<WorkflowIR>(() => cloneJson(initialTemplateRef.current));
  const [selectedNodeId, setSelectedNodeId] = useState<string>(() => (initialDemoRef.current ? 'verify_invoice' : 'amount_check'));
  const [rejectInfo, setRejectInfo] = useState<LineRejectInfo | null>(null);
  const [inputText, setInputText] = useState<Record<string, string>>(() => ({
    ...DEFAULT_RUN_INPUT_TEXT,
    request_title: '团队办公用品采购申请',
  }));
  const trialFields = trialInputFields(ir.input_schema);
  useEffect(() => {
    setInputText((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const field of trialInputFields(ir.input_schema)) {
        if (!(field.name in next) || next[field.name] === undefined) {
          next[field.name] = defaultTrialFieldText(field);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [ir.input_schema]);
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
  const [initialCanvas, setInitialCanvas] = useState<WorkflowJSON>(() => toCanvasJSON(initialTemplateRef.current));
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
  const [fullCatalog, setFullCatalog] = useState<RegistryCatalog>(() => defaultRegistryCatalog());
  const catalog = useMemo<RegistryCatalog>(
    () => (showDemoPresets ? fullCatalog : filterNonInvoicePresets(fullCatalog)),
    [fullCatalog, showDemoPresets],
  );
  const [highlightedIssueKey, setHighlightedIssueKey] = useState<string | null>(null);
  const [historyTick, setHistoryTick] = useState<number>(0);
  const [libraryType, setLibraryType] = useState<string>('agent');
  const [publishedModules, setPublishedModules] = useState<ModuleItem[]>([]);
  const [subgraphModuleChoice, setSubgraphModuleChoice] = useState<string>('');
  const [subgraphInsertPin, setSubgraphInsertPin] = useState<string>('');
  const [insertVersions, setInsertVersions] = useState<WorkflowVersion[]>([]);
  const [subgraphTargetVersions, setSubgraphTargetVersions] = useState<WorkflowVersion[]>([]);
  const previewReturnRef = useRef<{ ir: WorkflowIR; canvas: WorkflowJSON; selectedNodeId: string } | null>(null);
  const lastSeqRef = useRef<number>(0);
  const sseGenRef = useRef<number>(0);
  const sseOpenRef = useRef<boolean>(false);
  const sseAbortRef = useRef<AbortController | null>(null);
  const waitingApprovalRef = useRef<boolean>(false);
  const lastSnapshotRef = useRef<WorkflowIR>(cloneJson(initialTemplateRef.current));
  const undoStackRef = useRef<WorkflowIR[]>([]);
  const redoStackRef = useRef<WorkflowIR[]>([]);
  const restoringRef = useRef<boolean>(true);
  const suppressCanvasSyncRef = useRef<boolean>(false);
  const [activeView, setActiveView] = useState<'designer' | 'approval-center' | 'dynamic'>('designer');
  const [presetId, setPresetId] = useState<string>('local');
  const [customUserId, setCustomUserId] = useState<string>('');
  const [customRolesText, setCustomRolesText] = useState<string>('');
  const identity = useMemo(
    () => buildIdentitySelection(presetId, customUserId, customRolesText),
    [presetId, customUserId, customRolesText],
  );
  const identityHeadersRef = useRef<Record<string, string>>(identity.headers);
  identityHeadersRef.current = identity.headers;
  const authFetch = useMemo(() => createAuthFetch(() => identityHeadersRef.current), []);
  const [meInfo, setMeInfo] = useState<{ user_id: string; roles: string[]; permissions: string[] } | null>(null);
  const [businessTemplates, setBusinessTemplates] = useState<BusinessTemplateItem[]>(
    () => [...FALLBACK_BUSINESS_TEMPLATES],
  );
  useEffect(() => {
    let cancelled = false;
    fetchBusinessTemplates(DEFAULT_API_BASE, authFetch)
      .then((items) => {
        if (!cancelled) {
          setBusinessTemplates(mergeBusinessTemplates(items));
        }
      })
      .catch(() => {
        // Template catalog is optional: keep builtin fallback when mock/offline fails.
      });
    return () => {
      cancelled = true;
    };
  }, [authFetch]);
  const [permissions, setPermissions] = useState<string[]>(() => [...ALL_PERMISSION_NAMES]);
  const canEdit = permissions.includes('edit');
  const canPublish = permissions.includes('publish');
  const canTrialRun = permissions.includes('run') || permissions.includes('edit');
  const readonly = previewVersion !== null || isRunning || !canEdit;

  useEffect(() => {
    let cancelled = false;
    // Optimistic local preset permissions; /me is authoritative once it responds.
    setPermissions(identity.permissions);
    setMeInfo(null);
    fetchMe(DEFAULT_API_BASE, authFetch)
      .then((me) => {
        if (!cancelled && me && Array.isArray(me.permissions)) {
          setMeInfo(me);
          setPermissions(me.permissions);
        }
      })
      .catch(() => {
        // Backend unavailable or legacy mock without /me: keep derived preset permissions.
      });
    setTodos([]);
    listInterruptTodos(DEFAULT_API_BASE, 'pending', authFetch)
      .then((items) => {
        if (!cancelled) {
          setTodos(items);
        }
      })
      .catch(() => {
        // Ignore todo refresh failure when backend is not running or mocked.
      });
    return () => {
      cancelled = true;
    };
  }, [identity, authFetch]);

  useEffect(() => {
    return () => {
      sseAbortRef.current?.abort();
    };
  }, []);

  const prevActiveViewRef = useRef<string>(activeView);
  useEffect(() => {
    if (prevActiveViewRef.current === activeView) {
      return;
    }
    prevActiveViewRef.current = activeView;
    if (activeView !== 'designer') {
      return;
    }
    let cancelled = false;
    listInterruptTodos(DEFAULT_API_BASE, 'pending', authFetch)
      .then((items) => {
        if (!cancelled && Array.isArray(items)) {
          setTodos(items);
        }
      })
      .catch(() => {
        // Keep current list when refresh fails.
      });
    return () => {
      cancelled = true;
    };
  }, [activeView, authFetch]);

  useEffect(() => {
    restoringRef.current = false;
  }, [canvasKey]);

  useEffect(() => {
    let cancelled = false;
    fetchRegistryCatalog(DEFAULT_API_BASE, authFetch)
      .then((next) => {
        if (!cancelled) {
          setFullCatalog(next);
        }
      })
      .catch(() => {
        // 后端不可用或测试 mock 未提供 /registries 时使用内置默认目录
      });
    return () => {
      cancelled = true;
    };
  }, [authFetch]);

  const refreshVersions = useCallback(async (workflowId: string) => {
    try {
      const items = await listWorkflowVersions(DEFAULT_API_BASE, workflowId, authFetch);
      setVersions(items);
    } catch {
      setVersions([]);
    }
  }, [authFetch]);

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

  const selectedNodeForTarget = ir.nodes.find((node) => node.id === selectedNodeId) ?? ir.nodes[0];
  const selectedSubgraphTargetId =
    selectedNodeForTarget?.type === 'subgraph'
      ? String(selectedNodeForTarget.config.target_workflow_id ?? '')
      : '';

  useEffect(() => {
    if (!selectedSubgraphTargetId) {
      setSubgraphTargetVersions([]);
      return;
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
      return;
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

  const resetHistoryFor = useCallback((snapshot: WorkflowIR) => {
    lastSnapshotRef.current = snapshot;
    undoStackRef.current = [];
    redoStackRef.current = [];
    restoringRef.current = true;
    setHistoryTick((tick) => tick + 1);
  }, []);

  const applyIrMutation = useCallback((mutate: (prev: WorkflowIR) => WorkflowIR) => {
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
  }, []);

  const restoreSnapshot = useCallback((snapshot: WorkflowIR) => {
    restoringRef.current = true;
    lastSnapshotRef.current = snapshot;
    setIr(snapshot);
    setInitialCanvas(toCanvasJSON(snapshot));
    setCanvasKey((prev) => prev + 1);
    setSelectedNodeId((prev) => (snapshot.nodes.some((node) => node.id === prev) ? prev : (snapshot.nodes[0]?.id ?? '')));
    setHighlightedFieldPath(null);
    setHistoryTick((tick) => tick + 1);
  }, []);

  const performUndo = useCallback(() => {
    if (readonly || undoStackRef.current.length === 0) {
      return;
    }
    const previous = undoStackRef.current.pop() as WorkflowIR;
    redoStackRef.current.push(lastSnapshotRef.current);
    restoreSnapshot(previous);
  }, [readonly, restoreSnapshot]);

  const performRedo = useCallback(() => {
    if (readonly || redoStackRef.current.length === 0) {
      return;
    }
    const next = redoStackRef.current.pop() as WorkflowIR;
    undoStackRef.current.push(lastSnapshotRef.current);
    restoreSnapshot(next);
  }, [readonly, restoreSnapshot]);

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

  const handleCanvasContentChange = useCallback((ctx: FreeLayoutPluginContext, event: WorkflowContentChangeEvent) => {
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
    setSelectedNodeId((prev) => (next.nodes.some((node) => node.id === prev) ? prev : (next.nodes[0]?.id ?? '')));
    setHistoryTick((tick) => tick + 1);
  }, []);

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
          fetchImpl: authFetch,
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
    [handleEvent, authFetch],
  );

  const handleCancelRun = async () => {
    if (!activeRunId || runTerminal || cancelPending) {
      return;
    }
    setCancelPending(true);
    try {
      await cancelWorkflowRun(DEFAULT_API_BASE, activeRunId, authFetch);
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
    if (!canTrialRun) {
      setRunError('当前角色无试运行权限（需要 run 或 edit 权限）');
      return;
    }
    // Pin a deep snapshot at the click moment so later canvas edits never affect this run.
    const currentIr = pinTrialSnapshot(exportCurrentIr());
    setIr(currentIr);
    const schema = currentIr.input_schema && Object.keys(currentIr.input_schema).length > 0 ? currentIr.input_schema : ir.input_schema;
    const inputPayload: Record<string, unknown> = {};
    for (const field of trialInputFields(schema)) {
      const rawValue = inputText[field.name] ?? '';
      const trimmed = rawValue.trim();
      if (field.required && !trimmed) {
        setRunError(`请填写必填项：${field.title} (${field.name})`);
        setRunStatusText('未运行');
        return;
      }
      if (field.type === 'number' || field.type === 'integer') {
        if (!trimmed) {
          continue;
        }
        const numericValue = Number(rawValue);
        if (!Number.isFinite(numericValue)) {
          setRunError(`${field.title} (${field.name}) 必须是有效数字`);
          setRunStatusText('未运行');
          return;
        }
        inputPayload[field.name] = numericValue;
      } else {
        inputPayload[field.name] = rawValue;
      }
    }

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
      const handle = await startDraftTrialRun(DEFAULT_API_BASE, currentIr, inputPayload, authFetch);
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
    lastSnapshotRef.current = currentIr;
    setIr(currentIr);
    setHighlightedIssueKey(null);
    setValidationSummary('校验中…');
    try {
      const report = await validateWorkflowIr(DEFAULT_API_BASE, currentIr.workflow_id, currentIr, authFetch);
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
    resetHistoryFor(nextTemplate);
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
    setHighlightedIssueKey(null);
    setServerCatalog(undefined);
    setRejectInfo(null);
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

  const handleInsertSubgraphFromModule = async () => {
    if (readonly || !canEdit || !subgraphModuleChoice) {
      return;
    }
    const mod = publishedModules.find((item) => item.workflow_id === subgraphModuleChoice);
    if (!mod) {
      return;
    }
    const rawPin = Number(subgraphInsertPin);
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
        entity.ports.updateAllPorts(conditionPortsForBranches(getConditionBranches(selectedNode)));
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
      const saved = await saveWorkflowDraft(DEFAULT_API_BASE, currentIr.workflow_id, currentIr, options, authFetch);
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
      resetHistoryFor(backup.ir);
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
        resetHistoryFor(detail.ir_snapshot);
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
      authFetch,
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
    if (readonly || !selectedNode || selectedNode.type !== 'approval') {
      return;
    }
    const nodeId = selectedNode.id;
    applyIrMutation((prev) => updateApprovalConfigInIR(prev, nodeId, { [configKey]: value }));
    const ctx = ctxRef.current;
    const entity = ctx?.document.getNode(nodeId);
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
    const ctx = ctxRef.current;
    const entity = ctx?.document.getNode(nodeId);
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

    const ctx = ctxRef.current;
    const entity = ctx?.document.getNode(nodeId);
    if (!entity) {
      return;
    }
    withCanvasSyncSuppressed(() => {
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
  };

  const handleIssueLocate = (issue: ValidationIssue) => {
    if (issue.node_id) {
      setSelectedNodeId(issue.node_id);
    }
    setHighlightedFieldPath(issue.field_path ?? null);
    const index = issueIndexIn(validationIssues, issue);
    setHighlightedIssueKey(index >= 0 ? String(index) : null);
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

  /** 属性面板内联错误 → 反向高亮"检查流程"报告条目（双向定位）。 */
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
    const base = validationIssues ?? [];
    if (!selectedNode) {
      return base;
    }
    const extra = forbiddenExpressionIssues(ir).filter(
      (item) =>
        item.node_id === selectedNode.id &&
        !base.some((existing) => existing.node_id === item.node_id && existing.field_path === item.field_path),
    );
    return [...base, ...extra];
  }, [ir, selectedNode, validationIssues]);

  const selectedNodeState = selectedNode ? nodeStates[selectedNode.id] : undefined;
  const canCancelRun = activeRunId !== null && !runTerminal && !cancelPending;
  const canUndo = useMemo(() => undoStackRef.current.length > 0, [historyTick]);
  const canRedo = useMemo(() => redoStackRef.current.length > 0, [historyTick]);
  const canDeleteSelected = !!selectedNode && selectedNode.type !== 'start';

  const statusContextValue = useMemo(
    () => ({
      statuses: nodeStates,
      selectedNodeId: selectedNode?.id ?? null,
      onSelectNode: (nodeId: string) => setSelectedNodeId(nodeId),
    }),
    [nodeStates, selectedNode],
  );

  useEffect(() => {
    if (activeView !== 'designer') {
      return undefined;
    }
    const timer = window.setTimeout(() => {
      const host = document.querySelector<HTMLElement>('.wf-canvas');
      if (!host || host.clientWidth < 200 || host.clientHeight < 200) {
        return;
      }
      void ctxRef.current?.tools.fitView().catch(() => undefined);
    }, 120);
    return () => window.clearTimeout(timer);
  }, [canvasKey, activeView]);

  const templateOptionList = [
    { value: GENERIC_TEMPLATE_KEY, label: '通用事项审批' },
    ...(showDemoPresets ? LEGACY_DEMO_OPTION_LIST : []),
    ...businessTemplates
      .filter((item) => isBusinessTemplateKey(item.key))
      .map((item) => ({ value: item.key, label: item.title })),
  ];

  return (
    <div className="wf-app">
      <div className="wf-topbar">
        <div className="wf-view-tabs" role="tablist" aria-label="工作台视图切换">
          <button
            type="button"
            role="tab"
            aria-selected={activeView === 'designer'}
            className={`wf-view-tab${activeView === 'designer' ? ' wf-view-tab-active' : ''}`}
            data-testid="wf.view-tab.designer"
            onClick={() => setActiveView('designer')}
          >
            流程编排
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeView === 'approval-center'}
            className={`wf-view-tab${activeView === 'approval-center' ? ' wf-view-tab-active' : ''}`}
            data-testid="wf.view-tab.approval-center"
            onClick={() => setActiveView('approval-center')}
          >
            审批中心
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeView === 'dynamic'}
            className={`wf-view-tab${activeView === 'dynamic' ? ' wf-view-tab-active' : ''}`}
            data-testid="wf.view-tab.dynamic"
            onClick={() => setActiveView('dynamic')}
          >
            动态工作流
          </button>
        </div>
        <div className="wf-topbar-right">
          <label className="wf-demo-switch" title="开启后显示全部内置演示模板、助手与工具">
            <input
              type="checkbox"
              data-testid="wf.demo-presets.toggle"
              checked={showDemoPresets}
              onChange={(event) => setShowDemoPresets(event.target.checked)}
            />
            <span>内置演示样例</span>
          </label>
          <div className="wf-identity-bar">
          <label className="wf-input-item">
            当前身份
            <select
              aria-label="切换当前身份"
              data-testid="wf.identity.preset"
              value={presetId}
              onChange={(event) => setPresetId(event.target.value)}
            >
              {IDENTITY_PRESETS.map((option) => (
                <option key={option.id} value={option.id}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          {presetId === 'custom' ? (
            <>
              <input
                className="wf-identity-input"
                aria-label="自定义用户 ID"
                placeholder="用户 ID（X-User-Id）"
                data-testid="wf.identity.user-id"
                value={customUserId}
                onChange={(event) => setCustomUserId(event.target.value)}
              />
              <input
                className="wf-identity-input"
                aria-label="自定义角色列表"
                placeholder="角色（逗号分隔，如 finance_lead）"
                data-testid="wf.identity.roles"
                value={customRolesText}
                onChange={(event) => setCustomRolesText(event.target.value)}
              />
            </>
          ) : null}
          <span
            className="wf-identity-current"
            data-testid="wf.identity.current"
            title={`权限明细: ${permissions.join(', ') || '无'}`}
          >
            {meInfo?.user_id ?? identity.userId} · 角色 {(meInfo?.roles ?? identity.roles).join(', ') || '本地默认'} · 权限 {permissions.length} 项
          </span>
          </div>
        </div>
      </div>
      {activeView === 'approval-center' ? (
        <ApprovalCenter
          apiBase={DEFAULT_API_BASE}
          fetchImpl={authFetch}
          permissions={permissions}
        />
      ) : activeView === 'dynamic' ? (
        <DynamicWorkflowsPanel
          apiBase={DEFAULT_API_BASE}
          headers={identity.headers}
          onOpenApprovalCenter={() => setActiveView('approval-center')}
        />
      ) : (
      <div className="wf-designer-view" data-testid="wf.designer.view">
      <div className="wf-toolbar">
        <div className="wf-toolbar-row wf-toolbar-main-row">
          <div className="wf-toolbar-group">
            <span className="wf-toolbar-title">{ir.title}</span>
            <label className="wf-input-item">
              模板
              <select
                aria-label="选择工作流模板"
                data-testid="wf.template.select"
                value={ir.workflow_id}
                onChange={(e) => handleTemplateChange(e.target.value)}
              >
                {!templateOptionList.some((option) => option.value === ir.workflow_id) ? (
                  <option value={ir.workflow_id}>{ir.title}</option>
                ) : null}
                {templateOptionList.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
            {showDemoPresets ? (
              <>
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
              </>
            ) : null}
          </div>
          <div className="wf-toolbar-group">
            <button
              type="button"
              className="wf-btn"
              data-testid="wf.draft.save"
              disabled={readonly}
              onClick={() => void handleSaveDraft()}
            >
              保存草稿
            </button>
            <button
              type="button"
              className="wf-btn"
              data-testid="wf.draft.load"
              onClick={() => void handleLoadDraft()}
            >
              加载草稿
            </button>
            <span className="wf-draft-revision" data-testid="wf.draft.revision">
              {draftRevision !== null ? `revision ${draftRevision}` : 'revision 未加载'}
            </span>
            <span className="wf-draft-status" data-testid="wf.draft.status">
              {draftStatus}
            </span>
          </div>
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
              disabled={readonly || !canPublish}
              title={!canPublish ? '当前角色无 publish 权限，不可发布上线' : undefined}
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

        <div className="wf-toolbar-row">
          <div className="wf-toolbar-group wf-trial-group">
            <span className="wf-trial-tag">试运行输入</span>
            {trialFields.map((field) => (
              <label key={field.name} className="wf-input-item">
                {field.title}
                {field.required ? ' *' : ''}
                <input
                  aria-label={`试运行${field.title}`}
                  type={field.type === 'number' || field.type === 'integer' ? 'number' : 'text'}
                  inputMode={field.type === 'number' || field.type === 'integer' ? 'decimal' : undefined}
                  data-testid={`wf.input.${field.name}`}
                  value={inputText[field.name] ?? ''}
                  onChange={(e) => setInputText((prev) => ({ ...prev, [field.name]: e.target.value }))}
                />
              </label>
            ))}
            <button
              type="button"
              className="wf-btn wf-btn-primary"
              data-testid="wf.run.button"
              disabled={isRunning || !canTrialRun}
              title={!canTrialRun ? '当前角色无 run 或 edit 权限，不可试运行' : undefined}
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
          </div>
        </div>
      </div>

      {(() => {
        const guideItem = businessTemplates.find(
          (item) => item.key === ir.workflow_id || item.workflow_id === ir.workflow_id,
        );
        const guideText =
          guideItem?.operation_guide_zh ||
          guideItem?.description_zh ||
          (ir.workflow_id === GENERIC_TEMPLATE_KEY ? GENERIC_GUIDE_TEXT : undefined);
        return guideText ? (
          <div className="wf-template-guide" data-testid="wf.template.guide" title={guideText}>
            <span className="wf-template-guide-text">{guideText}</span>
          </div>
        ) : null;
      })()}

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
      {isRunning ? (
        <div className="wf-readonly-banner" data-testid="wf.readonly.banner">
          试运行进行中：画布已切换为只读，运行结束后可继续编辑
        </div>
      ) : null}
      {!canEdit ? (
        <div className="wf-readonly-banner" data-testid="wf.rbac.readonly-banner">
          当前角色无编辑权限，画布为只读模式
        </div>
      ) : null}
      {canEdit && !canPublish ? (
        <div className="wf-readonly-banner" data-testid="wf.rbac.no-publish-hint">
          当前角色无发布权限（publish），发布按钮已禁用
        </div>
      ) : null}

      <div className="wf-body">
        <aside className="wf-palette" aria-label="节点库面板" data-testid="wf.palette">
          <div className="wf-panel-title">节点库</div>
          <p className="wf-palette-desc">点击卡片添加节点到画布</p>
          <div className="wf-palette-quick">
            <select
              aria-label="选择要添加的节点类型"
              data-testid="wf.node.library.select"
              value={libraryType}
              disabled={readonly}
              onChange={(e) => setLibraryType(e.target.value)}
            >
              {ADDABLE_NODE_TYPES.map((item) => (
                <option key={item.type} value={item.type}>
                  {item.label}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="wf-btn wf-btn-small"
              data-testid="wf.node.library.add"
              disabled={readonly}
              onClick={() => handleAddNode(libraryType)}
            >
              添加节点
            </button>
          </div>
          <div className="wf-palette-grid">
            {ADDABLE_NODE_TYPES.map((item) => {
              const testId =
                item.type === 'parallel_fork'
                  ? 'wf.parallel.add-fork'
                  : item.type === 'parallel_join'
                    ? 'wf.parallel.add-join'
                    : item.type === 'approval'
                      ? 'wf.approval.add-node'
                      : `wf.palette.add.${item.type}`;
              return (
                <button
                  key={item.type}
                  type="button"
                  className={`wf-palette-card wf-palette-card--${item.type}`}
                  data-testid={testId}
                  data-node-type={item.type}
                  title={item.description}
                  disabled={readonly}
                  onClick={() => handleAddNode(item.type)}
                >
                  <span className="wf-palette-icon" aria-hidden="true">
                    <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
                      <path d={PALETTE_ICONS[item.type] ?? PALETTE_ICONS.assign} />
                    </svg>
                  </span>
                  <span className="wf-palette-card-title">
                    {PALETTE_SHORT_LABEL[item.type] ?? item.label}
                  </span>
                  <span className="wf-palette-card-sub">{PALETTE_SHORT_DESC[item.type] ?? ''}</span>
                </button>
              );
            })}
          </div>

          <div className="wf-palette-subflow">
            <div className="wf-subsection-title">引用已发布子流程</div>
            <label className="wf-field">
              <span>已发布子流程</span>
              <select
                aria-label="选择要插入的已发布子流程"
                data-testid="wf.subgraph.module-select"
                value={subgraphModuleChoice}
                disabled={readonly}
                onChange={(event) => setSubgraphModuleChoice(event.target.value)}
              >
                <option value="">请选择已发布子流程</option>
                {publishedModules.map((item) => (
                  <option key={item.workflow_id} value={item.workflow_id}>
                    {item.title} ({item.workflow_id}) · 最新 {item.version_label || `v${item.version}`}
                  </option>
                ))}
              </select>
            </label>
            <label className="wf-field">
              <span>固定版本</span>
              <select
                aria-label="选择插入子流程的固定版本"
                data-testid="wf.subgraph.insert-version"
                value={subgraphInsertPin}
                disabled={readonly || !subgraphModuleChoice}
                onChange={(event) => setSubgraphInsertPin(event.target.value)}
              >
                {!insertVersions.some((item) => !item.deprecated && String(item.version) === subgraphInsertPin) && subgraphInsertPin ? (
                  <option value={subgraphInsertPin}>v{subgraphInsertPin}</option>
                ) : null}
                {insertVersions
                  .filter((item) => !item.deprecated)
                  .map((item) => (
                    <option key={item.version} value={item.version}>
                      v{item.version}
                    </option>
                  ))}
              </select>
            </label>
            <button
              type="button"
              className="wf-btn wf-palette-insert-btn"
              data-testid="wf.subgraph.insert-button"
              disabled={readonly || !subgraphModuleChoice}
              onClick={() => void handleInsertSubgraphFromModule()}
            >
              从已发布子流程插入
            </button>
          </div>
        </aside>

        <div className="wf-main-column">
          <div className="wf-canvas">
            <div className="wf-canvas-top-tools">
              <button
                type="button"
                className="wf-btn wf-btn-small"
                data-testid="wf.undo.button"
                disabled={readonly || !canUndo}
                title="撤销 (Ctrl/Cmd+Z)"
                onClick={performUndo}
              >
                撤销
              </button>
              <button
                type="button"
                className="wf-btn wf-btn-small"
                data-testid="wf.redo.button"
                disabled={readonly || !canRedo}
                title="重做 (Shift+Ctrl/Cmd+Z)"
                onClick={performRedo}
              >
                重做
              </button>
            </div>
            <NodeStatusContext.Provider value={statusContextValue}>
              <FreeLayoutEditor
                key={canvasKey}
                ref={ctxRef}
                nodeRegistries={appNodeRegistries}
                materials={{ renderDefaultNode: RenderDefaultNode }}
                nodeEngine={{ enable: true }}
                readonly={readonly}
                canAddLine={canAddLine}
                isErrorLine={freeLayoutIsErrorLine}
                isDisabledPort={freeLayoutIsDisabledPort}
                onContentChange={handleCanvasContentChange}
                initialData={initialCanvas}
              />
            </NodeStatusContext.Provider>
            <div className="wf-canvas-hud">
              <span className="wf-canvas-tip">拖拽平移 · 滚轮缩放</span>
              <button
                type="button"
                className="wf-canvas-fit-btn"
                data-testid="wf.canvas.fit-view"
                onClick={() => {
                  void ctxRef.current?.tools.fitView();
                }}
              >
                适应视图
              </button>
            </div>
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
                setHighlightedIssueKey(null);
              }}
            >
              {ir.nodes.map((node) => (
                <option key={node.id} value={node.id}>
                  {nodeTitleInIr(node)} ({node.id})
                </option>
              ))}
            </select>
          </label>
          <div className="wf-node-actions">
            <button
              type="button"
              className="wf-btn wf-btn-small"
              data-testid="wf.node.duplicate"
              disabled={readonly || !selectedNode}
              onClick={handleDuplicateNode}
            >
              复制节点
            </button>
            <button
              type="button"
              className="wf-btn wf-btn-small"
              data-testid="wf.node.delete"
              disabled={readonly || !canDeleteSelected}
              onClick={handleDeleteNode}
            >
              删除节点
            </button>
          </div>

          {selectedNode ? (
            <>
              {selectedNode.type === 'condition' ? (
                <ConditionEditor
                  node={selectedNode}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  onLocateIssue={handleLocateIssueFromField}
                  onChange={handleBranchesChange}
                />
              ) : selectedNode.type === 'approval' ? (
                <ApprovalEditor
                  node={selectedNode}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  roleOptions={roleOptionsFromCatalog(catalog)}
                  onLocateIssue={handleLocateIssueFromField}
                  onChange={handleApprovalConfigChange}
                />
              ) : selectedNode.type === 'parallel_fork' || selectedNode.type === 'parallel_join' ? (
                <ParallelInspector kind={selectedNode.type} />
              ) : selectedNode.type === 'start' ? (
                <StartInspector schema={ir.input_schema as JsonSchema} />
              ) : selectedNode.type === 'agent' ? (
                <AgentInspector
                  node={selectedNode}
                  catalog={catalog}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  onConfigChange={handleNodeConfigPatch}
                  onMappingChange={handleMappingChange}
                  onLocateIssue={handleLocateIssueFromField}
                />
              ) : selectedNode.type === 'tool' ? (
                <ToolInspector
                  node={selectedNode}
                  catalog={catalog}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  onConfigChange={handleNodeConfigPatch}
                  onMappingChange={handleMappingChange}
                  onLocateIssue={handleLocateIssueFromField}
                />
              ) : selectedNode.type === 'subgraph' ? (
                <SubgraphInspector
                  node={selectedNode}
                  modules={publishedModules}
                  targetVersions={subgraphTargetVersions}
                  currentWorkflowId={ir.workflow_id}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  onConfigChange={handleNodeConfigPatch}
                  onMappingChange={handleMappingChange}
                  onOutputSchemaChange={handleNodeOutputSchemaChange}
                  onLocateIssue={handleLocateIssueFromField}
                />
              ) : (
                <MappingInspector
                  node={selectedNode}
                  group={selectedNode.type === 'end' ? 'outputs' : 'values'}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  onMappingChange={handleMappingChange}
                  onLocateIssue={handleLocateIssueFromField}
                />
              )}
              {selectedNode.type === 'agent' ||
              selectedNode.type === 'tool' ||
              selectedNode.type === 'assign' ||
              selectedNode.type === 'end' ||
              selectedNode.type === 'condition' ? (
                <div className="wf-scope-tip" data-testid="wf.scope.tip">
                  变量选择器仅列支配上游（所有路径必经的上游）字段，并按目标字段类型过滤；互斥分支内字段不可直接引用。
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
            {(validationIssues ?? []).map((issue, index) => {
              const active = highlightedIssueKey === String(index);
              return (
                <button
                  key={`${issue.code}-${index}`}
                  type="button"
                  className={`wf-validation-item${active ? ' wf-validation-item--active' : ''}`}
                  data-testid={`wf.validation.issue.${index}`}
                  data-node-id={issue.node_id ?? ''}
                  data-field-path={issue.field_path ?? ''}
                  data-highlighted={active ? 'true' : 'false'}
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
              );
            })}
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
      )}
    </div>
  );
}
