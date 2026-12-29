/** 校验问题定位、类型过滤与禁用表达式（expression）检测的纯函数集合。 */

import type { IFlowValue, IRNode, ValidationIssue, VariableOption, WorkflowIR } from './types/workflow-ir';

const TYPE_COMPAT: Record<string, string[]> = {
  integer: ['integer', 'number'],
  number: ['number'],
  string: ['string'],
  boolean: ['boolean'],
  object: ['object'],
  array: ['array'],
};

const SCALAR_EXCLUDED_TYPES = new Set(['object', 'array']);

export function parseTypeList(typeText: string | undefined | null): string[] {
  if (!typeText) {
    return [];
  }
  return typeText
    .split('/')
    .map((item) => item.trim())
    .filter(Boolean);
}

/** 去掉 `config.` 前缀，便于比较 `values.amount` 与 `config.values.amount`。 */
export function normalizeFieldPath(path: string | null | undefined): string {
  return (path ?? '').replace(/^config\./, '');
}

/** 判断两个字段路径是否指向同一字段或父子字段（支持 `a.b[0]` 数组下标写法）。 */
export function fieldPathsOverlap(left: string | null | undefined, right: string | null | undefined): boolean {
  const a = normalizeFieldPath(left);
  const b = normalizeFieldPath(right);
  if (!a || !b) {
    return false;
  }
  if (a === b) {
    return true;
  }
  return (
    a.startsWith(`${b}.`) ||
    b.startsWith(`${a}.`) ||
    a.startsWith(`${b}[`) ||
    b.startsWith(`${a}[`)
  );
}

/** 某个节点 + 字段路径上的校验问题列表。 */
export function issuesForField(
  issues: ValidationIssue[] | null | undefined,
  nodeId: string | null | undefined,
  fieldPath: string,
): ValidationIssue[] {
  if (!issues || !nodeId) {
    return [];
  }
  return issues.filter(
    (issue) => issue.node_id === nodeId && !!issue.field_path && fieldPathsOverlap(issue.field_path, fieldPath),
  );
}

/** 某个节点上的全部校验问题。 */
export function issuesForNode(
  issues: ValidationIssue[] | null | undefined,
  nodeId: string | null | undefined,
): ValidationIssue[] {
  if (!issues || !nodeId) {
    return [];
  }
  return issues.filter((issue) => issue.node_id === nodeId);
}

/** 在问题列表中定位一条问题的下标（用于报告列表高亮与双向定位）。 */
export function issueIndexIn(
  issues: ValidationIssue[] | null | undefined,
  issue: ValidationIssue | null | undefined,
): number {
  if (!issues || !issue) {
    return -1;
  }
  return issues.indexOf(issue);
}

/** 类型是否兼容（与后端 `TYPE_COMPAT` 口径一致：integer 可给 number）。 */
export function isTypeCompatible(optionType: string | undefined, expectedTypes: string[]): boolean {
  if (expectedTypes.length === 0) {
    return true;
  }
  const actual = parseTypeList(optionType);
  if (actual.length === 0 || actual.includes('any')) {
    return true;
  }
  const allowed = new Set<string>();
  for (const expected of expectedTypes) {
    for (const compatible of TYPE_COMPAT[expected] ?? [expected]) {
      allowed.add(compatible);
    }
  }
  return actual.some((item) => allowed.has(item));
}

/** 按字段期望类型过滤上游变量（无期望类型时不过滤）。 */
export function filterOptionsByType(
  options: VariableOption[],
  expectedTypes: string[],
): VariableOption[] {
  if (expectedTypes.length === 0) {
    return options;
  }
  return options.filter((option) => isTypeCompatible(option.type, expectedTypes));
}

/** 条件比较只接受标量字段：过滤掉 object/array 类型的上游变量。 */
export function filterConditionOptions(options: VariableOption[]): VariableOption[] {
  return options.filter((option) => {
    const types = parseTypeList(option.type);
    return !types.some((item) => SCALAR_EXCLUDED_TYPES.has(item));
  });
}

export function isExpressionValue(value: unknown): boolean {
  return !!value && typeof value === 'object' && (value as IFlowValue).type === 'expression';
}

/** 检测节点绑定里出现的禁用 expression 值（前端侧即时提示，后端校验兜底）。 */
export function findExpressionBindings(node: IRNode): Array<{ fieldPath: string; label: string }> {
  const found: Array<{ fieldPath: string; label: string }> = [];
  for (const [group, value] of Object.entries(node.config)) {
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      continue;
    }
    for (const [key, spec] of Object.entries(value as Record<string, unknown>)) {
      if (isExpressionValue(spec)) {
        found.push({ fieldPath: `config.${group}.${key}`, label: `${group}.${key}` });
      }
    }
  }
  return found;
}

/** 构造一条前端侧禁用表达式问题，便于在属性面板内联标红。 */
export function expressionIssue(nodeId: string, fieldPath: string): ValidationIssue {
  return {
    code: 'expression_forbidden',
    severity: 'error',
    node_id: nodeId,
    field_path: fieldPath,
    message_zh: '禁止使用脚本表达式 (expression),请改用引用变量、常量或文本模板',
    suggestion_zh: '在绑定方式下拉框中选择引用上游变量、常量或文本模板',
  };
}

/** 扫描整个 IR 中禁用的 expression 绑定，返回带节点 ID 的问题列表。 */
export function forbiddenExpressionIssues(ir: WorkflowIR): ValidationIssue[] {
  const issues: ValidationIssue[] = [];
  for (const node of ir.nodes) {
    for (const item of findExpressionBindings(node)) {
      issues.push(expressionIssue(node.id, item.fieldPath));
    }
  }
  return issues;
}

/** 是否存在任何禁用表达式（用于画布只读提示或表单校验）。 */
export function hasForbiddenExpression(ir: WorkflowIR): boolean {
  return forbiddenExpressionIssues(ir).length > 0;
}
