import type {
  FormMeta,
  WorkflowNodeEntity,
  WorkflowNodeRegistry,
  WorkflowPort,
} from '@flowgram.ai/free-layout-editor';
import {
  Field,
  FlowNodeFormData,
  NodeRender,
  WorkflowNodeRenderer,
  useNodeRender,
} from '@flowgram.ai/free-layout-editor';
import { useNodeStatusContext } from './node-status-context';
import { useHasNodeValidationError } from './pin-node-errors';
import './styles/canvas-agent-pin.css';
import { defaultRegistryCatalog } from './registry-catalog';
import type { ConditionBranch, NodeRunStatus } from './types/workflow-ir';

const DEFAULT_CATALOG = defaultRegistryCatalog();

/** 审批节点表单值。 */
export interface ApprovalFormValues {
  role?: string;
  comment?: string;
}

/** 命名输出端口的中文标签（端口 meta 本身没有 title 字段，由节点渲染组件负责标签）。 */
export const OUTPUT_PORT_LABELS: Record<string, string> = {
  approve: '通过',
  reject: '驳回',
  high: '大额分支',
  low: '小额分支',
  default: '其他情况',
  branch_1: '分支1',
  branch_2: '分支2',
};

/** 条件分支静态命名端口：1 入 + high/low/default 三个命名输出端口。 */
const conditionPorts: WorkflowPort[] = [
  { type: 'input' },
  { type: 'output', portID: 'high' },
  { type: 'output', portID: 'low' },
  { type: 'output', portID: 'default' },
];

/** 根据条件分支配置计算画布端口：固定保留 high/low/default，并补齐自定义分支 handle。 */
export function conditionPortsForBranches(branches: ConditionBranch[]): WorkflowPort[] {
  const handles: string[] = ['high', 'low'];
  for (const branch of branches) {
    const handle = typeof branch.handle === 'string' ? branch.handle.trim() : '';
    if (handle && handle !== 'default' && !handles.includes(handle)) {
      handles.push(handle);
    }
  }
  return [
    { type: 'input' },
    ...handles.map((portID) => ({ type: 'output' as const, portID })),
    { type: 'output', portID: 'default' },
  ];
}

/** 审批节点的端口：1 入 + 2 个命名出（approve/reject），全部静态端口。 */
const approvalPorts: WorkflowPort[] = [
  { type: 'input', portID: 'in' },
  { type: 'output', portID: 'approve' },
  { type: 'output', portID: 'reject' },
];

/** IR 审批节点固定输出 handle（与后端 `approve`/`reject` 一致）。 */
export const APPROVAL_OUTPUT_HANDLES = ['approve', 'reject'] as const;

/** 中文表单：原生 select/input 渲染，校验规则返回中文错误（数据与渲染分离）。 */
export const approvalFormMeta: FormMeta<ApprovalFormValues> = {
  render: () => (
    <div className="wf-approval-form">
      <Field<string>
        name="role"
        render={({ field, fieldState }) => {
          const firstError = Object.values(fieldState.errors ?? {}).flat()[0];
          return (
            <div className="wf-field">
              <label htmlFor={`wf-role-${field.key}`}>审批角色</label>
              <select
                id={`wf-role-${field.key}`}
                value={field.value ?? ''}
                onChange={(event) => field.onChange(event.target.value)}
              >
                <option value="">请选择</option>
                <option value="manager">经理</option>
                <option value="director">总监</option>
              </select>
              {firstError ? (
                <span role="alert" className="wf-field-error">
                  {firstError.message}
                </span>
              ) : null}
            </div>
          );
        }}
      />
      <Field<string>
        name="comment"
        render={({ field }) => (
          <div className="wf-field">
            <label htmlFor={`wf-comment-${field.key}`}>审批意见</label>
            <input
              id={`wf-comment-${field.key}`}
              value={field.value ?? ''}
              onChange={(event) => field.onChange(event.target.value)}
            />
          </div>
        )}
      />
    </div>
  ),
  validate: {
    role: ({ value }) =>
      typeof value === 'string' && value.length > 0
        ? undefined
        : '审批角色不能为空',
  },
};

/** 任务节点：默认端口（1 入 1 出），最小表单。 */
export const taskFormMeta: FormMeta = {
  render: () => <div className="wf-task-form">任务节点</div>,
};

/** AI 助手节点中文表单：下拉选预注册模板 + 补充要求（数据与渲染分离，校验返回中文）。 */
export const agentFormMeta: FormMeta = {
  render: () => (
    <div className="wf-agent-form">
      <Field<string>
        name="agent_ref"
        render={({ field, fieldState }) => {
          const firstError = Object.values(fieldState.errors ?? {}).flat()[0];
          return (
            <div className="wf-field">
              <label htmlFor={`wf-agent-ref-${field.key}`}>AI 助手模板</label>
              <select
                id={`wf-agent-ref-${field.key}`}
                value={field.value ?? ''}
                onChange={(event) => field.onChange(event.target.value)}
              >
                <option value="">请选择预注册模板</option>
                {DEFAULT_CATALOG.agents.map((item) => (
                  <option key={item.agent_ref} value={item.agent_ref}>
                    {item.title} ({item.agent_ref})
                  </option>
                ))}
              </select>
              {firstError ? (
                <span role="alert" className="wf-field-error">
                  {firstError.message}
                </span>
              ) : null}
            </div>
          );
        }}
      />
      <Field<string>
        name="instructions"
        render={({ field }) => (
          <div className="wf-field">
            <label htmlFor={`wf-agent-instructions-${field.key}`}>补充要求</label>
            <textarea
              id={`wf-agent-instructions-${field.key}`}
              rows={2}
              value={field.value ?? ''}
              onChange={(event) => field.onChange(event.target.value)}
            />
          </div>
        )}
      />
    </div>
  ),
  validate: {
    agent_ref: ({ value }) =>
      typeof value === 'string' && value.trim().length > 0
        ? undefined
        : '请选择预注册的 AI 助手模板',
    instructions: ({ value }) =>
      value === undefined || typeof value === 'string'
        ? undefined
        : '补充要求必须是文本',
  },
};

/** 业务工具节点中文表单：下拉选白名单注册工具。 */
export const toolFormMeta: FormMeta = {
  render: () => (
    <div className="wf-tool-form">
      <Field<string>
        name="tool_id"
        render={({ field, fieldState }) => {
          const firstError = Object.values(fieldState.errors ?? {}).flat()[0];
          return (
            <div className="wf-field">
              <label htmlFor={`wf-tool-id-${field.key}`}>业务工具</label>
              <select
                id={`wf-tool-id-${field.key}`}
                value={field.value ?? ''}
                onChange={(event) => field.onChange(event.target.value)}
              >
                <option value="">请选择已注册工具</option>
                {DEFAULT_CATALOG.tools.map((item) => (
                  <option key={item.tool_id} value={item.tool_id}>
                    {item.title} ({item.tool_id})
                  </option>
                ))}
              </select>
              {firstError ? (
                <span role="alert" className="wf-field-error">
                  {firstError.message}
                </span>
              ) : null}
            </div>
          );
        }}
      />
    </div>
  ),
  validate: {
    tool_id: ({ value }) =>
      typeof value === 'string' && value.trim().length > 0
        ? undefined
        : '请选择已注册的业务工具',
  },
};

/** 条件分支节点中文表单（右侧编辑分支规则，表单校验保证至少一个分支与条件行）。 */
export const conditionFormMeta: FormMeta = {
  render: () => <div className="wf-ir-node-hint">条件路由（右侧编辑分支与阈值）</div>,
  validate: {
    branches: ({ value }) => {
      if (!Array.isArray(value) || value.length === 0) {
        return '至少配置一个条件分支';
      }
      for (const branch of value) {
        const conditions = (branch as { conditions?: unknown } | null)?.conditions;
        if (!Array.isArray(conditions) || conditions.length === 0) {
          return '每个条件分支至少要配置一行比较条件';
        }
      }
      return undefined;
    },
  },
};

/** 结果汇总节点中文表单：校验至少一项赋值字段。 */
export const assignFormMeta: FormMeta = {
  render: () => <div className="wf-ir-node-hint">在右侧编辑赋值字段</div>,
  validate: {
    values: ({ value }) => {
      if (!value || typeof value !== 'object' || Array.isArray(value) || Object.keys(value).length === 0) {
        return '至少要配置一项赋值字段';
      }
      return undefined;
    },
  },
};

/** 结束节点中文表单：校验输出字段为对象。 */
export const endFormMeta: FormMeta = {
  render: () => <div className="wf-ir-node-hint">在右侧编辑最终输出字段</div>,
  validate: {
    outputs: ({ value }) =>
      value === undefined || (typeof value === 'object' && !Array.isArray(value))
        ? undefined
        : '最终输出字段必须是对象',
  },
};

/** 子流程节点中文表单：目标子流程、固定版本号 pin、输入映射校验。 */
export const subgraphFormMeta: FormMeta = {
  render: () => (
    <div className="wf-subgraph-form">
      <Field<string>
        name="target_workflow_id"
        render={({ field, fieldState }) => (
          <div className="wf-field">
            <label htmlFor={`wf-sg-target-${field.key}`}>目标子流程</label>
            <input
              id={`wf-sg-target-${field.key}`}
              value={field.value ?? ''}
              onChange={(event) => field.onChange(event.target.value)}
            />
            {Object.values(fieldState.errors ?? {}).flat()[0]?.message ? (
              <span role="alert" className="wf-field-error">
                {Object.values(fieldState.errors ?? {}).flat()[0]?.message}
              </span>
            ) : null}
          </div>
        )}
      />
      <Field<number>
        name="target_version"
        render={({ field }) => (
          <div className="wf-field">
            <label htmlFor={`wf-sg-pin-${field.key}`}>固定版本号 (pin)</label>
            <input
              id={`wf-sg-pin-${field.key}`}
              type="number"
              value={field.value ?? 1}
              onChange={(event) => field.onChange(Number(event.target.value))}
            />
          </div>
        )}
      />
    </div>
  ),
  validate: {
    target_workflow_id: ({ value }) =>
      typeof value === 'string' && value.trim().length > 0 ? undefined : '请选择目标子流程',
    target_version: ({ value }) =>
      typeof value === 'number' && Number.isInteger(value) && value >= 1
        ? undefined
        : '固定版本号必须是大于等于 1 的整数（不允许跟随最新）',
    input_mapping: ({ value }) =>
      value === undefined || (typeof value === 'object' && value !== null && !Array.isArray(value))
        ? undefined
        : '输入参数映射必须是对象',
  },
};

const startFormMeta: FormMeta = {
  render: () => <div className="wf-ir-node-hint">开始节点参数来自流程入口表单</div>,
};

const parallelForkFormMeta: FormMeta = {
  render: () => <div className="wf-ir-node-hint">并行开始:从分支端口扇出至少两条并行分支 (右侧提示)</div>,
};

const parallelJoinFormMeta: FormMeta = {
  render: () => <div className="wf-ir-node-hint">并行汇合:等齐同一并行开始的全部分支后执行一次</div>,
};

export const approvalNodeRegistry: WorkflowNodeRegistry = {
  type: 'approval',
  meta: {
    title: '审批节点',
    defaultPorts: approvalPorts,
  },
  formMeta: approvalFormMeta,
};

export const taskNodeRegistry: WorkflowNodeRegistry = {
  type: 'task',
  meta: {
    title: '任务节点',
  },
  formMeta: taskFormMeta,
};

const IR_TITLE_FALLBACK: Record<string, string> = {
  start: '开始',
  agent: 'AI 助手',
  tool: '业务工具',
  assign: '结果汇总',
  condition: '条件分支',
  approval: '审批节点',
  parallel_fork: '并行开始',
  parallel_join: '并行汇合',
  subgraph: '子流程',
  end: '结束',
};

export const conditionNodeRegistry: WorkflowNodeRegistry = {
  type: 'condition',
  meta: {
    title: IR_TITLE_FALLBACK.condition,
    defaultPorts: conditionPorts,
  },
  formMeta: conditionFormMeta,
};

export const startNodeRegistry: WorkflowNodeRegistry = {
  type: 'start',
  meta: {
    title: IR_TITLE_FALLBACK.start,
    isStart: true,
    defaultPorts: [{ type: 'output' }] as WorkflowPort[],
  },
  formMeta: startFormMeta,
};

export const agentNodeRegistry: WorkflowNodeRegistry = {
  type: 'agent',
  meta: { title: IR_TITLE_FALLBACK.agent },
  formMeta: agentFormMeta,
};

export const toolNodeRegistry: WorkflowNodeRegistry = {
  type: 'tool',
  meta: { title: IR_TITLE_FALLBACK.tool },
  formMeta: toolFormMeta,
};

export const assignNodeRegistry: WorkflowNodeRegistry = {
  type: 'assign',
  meta: { title: IR_TITLE_FALLBACK.assign },
  formMeta: assignFormMeta,
};

export const endNodeRegistry: WorkflowNodeRegistry = {
  type: 'end',
  meta: {
    title: IR_TITLE_FALLBACK.end,
    isNodeEnd: true,
    defaultPorts: [{ type: 'input' }] as WorkflowPort[],
  },
  formMeta: endFormMeta,
};

const parallelForkPorts: WorkflowPort[] = [
  { type: 'input' },
  { type: 'output', portID: 'branch_1' },
  { type: 'output', portID: 'branch_2' },
];

const parallelJoinPorts: WorkflowPort[] = [
  { type: 'input', portID: 'in_1' },
  { type: 'input', portID: 'in_2' },
];

export const parallelForkNodeRegistry: WorkflowNodeRegistry = {
  type: 'parallel_fork',
  meta: { title: IR_TITLE_FALLBACK.parallel_fork, defaultPorts: parallelForkPorts },
  formMeta: parallelForkFormMeta,
};

export const parallelJoinNodeRegistry: WorkflowNodeRegistry = {
  type: 'parallel_join',
  meta: { title: IR_TITLE_FALLBACK.parallel_join, defaultPorts: parallelJoinPorts },
  formMeta: parallelJoinFormMeta,
};

export const subgraphNodeRegistry: WorkflowNodeRegistry = {
  type: 'subgraph',
  meta: { title: IR_TITLE_FALLBACK.subgraph },
  formMeta: subgraphFormMeta,
};

export const nodeRegistries: WorkflowNodeRegistry[] = [
  startNodeRegistry,
  agentNodeRegistry,
  toolNodeRegistry,
  assignNodeRegistry,
  conditionNodeRegistry,
  endNodeRegistry,
  taskNodeRegistry,
  approvalNodeRegistry,
  parallelForkNodeRegistry,
  parallelJoinNodeRegistry,
  subgraphNodeRegistry,
];

const APP_NODE_HINTS: Record<string, string> = {
  start: '开始节点 (右侧查看入口参数)',
  agent: 'AI 助手 (右侧选择模板与限额)',
  tool: '业务工具 (右侧选择工具与入参)',
  assign: '结果汇总 (右侧编辑赋值字段)',
  condition: '条件路由 (右侧编辑分支与阈值)',
  approval: '人工审批路由 (右侧配置)',
  parallel_fork: '并行开始 (右侧查看提示)',
  parallel_join: '并行汇合 (右侧查看提示)',
  subgraph: '子流程 (右侧选择已发布目标与固定版本)',
  end: '结束 (右侧编辑最终输出)',
  task: '任务节点',
};

/** 工作台画布使用的 registry：节点卡片只显示中文提示，表单控件统一放在右侧面板；保留 formMeta.validate 规则。 */
export const appNodeRegistries: WorkflowNodeRegistry[] = nodeRegistries.map((registry) => {
  const hint = APP_NODE_HINTS[registry.type];
  if (!hint) {
    return registry;
  }
  const base = (registry.formMeta ?? {}) as FormMeta;
  const nextFormMeta: FormMeta = {
    ...base,
    render: () => <div className="wf-ir-node-hint">{hint}</div>,
  };
  if (registry.type === 'approval') {
    nextFormMeta.validate = {
      approver_role: ({ value }) =>
        typeof value === 'string' && value.trim().length > 0 ? undefined : '审批角色不能为空',
    };
  }
  return { ...registry, formMeta: nextFormMeta };
});

function nodeTitle(node: WorkflowNodeEntity): string {
  if (String(node.flowNodeType) in IR_TITLE_FALLBACK) {
    try {
      const values = node.getData(FlowNodeFormData).formModel.toJSON() as Record<string, unknown>;
      if (typeof values.title === 'string' && values.title.trim()) {
        return values.title;
      }
    } catch {
      // fall back to registry title
    }
  }
  const title = node.getNodeMeta<Record<string, unknown>>().title;
  return typeof title === 'string' && title.length > 0 ? title : String(node.flowNodeType);
}

function branchLabelForPort(node: WorkflowNodeEntity, portID: string): string | undefined {
  try {
    const values = node.getData(FlowNodeFormData).formModel.toJSON() as Record<string, unknown>;
    if (String(node.flowNodeType) === 'approval' && portID === 'approve') {
      return '通过';
    }
    if (String(node.flowNodeType) === 'approval' && portID === 'reject') {
      return '驳回';
    }
    if (Array.isArray(values.branches)) {
      for (const item of values.branches) {
        if (item && typeof item === 'object' && (item as ConditionBranch).handle === portID) {
          const label = (item as ConditionBranch).label;
          if (typeof label === 'string' && label.trim()) {
            return label;
          }
        }
      }
    }
  } catch {
    // fall back to port id
  }
  return undefined;
}

function PortLabels({ node }: { node: WorkflowNodeEntity }) {
  const { ports } = useNodeRender(node);
  return (
    <div className="wf-port-labels">
      {ports
        .filter((port) => port.portType === 'output' && typeof port.portID === 'string')
        .map((port) => {
          const portID = String(port.portID);
          const customLabel = OUTPUT_PORT_LABELS[portID] ? undefined : branchLabelForPort(node, portID);
          return (
            <span
              key={port.id}
              className="wf-port-label"
              data-testid={`wf.port.label.${node.id}.${portID}`}
            >
              {OUTPUT_PORT_LABELS[portID] ?? customLabel ?? portID}
            </span>
          );
        })}
    </div>
  );
}

const STATUS_TEXT: Record<NodeRunStatus | 'idle', string> = {
  idle: '未运行',
  pending: '等待中',
  running: '运行中',
  succeeded: '已完成',
  failed: '失败',
  waiting: '等待审批',
  cancelled: '已取消',
};

function formatOutputPreview(output: unknown): string {
  try {
    const text = typeof output === 'string' ? output : JSON.stringify(output);
    return text.length > 90 ? `${text.slice(0, 90)}…` : text;
  } catch {
    return String(output);
  }
}

/**
 * 默认节点渲染组件（materials.renderDefaultNode）。
 * 只用 FlowGram 自带组件 + 原生 DOM，并支持试运行蓝 → 绿状态高亮与输出预览。
 */
function subgraphPinBadgeText(node: WorkflowNodeEntity): string | null {
  if (String(node.flowNodeType) !== 'subgraph') {
    return null;
  }
  try {
    const values = node.getData(FlowNodeFormData).formModel.toJSON() as Record<string, unknown>;
    const pin = values.target_version;
    if (typeof pin === 'number' && Number.isInteger(pin) && pin >= 1) {
      return `已固定版本 pin v${pin}`;
    }
  } catch {
    // fall through to invalid pin hint
  }
  return '未固定有效版本（禁止跟随最新）';
}

/** Canvas badge text `智能体名 · vX` for pinned AI agent nodes; null for template mode. */
export function agentPinBadgeText(node: WorkflowNodeEntity): string | null {
  if (String(node.flowNodeType) !== 'agent') {
    return null;
  }
  let values: Record<string, unknown> = {};
  try {
    values = node.getData(FlowNodeFormData).formModel.toJSON() as Record<string, unknown>;
  } catch {
    const fallback = (node as unknown as { config?: unknown }).config;
    if (fallback && typeof fallback === 'object' && !Array.isArray(fallback)) {
      values = fallback as Record<string, unknown>;
    }
  }
  const nested = values.config && typeof values.config === 'object' ? (values.config as Record<string, unknown>) : {};
  if ((values.agent_source ?? nested.agent_source) !== 'agent_pin') {
    return null;
  }
  const rawTitle = values.agent_title ?? nested.agent_title ?? values.agent_id ?? nested.agent_id;
  const titlePart = typeof rawTitle === 'string' && rawTitle.trim() ? rawTitle.trim() : '智能体';
  const rawVer = values.agent_version ?? nested.agent_version;
  const verNum = typeof rawVer === 'number' || (typeof rawVer === 'string' && rawVer.trim() !== '') ? Number(rawVer) : NaN;
  if (!Number.isInteger(verNum) || verNum < 1) {
    return '未固定有效版本';
  }
  return `${titlePart} · v${verNum}`;
}

export function RenderDefaultNode({ node }: { node: WorkflowNodeEntity }) {
  const runtime = useNodeStatusContext();
  const runState = runtime.statuses[node.id];
  const status: NodeRunStatus | 'idle' = runState?.status ?? 'idle';
  const pinBadge = subgraphPinBadgeText(node);
  const agentPinBadge = agentPinBadgeText(node);
  const hasError = useHasNodeValidationError(node.id);

  return (
    <WorkflowNodeRenderer node={node} className={`wf-node wf-node--${status}`}>
      <div
        className={`wf-node-card wf-node-card--${status}${hasError ? ' wf-node-card--invalid' : ''}`}
        data-testid={`wf.node.card.${node.id}`}
        data-status={status}
        data-has-error={hasError ? 'true' : 'false'}
        data-node-type={String(node.flowNodeType)}
      >
        <div className="wf-node-header-row">
          <div
            className="wf-node-title"
            data-testid={`wf.node.title.${node.id}`}
            onClick={(event) => {
              event.stopPropagation();
              runtime.onSelectNode?.(node.id);
            }}
          >
            {nodeTitle(node)}
          </div>
          <span
            className={`wf-node-badge wf-node-badge--${status}`}
            data-testid={`wf.node.status.${node.id}`}
          >
            {STATUS_TEXT[status]}
          </span>
        </div>
        {pinBadge ? (
          <div className="wf-subgraph-pin-badge" data-testid={`wf.subgraph.pin.${node.id}`}>
            {pinBadge}
          </div>
        ) : null}
        {agentPinBadge ? <div className="wf-subgraph-pin-badge pa-cpin-badge" data-testid={`wf.agent.pin.${node.id}`}>{agentPinBadge}</div> : null}
        <PortLabels node={node} />
        <NodeRender node={node} />
        {runState?.error ? (
          <div className="wf-node-error-preview" data-testid={`wf.node.error.${node.id}`}>
            {formatOutputPreview(runState.error)}
          </div>
        ) : null}
        {runState?.output !== undefined ? (
          <div className="wf-node-output-preview" data-testid={`wf.node.output.${node.id}`}>
            {formatOutputPreview(runState.output)}
          </div>
        ) : null}
      </div>
    </WorkflowNodeRenderer>
  );
}
