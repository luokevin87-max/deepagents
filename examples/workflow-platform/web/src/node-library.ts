/** 节点库（添加节点/复制节点）定义与默认配置构造；不包含 expression/代码节点。 */

import type { WorkflowNodeJSON } from '@flowgram.ai/free-layout-editor';
import type { RegistryCatalog } from './registry-catalog';
import type { IFlowValue, IRNode, ModuleItem, VariableOption, WorkflowIR } from './types/workflow-ir';

export interface AddableNodeType {
  type: string;
  label: string;
  description: string;
}

/** 画布允许添加的节点类型（显式排除 expression/code/script 等代码执行节点）。 */
export const ADDABLE_NODE_TYPES: AddableNodeType[] = [
  { type: 'agent', label: 'AI 助手', description: '从预注册模板中选择 AI 助手并配置输入与限额' },
  { type: 'tool', label: '业务工具', description: '调用白名单注册的业务工具' },
  { type: 'assign', label: '结果汇总', description: '把上游变量汇总为结果字段' },
  { type: 'condition', label: '条件分支', description: '按字段比较结果路由到不同分支' },
  { type: 'approval', label: '人工审批', description: '暂停等待指定角色审批后继续' },
  { type: 'parallel_fork', label: '并行开始', description: '扇出多条并行分支' },
  { type: 'parallel_join', label: '并行汇合', description: '等齐同一并行开始的全部分支' },
  { type: 'subgraph', label: '子流程（引用已发布版本）', description: '引用已发布子流程的固定版本号并映射入参' },
  { type: 'end', label: '结束', description: '声明流程最终输出' },
];

export const FORBIDDEN_NODE_TYPES = ['expression', 'code', 'script', 'python', 'javascript'];

export function isForbiddenNodeType(type: string): boolean {
  return FORBIDDEN_NODE_TYPES.includes(type.toLowerCase());
}

export function nextNodeId(nodes: Iterable<{ id: string; type: string }>, type: string): string {
  const list = Array.from(nodes);
  const ids = new Set(list.map((node) => node.id));
  let counter = list.filter((node) => node.type === type).length + 1;
  let candidate = `${type}_${counter}`;
  while (ids.has(candidate)) {
    counter += 1;
    candidate = `${type}_${counter}`;
  }
  return candidate;
}

/** 新节点默认配置（agent 预填限额、tool 预填注册版本、approval 预填角色）。 */
export function defaultNodeConfig(type: string, catalog: RegistryCatalog): Record<string, unknown> {
  if (type === 'agent') {
    return {
      title: 'AI 助手',
      agent_ref: catalog.agents[0]?.agent_ref ?? '',
      inputs: {},
      instructions: '',
      limits: { model_call_run_limit: 8, tool_call_run_limit: 20 },
    };
  }
  if (type === 'tool') {
    const tool = catalog.tools[0];
    return {
      title: '业务工具',
      tool_id: tool?.tool_id ?? '',
      ...(tool ? { tool_version: tool.version } : {}),
      inputs: {},
    };
  }
  if (type === 'assign') {
    return { title: '结果汇总', values: {} };
  }
  if (type === 'condition') {
    return {
      title: '条件分支',
      branches: [
        {
          handle: 'high',
          combinator: 'and',
          conditions: [
            {
              left: { type: 'constant', content: 0 },
              op: 'gte',
              right: { type: 'constant', content: 0 },
            },
          ],
        },
      ],
    };
  }
  if (type === 'approval') {
    return {
      title: '人工审批',
      approver_role: catalog.approver_roles[0]?.approver_role ?? 'finance_lead',
      payload_fields: [],
    };
  }
  if (type === 'parallel_fork') {
    return { title: '并行开始' };
  }
  if (type === 'parallel_join') {
    return { title: '并行汇合' };
  }
  if (type === 'subgraph') {
    return { title: '子流程', target_workflow_id: '', target_version: 1, input_mapping: {} };
  }
  if (type === 'end') {
    return { title: '结束', outputs: {} };
  }
  return { title: type };
}

export function defaultOutputSchema(type: string): Record<string, unknown> | undefined {
  if (type === 'approval') {
    return {
      type: 'object',
      properties: { decision: { type: 'string' }, comment: { type: 'string' } },
    };
  }
  return undefined;
}

/** 计算新节点坐标：优先放在当前选中节点右侧，否则按序号错开。 */
export function nextNodePosition(ir: WorkflowIR, selectedNodeId: string | null, index: number): { x: number; y: number } {
  const positions = ir.ui?.positions ?? {};
  const anchor = selectedNodeId ? positions[selectedNodeId] : undefined;
  if (anchor && typeof anchor.x === 'number' && typeof anchor.y === 'number') {
    return { x: anchor.x + 260, y: anchor.y + 40 };
  }
  return { x: 260 + (index % 4) * 220, y: 120 + Math.floor(index / 4) * 140 };
}

/** 构造可交给 `ctx.operation.addNode` 的节点 JSON。 */
export function buildNodeJSON(
  type: string,
  id: string,
  position: { x: number; y: number },
  catalog: RegistryCatalog,
): WorkflowNodeJSON {
  const outputSchema = defaultOutputSchema(type);
  const data: Record<string, unknown> = { ...defaultNodeConfig(type, catalog) };
  if (outputSchema) {
    data.output_schema = outputSchema;
  }
  return {
    id,
    type,
    meta: { position },
    data,
  };
}

function defaultConstantForType(rawType: unknown): unknown {
  if (rawType === 'number' || rawType === 'integer') {
    return 0;
  }
  if (rawType === 'boolean') {
    return false;
  }
  return '';
}

/** 按目标 `input_schema` 初始化 `input_mapping`（同名兼容上游字段优先 ref，否则常量默认）。 */
export function subgraphInputMappingDefaults(
  inputSchema: Record<string, unknown> | undefined,
  upstreamOptions: VariableOption[] = [],
): Record<string, IFlowValue> {
  const schema = inputSchema ?? {};
  const props = (schema.properties && typeof schema.properties === 'object' ? schema.properties : {}) as Record<
    string,
    Record<string, unknown>
  >;
  const required = Array.isArray(schema.required) ? (schema.required as unknown[]).filter((k): k is string => typeof k === 'string') : [];
  const keys = Array.from(new Set([...required, ...Object.keys(props)]));
  const mapping: Record<string, IFlowValue> = {};
  for (const key of keys) {
    const prop = props[key] ?? {};
    const expected = prop.type;
    const match = upstreamOptions.find(
      (opt) => opt.field === key && (expected === undefined || opt.type === expected || (expected === 'number' && opt.type === 'integer')),
    );
    mapping[key] = match
      ? { type: 'ref', content: [match.node_id, match.field] }
      : { type: 'constant', content: defaultConstantForType(expected) };
  }
  return mapping;
}

export interface SubgraphNodeBuildOptions {
  version?: number;
  nodeId?: string;
  inputSchema?: Record<string, unknown>;
  outputSchema?: Record<string, unknown>;
  upstreamOptions?: VariableOption[];
}

/** 从已发布模块构造固定 pin 版本号的 `subgraph` IR 节点（绝不写 latest 跟随）。 */
export function buildSubgraphNodeFromModule(module: ModuleItem, options: SubgraphNodeBuildOptions = {}): IRNode {
  const rawPin = options.version ?? module.version;
  const pin = Number.isInteger(rawPin) && rawPin >= 1 ? rawPin : 1;
  const inputSchema = options.inputSchema ?? module.input_schema;
  return {
    id: options.nodeId ?? 'subgraph_1',
    type: 'subgraph',
    config: {
      title: `${module.title || module.workflow_id}（子流程）`,
      target_workflow_id: module.workflow_id,
      target_version: pin,
      input_mapping: subgraphInputMappingDefaults(inputSchema, options.upstreamOptions ?? []),
    },
    ...(options.outputSchema !== undefined ? { output_schema: JSON.parse(JSON.stringify(options.outputSchema)) as Record<string, unknown> } : {}),
  };
}

/** 复制一个已有节点（新 id + 新坐标，保留配置与输出结构）。 */
export function duplicateNodeJSON(
  node: IRNode,
  newId: string,
  position: { x: number; y: number },
): WorkflowNodeJSON {
  const data: Record<string, unknown> = JSON.parse(JSON.stringify(node.config)) as Record<string, unknown>;
  if (node.output_schema !== undefined) {
    data.output_schema = JSON.parse(JSON.stringify(node.output_schema)) as Record<string, unknown>;
  }
  return {
    id: newId,
    type: node.type,
    meta: { position },
    data,
  };
}
