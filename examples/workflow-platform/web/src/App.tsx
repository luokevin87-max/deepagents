import { useCallback, useMemo, useRef, useState } from 'react';
import {
  FlowNodeFormData,
  FreeLayoutEditor,
  isFormModelV2,
} from '@flowgram.ai/free-layout-editor';
import type { FreeLayoutPluginContext, WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { createCycleGuardCanAddLine } from './cycle-guard';
import type { LineRejectInfo } from './cycle-guard';
import { nodeRegistries, RenderDefaultNode } from './nodes';
import { NodeStatusContext } from './node-status-context';
import {
  DEFAULT_API_BASE,
  consumeRunSse,
  startWorkflowRun,
  validateWorkflowIr,
} from './api/workflow-api';
import { DEFAULT_RUN_INPUT_TEXT, INVOICE_IR } from './templates/invoice';
import {
  bindingGroupForType,
  computeUpstreamOptions,
  fromCanvasJSON,
  getNodeBindings,
  parseConstantInput,
  toCanvasJSON,
  updateBindingInIR,
} from './workflow-adapter/adapter';
import type {
  IFlowValue,
  NodeRunState,
  RunEventEnvelope,
  ValidationIssue,
  WorkflowIR,
} from './types/workflow-ir';
import './styles.css';

const INITIAL_CANVAS: WorkflowJSON = toCanvasJSON(INVOICE_IR);
const MAPPING_LABELS: Record<string, string> = {
  invoice_no: '发票号码',
  amount: '发票金额',
  seller: '销售方名称',
  verified: '查验结果',
  risk_level: '风险等级',
  summary: '汇总说明',
};

function nodeTitleInIr(node: WorkflowIR['nodes'][number]): string {
  const raw = node.config.title;
  return typeof raw === 'string' && raw ? raw : node.id;
}

/** 工作台首屏：FlowGram 自由布局 + 发票模板 + 输入映射编辑 + 试运行蓝→绿与输出。 */
export function App() {
  const ctxRef = useRef<FreeLayoutPluginContext | null>(null);
  const [ir, setIr] = useState<WorkflowIR>(INVOICE_IR);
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
    setRunStatusText('启动中');
    setNodeStates(
      Object.fromEntries(currentIr.nodes.map((node) => [node.id, { status: 'pending' }])),
    );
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
      setValidationSummary(report.valid ? '校验通过：流程配置有效' : `发现 ${report.issues.length} 个问题`);
    } catch (error) {
      setValidationIssues(null);
      setValidationSummary(error instanceof Error ? error.message : String(error));
    }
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

  const upstreamOptions = useMemo(
    () => (selectedNode ? computeUpstreamOptions(ir, selectedNode.id) : []),
    [ir, selectedNode],
  );

  const selectedNodeState = selectedNode ? nodeStates[selectedNode.id] : undefined;
  const bindings = selectedNode ? getNodeBindings(selectedNode) : {};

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
    return (
      <div
        className="wf-mapping-row"
        key={key}
        data-testid={`wf.mapping.row.${selectedNode?.id}.${key}`}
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
              <option value={refText}>{refText}</option>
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
              onChange={(event) => setSelectedNodeId(event.target.value)}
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
              <div className="wf-subsection-title">
                {selectedNode && bindingGroupForType(selectedNode.type)
                  ? '输入数据映射'
                  : '开始节点（参数来自上方输入表单）'}
              </div>
              {Object.entries(bindings).map(([key, value]) => renderBindingRow(key, value))}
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
                onClick={() => {
                  if (issue.node_id) {
                    setSelectedNodeId(issue.node_id);
                  }
                }}
              >
                <div className="wf-validation-msg">{issue.message_zh}</div>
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
