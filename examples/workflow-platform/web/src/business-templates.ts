import type { WorkflowIR } from './types/workflow-ir';
import { INVOICE_APPROVAL_IR } from './templates/invoice';
import fallbackData from './business-templates-fallback.json';

export interface BusinessTemplateItem {
  key: string;
  title: string;
  workflow_id: string;
  description_zh?: string;
  operation_guide_zh?: string;
  ir: WorkflowIR;
}

const LEGACY_TEMPLATE_KEYS = new Set([
  'invoice_condition',
  'invoice_minimal',
  'invoice_approval',
  'invoice_parallel',
]);

const invoiceFallback: BusinessTemplateItem = {
  key: 'invoice_approval',
  title: '发票审核',
  workflow_id: 'invoice_approval',
  description_zh: '发票要素提取与真伪查验，大额提交财务主管审批。',
  operation_guide_zh: '入口路径: 工作台顶部「模板」下拉选择「发票审核」或点击「加载发票审批模板」。 字段示例: 填写 invoice_no=INV-2026-001 (发票号码), amount=80000 (金额), seller=示例供应商 (销售方, 必填, 试运行表单可编辑)。 金额阈值与审批角色: amount >= 50000 进入 finance_lead (财务主管) 审批, amount < 50000 走 default 免审分支直达 auto_summary。 通过/驳回结果查看: 审批结果与汇总说明在 approved_summary / rejected_summary / auto_summary 对应汇总节点的 output (含 result=approved/rejected/auto_approved 与 decision/comment, 见 node_states 中该节点 output; 驳回为 result=rejected 并保留真实 decision/comment); 最终 run 的 end output 字段为 invoice_no/amount/verified/branch (不含 result), 审批结论请按 branch 或汇总节点 output 读取。 防错提示: invoice_no 以 INVALID 开头(含 INVALID 前缀)会体现在查验字段 verified=false, 但原发票 IR 免审判断仅按金额阈值 (<5 万仍走免审分支), 如需查验异常强制审批可使用合同/报销模板同类 OR 条件规则或另发新版本发票流程; 请勿把含税金额误填为未税金额。',
  ir: INVOICE_APPROVAL_IR,
};

export const FALLBACK_BUSINESS_TEMPLATES: BusinessTemplateItem[] = [
  invoiceFallback,
  ...(fallbackData as unknown as BusinessTemplateItem[]),
];

export function isBusinessTemplateKey(value: string): boolean {
  return !LEGACY_TEMPLATE_KEYS.has(value);
}

function isUsableItem(raw: unknown): raw is BusinessTemplateItem {
  if (!raw || typeof raw !== 'object') return false;
  const item = raw as Partial<BusinessTemplateItem>;
  return Boolean(
    typeof item.key === 'string' &&
      typeof item.title === 'string' &&
      item.ir &&
      typeof item.ir === 'object' &&
      Array.isArray(item.ir.nodes) &&
      Array.isArray(item.ir.edges),
  );
}

/** Merge API catalog with builtin fallback so offline/mock failures never hide templates. */
export function mergeBusinessTemplates(remote: unknown): BusinessTemplateItem[] {
  const merged = new Map<string, BusinessTemplateItem>();
  for (const item of FALLBACK_BUSINESS_TEMPLATES) {
    merged.set(item.key, { ...item, ir: JSON.parse(JSON.stringify(item.ir)) as WorkflowIR });
  }
  if (Array.isArray(remote)) {
    for (const raw of remote) {
      if (!isUsableItem(raw)) continue;
      const fallback = merged.get(raw.key);
      merged.set(raw.key, {
        ...fallback,
        ...raw,
        workflow_id: raw.workflow_id || raw.ir.workflow_id || raw.key,
        operation_guide_zh: raw.operation_guide_zh || fallback?.operation_guide_zh,
        ir: raw.ir,
      });
    }
  }
  return Array.from(merged.values());
}
