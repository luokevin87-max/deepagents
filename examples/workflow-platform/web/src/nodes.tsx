import type {
  FormMeta,
  WorkflowNodeEntity,
  WorkflowNodeRegistry,
  WorkflowPort,
} from '@flowgram.ai/free-layout-editor';
import {
  Field,
  NodeRender,
  WorkflowNodeRenderer,
  useNodeRender,
} from '@flowgram.ai/free-layout-editor';

/** 审批节点表单值。 */
export interface ApprovalFormValues {
  role?: string;
  comment?: string;
}

/** 命名输出端口的中文标签（端口 meta 本身没有 title 字段，由节点渲染组件负责标签）。 */
export const OUTPUT_PORT_LABELS: Record<string, string> = {
  approve: '通过',
  reject: '驳回',
};

/** 审批节点的端口：1 入 + 2 个命名出（approve/reject），全部静态端口。 */
const approvalPorts: WorkflowPort[] = [
  { type: 'input', portID: 'in' },
  { type: 'output', portID: 'approve' },
  { type: 'output', portID: 'reject' },
];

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

export const nodeRegistries: WorkflowNodeRegistry[] = [
  taskNodeRegistry,
  approvalNodeRegistry,
];

function nodeTitle(node: WorkflowNodeEntity): string {
  const title = node.getNodeMeta<Record<string, unknown>>().title;
  return typeof title === 'string' && title.length > 0 ? title : String(node.flowNodeType);
}

/** 命名端口标签，渲染在节点内，证明多输出端口不依赖 Semi UI。 */
function PortLabels({ node }: { node: WorkflowNodeEntity }) {
  const { ports } = useNodeRender(node);
  return (
    <div className="wf-port-labels">
      {ports
        .filter((port) => port.portType === 'output' && typeof port.portID === 'string')
        .map((port) => (
          <span
            key={port.id}
            className="wf-port-label"
            data-testid={`wf.port.label.${node.id}.${port.portID}`}
          >
            {OUTPUT_PORT_LABELS[String(port.portID)] ?? String(port.portID)}
          </span>
        ))}
    </div>
  );
}

/**
 * 默认节点渲染组件（materials.renderDefaultNode）。
 * 只用 FlowGram 自带组件 + 原生 DOM，不引入任何 UI 库。
 */
export function RenderDefaultNode({ node }: { node: WorkflowNodeEntity }) {
  return (
    <WorkflowNodeRenderer node={node} className="wf-node">
      <div className="wf-node-title" data-testid={`wf.node.title.${node.id}`}>
        {nodeTitle(node)}
      </div>
      <PortLabels node={node} />
      <NodeRender node={node} />
    </WorkflowNodeRenderer>
  );
}
