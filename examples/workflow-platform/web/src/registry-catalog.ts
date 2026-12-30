/** 预注册 AI 助手模板、业务工具与审批角色目录（与后端 `/api/v1/registries` 对齐）。 */

export interface JsonSchemaProperty {
  type?: string | string[];
  title?: string;
  description?: string;
  enum?: unknown[];
}

export interface JsonSchema {
  type?: string;
  title?: string;
  description?: string;
  properties?: Record<string, JsonSchemaProperty>;
  required?: string[];
}

export interface AgentCatalogItem {
  agent_ref: string;
  title: string;
  input_schema: JsonSchema;
  output_schema: JsonSchema;
  timeout_seconds?: number;
}

export interface ToolCatalogItem {
  tool_id: string;
  version: string;
  title: string;
  input_schema: JsonSchema;
  output_schema: JsonSchema;
  side_effect?: string;
  timeout_seconds?: number;
}

export interface ApproverRoleCatalogItem {
  approver_role: string;
  label: string;
  approvers: string[];
}

export interface RegistryCatalog {
  agents: AgentCatalogItem[];
  tools: ToolCatalogItem[];
  approver_roles: ApproverRoleCatalogItem[];
}

/** 表单字段定义：由注册模板/工具的 input_schema 或已有绑定生成。 */
export interface FieldSpec {
  key: string;
  label: string;
  type?: string;
  required?: boolean;
  description?: string;
}

const FALLBACK_CATALOG: RegistryCatalog = {
  agents: [
    {
      agent_ref: 'invoice_extractor',
      title: '发票要素提取员',
      input_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          amount: { type: 'number', title: '发票金额' },
          seller: { type: 'string', title: '销售方' },
        },
        required: ['invoice_no', 'amount'],
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          amount: { type: 'number', title: '发票金额' },
          seller: { type: 'string', title: '销售方' },
          category: { type: 'string', title: '费用类别' },
        },
      },
      timeout_seconds: 120,
    },
  ],
  tools: [
    {
      tool_id: 'invoice_verify',
      version: '1.0.0',
      title: '发票真伪查验',
      input_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string', title: '发票号码' },
          amount: { type: 'number', title: '发票金额' },
        },
        required: ['invoice_no'],
      },
      output_schema: {
        type: 'object',
        properties: {
          invoice_no: { type: 'string' },
          verified: { type: 'boolean', title: '查验通过' },
          risk_level: { type: 'string', title: '风险等级' },
        },
      },
      side_effect: 'read',
      timeout_seconds: 30,
    },
  ],
  approver_roles: [
    { approver_role: 'finance_lead', label: '财务主管', approvers: ['user_finance_zhang', 'user_finance_wang'] },
    { approver_role: 'dept_manager', label: '部门经理', approvers: ['user_dept_li'] },
    { approver_role: 'general_manager', label: '总经理', approvers: ['user_gm_chen'] },
  ],
};

function cloneCatalog<T>(source: T): T {
  return JSON.parse(JSON.stringify(source)) as T;
}

/** 离线/接口不可用时的默认目录（与后端内置注册表一致）。 */
export function defaultRegistryCatalog(): RegistryCatalog {
  return cloneCatalog(FALLBACK_CATALOG);
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {};
}

function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function normalizeSchema(raw: unknown): JsonSchema {
  const record = asRecord(raw);
  const properties: Record<string, JsonSchemaProperty> = {};
  for (const [key, value] of Object.entries(asRecord(record.properties))) {
    properties[key] = asRecord(value) as JsonSchemaProperty;
  }
  const required = asArray(record.required).filter((item): item is string => typeof item === 'string');
  return {
    ...(typeof record.type === 'string' ? { type: record.type } : {}),
    ...(typeof record.title === 'string' ? { title: record.title } : {}),
    ...(typeof record.description === 'string' ? { description: record.description } : {}),
    properties,
    required,
  };
}

function normalizeAgents(raw: unknown): AgentCatalogItem[] {
  const items: AgentCatalogItem[] = [];
  for (const entry of asArray(raw)) {
    const record = asRecord(entry);
    if (typeof record.agent_ref !== 'string' || !record.agent_ref) {
      continue;
    }
    items.push({
      agent_ref: record.agent_ref,
      title: typeof record.title === 'string' ? record.title : record.agent_ref,
      input_schema: normalizeSchema(record.input_schema),
      output_schema: normalizeSchema(record.output_schema),
      ...(typeof record.timeout_seconds === 'number' ? { timeout_seconds: record.timeout_seconds } : {}),
    });
  }
  return items;
}

function normalizeTools(raw: unknown): ToolCatalogItem[] {
  const items: ToolCatalogItem[] = [];
  for (const entry of asArray(raw)) {
    const record = asRecord(entry);
    if (typeof record.tool_id !== 'string' || !record.tool_id) {
      continue;
    }
    items.push({
      tool_id: record.tool_id,
      version: typeof record.version === 'string' ? record.version : '1.0.0',
      title: typeof record.title === 'string' ? record.title : record.tool_id,
      input_schema: normalizeSchema(record.input_schema),
      output_schema: normalizeSchema(record.output_schema),
      ...(typeof record.side_effect === 'string' ? { side_effect: record.side_effect } : {}),
      ...(typeof record.timeout_seconds === 'number' ? { timeout_seconds: record.timeout_seconds } : {}),
    });
  }
  return items;
}

function normalizeRoles(raw: unknown): ApproverRoleCatalogItem[] {
  const items: ApproverRoleCatalogItem[] = [];
  for (const entry of asArray(raw)) {
    const record = asRecord(entry);
    if (typeof record.approver_role !== 'string' || !record.approver_role) {
      continue;
    }
    items.push({
      approver_role: record.approver_role,
      label: typeof record.label === 'string' ? record.label : record.approver_role,
      approvers: asArray(record.approvers).filter((item): item is string => typeof item === 'string'),
    });
  }
  return items;
}

/** 解析 `/api/v1/registries` 响应；缺失或非法部分回退到内置默认目录。 */
export function normalizeRegistryCatalog(raw: unknown): RegistryCatalog {
  const fallback = defaultRegistryCatalog();
  const record = asRecord(raw);
  const agents = normalizeAgents(record.agents);
  const tools = normalizeTools(record.tools);
  const roles = normalizeRoles(record.approver_roles);
  return {
    agents: agents.length > 0 ? agents : fallback.agents,
    tools: tools.length > 0 ? tools : fallback.tools,
    approver_roles: roles.length > 0 ? roles : fallback.approver_roles,
  };
}

export function findAgentTemplate(catalog: RegistryCatalog, agentRef: string): AgentCatalogItem | undefined {
  return catalog.agents.find((item) => item.agent_ref === agentRef);
}

export function findToolDefinition(catalog: RegistryCatalog, toolId: string): ToolCatalogItem | undefined {
  return catalog.tools.find((item) => item.tool_id === toolId);
}

export function typeTextOf(prop: JsonSchemaProperty | undefined): string {
  if (!prop) {
    return 'any';
  }
  const raw = prop.type;
  if (typeof raw === 'string') {
    return raw;
  }
  if (Array.isArray(raw) && raw.length > 0) {
    return raw.filter((item) => typeof item === 'string').join('/');
  }
  return 'any';
}

/** 把 JSON Schema 属性转成中文表单字段定义（label/type/required/description）。 */
export function fieldsFromSchema(schema: JsonSchema | undefined, existingKeys: string[] = []): FieldSpec[] {
  const properties = schema?.properties ?? {};
  const required = new Set(schema?.required ?? []);
  const fields: FieldSpec[] = [];
  const seen = new Set<string>();
  for (const [key, prop] of Object.entries(properties)) {
    seen.add(key);
    const label = typeof prop.title === 'string' && prop.title.trim() ? prop.title : key;
    fields.push({
      key,
      label,
      type: typeTextOf(prop),
      required: required.has(key),
      ...(typeof prop.description === 'string' && prop.description ? { description: prop.description } : {}),
    });
  }
  for (const key of existingKeys) {
    if (seen.has(key)) {
      continue;
    }
    fields.push({ key, label: key });
  }
  return fields;
}

export function roleOptionsFromCatalog(catalog: RegistryCatalog): Array<{ value: string; label: string }> {
  return catalog.approver_roles.map((item) => ({
    value: item.approver_role,
    label: `${item.label} (${item.approver_role})`,
  }));
}

export function roleLabelOf(catalog: RegistryCatalog, role: string): string {
  const found = catalog.approver_roles.find((item) => item.approver_role === role);
  return found ? found.label : role;
}

const NON_INVOICE_FALLBACK_AGENTS: AgentCatalogItem[] = [
  {
    agent_ref: 'contract_clause_extractor',
    title: '合同条款要素提取员',
    input_schema: {
      type: 'object',
      properties: {
        contract_no: { type: 'string', title: '合同编号' },
        amount: { type: 'number', title: '合同金额' },
        seller: { type: 'string', title: '相对方' },
      },
      required: ['contract_no', 'amount'],
    },
    output_schema: {
      type: 'object',
      properties: {
        contract_no: { type: 'string' },
        amount: { type: 'number' },
        seller: { type: 'string' },
        clause_summary: { type: 'string' },
      },
    },
    timeout_seconds: 120,
  },
  {
    agent_ref: 'expense_extractor',
    title: '报销单要素提取员',
    input_schema: {
      type: 'object',
      properties: {
        expense_no: { type: 'string', title: '报销单号' },
        amount: { type: 'number', title: '报销金额' },
        applicant: { type: 'string', title: '申请人' },
      },
      required: ['expense_no', 'amount'],
    },
    output_schema: {
      type: 'object',
      properties: {
        expense_no: { type: 'string' },
        amount: { type: 'number' },
        applicant: { type: 'string' },
        category: { type: 'string' },
      },
    },
    timeout_seconds: 120,
  },
];

const NON_INVOICE_FALLBACK_TOOLS: ToolCatalogItem[] = [
  {
    tool_id: 'contract_risk_check',
    version: '1.0.0',
    title: '合同条款风险筛查',
    input_schema: {
      type: 'object',
      properties: {
        contract_no: { type: 'string', title: '合同编号' },
        amount: { type: 'number', title: '合同金额' },
      },
      required: ['contract_no', 'amount'],
    },
    output_schema: {
      type: 'object',
      properties: {
        contract_no: { type: 'string' },
        compliant: { type: 'boolean' },
        risk_level: { type: 'string' },
      },
    },
    side_effect: 'read',
    timeout_seconds: 30,
  },
  {
    tool_id: 'expense_policy_check',
    version: '1.0.0',
    title: '报销制度合规校验',
    input_schema: {
      type: 'object',
      properties: {
        expense_no: { type: 'string', title: '报销单号' },
        amount: { type: 'number', title: '报销金额' },
      },
      required: ['expense_no', 'amount'],
    },
    output_schema: {
      type: 'object',
      properties: {
        expense_no: { type: 'string' },
        verified: { type: 'boolean' },
        policy_result: { type: 'string' },
      },
    },
    side_effect: 'read',
    timeout_seconds: 30,
  },
];

/** 面向业务工作台时隐藏内置发票演示助手/工具，其余注册项原样保留。 */
export function filterNonInvoicePresets(catalog: RegistryCatalog): RegistryCatalog {
  const agents = catalog.agents.filter((item) => !item.agent_ref.startsWith('invoice_'));
  const tools = catalog.tools.filter((item) => !item.tool_id.startsWith('invoice_'));
  return {
    agents: agents.length > 0 ? agents : cloneCatalog(NON_INVOICE_FALLBACK_AGENTS),
    tools: tools.length > 0 ? tools : cloneCatalog(NON_INVOICE_FALLBACK_TOOLS),
    approver_roles: catalog.approver_roles,
  };
}
