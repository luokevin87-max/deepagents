import { useCallback, useEffect, useRef, useState } from 'react';
import {
  DEFAULT_API_BASE,
  cancelWorkflowRun,
  consumeRunSseWithReconnect,
  listInterruptTodos,
  resumeApprovalInterrupt,
  startDraftTrialRun,
  validateWorkflowIr,
} from '../api/workflow-api';
import type {
  ApprovalDecision,
  ApprovalInterrupt,
  NodeRunState,
  RunEventEnvelope,
} from '../types/workflow-ir';
import { pinTrialSnapshot, trialRunModeLabel } from '../versioning';
import { mergeInterruptTodos, trialInputFields } from './designer-constants';
import type { useCanvasHistory } from './use-canvas-history';
import type { useWorkflowDesignerState } from './use-workflow-designer-state';

type DesignerBase = ReturnType<typeof useWorkflowDesignerState>;
type CanvasControls = ReturnType<typeof useCanvasHistory>;

/** Trial-run state, SSE consumption, cancellation, todo resume, and validation. */
export function useWorkflowRun(base: DesignerBase, _canvas: CanvasControls) {
  const {
    ir,
    setIr,
    inputText,
    authFetch,
    identity,
    canTrialRun,
    setIsRunning,
    exportCurrentIr,
    lastSnapshotRef,
    activeView,
    setValidationIssues,
    setValidationSummary,
    setValidationValid,
    setValidationModalOpen,
    setServerCatalog,
    setHighlightedFieldPath,
    setHighlightedIssueKey,
  } = base;
  const [nodeStates, setNodeStates] = useState<Record<string, NodeRunState>>({});
  const [runStatusText, setRunStatusText] = useState<string>('未运行');
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const [runTerminal, setRunTerminal] = useState<boolean>(true);
  const [cancelPending, setCancelPending] = useState<boolean>(false);
  const [runOutput, setRunOutput] = useState<unknown>(undefined);
  const [runError, setRunError] = useState<string | null>(null);
  const [runModeText, setRunModeText] = useState<string>('');
  const [todos, setTodos] = useState<ApprovalInterrupt[]>([]);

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
    setTodos([]);
    listInterruptTodos(DEFAULT_API_BASE, 'pending', authFetch)
      .then((items) => {
        if (!cancelled) {
          setTodos(items);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [identity, authFetch]);

  const prevActiveViewRef = useRef<string>(activeView);
  useEffect(() => {
    if (prevActiveViewRef.current === activeView) {
      return undefined;
    }
    prevActiveViewRef.current = activeView;
    if (activeView !== 'designer') {
      return undefined;
    }
    let cancelled = false;
    listInterruptTodos(DEFAULT_API_BASE, 'pending', authFetch)
      .then((items) => {
        if (!cancelled && Array.isArray(items)) {
          setTodos(items);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [activeView, authFetch]);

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
        const rawPayload =
          data.payload && typeof data.payload === 'object'
            ? (data.payload as Record<string, unknown>)
            : {};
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
    if (event.type === 'node.started' || event.type === 'node.completed' || event.type === 'node.failed') {
      const nodeId = typeof data.node_id === 'string' ? data.node_id : '';
      if (!nodeId) {
        return;
      }
      const nextStatus =
        event.type === 'node.started' ? 'running' : event.type === 'node.completed' ? 'succeeded' : 'failed';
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
  }, [setIsRunning]);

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
    [handleEvent, authFetch, setIsRunning],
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
    const currentIr = pinTrialSnapshot(exportCurrentIr());
    setIr(currentIr);
    const schema =
      currentIr.input_schema && Object.keys(currentIr.input_schema).length > 0
        ? currentIr.input_schema
        : ir.input_schema;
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

  const resetRunForTemplate = useCallback(() => {
    sseGenRef.current += 1;
    sseAbortRef.current?.abort();
    sseOpenRef.current = false;
    waitingApprovalRef.current = false;
    setActiveRunId(null);
    setRunTerminal(true);
    setIsRunning(false);
    setNodeStates({});
    setRunOutput(undefined);
    setRunStatusText('未运行');
    setRunError(null);
  }, [setIsRunning]);

  const canCancelRun = activeRunId !== null && !runTerminal && !cancelPending;

  return {
    nodeStates,
    setNodeStates,
    runStatusText,
    setRunStatusText,
    activeRunId,
    setActiveRunId,
    runTerminal,
    setRunTerminal,
    runOutput,
    setRunOutput,
    runError,
    setRunError,
    runModeText,
    cancelPending,
    todos,
    setTodos,
    handleEvent,
    openRunStream,
    handleCancelRun,
    handleTrialRun,
    handleValidate,
    handleResumeTodo,
    canCancelRun,
    resetRunForTemplate,
  };
}
