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
import type { ConditionBranch, NodeRunStatus } from './types/workflow-ir';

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
  end: '结束',
};

const irNodeHintMeta: FormMeta = {
  render: () => (
    <div className="wf-ir-node-hint">在右侧编辑输入映射</div>
  ),
};

const conditionHintFormMeta: FormMeta = {
  render: () => (
    <div className="wf-ir-node-hint">条件路由（右侧编辑分支与阈值）</div>
  ),
};

export const conditionNodeRegistry: WorkflowNodeRegistry = {
  type: 'condition',
  meta: {
    title: IR_TITLE_FALLBACK.condition,
    defaultPorts: conditionPorts,
  },
  formMeta: conditionHintFormMeta,
};

export const startNodeRegistry: WorkflowNodeRegistry = {
  type: 'start',
  meta: {
    title: IR_TITLE_FALLBACK.start,
    isStart: true,
    defaultPorts: [{ type: 'output' }] as WorkflowPort[],
  },
  formMeta: irNodeHintMeta,
};

export const agentNodeRegistry: WorkflowNodeRegistry = {
  type: 'agent',
  meta: { title: IR_TITLE_FALLBACK.agent },
  formMeta: irNodeHintMeta,
};

export const toolNodeRegistry: WorkflowNodeRegistry = {
  type: 'tool',
  meta: { title: IR_TITLE_FALLBACK.tool },
  formMeta: irNodeHintMeta,
};

export const assignNodeRegistry: WorkflowNodeRegistry = {
  type: 'assign',
  meta: { title: IR_TITLE_FALLBACK.assign },
  formMeta: irNodeHintMeta,
};

export const endNodeRegistry: WorkflowNodeRegistry = {
  type: 'end',
  meta: {
    title: IR_TITLE_FALLBACK.end,
    isNodeEnd: true,
    defaultPorts: [{ type: 'input' }] as WorkflowPort[],
  },
  formMeta: irNodeHintMeta,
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
  formMeta: { render: () => <div className="wf-ir-node-hint">并行开始:从分支端口扇出至少两条并行分支 (右侧提示)</div> },
};

export const parallelJoinNodeRegistry: WorkflowNodeRegistry = {
  type: 'parallel_join',
  meta: { title: IR_TITLE_FALLBACK.parallel_join, defaultPorts: parallelJoinPorts },
  formMeta: { render: () => <div className="wf-ir-node-hint">并行汇合:等齐同一并行开始的全部分支后执行一次</div> },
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
];

/** 工作台画布使用的审批 registry：不在节点卡片里塞表单控件，由右侧审批编辑器配置。 */
export const appNodeRegistries: WorkflowNodeRegistry[] = nodeRegistries.map((registry) =>
  registry.type === 'approval'
    ? {
        ...registry,
        formMeta: { render: () => <div className="wf-ir-node-hint">人工审批路由 (右侧配置)</div> },
      }
    : registry,
);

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
export function RenderDefaultNode({ node }: { node: WorkflowNodeEntity }) {
  const runtime = useNodeStatusContext();
  const runState = runtime.statuses[node.id];
  const status: NodeRunStatus | 'idle' = runState?.status ?? 'idle';

  return (
    <WorkflowNodeRenderer node={node} className={`wf-node wf-node--${status}`}>
      <div
        className={`wf-node-card wf-node-card--${status}`}
        data-testid={`wf.node.card.${node.id}`}
        data-status={status}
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
