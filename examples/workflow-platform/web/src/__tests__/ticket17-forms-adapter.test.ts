import { describe, expect, it } from 'vitest';
import {
  ADDABLE_NODE_TYPES,
  buildNodeJSON,
  defaultNodeConfig,
  duplicateNodeJSON,
  isForbiddenNodeType,
  nextNodeId,
  nextNodePosition,
} from '../node-library';
import {
  defaultRegistryCatalog,
  fieldsFromSchema,
  findAgentTemplate,
  findToolDefinition,
  normalizeRegistryCatalog,
  roleOptionsFromCatalog,
} from '../registry-catalog';
import { CONDITION_INVOICE_IR } from '../templates/invoice';
import type { VariableOption, WorkflowIR } from '../types/workflow-ir';
import { isEditableTarget, undoRedoShortcut } from '../undo-redo';
import {
  expressionIssue,
  fieldPathsOverlap,
  filterConditionOptions,
  filterOptionsByType,
  findExpressionBindings,
  forbiddenExpressionIssues,
  hasForbiddenExpression,
  isTypeCompatible,
  issueIndexIn,
  issuesForField,
  normalizeFieldPath,
} from '../validation-helpers';
import {
  removeNodeConfigKeyInIR,
  sameIrSnapshot,
  updateNodeConfigInIR,
} from '../workflow-adapter/adapter';

function option(nodeId: string, field: string, type: string): VariableOption {
  return {
    node_id: nodeId,
    node_title: nodeId,
    field,
    type,
    label: `${nodeId}.${field} (${type})`,
  };
}

describe('票 17：注册目录 adapter（/registries 解析、Schema 表单字段与角色下拉）', () => {
  it('解析后端 /registries 响应，非法/缺失时回退默认目录', () => {
    const parsed = normalizeRegistryCatalog({
      agents: [
        {
          agent_ref: 'custom_agent',
          title: '合同复核员',
          input_schema: {
            type: 'object',
            properties: { contract_no: { type: 'string', title: '合同编号' } },
            required: ['contract_no'],
          },
          output_schema: { type: 'object', properties: {} },
          timeout_seconds: 90,
        },
      ],
      tools: [
        {
          tool_id: 'clause_check',
          version: '2.1.0',
          title: '条款校验',
          input_schema: { type: 'object', properties: { clause: { type: 'string', title: '条款' } } },
          output_schema: { type: 'object', properties: {} },
          side_effect: 'read',
        },
      ],
      approver_roles: [{ approver_role: 'risk_officer', label: '风控专员', approvers: ['u1'] }],
    });
    expect(parsed.agents[0].agent_ref).toBe('custom_agent');
    expect(parsed.tools[0].version).toBe('2.1.0');
    expect(roleOptionsFromCatalog(parsed)).toEqual([{ value: 'risk_officer', label: '风控专员 (risk_officer)' }]);
    expect(findAgentTemplate(parsed, 'custom_agent')?.title).toBe('合同复核员');
    expect(findToolDefinition(parsed, 'clause_check')?.title).toBe('条款校验');

    const fallback = normalizeRegistryCatalog({ agents: 'oops', tools: null, approver_roles: [] });
    const defaults = defaultRegistryCatalog();
    expect(fallback.agents.map((item) => item.agent_ref)).toEqual(defaults.agents.map((item) => item.agent_ref));
    expect(fallback.tools.map((item) => item.tool_id)).toEqual(defaults.tools.map((item) => item.tool_id));
    expect(fallback.approver_roles.length).toBeGreaterThan(0);
  });

  it('按 JSON Schema 生成中文字段定义（title/required/type/description 与补充字段）', () => {
    const fields = fieldsFromSchema(
      {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码', description: '业务发票编号' },
          amount: { type: 'number', title: '发票金额' },
          tags: { type: ['string', 'null'] },
        },
        required: ['invoice_no'],
      },
      ['amount', 'extra_field'],
    );
    expect(fields.map((field) => field.key)).toEqual(['invoice_no', 'amount', 'tags', 'extra_field']);
    expect(fields[0]).toMatchObject({ label: '发票号码', type: 'string', required: true, description: '业务发票编号' });
    expect(fields[1]).toMatchObject({ label: '发票金额', type: 'number', required: false });
    expect(fields[2].label).toBe('tags');
    expect(fields[2].type).toBe('string/null');
    expect(fields[3]).toEqual({ key: 'extra_field', label: 'extra_field' });
  });
});

describe('票 17：变量选择器类型过滤与支配作用域（B3）', () => {
  const options = [
    option('start', 'invoice_no', 'string'),
    option('start', 'amount', 'number'),
    option('extract_invoice', 'amount', 'number'),
    option('extract_invoice', 'count', 'integer'),
    option('extract_invoice', 'meta', 'object'),
    option('extract_invoice', 'tags', 'array'),
  ];

  it('按期望类型过滤，integer 可兼容 number 口径与后端一致', () => {
    expect(isTypeCompatible('number', ['integer'])).toBe(true);
    expect(isTypeCompatible('integer', ['number'])).toBe(false);
    expect(isTypeCompatible('string', ['number'])).toBe(false);
    expect(isTypeCompatible('any', ['number'])).toBe(true);
    expect(isTypeCompatible('string', [])).toBe(true);

    const forString = filterOptionsByType(options, ['string']);
    expect(forString.map((item) => `${item.node_id}.${item.field}`)).toEqual(['start.invoice_no']);

    const forNumber = filterOptionsByType(options, ['number']);
    expect(forNumber.map((item) => `${item.node_id}.${item.field}`)).toEqual([
      'start.amount',
      'extract_invoice.amount',
    ]);
    expect(filterOptionsByType(options, [])).toHaveLength(options.length);
  });

  it('条件比较只保留标量字段，排除 object/array', () => {
    const scalar = filterConditionOptions(options);
    expect(scalar.map((item) => item.field)).toEqual(['invoice_no', 'amount', 'amount', 'count']);
  });
});

describe('票 17：字段错误定位与禁用表达式（expression）检测', () => {
  it('字段路径匹配兼容 config 前缀与数组下标，支持父子字段', () => {
    expect(normalizeFieldPath('config.branches[0].conditions[0].left')).toBe('branches[0].conditions[0].left');
    expect(fieldPathsOverlap('config.branches[0].conditions[0].left', 'config.branches[0]')).toBe(true);
    expect(fieldPathsOverlap('config.branches[0].conditions[0].left', 'config.branches[0].conditions[0]')).toBe(true);
    expect(fieldPathsOverlap('values.amount', 'config.values.amount')).toBe(true);
    expect(fieldPathsOverlap('config.inputs.amount', 'config.inputs.invoice_no')).toBe(false);
  });

  it('按节点与字段筛选问题并可定位报告下标', () => {
    const issues = [
      {
        code: 'required_input_unbound',
        severity: 'error',
        node_id: 'verify_invoice',
        field_path: 'config.inputs.invoice_no',
        message_zh: '必填参数未绑定',
      },
      {
        code: 'ref_not_upstream',
        severity: 'error',
        node_id: 'amount_check',
        field_path: 'config.branches[0].conditions[0].left',
        message_zh: '不能引用非支配上游',
      },
    ];
    expect(issuesForField(issues, 'verify_invoice', 'inputs.invoice_no')).toHaveLength(1);
    expect(issuesForField(issues, 'verify_invoice', 'inputs.amount')).toHaveLength(0);
    expect(issuesForField(issues, 'amount_check', 'config.branches[0]')).toHaveLength(1);
    expect(issueIndexIn(issues, issues[1])).toBe(1);
    expect(issueIndexIn(issues, null)).toBe(-1);
  });

  it('识别节点绑定中的禁用 expression 值并生成中文问题', () => {
    const ir: WorkflowIR = JSON.parse(JSON.stringify(CONDITION_INVOICE_IR)) as WorkflowIR;
    expect(hasForbiddenExpression(ir)).toBe(false);
    const tool = ir.nodes.find((node) => node.id === 'verify_invoice')!;
    (tool.config.inputs as Record<string, unknown>).invoice_no = { type: 'expression', content: 'a+b' };
    const found = findExpressionBindings(tool);
    expect(found).toEqual([{ fieldPath: 'config.inputs.invoice_no', label: 'inputs.invoice_no' }]);
    const issues = forbiddenExpressionIssues(ir);
    expect(issues).toHaveLength(1);
    expect(issues[0]).toMatchObject({
      code: 'expression_forbidden',
      node_id: 'verify_invoice',
      field_path: 'config.inputs.invoice_no',
    });
    expect(issues[0].message_zh).toContain('禁止使用脚本表达式');
    expect(hasForbiddenExpression(ir)).toBe(true);
    expect(expressionIssue('n1', 'config.x').message_zh).toContain('expression');
  });
});

describe('票 17：节点库与配置更新（禁 expression/代码节点、复制与限额默认值）', () => {
  it('节点库不提供 expression/code 节点类型', () => {
    const types = ADDABLE_NODE_TYPES.map((item) => item.type);
    expect(types).toContain('agent');
    expect(types).toContain('tool');
    expect(types).toContain('condition');
    expect(types).toContain('approval');
    expect(types).not.toContain('expression');
    expect(types).not.toContain('code');
    expect(isForbiddenNodeType('expression')).toBe(true);
    expect(isForbiddenNodeType('code')).toBe(true);
    expect(isForbiddenNodeType('JavaScript')).toBe(true);
    expect(isForbiddenNodeType('agent')).toBe(false);
  });

  it('新节点默认配置含模板/限额/工具版本/审批角色，复制保留配置与输出结构', () => {
    const catalog = defaultRegistryCatalog();
    const agent = defaultNodeConfig('agent', catalog);
    expect(agent.agent_ref).toBe('invoice_extractor');
    expect(agent.limits).toEqual({ model_call_run_limit: 8, tool_call_run_limit: 20 });
    expect(agent.instructions).toBe('');

    const tool = defaultNodeConfig('tool', catalog);
    expect(tool).toMatchObject({ tool_id: 'invoice_verify', tool_version: '1.0.0' });

    const approval = defaultNodeConfig('approval', catalog);
    expect(approval.approver_role).toBe('finance_lead');

    const json = buildNodeJSON('approval', 'approval_9', { x: 10, y: 20 }, catalog);
    expect(json.data).toMatchObject({
      title: '人工审批',
      output_schema: { type: 'object', properties: { decision: { type: 'string' }, comment: { type: 'string' } } },
    });

    const source = CONDITION_INVOICE_IR.nodes.find((node) => node.id === 'verify_invoice')!;
    const copied = duplicateNodeJSON(source, 'tool_9', { x: 50, y: 60 });
    expect(copied.id).toBe('tool_9');
    expect(copied.type).toBe('tool');
    expect(copied.data).toMatchObject(source.config as Record<string, unknown>);
    expect(copied.data.output_schema).toEqual(source.output_schema);
    expect(copied.meta?.position).toEqual({ x: 50, y: 60 });
  });

  it('节点 ID 按同类型数量递增且避开已有 ID；坐标优先放在选中节点右侧', () => {
    expect(nextNodeId(CONDITION_INVOICE_IR.nodes, 'approval')).toBe('approval_1');
    expect(nextNodeId(CONDITION_INVOICE_IR.nodes, 'tool')).toBe('tool_2');
    expect(nextNodeId([{ id: 'agent_1', type: 'agent' }, { id: 'agent_2', type: 'agent' }], 'agent')).toBe('agent_3');
    expect(nextNodeId([{ id: 'agent_2', type: 'agent' }], 'agent')).toBe('agent_3');

    const position = nextNodePosition(
      { ...CONDITION_INVOICE_IR, ui: { positions: { verify_invoice: { x: 100, y: 50 } } } },
      'verify_invoice',
      3,
    );
    expect(position).toEqual({ x: 360, y: 90 });
  });
});

describe('票 17：配置更新与快照比较（撤销/重做基础）', () => {
  it('更新/删除任意节点配置字段并比较逻辑与坐标快照', () => {
    const base = JSON.parse(JSON.stringify(CONDITION_INVOICE_IR)) as WorkflowIR;
    const updated = updateNodeConfigInIR(base, 'extract_invoice', {
      instructions: '只提取要素',
      limits: { model_call_run_limit: 5, tool_call_run_limit: 10 },
    });
    const agent = updated.nodes.find((node) => node.id === 'extract_invoice')!;
    expect(agent.config.instructions).toBe('只提取要素');
    expect(agent.config.limits).toEqual({ model_call_run_limit: 5, tool_call_run_limit: 10 });

    const removed = removeNodeConfigKeyInIR(updated, 'extract_invoice', 'instructions');
    expect(removed.nodes.find((node) => node.id === 'extract_invoice')!.config.instructions).toBeUndefined();

    // 仅拖动位置：逻辑等价但坐标快照不同
    const moved: WorkflowIR = {
      ...base,
      ui: { ...(base.ui ?? {}), positions: { ...(base.ui?.positions ?? {}), verify_invoice: { x: 999, y: 888 } } },
    };
    expect(sameIrSnapshot(base, base)).toBe(true);
    expect(sameIrSnapshot(base, moved)).toBe(false);
    expect(sameIrSnapshot(base, updated)).toBe(false);
  });
});

describe('票 17：撤销/重做快捷键判定不与输入框冲突', () => {
  it('识别 Ctrl/Cmd+Z 与 Shift 组合，忽略 Alt 与非 Z 键', () => {
    expect(undoRedoShortcut({ key: 'z', metaKey: true, ctrlKey: false, shiftKey: false, altKey: false })).toBe('undo');
    expect(undoRedoShortcut({ key: 'Z', ctrlKey: true, metaKey: false, shiftKey: false, altKey: false })).toBe('undo');
    expect(undoRedoShortcut({ key: 'z', metaKey: true, ctrlKey: false, shiftKey: true, altKey: false })).toBe('redo');
    expect(undoRedoShortcut({ key: 'z', ctrlKey: true, metaKey: false, shiftKey: true, altKey: false })).toBe('redo');
    expect(undoRedoShortcut({ key: 'z', ctrlKey: true, metaKey: false, shiftKey: false, altKey: true })).toBeNull();
    expect(undoRedoShortcut({ key: 'x', ctrlKey: true, metaKey: false, shiftKey: false, altKey: false })).toBeNull();
    expect(undoRedoShortcut({ key: 'z', ctrlKey: false, metaKey: false, shiftKey: false, altKey: false })).toBeNull();
  });

  it('输入控件（input/textarea/select/contenteditable）不劫持快捷键', () => {
    const input = document.createElement('input');
    const textarea = document.createElement('textarea');
    const select = document.createElement('select');
    const editable = document.createElement('div');
    Object.defineProperty(editable, 'isContentEditable', { value: true });
    const canvas = document.createElement('div');
    expect(isEditableTarget(input)).toBe(true);
    expect(isEditableTarget(textarea)).toBe(true);
    expect(isEditableTarget(select)).toBe(true);
    expect(isEditableTarget(editable)).toBe(true);
    expect(isEditableTarget(canvas)).toBe(false);
    expect(isEditableTarget(null)).toBe(false);
  });
});
