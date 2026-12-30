import type { ApprovalInterrupt, WorkflowIR } from '../types/workflow-ir';
import { DEFAULT_RUN_INPUT_TEXT, CONDITION_INVOICE_IR } from '../templates/invoice';
import { GENERIC_APPROVAL_IR } from '../templates/generic';
import { cloneJson } from '../workflow-adapter/adapter';

export const INITIAL_TEMPLATE: WorkflowIR = cloneJson(CONDITION_INVOICE_IR);
export const GENERIC_TEMPLATE_KEY = GENERIC_APPROVAL_IR.workflow_id;
export const GENERIC_GUIDE_TEXT =
  '通用起步模板：填写「事项标题」与「涉及金额」后点试运行。金额 ≥ 10000 时进入「负责人审批」（部门经理 dept_manager），低于 1 万自动通过；可在画布上增删或替换任意节点。';

export const LEGACY_DEMO_OPTION_LIST: Array<{ value: string; label: string }> = [
  { value: 'invoice_condition', label: '条件分支审核（含金额分级）' },
  { value: 'invoice_minimal', label: '最小线性模板' },
  { value: 'invoice_approval', label: '发票人工审批（含通过/驳回）' },
  { value: 'invoice_parallel', label: '并行审核（并行开始/汇合）' },
];

export const PALETTE_SHORT_LABEL: Record<string, string> = {
  subgraph: '子流程引用',
};

export const PALETTE_SHORT_DESC: Record<string, string> = {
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

export const PALETTE_ICONS: Record<string, string> = {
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

export function resolveInitialDemoPresets(prop?: boolean): boolean {
  if (typeof prop === 'boolean') {
    return prop;
  }
  try {
    return new URLSearchParams(window.location.search).get('demo') === '1';
  } catch {
    return false;
  }
}

export function mergeInterruptTodos(prev: ApprovalInterrupt[], incoming: ApprovalInterrupt[]): ApprovalInterrupt[] {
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

export function nodeTitleInIr(node: WorkflowIR['nodes'][number]): string {
  const raw = node.config.title;
  return typeof raw === 'string' && raw ? raw : node.id;
}

export interface TrialInputField {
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

export function trialInputFields(schema: Record<string, unknown> | undefined): TrialInputField[] {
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

export function defaultTrialFieldText(field: TrialInputField): string {
  if (field.name in TRIAL_FIELD_DEFAULT_TEXT) {
    return TRIAL_FIELD_DEFAULT_TEXT[field.name];
  }
  return field.type === 'number' || field.type === 'integer' ? '0' : '';
}
