import { useCallback, useMemo, useRef, useState } from 'react';
import {
  FlowNodeFormData,
  FreeLayoutEditor,
  isFormModelV2,
} from '@flowgram.ai/free-layout-editor';
import type { FreeLayoutPluginContext, WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { ConditionEditor, fieldPathMatches } from './condition-editor';
import {
  createCycleGuardCanAddLine,
  freeLayoutIsDisabledPort,
  freeLayoutIsErrorLine,
} from './cycle-guard';
import type { LineRejectInfo } from './cycle-guard';
import { conditionPortsForBranches, nodeRegistries, RenderDefaultNode } from './nodes';
import { NodeStatusContext } from './node-status-context';
import {
  DEFAULT_API_BASE,
  consumeRunSse,
  startWorkflowRun,
  validateWorkflowIr,
} from './api/workflow-api';
import { CONDITION_INVOICE_IR, DEFAULT_RUN_INPUT_TEXT, INVOICE_IR } from './templates/invoice';
import {
  bindingGroupForType,
  cloneJson,
  computeUpstreamOptions,
  fromCanvasJSON,
  getConditionBranches,
  getNodeBindings,
  parseConstantInput,
  toCanvasJSON,
  updateBindingInIR,
  updateConditionBranchesInIR,
} from './workflow-adapter/adapter';
import type {
  ConditionBranch,
  IFlowValue,
  NodeRunState,
  RunEventEnvelope,
  ValidationIssue,
  VariableOption,
  WorkflowIR,
} from './types/workflow-ir';
import './styles.css';

const INITIAL_TEMPLATE: WorkflowIR = cloneJson(CONDITION_INVOICE_IR);
const INITIAL_CANVAS: WorkflowJSON = toCanvasJSON(INITIAL_TEMPLATE);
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
  const [runOutput, setRunOutput] = useState<unknown>(undefined);
  const [runError, setRunError] = useState<string | null>(null);
  const [isRunning, setIsRunning] = useState<boolean>(false);
  const [validationIssues, setValidationIssues] = useState<ValidationIssue[] | null>(null);
  const [validationSummary, setValidationSummary] = useState<string>('');
  const [highlightedFieldPath, setHighlightedFieldPath] = useState<string | null>(null);
  const [serverCatalog, setServerCatalog] = useState<Record<string, VariableOption[]> | undefined>(undefined);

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
    const data = event.data;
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
      setRunOutput(data.output);
      setRunStatusText('已完成');
      setRunError(null);
    } else if (event.type === 'run.failed') {
      setRunError(typeof data.error === 'string' ? data.error : '工作流运行失败');
      setRunStatusText('运行失败');
    } else if (event.type === 'run.started') {
      setRunStatusText('运行中');
    }
  }, []);

  const handleTrialRun = async () => {
    const currentIr = exportCurrentIr();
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

    setIsRunning(true);
    setRunError(null);
    setRunOutput(undefined);
    setValidationIssues(null);
    setHighlightedFieldPath(null);
    setRunStatusText('启动中');
    // 未走到的分支不进入 pending 高亮，仅标记实际产生 node.started 的节点。
    setNodeStates({});
    try {
      const handle = await startWorkflowRun(
        DEFAULT_API_BASE,
        currentIr.workflow_id,
        currentIr,
        inputPayload,
      );
      setRunStatusText('运行中');
      await consumeRunSse(DEFAULT_API_BASE, handle.run_id, handleEvent);
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      setRunError(message);
      setRunStatusText('运行失败');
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
      setValidationSummary(report.valid ? '校验通过：流程配置有效' : `发现 ${report.issues.length} 个问题`);
    } catch (error) {
      setValidationIssues(null);
      setValidationSummary(error instanceof Error ? error.message : String(error));
    }
  };

  const handleTemplateChange = (templateId: string) => {
    const source = templateId === 'invoice_minimal' ? INVOICE_IR : CONDITION_INVOICE_IR;
    const nextTemplate = cloneJson(source);
    setIr(nextTemplate);
    const ctx = ctxRef.current;
    if (ctx) {
      ctx.operation.fromJSON(toCanvasJSON(nextTemplate));
    }
    setSelectedNodeId('verify_invoice');
    setNodeStates({});
    setRunOutput(undefined);
    setRunStatusText('未运行');
    setRunError(null);
    setValidationIssues(null);
    setValidationSummary('');
    setHighlightedFieldPath(null);
    setServerCatalog(undefined);
    setRejectInfo(null);
  };

  const handleMappingChange = (key: string, nextValue: IFlowValue) => {
    if (!selectedNode) {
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
    if (!selectedNode || selectedNode.type !== 'condition') {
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
          onChange={(event) => {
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
            onChange={(event) => {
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
            value={ir.workflow_id === 'invoice_minimal' ? 'invoice_minimal' : 'invoice_condition'}
            onChange={(e) => handleTemplateChange(e.target.value)}
          >
            <option value="invoice_condition">条件分支审核（含金额分级）</option>
            <option value="invoice_minimal">最小线性模板</option>
          </select>
        </label>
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
          data-testid="wf.validate.button"
          onClick={() => void handleValidate()}
        >
          检查流程
        </button>
        <span className="wf-run-status" data-testid="wf.run.status">
          {runStatusText}
        </span>
        <span className="wf-reject-reason" data-testid="wf.reject-reason">
          {rejectInfo?.reason ?? ''}
        </span>
      </div>

      <div className="wf-body">
        <div className="wf-main-column">
          <div className="wf-canvas">
            <NodeStatusContext.Provider value={statusContextValue}>
              <FreeLayoutEditor
                ref={ctxRef}
                nodeRegistries={nodeRegistries}
                materials={{ renderDefaultNode: RenderDefaultNode }}
                nodeEngine={{ enable: true }}
                canAddLine={canAddLine}
                isErrorLine={freeLayoutIsErrorLine}
                isDisabledPort={freeLayoutIsDisabledPort}
                initialData={INITIAL_CANVAS}
              />
            </NodeStatusContext.Provider>
          </div>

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
    </div>
  );
}
